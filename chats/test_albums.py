"""Albums: photos picked together stay one album for sender and receiver."""

import uuid

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from chats.models import Message
from chats.test_media_retention import RETENTION, _chat, _token, _user


@override_settings(**RETENTION)
class AlbumSendTests(APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _send(self, expect=201, name="p.jpg", **extra):
        res = self.client.post(
            f"/api/chats/{self.chat.id}/attachments/send/",
            {
                "attachment_type": "photos",
                "file": SimpleUploadedFile(name, b"\xff\xd8jpeg", content_type="image/jpeg"),
                **extra,
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, expect, res.content)
        return res.json()

    def _id(self, body):
        return (body.get("message") or body).get("id") or body["id"]

    def test_every_photo_of_an_album_carries_it(self):
        album = str(uuid.uuid4())
        for i in range(3):
            self._send(
                album_id=album, album_index=i, album_size=3,
                caption="Trip" if i == 0 else "",
            )
        rows = Message.objects.filter(album_id=album).order_by("album_index")
        self.assertEqual([m.album_index for m in rows], [0, 1, 2])
        self.assertTrue(all(m.album_size == 3 for m in rows))
        self.assertEqual(rows[0].content, "Trip")

    def test_thread_lists_album_fields_for_the_receiver(self):
        album = str(uuid.uuid4())
        self._send(album_id=album, album_index=1, album_size=2)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.bob)}")
        res = self.client.get(f"/api/chats/{self.chat.id}/messages/")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        listed = body if isinstance(body, list) else (body.get("results") or body.get("messages"))
        photo = next(m for m in listed if m.get("message_type") == "image")
        self.assertEqual(photo["album_id"], album)
        self.assertEqual(photo["album_index"], 1)
        self.assertEqual(photo["album_size"], 2)

    def test_a_lone_photo_has_no_album(self):
        body = self._send()
        msg = Message.objects.get(id=self._id(body))
        self.assertIsNone(msg.album_id)
        self.assertIsNone(msg.album_index)

    def test_bad_albums_are_refused_and_nothing_is_saved(self):
        before = Message.objects.count()
        self._send(expect=400, album_id="not-a-uuid", album_index=0, album_size=2)
        self._send(expect=400, album_id=str(uuid.uuid4()), album_index=2, album_size=2)
        self._send(expect=400, album_id=str(uuid.uuid4()), album_index=0, album_size=999)
        self._send(expect=400, album_index=0, album_size=2)
        self.assertEqual(Message.objects.count(), before)
