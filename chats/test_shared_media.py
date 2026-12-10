"""`GET chats/<id>/media/`: a chat's shared photos, videos, files, audio and
links, by kind, paged newest first, with a count per kind."""

from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from chats.models import Message, MessageClearance
from chats.test_media_retention import RETENTION, _Base, _chat, _token, _user


def _file(chat, sender, message_type, name, content="", **extra):
    return Message.objects.create(
        conversation=chat,
        sender=sender,
        message_type=message_type,
        content=content,
        attachment=SimpleUploadedFile(name, b"bytes", content_type="application/octet-stream"),
        attachment_name=name,
        **extra,
    )


def _text(chat, sender, content, **extra):
    return Message.objects.create(
        conversation=chat, sender=sender, message_type="text", content=content, **extra
    )


@override_settings(**RETENTION)
class SharedMediaTests(_Base, APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _get(self, **params):
        return self.client.get(f"/api/chats/{self.chat.id}/media/", params)

    def _ids(self, res):
        return [r["id"] for r in res.data["results"]]

    def test_each_kind_lists_only_its_own(self):
        photo = _file(self.chat, self.bob, "image", "a.jpg")
        video = _file(self.chat, self.alice, "video", "b.mp4")
        doc = _file(self.chat, self.bob, "document", "c.pdf")
        voice = _file(self.chat, self.bob, "voice", "d.m4a")
        link = _text(self.chat, self.bob, "look https://example.com/x")
        _text(self.chat, self.bob, "no link here")

        expect = {
            "photos": [photo],
            "videos": [video],
            "docs": [doc],
            "audio": [voice],
            "links": [link],
            "media": [photo, video],
        }
        for kind, messages in expect.items():
            res = self._get(kind=kind)
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(self._ids(res), [str(m.id) for m in messages], kind)

        res = self._get(kind="links")
        self.assertEqual(res.data["results"][0]["shared_kind"], "links")

    def test_counts_come_with_the_first_page(self):
        for i in range(3):
            _file(self.chat, self.bob, "image", f"{i}.jpg")
        _file(self.chat, self.bob, "document", "a.pdf")
        _text(self.chat, self.bob, "www.example.org")
        _file(self.chat, self.bob, "image", "cap.jpg", content="see https://a.io")

        res = self._get(kind="photos")
        self.assertEqual(
            res.data["counts"],
            {"photos": 4, "videos": 0, "docs": 1, "audio": 0, "links": 2},
        )

    def test_pages_newest_first_without_gaps_or_repeats(self):
        now = timezone.now()
        photos = []
        for i in range(7):
            m = _file(self.chat, self.bob, "image", f"{i}.jpg")
            # Two share a timestamp: paging must still be stable.
            Message.objects.filter(id=m.id).update(
                created_at=now - timedelta(minutes=10 - min(i, 5))
            )
            photos.append(m)

        seen = []
        before = None
        pages = 0
        while True:
            params = {"kind": "photos", "limit": 3}
            if before:
                params["before"] = before
            res = self._get(**params)
            self.assertEqual(res.status_code, 200, res.data)
            if before:
                self.assertNotIn("counts", res.data)
            ids = self._ids(res)
            # Each page is oldest first; pages walk back in time.
            seen = ids + seen
            pages += 1
            if not res.data["has_more"]:
                self.assertIsNone(res.data["next_before"])
                break
            before = res.data["next_before"]
        self.assertEqual(pages, 3)
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)

    def test_hidden_cleared_and_encrypted_are_left_out(self):
        hidden = _file(self.chat, self.bob, "image", "hidden.jpg")
        cleared = _file(self.chat, self.bob, "image", "cleared.jpg")
        kept = _file(self.chat, self.bob, "image", "kept.jpg")
        MessageClearance.objects.create(message=hidden, user=self.alice, message_hidden=True)
        MessageClearance.objects.create(message=cleared, user=self.alice)
        _text(self.chat, self.bob, "https://secret.example", is_encrypted=True)
        expired = _file(self.chat, self.bob, "image", "gone.jpg")
        Message.objects.filter(id=expired.id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        self.assertEqual(self._ids(self._get(kind="photos")), [str(kept.id)])
        self.assertEqual(self._ids(self._get(kind="links")), [])

    def test_someone_elses_scheduled_message_stays_hidden(self):
        _file(
            self.chat, self.bob, "image", "later.jpg",
            is_scheduled=True, status="scheduled",
            scheduled_for=timezone.now() + timedelta(hours=1),
        )
        self.assertEqual(self._ids(self._get(kind="photos")), [])

    def test_nothing_from_before_a_clear(self):
        _file(self.chat, self.bob, "image", "old.jpg")
        self.chat.conversationparticipant_set.filter(user=self.alice).update(
            cleared_at=timezone.now() + timedelta(seconds=1)
        )
        self.assertEqual(self._ids(self._get(kind="photos")), [])

    def test_no_kind_keeps_the_old_answer(self):
        photo = _file(self.chat, self.bob, "image", "a.jpg")
        doc = _file(self.chat, self.bob, "document", "b.pdf")
        _text(self.chat, self.bob, "https://example.com")

        res = self._get()
        self.assertEqual(res.data["kind"], "all")
        self.assertEqual(self._ids(res), [str(photo.id), str(doc.id)])

    def test_aliases_and_bad_input(self):
        photo = _file(self.chat, self.bob, "image", "a.jpg")
        self.assertEqual(self._ids(self._get(kind="images")), [str(photo.id)])
        self.assertEqual(self._get(kind="stickers").status_code, 400)
        self.assertEqual(self._get(kind="photos", before="not-a-uuid").status_code, 400)
        # An id of another kind isn't a place in this list.
        doc = _file(self.chat, self.bob, "document", "b.pdf")
        self.assertEqual(self._get(kind="photos", before=str(doc.id)).status_code, 400)

    def test_outsiders_get_not_found(self):
        eve = _user("eve")
        outsider = APIClient()
        outsider.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(eve)}")
        res = outsider.get(f"/api/chats/{self.chat.id}/media/", {"kind": "photos"})
        self.assertEqual(res.status_code, 404)
