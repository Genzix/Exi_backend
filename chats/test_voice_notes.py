"""A voice note carries its length and waveform to the other side, so the
bubble can be drawn before the file is downloaded."""

import json
from urllib.parse import urlparse

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from chats.models import Message
from chats.serializers import AUDIO_WAVEFORM_MAX_BARS
from chats.test_media_retention import RETENTION, _chat, _token, _user

M4A = b"\x00\x00\x00\x18ftypM4A voice-bytes"
JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"


@override_settings(**RETENTION)
class VoiceNoteTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.as_alice = APIClient()
        self.as_alice.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")
        self.as_bob = APIClient()
        self.as_bob.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.bob)}")

    # -- helpers -----------------------------------------------------------

    def _send_form(self, media_type="voice", name="note.m4a", data=M4A,
                   mime="audio/mp4", **extra):
        return self.as_alice.post(
            f"/api/chats/{self.chat.id}/messages/media/",
            {
                "media_type": media_type,
                "file": SimpleUploadedFile(name, data, content_type=mime),
                **extra,
            },
            format="multipart",
        )

    def _send_direct(self, media_type="voice", name="note.m4a", data=M4A,
                     mime="audio/mp4", **extra):
        res = self.as_alice.post(
            "/api/media/upload-url/",
            {"media_type": media_type, "file_name": name, "mime_type": mime,
             "file_size": len(data)},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        put = APIClient().put(
            urlparse(res.data["upload_url"]).path,
            {"file": SimpleUploadedFile(name, data, content_type=mime)},
            format="multipart",
            HTTP_X_UPLOAD_TOKEN=res.data["upload_token"],
        )
        self.assertEqual(put.status_code, 200, getattr(put, "data", put))
        return self.as_alice.post(
            "/api/media/complete/",
            {"media_id": res.data["media_id"], "chat_id": str(self.chat.id), **extra},
            format="json",
        )

    def _bobs_copy(self, message_id):
        res = self.as_bob.get(f"/api/chats/{self.chat.id}/messages/")
        self.assertEqual(res.status_code, 200, res.data)
        rows = res.data.get("results", res.data) if isinstance(res.data, dict) else res.data
        for row in rows:
            if str(row["id"]) == str(message_id):
                return row
        self.fail(f"message {message_id} not in Bob's thread")

    # -- one-request upload ------------------------------------------------

    def test_form_upload_keeps_length_and_waveform(self):
        res = self._send_form(duration_seconds="7.6", waveform="[0.1, 0.5, 0.9]")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["message_type"], "voice")
        self.assertEqual(res.data["duration_seconds"], 8)
        self.assertEqual(res.data["waveform"], [0.1, 0.5, 0.9])

        msg = Message.objects.get(id=res.data["id"])
        self.assertEqual(msg.attachment_duration_seconds, 8)
        self.assertEqual(msg.attachment_waveform, [0.1, 0.5, 0.9])

        theirs = self._bobs_copy(res.data["id"])
        self.assertEqual(theirs["duration_seconds"], 8)
        self.assertEqual(theirs["waveform"], [0.1, 0.5, 0.9])

    def test_form_waveform_as_comma_separated_numbers(self):
        res = self._send_form(duration_seconds="3", waveform="0.2,1.7,-1")
        self.assertEqual(res.status_code, 201, res.data)
        # Clamped to what a bubble can draw.
        self.assertEqual(res.data["waveform"], [0.2, 1.0, 0.0])

    def test_without_details_still_sends(self):
        res = self._send_form()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["duration_seconds"])
        self.assertIsNone(res.data["waveform"])

    # -- direct upload -----------------------------------------------------

    def test_direct_upload_keeps_length_and_waveform(self):
        res = self._send_direct(duration_seconds=12, waveform=[0.3, 0.6])
        self.assertEqual(res.status_code, 200, res.data)
        message = res.data["message"]
        self.assertEqual(message["message_type"], "voice")
        self.assertEqual(message["duration_seconds"], 12)
        self.assertEqual(message["waveform"], [0.3, 0.6])

    # -- refused and ignored -----------------------------------------------

    def test_too_many_bars_refused(self):
        bars = [0.5] * (AUDIO_WAVEFORM_MAX_BARS + 1)
        res = self._send_form(waveform=json.dumps(bars))
        self.assertEqual(res.status_code, 400)
        self.assertIn("waveform", res.data)
        self.assertFalse(Message.objects.exists())

    def test_bad_waveform_refused(self):
        res = self._send_form(waveform='["loud"]')
        self.assertEqual(res.status_code, 400)
        self.assertIn("waveform", res.data)

    def test_negative_duration_refused(self):
        res = self._send_form(duration_seconds="-2")
        self.assertEqual(res.status_code, 400)
        self.assertIn("duration_seconds", res.data)

    def test_photo_ignores_audio_details(self):
        res = self._send_form(
            media_type="image", name="p.jpg", data=JPEG, mime="image/jpeg",
            duration_seconds="5", waveform="[0.4]",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["duration_seconds"])
        self.assertIsNone(res.data["waveform"])
