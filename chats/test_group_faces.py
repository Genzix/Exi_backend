"""Group rows and threads say who is in them and who said what, with
list-sized photos."""

import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from chats.models import Conversation, ConversationParticipant, Message

User = get_user_model()

MEDIA = tempfile.mkdtemp()
IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


def _photo(name="face.png", size=900):
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (200, 120, 40)).save(buf, "PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@override_settings(
    SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, MEDIA_ROOT=MEDIA
)
class GroupFacesTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.me = User.objects.create_user(
            username="me", email="me@example.com", password="Password123!"
        )
        self.priya = User.objects.create_user(
            username="priya", email="p@example.com", password="Password123!",
            display_name="Priya", profile_photo=_photo(),
        )
        self.gone = User.objects.create_user(
            username="gone", email="g@example.com", password="Password123!",
            display_name="Gone",
        )
        self.group = Conversation.objects.create(type="group")
        for u in (self.me, self.priya, self.gone):
            ConversationParticipant.objects.create(conversation=self.group, user=u)
        ConversationParticipant.objects.filter(
            conversation=self.group, user=self.gone
        ).update(deleted_at=timezone.now())
        Message.objects.create(
            conversation=self.group, sender=self.priya, content="Hi. Guys"
        )
        token = str(RefreshToken.for_user(self.me).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_inbox_row_counts_members_names_sender_and_sends_a_thumb(self):
        rows = self.client.get("/api/chats/").json()
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        row = next(r for r in rows if r["conversation_id"] == str(self.group.id))
        # You and Priya; the member who left is neither listed nor counted.
        self.assertEqual(row["member_count"], 2)
        self.assertEqual([p["display_name"] for p in row["participants"]], ["Priya"])
        self.assertEqual(row["last_message"]["sender_name"], "Priya")
        face = row["participants"][0]
        self.assertIn("/thumbs/", face["profile_photo_thumb"])
        self.assertNotEqual(face["profile_photo_thumb"], face["profile_photo"])
        # The thumbnail is a small square JPEG.
        from accounts.avatar_thumbs import thumb_name
        from django.core.files.storage import default_storage

        self.priya.refresh_from_db()
        with default_storage.open(thumb_name(self.priya.profile_photo.name)) as fh:
            img = Image.open(fh)
            self.assertEqual(img.size, (256, 256))
            self.assertEqual(img.format, "JPEG")

    def test_messages_say_who_sent_them(self):
        res = self.client.get(f"/api/chats/{self.group.id}/messages/").json()
        msgs = res.get("results", res) if isinstance(res, dict) else res
        msg = msgs[0]
        self.assertEqual(msg["sender"], self.priya.id)
        self.assertEqual(msg["sender_name"], "Priya")
        self.assertEqual(msg["sender_profile"]["id"], self.priya.id)
        self.assertIn("/thumbs/", msg["sender_profile"]["profile_photo_thumb"])

    def test_members_list_marks_you_and_carries_photos(self):
        body = self.client.get(f"/api/groups/{self.group.id}/members/").json()
        by_name = {m["display_name"]: m for m in body["members"]}
        self.assertTrue(by_name["me"]["is_me"])
        self.assertFalse(by_name["Priya"]["is_me"])
        self.assertIsNotNone(by_name["Priya"]["profile_photo"])
        self.assertIn("/thumbs/", by_name["Priya"]["profile_photo_thumb"])
        self.assertNotIn("Gone", by_name)
