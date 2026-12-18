"""`POST chats/<id>/disappearing/`: the timer covers new messages only."""

from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from chats.models import ConversationParticipant, Message
from chats.serializers import RecentConversationSerializer
from chats.test_media_retention import _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False)
class DisappearingMessagesTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")
        self.url = f"/api/chats/{self.chat.id}/disappearing/"

    def _say(self, content):
        return Message.objects.create(
            conversation=self.chat, sender=self.bob, content=content
        )

    def test_turning_it_on_leaves_earlier_messages_alone(self):
        earlier = self._say("earlier")
        res = self.client.post(self.url, {"duration": 86400}, format="json")
        self.assertEqual(res.status_code, 200)
        earlier.refresh_from_db()
        self.assertIsNone(earlier.expires_at)
        self.assertIsNotNone(self._say("later").expires_at)

    def test_the_timer_is_still_there_when_read_again(self):
        self.client.post(self.url, {"duration": 7776000}, format="json")
        res = self.client.get(self.url)
        self.assertEqual(res.data["disappearing_duration"], 7776000)
        self.assertTrue(res.data["is_enabled"])

    def test_the_inbox_previews_the_last_message_not_yet_expired(self):
        kept = self._say("kept")
        Message.objects.filter(id=kept.id).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        self.chat.disappearing_duration = 86400
        self.chat.save()
        gone = self._say("gone")
        Message.objects.filter(id=gone.id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        row = ConversationParticipant.objects.select_related("conversation").get(
            conversation=self.chat, user=self.alice
        )
        last = RecentConversationSerializer(row).data["last_message"]
        self.assertEqual(last["content"], "kept")
