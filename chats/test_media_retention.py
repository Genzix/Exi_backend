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
