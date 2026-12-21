"""A time capsule's photo, voice note and video reach the person it's for."""

import json
from datetime import timedelta
from urllib.parse import urlparse

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from chats.capsule_memories import LINK_BUCKET_SECONDS, memory_token, read_memory_token
from chats.models import Media, Message
from chats.test_media_retention import RETENTION, _chat, _token, _user

JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"
M4A = b"\x00\x00\x00\x18ftypM4A voice-bytes"


@override_settings(**RETENTION)
class CapsuleMemoryTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.as_alice = APIClient()
        self.as_alice.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")
        self.as_bob = APIClient()
        self.as_bob.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.bob)}")

    # -- helpers -----------------------------------------------------------

    def _upload(self, client, media_type, name, data, mime):
        res = client.post(
            "/api/media/upload-url/",
            {"media_type": media_type, "file_name": name, "mime_type": mime, "file_size": len(data)},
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
        return res.data["media_id"]

    def _seal(self, memories, expect=201, **extra):
        res = self.as_alice.post(
            f"/api/chats/{self.chat.id}/attachments/time-capsule/",
            {
                "capsule_type": "time_capsule",
                "content": "For later",
                "unlock_at": (timezone.now() + timedelta(days=2)).isoformat(),
                "memories": memories,
                **extra,
            },
            format="json",
        )
        self.assertEqual(res.status_code, expect, res.data)
        return res

    def _capsule(self):
        return Message.objects.get(conversation=self.chat, message_type="capsule")

    def _detail(self, client, msg):
        return client.get(f"/api/chats/{self.chat.id}/attachments/time-capsule/{msg.id}/")

    def _come_due(self, msg):
        msg.scheduled_for = timezone.now() - timedelta(minutes=1)
        msg.save(update_fields=["scheduled_for"])

    # -- sealing -----------------------------------------------------------

    def test_memories_are_sealed_by_media_id_and_marked_ready(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        voice = self._upload(self.as_alice, "voice", "v.m4a", M4A, "audio/mp4")
        self._seal([
            {"media_id": photo, "kind": "photo"},
            {"media_id": voice, "kind": "voice", "duration_seconds": 7.4},
        ])
        stored = json.loads(self._capsule().content)["memories"]
        self.assertEqual([m["kind"] for m in stored], ["photo", "voice"])
        self.assertEqual(stored[1]["duration_seconds"], 7)
        # Out of the abandoned-upload sweep, and no storage key or URL kept.
        self.assertEqual(Media.objects.get(id=photo).status, "ready")
        self.assertNotIn("url", stored[0])

    def test_someone_elses_upload_cannot_be_sealed(self):
        bobs = self._upload(self.as_bob, "image", "b.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": bobs, "kind": "photo"}], expect=400)

    def test_kind_must_match_the_upload(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "video"}], expect=400)

    def test_garbage_ids_and_duplicates_are_refused(self):
        self._seal([{"media_id": "not-a-uuid", "kind": "photo"}], expect=400)
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal(
            [{"media_id": photo, "kind": "photo"}, {"media_id": photo, "kind": "photo"}],
            expect=400,
        )

    def test_sealed_media_cannot_be_deleted(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "photo"}])
        res = self.as_alice.delete(f"/api/media/{photo}/")
        self.assertEqual(res.status_code, 400)

    # -- revealing ---------------------------------------------------------

    def test_locked_capsule_says_what_is_inside_but_not_where(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "photo"}])
        res = self._detail(self.as_bob, self._capsule())
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["memories"], [])
        self.assertEqual(res.data["memory_kinds"], ["photo"])

    def test_unlocked_capsule_hands_the_reader_a_working_link(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "photo"}])
        msg = self._capsule()
        self._come_due(msg)

        memories = self._detail(self.as_bob, msg).data["memories"]
        self.assertEqual(len(memories), 1)
        self.assertTrue(memories[0]["available"])
        # No auth header: the signed link is the authorisation.
        res = APIClient().get(memories[0]["url"])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(b"".join(res.streaming_content), JPEG)

        # The thread's copy of the message carries the same link.
        listed = self.as_bob.get(f"/api/chats/{self.chat.id}/messages/")
        body = json.dumps(listed.data)
        self.assertIn(f"/memories/{photo}/", body)

    def test_links_are_stable_within_a_window_and_expire(self):
        now = 1_700_000_000
        a = memory_token("m", "f", now=now)
        self.assertEqual(a, memory_token("m", "f", now=now + 60))
        self.assertEqual(read_memory_token(a, now=now), ("m", "f"))
        self.assertIsNone(read_memory_token(a, now=now + 3 * LINK_BUCKET_SECONDS))
        self.assertIsNone(read_memory_token(a + "x", now=now))

    def test_a_link_for_one_capsule_does_not_open_another_memory(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        voice = self._upload(self.as_alice, "voice", "v.m4a", M4A, "audio/mp4")
        self._seal([{"media_id": photo, "kind": "photo"}, {"media_id": voice, "kind": "voice"}])
        msg = self._capsule()
        token = memory_token(msg.id, photo)
        res = APIClient().get(
            f"/api/chats/{self.chat.id}/attachments/time-capsule/{msg.id}/memories/{voice}/?t={token}"
        )
        self.assertEqual(res.status_code, 403)

    def test_video_is_served_in_byte_ranges(self):
        data = b"0123456789" * 100
        video = self._upload(self.as_alice, "video", "v.mp4", data, "video/mp4")
        self._seal([{"media_id": video, "kind": "video", "duration_seconds": 3}])
        msg = self._capsule()
        self._come_due(msg)
        url = self._detail(self.as_bob, msg).data["memories"][0]["url"]
        res = APIClient().get(url, HTTP_RANGE="bytes=10-19")
        self.assertEqual(res.status_code, 206)
        self.assertEqual(b"".join(res.streaming_content), data[10:20])
        self.assertEqual(res["Content-Range"], f"bytes 10-19/{len(data)}")

    def test_passcode_capsule_reveals_memories_only_when_opened(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "photo"}], passcode="paris")
        msg = self._capsule()
        self._come_due(msg)
        self.assertEqual(self._detail(self.as_bob, msg).data["memories"], [])

        opened = self.as_bob.post(
            f"/api/chats/{self.chat.id}/attachments/time-capsule/{msg.id}/open/",
            {"passcode": "paris"},
            format="json",
        )
        self.assertEqual(opened.status_code, 200, opened.data)
        self.assertIsNotNone(opened.data["unlock_at"])
        self.assertEqual(opened.data["memories"][0]["kind"], "photo")
        self.assertTrue(opened.data["memories"][0]["url"])

    def _open(self, client, msg, **body):
        return client.post(
            f"/api/chats/{self.chat.id}/attachments/time-capsule/{msg.id}/open/",
            body,
            format="json",
        )

    def test_the_sender_looking_does_not_open_it_for_the_reader(self):
        self._seal([], passcode="paris", content="the secret note")
        msg = self._capsule()
        self.assertEqual(self._open(self.as_alice, msg).status_code, 200)

        for due in (False, True):
            if due:
                self._come_due(msg)
                self.assertEqual(self._open(self.as_alice, msg).status_code, 200)
            seen = self._detail(self.as_bob, msg).data
            self.assertEqual(seen["is_unlocked"], due)
            self.assertFalse(seen["is_opened"])
            self.assertTrue(seen["is_passcode_required"])
            self.assertIsNone(seen["secret_content"])
            body = json.dumps(self.as_bob.get(f"/api/chats/{self.chat.id}/messages/").data)
            self.assertNotIn("the secret note", body)

    def test_an_opening_is_kept_once_and_the_sender_sees_it(self):
        self._seal([])
        msg = self._capsule()
        self._come_due(msg)
        self.assertFalse(self._detail(self.as_bob, msg).data["is_opened"])

        first = self._open(self.as_bob, msg)
        self.assertEqual(first.status_code, 200, first.data)
        again = self._open(self.as_bob, msg)
        self.assertEqual(again.data["opened_at"], first.data["opened_at"])
        for client in (self.as_alice, self.as_bob):
            seen = self._detail(client, msg).data
            self.assertTrue(seen["is_opened"])
            self.assertEqual(seen["opened_at"], first.data["opened_at"])

    def test_an_old_record_opened_by_its_sender_is_still_sealed(self):
        self._seal([], content="the secret note")
        msg = self._capsule()
        data = json.loads(msg.content)
        data.update(is_opened=True, is_unlocked=True, opened_by=self.alice.id, opened_at="2026-01-01T00:00:00+00:00")
        msg.content = json.dumps(data, default=str)
        msg.save(update_fields=["content"])
        seen = self._detail(self.as_bob, msg).data
        self.assertFalse(seen["is_opened"])
        self.assertFalse(seen["is_unlocked"])
        self.assertIsNone(seen["secret_content"])

    def test_a_sealed_capsule_cannot_be_read_off_its_raw_content(self):
        self._seal([], passcode="paris", content="the secret note")
        for url in (f"/api/chats/{self.chat.id}/messages/", "/api/chats/"):
            body = json.dumps(self.as_bob.get(url).data)
            self.assertNotIn("the secret note", body, url)
            self.assertNotIn("paris", body, url)

    def test_raw_content_carries_the_links_once_open(self):
        photo = self._upload(self.as_alice, "image", "p.jpg", JPEG, "image/jpeg")
        self._seal([{"media_id": photo, "kind": "photo"}])
        self._come_due(self._capsule())
        data = self.as_bob.get(f"/api/chats/{self.chat.id}/messages/").data

        def rows(node):
            if isinstance(node, dict):
                if node.get("message_type") == "capsule":
                    yield node
                for v in node.values():
                    yield from rows(v)
            elif isinstance(node, list):
                for v in node:
                    yield from rows(v)

        capsule = next(rows(data))
        content = json.loads(capsule["content"])
        self.assertIn(f"/memories/{photo}/?t=", content["memories"][0]["url"])
