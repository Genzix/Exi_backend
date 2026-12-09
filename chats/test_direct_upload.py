"""Uploads straight to Spaces: pre-signed PUTs, and the checks on complete."""

import os
import uuid
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from chats.models import Media, Message
from chats.test_media_retention import _MEDIA_ROOT, RETENTION, _chat, _token, _user
from exi_chat_backend.s3_storage import ExiSpacesStorage


class _PresigningStorage(FileSystemStorage):
    """Local files, plus the pre-signing the Spaces storage offers."""

    def presigned_put(self, name, content_type, expire):
        return (
            f"https://bucket.example/{name}?X-Amz-Expires={expire}",
            {"Content-Type": content_type, "x-amz-acl": "private"},
        )


@override_settings(**RETENTION)
class DirectUploadTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")
        storage = _PresigningStorage(location=_MEDIA_ROOT)
        patcher = mock.patch("chats.direct_upload.media_storage", return_value=storage)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _reserve(self, size=2048, media_type="image", name="big.jpg", mime="image/jpeg"):
        res = self.client.post(
            "/api/media/upload-url/",
            {"media_type": media_type, "file_name": name, "mime_type": mime, "file_size": size},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()

    def _put(self, ticket, size):
        """What the phone's PUT to the bucket leaves behind."""
        media = Media.objects.get(id=ticket["media_id"])
        path = os.path.join(_MEDIA_ROOT, media.file.name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"\xff" * size)
        return media

    def _complete(self, ticket, expect=200, **extra):
        res = self.client.post(
            "/api/media/complete/",
            {"media_id": ticket["media_id"], "chat_id": str(self.chat.id), **extra},
            format="json",
        )
        self.assertEqual(res.status_code, expect, res.content)
        return res.json()

    def test_upload_url_is_a_presigned_put_to_the_bucket(self):
        ticket = self._reserve()
        self.assertEqual(ticket["upload_mode"], "direct")
        self.assertEqual(ticket["method"], "PUT")
        self.assertTrue(ticket["upload_url"].startswith("https://bucket.example/chat_media/"))
        self.assertEqual(ticket["headers"]["Content-Type"], "image/jpeg")
        # No token: the signature alone allows the PUT.
        self.assertNotIn("upload_token", ticket)
        media = Media.objects.get(id=ticket["media_id"])
        self.assertIn(media.id.hex, media.file.name)

    def test_complete_sends_the_uploaded_photo_into_its_album(self):
        ticket = self._reserve(size=3000)
        self._put(ticket, 2500)
        album = str(uuid.uuid4())
        body = self._complete(ticket, album_id=album, album_index=1, album_size=4)
        msg = Message.objects.get(id=body["message"]["id"])
        self.assertEqual(str(msg.album_id), album)
        self.assertEqual((msg.album_index, msg.album_size), (1, 4))
        media = Media.objects.get(id=ticket["media_id"])
        self.assertEqual(media.status, "ready")
        # The size is what's stored, not what was declared.
        self.assertEqual(media.file_size, 2500)

    def test_complete_before_the_bytes_are_up_can_be_retried(self):
        ticket = self._reserve()
        body = self._complete(ticket, expect=409)
        self.assertEqual(body["code"], "not_uploaded")
        self.assertFalse(Message.objects.exists())
        # Still pending: once the PUT lands, completing again works.
        self._put(ticket, 1000)
        self._complete(ticket)
        self.assertEqual(Message.objects.count(), 1)

    def test_more_than_declared_is_refused_and_deleted(self):
        ticket = self._reserve(size=1000)
        media = self._put(ticket, 5000)
        path = os.path.join(_MEDIA_ROOT, media.file.name)
        body = self._complete(ticket, expect=413)
        self.assertEqual(body["code"], "file_too_large")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(Media.objects.get(id=media.id).status, "failed")
        self.assertFalse(Message.objects.exists())

    @override_settings(MEDIA_DIRECT_UPLOADS=False)
    def test_switched_off_falls_back_to_the_token_upload(self):
        ticket = self._reserve()
        self.assertEqual(ticket["upload_mode"], "form")
        self.assertIn("upload_token", ticket)

    def test_presign_failure_falls_back_to_the_token_upload(self):
        with mock.patch(
            "chats.direct_upload.reserve_direct_upload", side_effect=RuntimeError("no creds")
        ):
            ticket = self._reserve()
        self.assertEqual(ticket["upload_mode"], "form")
        self.assertIn("upload_token", ticket)


class SpacesPresignTests(SimpleTestCase):
    def _storage(self, **extra):
        return ExiSpacesStorage(
            access_key="key",
            secret_key="secret",
            bucket_name="exi-media",
            region_name="sgp1",
            endpoint_url="https://sgp1.digitaloceanspaces.com",
            location="media",
            signature_version="s3v4",
            addressing_style="virtual",
            object_parameters={"CacheControl": "max-age=86400"},
            **extra,
        )

    def test_signs_a_put_under_the_media_location(self):
        url, headers = self._storage(default_acl="private").presigned_put(
            "chat_media/2026/12/09/abc_p.jpg", "image/jpeg", 900
        )
        parsed = urlparse(url)
        self.assertEqual(parsed.netloc, "exi-media.sgp1.digitaloceanspaces.com")
        self.assertEqual(parsed.path, "/media/chat_media/2026/12/09/abc_p.jpg")
        query = parse_qs(parsed.query)
        self.assertEqual(query["X-Amz-Expires"], ["900"])
        signed = query["X-Amz-SignedHeaders"][0].split(";")
        # Every header handed to the phone is part of the signature.
        for header in headers:
            self.assertIn(header.lower(), signed)
        self.assertEqual(
            headers,
            {"Content-Type": "image/jpeg", "Cache-Control": "max-age=86400", "x-amz-acl": "private"},
        )
