"""Message notifications that reply / mark read with the app closed."""
import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import UserDevice
from chats.models import ConversationParticipant, Message
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class MessagePushReplyTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = _user("mpsender")
        self.them = _user("mpreceiver")
        self.chat = _chat(self.me, self.them)
        self.sent = []
        patches = [
            mock.patch("chats.utils._load_firebase_service_account", return_value={"project_id": "exi-test"}),
            mock.patch("chats.utils._get_fcm_v1_access_token", return_value="at"),
            mock.patch("chats.utils.urllib.request.urlopen", side_effect=self._capture),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def _capture(self, req, timeout=None):
        self.sent.append(json.loads(req.data.decode())["message"])
        return mock.MagicMock()

    def _device(self, rich):
        return UserDevice.objects.create(
            user=self.them, device_id=f"d-{rich}", platform="android",
            push_token=f"tok-{rich}", rich_push=rich,
        )

    def _send(self, text="hello there"):
        r = self.client.post(
            f"/api/chats/{self.chat.id}/messages/send/", {"content": text}, format="json"
        )
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def _push_for(self, token):
        return next(m for m in self.sent if m["token"] == token and m["data"].get("type") == "new_message")

    def test_rich_device_gets_data_only_push_with_reply_token(self):
        self._device(True)
        self._send()
        msg = self._push_for("tok-True")
        self.assertNotIn("notification", msg)
        self.assertEqual(msg["android"]["priority"], "HIGH")
        self.assertTrue(msg["data"]["reply_token"])
        self.assertEqual(msg["data"]["body"], "hello there")
        self.assertEqual(msg["data"]["is_group"], "false")

    def test_old_device_keeps_plain_notification(self):
        self._device(False)
        self._send()
        msg = self._push_for("tok-False")
        self.assertIn("notification", msg)
        self.assertNotIn("reply_token", msg["data"])

    def _token(self):
        self._device(True)
        self._send()
        return self._push_for("tok-True")["data"]["reply_token"]

    def test_reply_without_jwt_sends_and_marks_read(self):
        token = self._token()
        self.client.credentials()
        url = f"/api/chats/{self.chat.id}/push-action/"
        body = {"token": token, "action": "reply", "content": "on my way", "client_id": "n1"}
        r = self.client.post(url, body, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        reply = Message.objects.get(id=r.data["id"])
        self.assertEqual(reply.sender_id, self.them.id)
        self.assertEqual(reply.content, "on my way")
        part = ConversationParticipant.objects.get(conversation=self.chat, user=self.them)
        self.assertEqual(part.unread_count, 0)
        # A retried reply (flaky network) is not sent twice.
        again = self.client.post(url, body, format="json")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Message.objects.filter(content="on my way").count(), 1)

    def test_mark_read(self):
        token = self._token()
        self.client.credentials()
        r = self.client.post(
            f"/api/chats/{self.chat.id}/push-action/", {"token": token, "action": "read"}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)

    def test_token_is_bound_to_chat_and_dies_on_sign_out_everywhere(self):
        token = self._token()
        self.client.credentials()
        other = _chat(self.them, _user("someoneelse"))
        r = self.client.post(
            f"/api/chats/{other.id}/push-action/",
            {"token": token, "action": "reply", "content": "x"}, format="json",
        )
        self.assertEqual(r.status_code, 403)
        self.them.revoke_all_sessions()
        r = self.client.post(
            f"/api/chats/{self.chat.id}/push-action/",
            {"token": token, "action": "reply", "content": "x"}, format="json",
        )
        self.assertEqual(r.status_code, 403)
        forged = self.client.post(
            f"/api/chats/{self.chat.id}/push-action/",
            {"token": "nope", "action": "read"}, format="json",
        )
        self.assertEqual(forged.status_code, 403)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class RichPushCategoryTests(APITestCase):
    """Every notification kind reaches rich devices data-only, with a category."""

    def setUp(self):
        cache.clear()
        self.user = _user("rpuser")
        self.other = _user("rpother")
        self.chat = _chat(self.user, self.other)
        UserDevice.objects.create(
            user=self.user, device_id="rich", platform="android", push_token="tok-rich", rich_push=True,
        )
        UserDevice.objects.create(
            user=self.user, device_id="old", platform="android", push_token="tok-old",
        )
        self.sent = []
        patches = [
            mock.patch("chats.utils._load_firebase_service_account", return_value={"project_id": "exi-test"}),
            mock.patch("chats.utils._get_fcm_v1_access_token", return_value="at"),
            mock.patch("chats.utils.urllib.request.urlopen", side_effect=self._capture),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _capture(self, req, timeout=None):
        self.sent.append(json.loads(req.data.decode())["message"])
        return mock.MagicMock()

    def _to(self, token):
        return next(m for m in self.sent if m["token"] == token)

    def test_security_alert(self):
        from accounts.utils import send_security_alert

        send_security_alert(self.user, "new_login_alert", "New device linked", "A Pixel signed in.")
        rich = self._to("tok-rich")
        self.assertNotIn("notification", rich)
        self.assertEqual(rich["data"]["category"], "security")
        self.assertEqual(rich["data"]["title"], "New device linked")
        self.assertTrue(rich["data"]["notification_id"])
        # Older builds still get the plain system notification.
        self.assertIn("notification", self._to("tok-old"))

    def test_missed_call(self):
        from chats.models import Call
        from chats.utils import notify_missed_call

        call = Call.objects.create(
            conversation=self.chat, caller=self.other, callee=self.user, call_type="video", status="missed",
        )
        notify_missed_call(call)
        data = self._to("tok-rich")["data"]
        self.assertEqual(data["category"], "missed_call")
        self.assertEqual(data["conversation_id"], str(self.chat.id))
        self.assertEqual(data["call_type"], "video")
        self.assertEqual(data["sender_name"], "rpother")

    def test_category_rules(self):
        from chats.utils import push_category

        self.assertEqual(push_category("new_message"), "message")
        self.assertEqual(push_category("system", {"type": "password_changed"}), "security")
        self.assertEqual(push_category("system", {"type": "group_added"}), "general")
