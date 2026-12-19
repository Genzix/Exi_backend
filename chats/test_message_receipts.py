"""Receipts only move forward: sent -> delivered -> read."""
from unittest import mock

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from chats.consumers import ChatConsumer
from chats.models import Message
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class MessageReceiptTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.sender = _user("rcsender")
        self.reader = _user("rcreader")
        self.chat = _chat(self.sender, self.reader)
        self.msg = Message.objects.create(
            conversation=self.chat, sender=self.sender, content="hi"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.reader)}")

    def _patch(self, value):
        with mock.patch("chats.views.broadcast_message_status") as sent:
            r = self.client.patch(
                f"/api/messages/{self.msg.id}/status/", {"status": value}, format="json"
            )
        self.assertEqual(r.status_code, 200, r.data)
        self.msg.refresh_from_db()
        return sent.call_count

    def test_each_step_is_saved_and_broadcast_once(self):
        self.assertEqual(self._patch("delivered"), 1)
        self.assertEqual(self.msg.status, "delivered")
        self.assertEqual(self._patch("read"), 1)
        self.assertEqual(self.msg.status, "read")
        self.assertEqual(self._patch("read"), 0)

    def test_late_delivered_does_not_undo_read(self):
        self._patch("read")
        self.assertEqual(self._patch("delivered"), 0)
        self.assertEqual(self.msg.status, "read")

    def test_socket_late_delivered_does_not_undo_read(self):
        update = async_to_sync(ChatConsumer()._update_message_status)
        self.assertEqual(update(self.reader.id, self.msg.id, "read")["status"], "read")
        self.assertIsNone(update(self.reader.id, self.msg.id, "delivered"))
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.status, "read")
