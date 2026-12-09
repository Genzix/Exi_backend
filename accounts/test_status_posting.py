"""Posting a status: idempotent retries, upload checks, live pushes."""

from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase

from accounts import user_preferences
from chats.test_media_retention import _chat, _token, _user


class StatusPostingTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.carol = _user("carol")
        _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _post(self, expect=201, fmt="json", **fields):
        res = self.client.post("/api/status/", fields, format=fmt)
        self.assertEqual(res.status_code, expect, res.content)
        return res.json()

    def test_same_client_id_twice_gives_back_the_first(self):
        first = self._post(status_type="text", text_content="hi", client_id="c-1")
        again = self._post(expect=200, status_type="text", text_content="hi", client_id="c-1")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(first["client_id"], "c-1")
        self.assertEqual(len(user_preferences.get_user_statuses(self.alice.id)), 1)

    def test_different_client_ids_are_different_posts(self):
        self._post(status_type="text", text_content="a", client_id="c-1")
        self._post(status_type="text", text_content="b", client_id="c-2")
        self.assertEqual(len(user_preferences.get_user_statuses(self.alice.id)), 2)

    def test_an_empty_text_status_is_refused(self):
        self._post(expect=400, status_type="text", text_content="   ")

    def test_a_non_image_upload_is_refused(self):
        self._post(
            expect=400,
            fmt="multipart",
            status_type="photo",
            media=SimpleUploadedFile("x.pdf", b"%PDF", content_type="application/pdf"),
        )

    def test_an_oversized_photo_is_refused(self):
        with mock.patch.object(user_preferences, "STATUS_PHOTO_MAX_BYTES", 3):
            self._post(
                expect=413,
                fmt="multipart",
                status_type="photo",
                media=SimpleUploadedFile("p.jpg", b"\xff\xd8jpeg", content_type="image/jpeg"),
            )

    def test_the_audience_is_chat_partners_minus_excluded_and_blocked(self):
        status = {"visibility": "contacts"}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [self.bob.id])
        status = {"visibility": "contacts_except", "excluded_contacts": [self.bob.id]}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [])
        status = {"visibility": "selected", "selected_contacts": [self.carol.id]}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [self.carol.id])
        self.assertEqual(user_preferences.status_audience_ids(self.alice, {"visibility": "nobody"}), [])

        from accounts.models import BlockedUser
        BlockedUser.objects.create(blocker=self.bob, blocked=self.alice)
        status = {"visibility": "contacts"}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [])

    def test_posting_and_deleting_push_to_the_audience(self):
        sent = []
        layer = mock.Mock()

        async def group_send(group, event):
            sent.append((group, event))

        layer.group_send = group_send
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            body = self._post(status_type="text", text_content="hi", visibility="contacts")
            res = self.client.delete(f"/api/status/{body['id']}/")
            self.assertEqual(res.status_code, 200, res.content)

        self.assertEqual(
            [(g, e["event_type"]) for g, e in sent],
            [(f"user_calls_{self.bob.id}", "status_posted"), (f"user_calls_{self.bob.id}", "status_deleted")],
        )
        self.assertEqual(sent[0][1]["status_id"], body["id"])
