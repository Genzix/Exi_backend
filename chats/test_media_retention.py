"""Server-side media retention: delete after delivery, expire, re-upload."""

import shutil
import tempfile
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from chats import media_retention
from chats.models import (
    AttachmentDownload,
    Conversation,
    ConversationParticipant,
    Media,
    Message,
)
from chats.serializers import MessageSerializer

User = get_user_model()

_MEDIA_ROOT = tempfile.mkdtemp(prefix="exi-retention-test-")
STORAGE = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
RETENTION = dict(
    MEDIA_ROOT=_MEDIA_ROOT,
    STORAGES=STORAGE,
    USE_S3_MEDIA=False,
    SECURE_SSL_REDIRECT=False,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    MEDIA_SERVER_RETENTION_DAYS=30,
    MEDIA_DELIVERED_GRACE_SECONDS=3600,
    MEDIA_ABANDONED_UPLOAD_GRACE_SECONDS=600,
)


def _user(name):
    return User.objects.create_user(
        username=name, email=f"{name}@example.com", password="Password123!"
    )


def _chat(*users, kind="direct"):
    chat = Conversation.objects.create(type=kind)
    for u in users:
        ConversationParticipant.objects.create(conversation=chat, user=u)
    return chat


def _photo(chat, sender, name="photo.jpg", data=b"\xff\xd8jpeg-bytes"):
    return Message.objects.create(
        conversation=chat,
        sender=sender,
        message_type="image",
        attachment=SimpleUploadedFile(name, data, content_type="image/jpeg"),
        attachment_name=name,
        attachment_mime_type="image/jpeg",
        attachment_size=len(data),
    )


def _token(user):
    return str(RefreshToken.for_user(user).access_token)


class _Base:
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA_ROOT, ignore_errors=True)


@override_settings(**RETENTION)
class RetentionLogicTests(_Base, TestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.carol = _user("carol")
        self.direct = _chat(self.alice, self.bob)

    # -- the clock ---------------------------------------------------------

    def test_new_media_message_gets_hard_expiry_text_does_not(self):
        before = timezone.now()
        photo = _photo(self.direct, self.alice)
        text = Message.objects.create(conversation=self.direct, sender=self.alice, content="hi")
        self.assertIsNotNone(photo.attachment_expires_at)
        self.assertGreaterEqual(photo.attachment_expires_at, before + timedelta(days=30))
        self.assertLess(photo.attachment_expires_at, before + timedelta(days=30, minutes=1))
        self.assertIsNone(text.attachment_expires_at)

    def test_scheduled_media_clock_starts_at_delivery(self):
        later = timezone.now() + timedelta(days=10)
        self.assertGreaterEqual(
            media_retention.initial_expiry(later), later + timedelta(days=30)
        )

    # -- acknowledgements --------------------------------------------------

    def test_direct_chat_recipient_ack_schedules_purge_after_grace(self):
        photo = _photo(self.direct, self.alice)
        result = media_retention.record_downloads(self.bob, [photo.id])
        self.assertEqual(result.acked, [str(photo.id)])
        self.assertEqual(result.scheduled_for_purge, [str(photo.id)])
        photo.refresh_from_db()
        self.assertAlmostEqual(
            photo.attachment_purge_after,
            timezone.now() + timedelta(hours=1),
            delta=timedelta(seconds=30),
        )
        # Clients are told the earlier of the two deadlines.
        data = MessageSerializer(photo).data
        self.assertTrue(data["attachment_available"])
        self.assertEqual(data["attachment_expires_at"], photo.attachment_purge_after.isoformat().replace("+00:00", "Z"))

    def test_ack_is_idempotent(self):
        photo = _photo(self.direct, self.alice)
        media_retention.record_downloads(self.bob, [photo.id])
        first = Message.objects.get(id=photo.id).attachment_purge_after
        media_retention.record_downloads(self.bob, [photo.id])
        self.assertEqual(AttachmentDownload.objects.filter(message=photo).count(), 1)
        self.assertEqual(Message.objects.get(id=photo.id).attachment_purge_after, first)

    def test_group_waits_for_every_recipient(self):
        group = _chat(self.alice, self.bob, self.carol, kind="group")
        photo = _photo(group, self.alice)
        media_retention.record_downloads(self.bob, [photo.id])
        photo.refresh_from_db()
        self.assertIsNone(photo.attachment_purge_after)
        self.assertEqual(media_retention.pending_recipient_ids(photo), {self.carol.id})
        media_retention.record_downloads(self.carol, [photo.id])
        photo.refresh_from_db()
        self.assertIsNotNone(photo.attachment_purge_after)

    def test_member_who_joined_later_is_not_waited_for(self):
        group = _chat(self.alice, self.bob, kind="group")
        photo = _photo(group, self.alice)
        late = ConversationParticipant.objects.create(conversation=group, user=self.carol)
        ConversationParticipant.objects.filter(id=late.id).update(
            joined_at=photo.created_at + timedelta(minutes=5)
        )
        media_retention.record_downloads(self.bob, [photo.id])
        photo.refresh_from_db()
        self.assertIsNotNone(photo.attachment_purge_after)

    def test_sender_outsider_and_unknown_ids_are_ignored(self):
        photo = _photo(self.direct, self.alice)
        outsider = _user("mallory")
        self.assertEqual(media_retention.record_downloads(self.alice, [photo.id]).acked, [])
        res = media_retention.record_downloads(outsider, [photo.id])
        self.assertEqual(res.acked, [])
        self.assertEqual(res.ignored, [str(photo.id)])
        self.assertFalse(AttachmentDownload.objects.exists())

    def test_ack_by_media_id(self):
        media = self._uploaded_media(self.alice)
        msg = self._send_media(media, self.direct, self.alice)
        res = media_retention.record_downloads(self.bob, media_ids=[media.id])
        self.assertEqual(res.acked, [str(msg.id)])
        self.assertEqual(res.ignored, [])

    def test_leaving_group_releases_media_waiting_on_that_member(self):
        group = _chat(self.alice, self.bob, self.carol, kind="group")
        photo = _photo(group, self.alice)
        media_retention.record_downloads(self.bob, [photo.id])
        with self.captureOnCommitCallbacks(execute=True):
            part = ConversationParticipant.objects.get(conversation=group, user=self.carol)
            part.deleted_at = timezone.now()
            part.save(update_fields=["deleted_at"])
        photo.refresh_from_db()
        self.assertIsNotNone(photo.attachment_purge_after)

    # -- the sweep ---------------------------------------------------------

    def test_sweep_deletes_delivered_file_but_keeps_message(self):
        photo = _photo(self.direct, self.alice)
        name = photo.attachment.name
        self.assertTrue(default_storage.exists(name))
        media_retention.record_downloads(self.bob, [photo.id])

        # Not yet: still inside the grace period.
        self.assertEqual(media_retention.sweep().delivered, 0)
        self.assertTrue(default_storage.exists(name))

        stats = media_retention.sweep(now=timezone.now() + timedelta(hours=2))
        self.assertEqual(stats.delivered, 1)
        self.assertEqual(stats.bytes_freed, photo.attachment_size)
        self.assertFalse(default_storage.exists(name))

        photo.refresh_from_db()
        self.assertIsNotNone(photo.attachment_purged_at)
        self.assertFalse(photo.attachment)
        self.assertEqual(photo.attachment_name, "photo.jpg")  # still says what it was
        data = MessageSerializer(photo).data
        self.assertFalse(data["attachment_available"])
        self.assertIsNone(data["download_url"])
        self.assertIsNone(data["attachment_expires_at"])

    def test_sweep_expires_files_nobody_fetched(self):
        photo = _photo(self.direct, self.alice)
        self.assertEqual(media_retention.sweep(now=timezone.now() + timedelta(days=29)).expired, 0)
        stats = media_retention.sweep(now=timezone.now() + timedelta(days=31))
        self.assertEqual(stats.expired, 1)
        self.assertFalse(default_storage.exists(photo.attachment.name))

    def test_dry_run_deletes_nothing(self):
        photo = _photo(self.direct, self.alice)
        stats = media_retention.sweep(now=timezone.now() + timedelta(days=31), dry_run=True)
        self.assertEqual(stats.expired, 1)
        self.assertTrue(default_storage.exists(photo.attachment.name))
        self.assertIsNone(Message.objects.get(id=photo.id).attachment_purged_at)

    def test_sweep_works_in_batches(self):
        for i in range(5):
            _photo(self.direct, self.alice, name=f"p{i}.jpg")
        stats = media_retention.sweep(now=timezone.now() + timedelta(days=31), batch_size=2)
        self.assertEqual(stats.expired, 5)
        self.assertFalse(
            Message.objects.filter(attachment_purged_at__isnull=True, message_type="image").exists()
        )

    def test_file_shared_by_media_and_message_is_deleted_once_and_both_marked(self):
        media = self._uploaded_media(self.alice)
        msg = self._send_media(media, self.direct, self.alice)
        self.assertEqual(msg.attachment.name, media.file.name)
        name = media.file.name
        media_retention.sweep(now=timezone.now() + timedelta(days=31))
        self.assertFalse(default_storage.exists(name))
        media.refresh_from_db()
        self.assertIsNotNone(media.purged_at)
        self.assertFalse(media.file)

    def test_file_still_used_by_another_live_message_is_kept(self):
        first = _photo(self.direct, self.alice)
        other_chat = _chat(self.alice, self.carol)
        second = Message.objects.create(
            conversation=other_chat, sender=self.alice, message_type="image",
            attachment=first.attachment.name, attachment_name="photo.jpg", attachment_size=10,
        )
        media_retention.record_downloads(self.bob, [first.id])
        media_retention.sweep(now=timezone.now() + timedelta(hours=2))
        first.refresh_from_db()
        self.assertIsNotNone(first.attachment_purged_at)
        self.assertTrue(default_storage.exists(second.attachment.name))

    def test_scheduled_message_is_not_purged_before_delivery(self):
        photo = _photo(self.direct, self.alice)
        Message.objects.filter(id=photo.id).update(is_scheduled=True)
        self.assertEqual(media_retention.sweep(now=timezone.now() + timedelta(days=31)).expired, 0)

    def test_abandoned_uploads_are_removed_but_ready_unsent_media_is_kept(self):
        abandoned = self._uploaded_media(self.alice, status="pending")
        Media.objects.filter(id=abandoned.id).update(expires_at=timezone.now() - timedelta(hours=1))
        ready = self._uploaded_media(self.alice, status="ready")
        Media.objects.filter(id=ready.id).update(expires_at=timezone.now() - timedelta(days=3))
        name = abandoned.file.name

        stats = media_retention.sweep()
        self.assertEqual(stats.abandoned_uploads, 1)
        self.assertFalse(Media.objects.filter(id=abandoned.id).exists())
        self.assertFalse(default_storage.exists(name))
        self.assertTrue(default_storage.exists(ready.file.name))

    def test_management_command(self):
        _photo(self.direct, self.alice)
        out = StringIO()
        call_command("purge_delivered_media", "--dry-run", stdout=out)
        self.assertIn("[DRY-RUN]", out.getvalue())
        self.assertIn("errors: 0", out.getvalue())

    # -- helpers -----------------------------------------------------------

    def _uploaded_media(self, owner, status="ready"):
        media = Media.objects.create(
            owner=owner, media_type="image", file_name="up.jpg", mime_type="image/jpeg",
            file_size=9, upload_token=f"tok-{timezone.now().timestamp()}-{Media.objects.count()}",
            expires_at=timezone.now() + timedelta(minutes=15), status=status,
        )
        media.file.save("up.jpg", ContentFile(b"jpegbytes"), save=True)
        return media

    def _send_media(self, media, chat, sender):
        return Message.objects.create(
            conversation=chat, sender=sender, message_type="image",
            attachment=media.file, attachment_name=media.file_name,
            attachment_mime_type=media.mime_type, attachment_size=media.file_size,
            media=media,
        )


@override_settings(**RETENTION)
class RetentionApiTests(_Base, APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.photo = _photo(self.chat, self.alice)

    def as_user(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def test_batch_ack_endpoint(self):
        self.as_user(self.bob)
        res = self.client.post(
            "/api/media/acks/",
            {"message_ids": [str(self.photo.id), "not-a-uuid"], "media_ids": []},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["acked"], [str(self.photo.id)])
        self.assertEqual(res.json()["scheduled_for_purge"], [str(self.photo.id)])

    def test_ack_endpoint_validation(self):
        self.as_user(self.bob)
        self.assertEqual(self.client.post("/api/media/acks/", {}, format="json").status_code, 400)
        self.assertEqual(
            self.client.post("/api/media/acks/", {"message_ids": "x"}, format="json").status_code, 400
        )
        too_many = [str(self.photo.id)] * 501
        self.assertEqual(
            self.client.post("/api/media/acks/", {"message_ids": too_many}, format="json").status_code,
            400,
        )

    def test_single_ack_endpoint(self):
        self.as_user(self.bob)
        self.assertEqual(
            self.client.post(f"/api/messages/{self.photo.id}/attachment/ack/").status_code, 200
        )
        self.as_user(self.alice)  # the sender has nothing to confirm
        self.assertEqual(
            self.client.post(f"/api/messages/{self.photo.id}/attachment/ack/").status_code, 404
        )

    def test_download_is_410_once_purged(self):
        self.as_user(self.bob)
        self.assertEqual(self.client.get(f"/api/messages/{self.photo.id}/attachment/").status_code, 200)
        media_retention.sweep(now=timezone.now() + timedelta(days=31))
        res = self.client.get(f"/api/messages/{self.photo.id}/attachment/")
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.json()["code"], "media_expired")

    def test_media_download_is_410_once_purged(self):
        media = Media.objects.create(
            owner=self.alice, media_type="image", file_name="up.jpg", mime_type="image/jpeg",
            file_size=9, upload_token="tok-api", status="ready",
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        media.file.save("up.jpg", ContentFile(b"jpegbytes"), save=True)
        Message.objects.create(
            conversation=self.chat, sender=self.alice, message_type="image",
            attachment=media.file, attachment_name="up.jpg", attachment_size=9, media=media,
        )
        self.as_user(self.bob)
        self.assertEqual(self.client.get(f"/api/media/{media.id}/download/").status_code, 200)
        media_retention.sweep(now=timezone.now() + timedelta(days=31))
        res = self.client.get(f"/api/media/{media.id}/download/")
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.json()["code"], "media_expired")

    def test_message_list_reports_availability(self):
        self.as_user(self.bob)
        res = self.client.get(f"/api/chats/{self.chat.id}/messages/")
        row = next(m for m in res.json() if m["id"] == str(self.photo.id))
        self.assertTrue(row["attachment_available"])
        self.assertIsNotNone(row["attachment_expires_at"])

    def _reupload(self, user, data=b"\xff\xd8fresh"):
        self.as_user(user)
        return self.client.post(
            f"/api/messages/{self.photo.id}/attachment/reupload/",
            {"file": SimpleUploadedFile("photo.jpg", data, content_type="image/jpeg")},
            format="multipart",
        )

    def test_reupload_rules(self):
        # Not yet purged.
        self.assertEqual(self._reupload(self.alice).status_code, 409)
        media_retention.sweep(now=timezone.now() + timedelta(days=31))
        # Only the sender.
        self.assertEqual(self._reupload(self.bob).status_code, 403)
        # Wrong kind of file.
        self.as_user(self.alice)
        bad = self.client.post(
            f"/api/messages/{self.photo.id}/attachment/reupload/",
            {"file": SimpleUploadedFile("x.pdf", b"%PDF", content_type="application/pdf")},
            format="multipart",
        )
        self.assertEqual(bad.status_code, 400)

        res = self._reupload(self.alice)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["attachment_available"])
        self.photo.refresh_from_db()
        self.assertIsNone(self.photo.attachment_purged_at)
        self.assertTrue(default_storage.exists(self.photo.attachment.name))
        self.as_user(self.bob)
        self.assertEqual(self.client.get(f"/api/messages/{self.photo.id}/attachment/").status_code, 200)

    def test_reupload_refused_when_everyone_already_has_it(self):
        media_retention.record_downloads(self.bob, [self.photo.id])
        media_retention.sweep(now=timezone.now() + timedelta(hours=2))
        res = self._reupload(self.alice)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "media_delivered")


@override_settings(**RETENTION)
class AttachmentTypeTests(_Base, APITestCase):
    """The unified attachment endpoint files each kind under its own type."""

    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _send(self, name, mime, **extra):
        res = self.client.post(
            f"/api/chats/{self.chat.id}/attachments/send/",
            {"file": SimpleUploadedFile(name, b"bytes", content_type=mime), **extra},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.content)
        return Message.objects.get(id=res.json()["id"] if "id" in res.json() else res.json()["message"]["id"])

    def test_audio_is_audio_not_image(self):
        self.assertEqual(self._send("song.mp3", "audio/mpeg").message_type, "audio")
        self.assertEqual(
            self._send("note.m4a", "audio/mp4", attachment_type="voice").message_type, "voice"
        )

    def test_other_kinds(self):
        self.assertEqual(self._send("a.jpg", "image/jpeg").message_type, "image")
        self.assertEqual(self._send("v.mp4", "video/mp4", attachment_type="media").message_type, "video")
        self.assertEqual(self._send("d.pdf", "application/pdf").message_type, "document")

    def test_every_kind_gets_a_retention_clock(self):
        for name, mime in (("v.mp4", "video/mp4"), ("d.pdf", "application/pdf"), ("s.mp3", "audio/mpeg")):
            msg = self._send(name, mime, attachment_type="media")
            self.assertIsNotNone(msg.attachment_expires_at)


# A 1x1 JPEG, base64.
TINY_JPEG = (
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////"
    "////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAA"
    "AAAAAP/aAAgBAQABPxA="
)


@override_settings(**RETENTION)
class PersonalClearTests(_Base, APITestCase):
    """Clear media / delete for me act on one person's view only."""

    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.photo = _photo(self.chat, self.alice)

    def as_user(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def row(self, user, message_id):
        self.as_user(user)
        rows = self.client.get(f"/api/chats/{self.chat.id}/messages/").json()
        return next((m for m in rows if m["id"] == str(message_id)), None)

    def test_recipient_clear_hides_file_for_them_only_and_counts_as_receipt(self):
        media_retention.clear_for_user(self.bob, [self.photo])
        mine = self.row(self.bob, self.photo.id)
        self.assertTrue(mine["attachment_cleared"])
        self.assertFalse(mine["attachment_available"])
        self.assertIsNone(mine["download_url"])
        res = self.client.get(f"/api/messages/{self.photo.id}/attachment/")
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.json()["code"], "media_cleared")

        theirs = self.row(self.alice, self.photo.id)
        self.assertTrue(theirs["attachment_available"])
        self.assertFalse(theirs["attachment_cleared"])
        self.assertEqual(self.client.get(f"/api/messages/{self.photo.id}/attachment/").status_code, 200)

        # Bob needed it, now doesn't: the server copy is on its way out.
        self.photo.refresh_from_db()
        self.assertIsNotNone(self.photo.attachment_purge_after)

    def test_sender_clear_does_not_release_the_recipients_copy(self):
        media_retention.clear_for_user(self.alice, [self.photo])
        self.photo.refresh_from_db()
        self.assertIsNone(self.photo.attachment_purge_after)
        self.assertTrue(self.row(self.bob, self.photo.id)["attachment_available"])

    def test_delete_message_hides_it_for_that_person_only(self):
        media_retention.clear_for_user(self.bob, [self.photo], hide_messages=True)
        self.assertIsNone(self.row(self.bob, self.photo.id))
        self.assertIsNotNone(self.row(self.alice, self.photo.id))
        self.assertTrue(Message.objects.filter(id=self.photo.id).exists())

    def test_delete_for_me_endpoint_now_works(self):
        self.as_user(self.bob)
        res = self.client.delete(
            f"/api/messages/{self.photo.id}/", {"delete_for_everyone": "false"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(self.row(self.bob, self.photo.id))
        self.assertIsNotNone(self.row(self.alice, self.photo.id))

    def test_delete_for_me_needs_to_be_in_the_chat(self):
        self.as_user(_user("mallory"))
        res = self.client.delete(f"/api/messages/{self.photo.id}/", {}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_delete_for_everyone_frees_the_stored_file(self):
        name = self.photo.attachment.name
        self.as_user(self.alice)
        res = self.client.delete(
            f"/api/messages/{self.photo.id}/", {"delete_for_everyone": "true"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(default_storage.exists(name))

    def test_chat_list_preview_skips_messages_deleted_for_me(self):
        later = Message.objects.create(conversation=self.chat, sender=self.alice, content="later")
        media_retention.clear_for_user(self.bob, [later], hide_messages=True)
        self.as_user(self.bob)
        chats = self.client.get("/api/chats/").json()
        rows = chats["results"] if isinstance(chats, dict) else chats
        mine = next(c for c in rows if c["conversation_id"] == str(self.chat.id))
        self.assertNotEqual((mine.get("last_message") or {}).get("id"), str(later.id))

    def test_unsent_own_upload_is_deleted_outright(self):
        from accounts.user_preferences import delete_manage_storage_items
        media = Media.objects.create(
            owner=self.alice, media_type="image", file_name="u.jpg", mime_type="image/jpeg",
            file_size=9, upload_token="tok-unsent", status="ready",
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        media.file.save("u.jpg", ContentFile(b"jpegbytes"), save=True)
        name = media.file.name
        out = delete_manage_storage_items(self.alice, item_ids=[str(media.id)])
        self.assertEqual(out["deleted_count"], 1)
        self.assertFalse(Media.objects.filter(id=media.id).exists())
        self.assertFalse(default_storage.exists(name))


@override_settings(**RETENTION)
class ThumbnailTests(_Base, APITestCase):
    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.chat = _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _send_video(self, **extra):
        return self.client.post(
            f"/api/chats/{self.chat.id}/messages/media/",
            {
                "file": SimpleUploadedFile("v.mp4", b"\x00\x00\x00\x18ftypmp42", content_type="video/mp4"),
                "media_type": "video",
                **extra,
            },
            format="multipart",
        )

    def test_clean_thumbnail(self):
        self.assertEqual(media_retention.clean_thumbnail(""), "")
        self.assertEqual(media_retention.clean_thumbnail(None), "")
        self.assertEqual(media_retention.clean_thumbnail(TINY_JPEG), TINY_JPEG)
        self.assertEqual(
            media_retention.clean_thumbnail(f"data:image/jpeg;base64,{TINY_JPEG}"), TINY_JPEG
        )
        for bad in ("not base64!!", "aGVsbG8=", "data:text/plain;base64,aGVsbG8="):
            with self.assertRaises(media_retention.ThumbnailError):
                media_retention.clean_thumbnail(bad)
        import base64
        huge = base64.b64encode(b"\xff\xd8\xff" + b"0" * (49 * 1024)).decode()
        with self.assertRaises(media_retention.ThumbnailError):
            media_retention.clean_thumbnail(huge)

    def test_video_keeps_its_thumbnail_after_the_file_is_purged(self):
        res = self._send_video(thumbnail=TINY_JPEG)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["attachment_thumbnail"], TINY_JPEG)
        msg_id = res.json()["id"]
        media_retention.sweep(now=timezone.now() + timedelta(days=31))
        msg = Message.objects.get(id=msg_id)
        self.assertIsNotNone(msg.attachment_purged_at)
        self.assertEqual(MessageSerializer(msg).data["attachment_thumbnail"], TINY_JPEG)

    def test_bad_thumbnail_is_refused(self):
        res = self._send_video(thumbnail="aGVsbG8=")
        self.assertEqual(res.status_code, 400)
        self.assertIn("thumbnail", res.json())

    def test_thumbnail_is_optional(self):
        res = self._send_video()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["attachment_thumbnail"], "")

    def test_upload_flow_carries_thumbnail(self):
        media = Media.objects.create(
            owner=self.alice, media_type="video", file_name="v.mp4", mime_type="video/mp4",
            file_size=9, upload_token="tok-thumb", status="pending",
            expires_at=timezone.now() + timedelta(minutes=15),
        )
        media.file.save("v.mp4", ContentFile(b"videobyte"), save=True)
        res = self.client.post(
            "/api/media/complete/",
            {"media_id": str(media.id), "chat_id": str(self.chat.id), "thumbnail": TINY_JPEG},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["message"]["attachment_thumbnail"], TINY_JPEG)
