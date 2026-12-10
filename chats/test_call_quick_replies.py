"""Declining a call with a quick message, and the presets behind it."""

from datetime import timedelta

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import Call, ConversationParticipant, Message
from .tests import IN_MEMORY_LAYER, _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class DeclineWithMessageTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = _user("qrcaller")
        self.them = _user("qrcallee")
        self.chat = _chat(self.me, self.them)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _dial(self):
        self._as(self.me)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(
                "/api/calls/",
                {"chat_id": str(self.chat.id), "call_type": "voice"},
                format="json",
            )
        self.assertEqual(r.status_code, 201, r.data)
        return r.data["id"]

    def _reject(self, call_id, body=None, user=None):
        self._as(user or self.them)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                f"/api/calls/{call_id}/reject/", body, format="json" if body else None
            )

    def _texts(self):
        return list(
            Message.objects.filter(conversation=self.chat, message_type="text").order_by(
                "created_at"
            )
        )

    def test_plain_reject_is_unchanged(self):
        call_id = self._dial()
        r = self._reject(call_id)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["status"], "rejected")
        self.assertNotIn("quick_reply", r.data)
        self.assertEqual(self._texts(), [])

    def test_reject_with_message_declines_then_sends_it(self):
        call_id = self._dial()
        r = self._reject(call_id, {"message": "  I'm in a meeting  ", "client_id": "c-1"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Call.objects.get(id=call_id).status, "rejected")
        reply = r.data["quick_reply"]
        self.assertTrue(reply["sent"], reply)
        self.assertEqual(reply["message"]["client_id"], "c-1")

        (msg,) = self._texts()
        self.assertEqual(msg.content, "I'm in a meeting")
        self.assertEqual(msg.sender_id, self.them.id)
        # The call's "Declined" log comes first, then the reason.
        log = Message.objects.get(conversation=self.chat, message_type="call")
        self.assertLess(log.created_at, msg.created_at)
        unread = ConversationParticipant.objects.get(conversation=self.chat, user=self.me)
        self.assertGreaterEqual(unread.unread_count, 1)

    def test_one_reply_per_call(self):
        call_id = self._dial()
        first = self._reject(call_id, {"message": "Call you later"})
        again = self._reject(call_id, {"message": "Call you later"})
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.data["quick_reply"]["duplicate"])
        self.assertEqual(
            again.data["quick_reply"]["message"]["id"],
            first.data["quick_reply"]["message"]["id"],
        )
        self.assertEqual(len(self._texts()), 1)

    def test_bad_message_still_declines(self):
        call_id = self._dial()
        r = self._reject(call_id, {"message": "x" * 501})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Call.objects.get(id=call_id).status, "rejected")
        self.assertEqual(r.data["quick_reply"], {
            "sent": False, "code": "too_long", "detail": "That message is too long.",
        })
        empty = self._reject(self._dial(), {"message": "   "})
        self.assertEqual(empty.data["quick_reply"]["code"], "empty")
        self.assertEqual(self._texts(), [])

    def test_reply_after_ring_out_is_sent_but_not_long_after(self):
        call_id = self._dial()
        Call.objects.filter(id=call_id).update(status="missed", ended_at=timezone.now())
        r = self._reject(call_id, {"message": "Sorry, missed you"})
        self.assertTrue(r.data["quick_reply"]["sent"], r.data)

        old = self._dial()
        Call.objects.filter(id=old).update(
            status="missed", started_at=timezone.now() - timedelta(hours=1)
        )
        r = self._reject(old, {"message": "Late"})
        self.assertEqual(r.data["quick_reply"]["code"], "too_late")

    def test_never_hangs_up_a_call_answered_elsewhere(self):
        call_id = self._dial()
        Call.objects.filter(id=call_id).update(status="active", answered_at=timezone.now())
        r = self._reject(call_id, {"message": "In a meeting"})
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(Call.objects.get(id=call_id).status, "active")
        self.assertEqual(self._texts(), [])

    def test_caller_cannot_use_it(self):
        call_id = self._dial()
        r = self._reject(call_id, {"message": "hi"}, user=self.me)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._texts(), [])

    def test_push_action_decline_forwards_the_message(self):
        from .utils import make_call_push_token

        call_id = self._dial()
        token = make_call_push_token(Call.objects.get(id=call_id), self.them.id)
        self.client.credentials()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(
                f"/api/calls/{call_id}/push-action/",
                {"token": token, "action": "decline", "message": "Driving"},
                format="json",
            )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data["quick_reply"]["sent"])
        self.assertEqual([m.content for m in self._texts()], ["Driving"])


@override_settings(SECURE_SSL_REDIRECT=False)
class QuickReplyPresetTests(APITestCase):
    def setUp(self):
        self.me = _user("qrpresets")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def test_defaults_until_changed(self):
        r = self.client.get("/api/calls/quick-replies/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["is_default"])
        self.assertIn("I'm in a meeting. I'll call you back.", r.data["replies"])

    def test_save_cleans_and_dedupes_then_reset(self):
        r = self.client.put(
            "/api/calls/quick-replies/",
            {"replies": ["  In a   meeting ", "in a meeting", "", "At the gym"]},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["replies"], ["In a meeting", "At the gym"])
        self.assertFalse(r.data["is_default"])
        self.assertEqual(
            self.client.get("/api/calls/quick-replies/").data["replies"],
            ["In a meeting", "At the gym"],
        )
        r = self.client.delete("/api/calls/quick-replies/")
        self.assertTrue(r.data["is_default"])

    def test_limits(self):
        too_many = self.client.put(
            "/api/calls/quick-replies/", {"replies": [f"r{i}" for i in range(9)]}, format="json"
        )
        self.assertEqual(too_many.status_code, 400)
        too_long = self.client.put(
            "/api/calls/quick-replies/", {"replies": ["x" * 121]}, format="json"
        )
        self.assertEqual(too_long.status_code, 400)
        not_list = self.client.put("/api/calls/quick-replies/", {"replies": "hi"}, format="json")
        self.assertEqual(not_list.status_code, 400)
