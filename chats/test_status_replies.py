"""Replying to a status: it lands in the direct chat, quoting the status."""

from datetime import timedelta
from unittest import mock

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts import user_preferences
from accounts.test_status_posting import _clear_statuses, _jpeg_upload
from chats.models import Conversation, ConversationParticipant, Message
from chats.status_replies import status_reply_payload
from chats.test_media_retention import _chat, _token, _user


class StatusReplyTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.carol = _user("carol")
        self.chat = _chat(self.alice, self.bob)
        self._as(self.alice)
        res = self.client.post(
            "/api/status/",
            {
                "status_type": "text",
                "text_content": "Sunset at the lake",
                "background_color": "#FF5733",
                # Explicit: the default comes from saved preferences.
                "visibility": "contacts",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.status_id = res.json()["id"]

    def tearDown(self):
        _clear_statuses()

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _reply(self, expect=201, status_id=None, **body):
        res = self.client.post(
            f"/api/status/{status_id or self.status_id}/reply/", body, format="json"
        )
        self.assertEqual(res.status_code, expect, res.content)
        return res.json()

    def test_a_reply_lands_in_the_direct_chat_quoting_the_status(self):
        self._as(self.bob)
        body = self._reply(text="Gorgeous!", client_id="r-1")
        self.assertEqual(body["chat_id"], str(self.chat.id))
        self.assertTrue(body["created"])
        message = body["message"]
        self.assertEqual(message["content"], "Gorgeous!")
        quote = message["status_reply"]
        self.assertEqual(quote["status_id"], self.status_id)
        self.assertEqual(quote["owner_id"], self.alice.id)
        self.assertEqual(quote["owner_name"], "alice")
        self.assertEqual(quote["status_type"], "text")
        self.assertEqual(quote["text"], "Sunset at the lake")
        self.assertEqual(quote["background_color"], "#FF5733")
        self.assertFalse(quote["is_expired"])
        self.assertNotIn("preview_path", quote)
        alice_side = ConversationParticipant.objects.get(conversation=self.chat, user=self.alice)
        self.assertEqual(alice_side.unread_count, 1)

    def test_the_poster_sees_the_quote_in_the_thread(self):
        self._as(self.bob)
        self._reply(text="Gorgeous!")
        self._as(self.alice)
        messages = self.client.get(f"/api/chats/{self.chat.id}/messages/").json()
        rows = messages["results"] if isinstance(messages, dict) else messages
        self.assertEqual(rows[0]["status_reply"]["status_id"], self.status_id)

    def test_a_retry_with_the_same_client_id_is_one_message(self):
        self._as(self.bob)
        first = self._reply(text="hi", client_id="r-1")
        again = self._reply(expect=200, text="hi", client_id="r-1")
        self.assertEqual(again["message"]["id"], first["message"]["id"])
        self.assertFalse(again["created"])
        self.assertEqual(Message.objects.filter(conversation=self.chat).count(), 1)

    def test_a_heart_is_sent_as_its_emoji(self):
        self._as(self.bob)
        body = self._reply(kind="reaction")
        self.assertEqual(body["message"]["content"], "❤️")

    def test_a_reply_opens_a_chat_when_there_is_none(self):
        self.alice_and_carol_status = user_preferences.create_status(
            self.alice, "text", text_content="for all", visibility="everyone"
        )
        self._as(self.carol)
        body = self._reply(status_id=self.alice_and_carol_status["id"], text="hey")
        chat = Conversation.objects.get(id=body["chat_id"])
        self.assertEqual(chat.type, "direct")
        self.assertEqual(
            set(chat.participants.values_list("id", flat=True)), {self.alice.id, self.carol.id}
        )

    def test_someone_outside_the_audience_cannot_reply(self):
        self._as(self.carol)
        self._reply(expect=404, text="hi")
        self.assertFalse(Message.objects.exists())

    def test_you_cannot_reply_to_your_own_status(self):
        self._reply(expect=400, text="hi")

    def test_an_empty_reply_is_refused(self):
        self._as(self.bob)
        self._reply(expect=400, text="   ")

    def test_a_missing_status_is_404(self):
        self._as(self.bob)
        self._reply(expect=404, status_id="nope", text="hi")

    def test_a_blocked_replier_is_refused(self):
        from accounts.models import BlockedUser
        BlockedUser.objects.create(blocker=self.alice, blocked=self.bob)
        self._as(self.bob)
        self._reply(expect=404, text="hi")

    def test_the_quote_outlives_the_status_without_its_preview(self):
        snapshot = {
            "status_id": "s-1",
            "status_type": "photo",
            "thumbnail": "abc",
            "preview_path": "status_media/x_preview.jpg",
            "expires_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
        }
        quote = status_reply_payload(snapshot)
        self.assertTrue(quote["is_expired"])
        self.assertEqual(quote["preview_url"], "")
        self.assertEqual(quote["thumbnail"], "abc")

        snapshot["expires_at"] = (timezone.now() + timedelta(hours=1)).isoformat()
        live = status_reply_payload(snapshot)
        self.assertFalse(live["is_expired"])
        self.assertIn("x_preview.jpg", live["preview_url"])


class StatusPreviewOrderTests(APITestCase):
    """Remote storage (boto3) closes the upload once it has sent it; the
    previews must already be made by then."""

    def tearDown(self):
        _clear_statuses()

    def test_previews_survive_a_storage_that_closes_the_file(self):
        from django.core.files.storage import default_storage

        real_save = default_storage.save

        def save_then_close(name, content, *args, **kwargs):
            path = real_save(name, content, *args, **kwargs)
            content.close()
            return path

        alice = _user("alice")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(alice)}")
        with mock.patch.object(default_storage, "save", side_effect=save_then_close):
            res = self.client.post(
                "/api/status/", {"status_type": "photo", "media": _jpeg_upload()}, format="multipart"
            )
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertTrue(body["thumbnail"])
        self.assertEqual((body["width"], body["height"]), (1600, 1200))
