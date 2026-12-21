"""Videos from the gallery: classified as video, sized, and timed."""

from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from chats.models import Message
from chats.test_media_retention import RETENTION, _chat, _token, _user


@override_settings(**RETENTION)
class VideoAttachmentTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _tray(self, name, content_type, expect=201, **extra):
        res = self.client.post(
            f"/api/chats/{self.chat.id}/attachments/send/",
            {
                "attachment_type": "photos",
                "file": SimpleUploadedFile(name, b"\x00\x00\x00\x18ftypmp42", content_type=content_type),
                **extra,
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, expect, res.content)
        return res

    def test_tray_video_is_a_video(self):
        self._tray("clip.mp4", "video/mp4", duration_seconds="12.4")
        msg = Message.objects.get(conversation=self.chat)
        self.assertEqual(msg.message_type, "video")
        self.assertEqual(msg.attachment_duration_seconds, 12)

    def test_octet_stream_video_is_not_filed_as_a_document(self):
        for name in ("clip.mov", "clip.3gp", "clip.webm", "clip.m4v"):
            self._tray(name, "application/octet-stream")
        kinds = set(Message.objects.filter(conversation=self.chat).values_list("message_type", flat=True))
        self.assertEqual(kinds, {"video"})

    def test_bad_duration_is_dropped_not_fatal(self):
        self._tray("clip.mp4", "video/mp4", duration_seconds="soon")
        self.assertIsNone(Message.objects.get(conversation=self.chat).attachment_duration_seconds)

    def test_tray_enforces_the_video_ceiling(self):
        with mock.patch.dict("chats.serializers.MEDIA_MAX_FILE_SIZES", {"video": 4}):
            self._tray("clip.mp4", "video/mp4", expect=413)
        self.assertFalse(Message.objects.filter(conversation=self.chat).exists())

    def test_direct_upload_keeps_video_duration(self):
        res = self.client.post(
            f"/api/chats/{self.chat.id}/messages/media/",
            {
                "media_type": "video",
                "file": SimpleUploadedFile("clip.mov", b"\x00\x00\x00\x14ftypqt", content_type="application/octet-stream"),
                "duration_seconds": "42",
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.content)
        msg = Message.objects.get(conversation=self.chat)
        self.assertEqual(msg.attachment_duration_seconds, 42)
        self.assertEqual(msg.attachment_mime_type, "video/quicktime")
