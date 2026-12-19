"""In-app notifications: bulk read and clear, scoped so nothing the user
never saw is touched."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.serializers import get_tokens
from chats.models import Notification

User = get_user_model()

READ_ALL = "/api/notifications/read-all/"
CLEAR = "/api/notifications/clear/"


@override_settings(SECURE_SSL_REDIRECT=False)
class NotificationBulkTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me, self.api = self.person("Me", "+919876511001")
        self.them, self.their_api = self.person("Them", "+919876511002")
        patcher = mock.patch("chats.views._broadcast_notification_sync")
        self.broadcast = patcher.start()
        self.addCleanup(patcher.stop)

    def person(self, name, phone):
        user = User.objects.create_user(
            username=name, email=f"{name}@example.com", phone=phone,
            password="x", display_name=name,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {get_tokens(user)['access']}")
        return user, client

    def note(self, user=None, ago=0, kind="new_message", read=False):
        n = Notification.objects.create(
            recipient=user or self.me, notification_type=kind,
            title="t", body="b", is_read=read,
        )
        # created_at is auto_now_add, so age it after the insert.
        when = timezone.now() - timedelta(minutes=ago)
        Notification.objects.filter(pk=n.pk).update(created_at=when)
        n.created_at = when
        return n

    def mine(self):
        return Notification.objects.filter(recipient=self.me)

    # --- clear -------------------------------------------------------------

    def test_clear_with_no_scope_clears_only_your_own(self):
        self.note(), self.note(), self.note(user=self.them)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.api.post(CLEAR, {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["cleared"], 2)
        self.assertEqual(res.data["notification_unread_count"], 0)
        self.assertFalse(self.mine().exists())
        self.assertEqual(Notification.objects.filter(recipient=self.them).count(), 1)
        self.broadcast.assert_called_once()
        self.assertEqual(self.broadcast.call_args.args[1], "notifications_cleared")

    def test_clear_by_ids_ignores_other_users_rows_and_bad_ids(self):
        a, b = self.note(), self.note()
        theirs = self.note(user=self.them)
        res = self.api.post(
            CLEAR, {"ids": [str(a.pk), str(theirs.pk), "local-n1"]}, format="json"
        )
        self.assertEqual(res.data["cleared"], 1)
        self.assertEqual(list(self.mine().values_list("pk", flat=True)), [b.pk])
        self.assertTrue(Notification.objects.filter(pk=theirs.pk).exists())

    def test_before_watermark_spares_rows_that_arrived_after(self):
        old, seen = self.note(ago=60), self.note(ago=5)
        newer = self.note(ago=0)
        res = self.api.post(
            CLEAR, {"before": seen.created_at.isoformat()}, format="json"
        )
        self.assertEqual(res.data["cleared"], 2)
        self.assertEqual(list(self.mine().values_list("pk", flat=True)), [newer.pk])
        self.assertFalse(Notification.objects.filter(pk=old.pk).exists())

    def test_ids_and_before_together_match_either(self):
        old = self.note(ago=60)
        loose = self.note(ago=0)
        keep = self.note(ago=1)
        res = self.api.post(
            CLEAR,
            {"ids": [str(loose.pk)], "before": (old.created_at + timedelta(seconds=1)).isoformat()},
            format="json",
        )
        self.assertEqual(res.data["cleared"], 2)
        self.assertEqual(list(self.mine().values_list("pk", flat=True)), [keep.pk])

    def test_clear_narrowed_by_type_and_read_only(self):
        self.note(kind="missed_call", read=True)
        call_unread = self.note(kind="missed_call")
        msg = self.note(kind="new_message", read=True)
        res = self.api.post(
            CLEAR, {"types": ["missed_call"], "read_only": True}, format="json"
        )
        self.assertEqual(res.data["cleared"], 1)
        self.assertEqual(
            set(self.mine().values_list("pk", flat=True)), {call_unread.pk, msg.pk}
        )

    def test_clear_rejects_bad_scope(self):
        for body in (
            {"ids": "nope"},
            {"ids": ["x"] * 501},
            {"before": "yesterday"},
            {"types": ["bogus"]},
        ):
            res = self.api.post(CLEAR, body, format="json")
            self.assertEqual(res.status_code, 400, body)

    def test_clear_twice_is_safe(self):
        a = self.note()
        body = {"ids": [str(a.pk)]}
        self.assertEqual(self.api.post(CLEAR, body, format="json").data["cleared"], 1)
        res = self.api.post(CLEAR, body, format="json")
        self.assertEqual((res.status_code, res.data["cleared"]), (200, 0))

    def test_clear_needs_auth(self):
        self.assertEqual(APIClient().post(CLEAR, {}, format="json").status_code, 401)

    # --- read-all ----------------------------------------------------------

    def test_read_all_empty_body_still_marks_everything(self):
        self.note(), self.note(), self.note(user=self.them)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.api.post(READ_ALL)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["updated"], 2)
        self.assertFalse(self.mine().filter(is_read=False).exists())
        self.assertEqual(
            Notification.objects.filter(recipient=self.them, is_read=False).count(), 1
        )
        self.assertEqual(self.broadcast.call_args.args[1], "notifications_read")

    def test_read_all_scoped_leaves_newer_and_unnamed_unread(self):
        seen = self.note(ago=10)
        call = self.note(ago=20, kind="missed_call")
        newer = self.note(ago=0)
        res = self.api.post(
            READ_ALL,
            {"before": seen.created_at.isoformat(), "types": ["new_message"]},
            format="json",
        )
        self.assertEqual(res.data["updated"], 1)
        self.assertEqual(res.data["notification_unread_count"], 2)
        unread = set(self.mine().filter(is_read=False).values_list("pk", flat=True))
        self.assertEqual(unread, {call.pk, newer.pk})

    def test_read_all_with_nothing_unread_does_not_broadcast(self):
        self.note(read=True)
        res = self.api.post(READ_ALL)
        self.assertEqual(res.data["updated"], 0)
        self.broadcast.assert_not_called()
