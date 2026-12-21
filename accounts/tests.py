from datetime import timedelta
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from chats.models import (
    Conversation,
    ConversationParticipant,
    Media,
    Message,
    MessageClearance,
    StarredMessage,
)

User = get_user_model()


class StorageFeaturesTestCase(APITestCase):
    def setUp(self):
        # Create users
        self.user = User.objects.create_user(
            username="test_user",
            email="test_user@example.com",
            password="Password123!",
            display_name="Test User",
        )
        self.other_user = User.objects.create_user(
            username="other_user",
            email="other_user@example.com",
            password="Password123!",
            display_name="Other User",
        )

        # JWT auth
        self._as(self.user)

        # Create direct conversation
        self.conversation = Conversation.objects.create(type="direct")
        self.p1 = ConversationParticipant.objects.create(
            conversation=self.conversation,
            user=self.user,
        )
        self.p2 = ConversationParticipant.objects.create(
            conversation=self.conversation,
            user=self.other_user,
        )

    def _as(self, user):
        refresh = RefreshToken.for_user(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def test_10_1_storage_usage(self):
        """10.1 Storage Usage: returns categorized breakdown (Photos, Videos, Documents, Audio, Total)."""
        # Create a photo message with attachment
        photo_file = SimpleUploadedFile("photo.jpg", b"x" * (2 * 1024 * 1024), content_type="image/jpeg")
        Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="image",
            attachment=photo_file,
            attachment_name="photo.jpg",
            attachment_size=2 * 1024 * 1024,
        )

        # Create a video message with attachment
        video_file = SimpleUploadedFile("video.mp4", b"x" * (5 * 1024 * 1024), content_type="video/mp4")
        Message.objects.create(
            conversation=self.conversation,
            sender=self.other_user,
            message_type="video",
            attachment=video_file,
            attachment_name="video.mp4",
            attachment_size=5 * 1024 * 1024,
        )

        # Create a document message
        doc_file = SimpleUploadedFile("doc.pdf", b"x" * (1 * 1024 * 1024), content_type="application/pdf")
        Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="document",
            attachment=doc_file,
            attachment_name="doc.pdf",
            attachment_size=1 * 1024 * 1024,
        )

        # Create an audio message
        audio_file = SimpleUploadedFile("audio.mp3", b"x" * (512 * 1024), content_type="audio/mpeg")
        Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="audio",
            attachment=audio_file,
            attachment_name="audio.mp3",
            attachment_size=512 * 1024,
        )

        response = self.client.get("/api/settings/storage/usage/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        self.assertIn("storage_usage", data)
        usage = data["storage_usage"]

        self.assertIn("photos", usage)
        self.assertIn("videos", usage)
        self.assertIn("documents", usage)
        self.assertIn("audio", usage)
        self.assertIn("total", usage)

        self.assertEqual(usage["photos"]["count"], 1)
        self.assertEqual(usage["videos"]["count"], 1)
        self.assertEqual(usage["documents"]["count"], 1)
        self.assertEqual(usage["audio"]["count"], 1)
        self.assertEqual(usage["total"]["count"], 4)

        # Verify formatted strings
        self.assertIn("MB", usage["photos"]["formatted"])
        self.assertIn("MB", usage["videos"]["formatted"])
        self.assertIn("MB", usage["documents"]["formatted"])
        self.assertIn("KB", usage["audio"]["formatted"])
        self.assertIn("MB", usage["total"]["formatted"])

    def test_10_2_manage_storage_overview_and_batch_delete(self):
        """10.2 Manage Storage: overview categories and batch delete preserving message."""
        # Create a large file (> 5MB)
        large_msg = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            content="Check this large video",
            message_type="video",
            attachment=SimpleUploadedFile("large_video.mp4", b"x" * (6 * 1024 * 1024), content_type="video/mp4"),
            attachment_name="large_video.mp4",
            attachment_size=6 * 1024 * 1024,
        )

        # Check overview
        response = self.client.get("/api/settings/storage/manage/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn("categories", data)
        categories = data["categories"]
        self.assertIn("large_files", categories)
        self.assertIn("frequently_forwarded", categories)
        self.assertIn("old_media", categories)
        self.assertIn("unused_media", categories)
        self.assertGreaterEqual(categories["large_files"]["count"], 1)

        # Check category listing
        cat_resp = self.client.get("/api/settings/storage/manage/category/?category=large_files&sort=largest")
        self.assertEqual(cat_resp.status_code, status.HTTP_200_OK)
        cat_data = cat_resp.json()
        self.assertGreaterEqual(cat_data["total_count"], 1)

        # Batch delete with message retention (delete_message=False)
        del_resp = self.client.post("/api/settings/storage/manage/delete/", {
            "item_ids": [str(large_msg.id)],
            "delete_message": False,
        })
        self.assertEqual(del_resp.status_code, status.HTTP_200_OK)
        del_data = del_resp.json()
        self.assertEqual(del_data["deleted_count"], 1)
        self.assertEqual(del_data["messages_retained"], 1)
        self.assertEqual(del_data["messages_deleted"], 0)

        # Verify the Message row STILL EXISTS in the database
        large_msg.refresh_from_db()
        self.assertEqual(large_msg.content, "Check this large video")
        # Gone for this user only: the other person still has the file.
        self.assertTrue(bool(large_msg.attachment))
        self.assertTrue(MessageClearance.objects.filter(message=large_msg, user=self.user).exists())
        again = self.client.get("/api/settings/storage/manage/category/?category=large_files").json()
        self.assertNotIn(str(large_msg.id), [i["id"] for i in again["items"]])
        self._as(self.other_user)
        theirs = self.client.get("/api/settings/storage/manage/category/?category=large_files").json()
        self.assertIn(str(large_msg.id), [i["id"] for i in theirs["items"]])

    def test_10_3_large_files_sorting(self):
        """10.3 Large Files: lists large files and sorts by largest, newest, oldest."""
        now = timezone.now()

        # File 1: 35 MB, oldest
        m1 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="video",
            attachment=SimpleUploadedFile("movie.mp4", b"x" * 100, content_type="video/mp4"),
            attachment_name="movie.mp4",
            attachment_size=35 * 1024 * 1024,
        )
        Message.objects.filter(id=m1.id).update(created_at=now - timedelta(days=5))

        # File 2: 85 MB, medium
        m2 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="video",
            attachment=SimpleUploadedFile("Video.mp4", b"x" * 100, content_type="video/mp4"),
            attachment_name="Video.mp4",
            attachment_size=85 * 1024 * 1024,
        )
        Message.objects.filter(id=m2.id).update(created_at=now - timedelta(days=2))

        # File 3: 42 MB, newest
        m3 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            message_type="document",
            attachment=SimpleUploadedFile("Presentation.pdf", b"x" * 100, content_type="application/pdf"),
            attachment_name="Presentation.pdf",
            attachment_size=42 * 1024 * 1024,
        )
        Message.objects.filter(id=m3.id).update(created_at=now - timedelta(days=1))

        # Test Sort by Largest
        resp_largest = self.client.get("/api/settings/storage/large-files/?sort=largest")
        self.assertEqual(resp_largest.status_code, status.HTTP_200_OK)
        files = resp_largest.json()["files"]
        self.assertEqual(files[0]["file_name"], "Video.mp4")
        self.assertEqual(files[0]["formatted_size"], "85 MB")
        self.assertEqual(files[1]["file_name"], "Presentation.pdf")
        self.assertEqual(files[1]["formatted_size"], "42 MB")
        self.assertEqual(files[2]["file_name"], "movie.mp4")
        self.assertEqual(files[2]["formatted_size"], "35 MB")

        # Test Sort by Newest
        resp_newest = self.client.get("/api/settings/storage/large-files/?sort=newest")
        self.assertEqual(resp_newest.status_code, status.HTTP_200_OK)
        files_newest = resp_newest.json()["files"]
        self.assertEqual(files_newest[0]["file_name"], "Presentation.pdf")

        # Test Sort by Oldest
        resp_oldest = self.client.get("/api/settings/storage/large-files/?sort=oldest")
        self.assertEqual(resp_oldest.status_code, status.HTTP_200_OK)
        files_oldest = resp_oldest.json()["files"]
        self.assertEqual(files_oldest[0]["file_name"], "movie.mp4")

    def test_10_4_auto_download_settings(self):
        """10.4 Auto Download: configure mobile data, Wi-Fi, and Roaming."""
        # Get settings
        response = self.client.get("/api/settings/storage/auto-download/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()["settings"]
        self.assertIn("mobile_data", data)
        self.assertIn("wifi", data)
        self.assertIn("roaming", data)

        # Update valid settings (matching user's example: Mobile Data = Photos + Audio)
        patch_resp = self.client.patch("/api/settings/storage/auto-download/", {
            "mobile_data": ["photos", "audio"],
            "wifi": ["photos", "videos", "documents", "audio"],
            "roaming": [],
            "low_data_usage_calls": True,
        })
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK)
        updated = patch_resp.json()["settings"]
        self.assertEqual(updated["mobile_data"], ["photos", "audio"])
        self.assertEqual(updated["roaming"], [])
        self.assertTrue(updated["low_data_usage_calls"])

        # Test invalid media category validation
        invalid_resp = self.client.patch("/api/settings/storage/auto-download/", {
            "mobile_data": ["invalid_type"],
        })
        self.assertEqual(invalid_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_10_5_clear_media_with_message_retention_and_starred_protection(self):
        """10.5 Clear Media: selective clearing, message retention, and starred message protection."""
        # Photo 1: normal photo
        photo1 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            content="Regular photo",
            message_type="image",
            attachment=SimpleUploadedFile("regular.jpg", b"x" * 1024, content_type="image/jpeg"),
            attachment_name="regular.jpg",
            attachment_size=1024,
        )

        # Photo 2: starred photo
        photo2 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            content="Favorite photo",
            message_type="image",
            attachment=SimpleUploadedFile("favorite.jpg", b"x" * 2048, content_type="image/jpeg"),
            attachment_name="favorite.jpg",
            attachment_size=2048,
        )
        StarredMessage.objects.create(user=self.user, message=photo2)

        # Video 1: video
        video1 = Message.objects.create(
            conversation=self.conversation,
            sender=self.user,
            content="Video clip",
            message_type="video",
            attachment=SimpleUploadedFile("clip.mp4", b"x" * 4096, content_type="video/mp4"),
            attachment_name="clip.mp4",
            attachment_size=4096,
        )

        # Test Clear Media Preview (dry-run)
        preview_resp = self.client.post("/api/settings/storage/clear-media/preview/", {
            "clear_photos": True,
            "clear_videos": False,
            "keep_starred": True,
            "delete_message": False,
        })
        self.assertEqual(preview_resp.status_code, status.HTTP_200_OK)
        preview_data = preview_resp.json()
        self.assertEqual(preview_data["deleted_files_count"], 1)  # only photo1, photo2 is protected
        self.assertEqual(preview_data["starred_protected_count"], 1)

        # Execute Clear Media (only clear photos, keep starred, preserve message)
        clear_resp = self.client.post("/api/settings/storage/clear-media/", {
            "clear_photos": True,
            "clear_videos": False,
            "keep_starred": True,
            "delete_message": False,
        })
        self.assertEqual(clear_resp.status_code, status.HTTP_200_OK)
        clear_data = clear_resp.json()
        self.assertEqual(clear_data["deleted_files_count"], 1)
        self.assertEqual(clear_data["messages_retained"], 1)

        # Verify photo1 message row is retained but the file is cleared for
        # this user only — the other person in the chat still has it.
        photo1.refresh_from_db()
        self.assertEqual(photo1.content, "Regular photo")
        self.assertTrue(bool(photo1.attachment))
        self.assertTrue(MessageClearance.objects.filter(message=photo1, user=self.user).exists())
        usage = self.client.get("/api/settings/storage/usage/").json()["storage_usage"]
        self.assertEqual(usage["photos"]["count"], 1)  # only the starred one is left
        self._as(self.other_user)
        theirs = self.client.get("/api/settings/storage/usage/").json()["storage_usage"]
        self.assertEqual(theirs["photos"]["count"], 2)
        self.assertEqual(clear_data["cleared_message_ids"], [str(photo1.id)])
        self.assertEqual(preview_data["cleared_message_ids"], [])
        self._as(self.user)

        # Verify photo2 (starred) is completely intact with its attachment
        photo2.refresh_from_db()
        self.assertTrue(bool(photo2.attachment))
        self.assertEqual(photo2.attachment_size, 2048)

        # Verify video1 is untouched
        video1.refresh_from_db()
        self.assertTrue(bool(video1.attachment))
        self.assertEqual(video1.attachment_size, 4096)

    def test_10_5_clear_media_only_reaches_your_own_chats(self):
        """A chat_id you're not in, or junk, clears and reveals nothing."""
        stranger = User.objects.create_user(
            username="stranger",
            email="stranger@example.com",
            password="Password123!",
            display_name="Stranger",
        )
        elsewhere = Conversation.objects.create(type="direct")
        ConversationParticipant.objects.create(conversation=elsewhere, user=stranger)
        theirs = Message.objects.create(
            conversation=elsewhere,
            sender=stranger,
            message_type="image",
            attachment=SimpleUploadedFile("t.jpg", b"x" * 512, content_type="image/jpeg"),
            attachment_name="t.jpg",
            attachment_size=512,
        )
        for chat_id in (str(elsewhere.id), "not-a-uuid"):
            for path in (
                "/api/settings/storage/clear-media/preview/",
                "/api/settings/storage/clear-media/",
            ):
                resp = self.client.post(path, {"chat_id": chat_id, "older_than_days": "x"})
                self.assertEqual(resp.status_code, status.HTTP_200_OK, (chat_id, path))
                self.assertEqual(resp.json()["deleted_files_count"], 0)
        self.assertFalse(MessageClearance.objects.filter(message=theirs).exists())

    def test_clear_cache_never_touches_shared_server_files(self):
        """One person's "clear cache" can't delete anyone else's temp files."""
        import os
        from accounts.user_preferences import TEMP_DIR
        path = os.path.join(TEMP_DIR, "someone-elses-upload.part")
        with open(path, "wb") as f:
            f.write(b"x" * 100)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))

        usage = self.client.get("/api/settings/storage/cache/").json()
        self.assertEqual(usage["cache_size_bytes"], 0)
        resp = self.client.post("/api/settings/storage/clear-cache/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(os.path.exists(path))
        self.assertIsNotNone(
            self.client.get("/api/settings/storage/cache/").json()["last_cleared_at"]
        )

    def test_auto_download_can_be_turned_off_for_every_type(self):
        """An empty choice turns auto-download off, rather than being ignored."""
        for path, key in (
            ("/api/settings/storage/wifi/", "wifi"),
            ("/api/settings/storage/cellular/", "cellular"),
        ):
            resp = self.client.patch(path, {"selected": []}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.json()["selected"], [])
            flow = self.client.get("/api/settings/storage/flow/").json()
            self.assertEqual(flow[key], [], path)

        resp = self.client.patch(
            "/api/settings/storage/",
            {"wifi": ["photos", "videos"], "cellular": []},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        flow = self.client.get("/api/settings/storage/flow/").json()
        self.assertEqual(flow["wifi"], ["photos", "videos"])
        self.assertEqual(flow["cellular"], [])

    def test_less_data_for_calls_is_one_setting_on_both_screens(self):
        """Storage & Data's "use less data for calls" and Call Settings' "low
        data mode" are the same switch, whichever screen flips it."""
        from accounts.user_preferences import get_low_data_calls

        def storage_flag():
            return self.client.get("/api/settings/storage/flow/").json()["low_data_usage_calls"]

        resp = self.client.patch(
            "/api/settings/storage/", {"low_data_usage_calls": True}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(get_low_data_calls(self.user.id))
        self.assertTrue(storage_flag())

        resp = self.client.patch(
            "/api/settings/calls/video/", {"low_data_mode": False}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(get_low_data_calls(self.user.id))
        self.assertFalse(storage_flag())

        self.client.patch(
            "/api/settings/storage/flow/", {"low_data_usage_calls": True}, format="json"
        )
        self.assertTrue(get_low_data_calls(self.user.id))
        self.assertTrue(storage_flag())

    def test_typing_indicator_switch_reaches_the_typing_check(self):
        """Turning typing off in Chat Settings or Privacy stops the server
        sharing it, and survives a cache flush (it's a saved preference)."""
        from django.core.cache import cache
        from accounts.utils import get_typing_privacy

        self.assertTrue(get_typing_privacy(self.user))
        resp = self.client.patch(
            "/api/settings/chats/", {"typing_indicator": False}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(get_typing_privacy(self.user))

        cache.clear()
        self.assertFalse(get_typing_privacy(self.user))

        resp = self.client.patch(
            "/api/privacy/activity/", {"typing_indicator": "contacts"}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(get_typing_privacy(self.user))


@override_settings(SECURE_SSL_REDIRECT=False)
class ExiIdContactSaveTestCase(APITestCase):
    """Saving an exi-ID connection to contacts, and renaming it."""

    def setUp(self):
        import tempfile
        from unittest import mock

        from django.core.cache import cache

        from accounts import user_preferences
        from chats import chat_permissions

        # Contacts and chat permissions live in files and the cache: keep
        # each test's own, away from real data.
        for module, attr in (
            (user_preferences, "PREFS_DIR"),
            (chat_permissions, "CHAT_PERMS_DIR"),
        ):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            patcher = mock.patch.object(module, attr, tmp.name)
            patcher.start()
            self.addCleanup(patcher.stop)
        cache.clear()
        self.addCleanup(cache.clear)

        self.me = User.objects.create_user(
            username="me", email="me@example.com", password="Password123!",
            display_name="Me",
        )
        self.friend = User.objects.create_user(
            username="friend", email="friend@example.com", password="Password123!",
            display_name="Riya Exi",
        )
        refresh = RefreshToken.for_user(self.me)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def _connect(self, **extra):
        return self.client.post(
            "/api/contacts/",
            {"exi_id": self.friend.exi_id, "first_name": "Riya", "last_name": "Exi", **extra},
            format="json",
        )

    def test_connect_alone_is_not_saved(self):
        res = self._connect()
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["addition_method"], "exi_id")
        self.assertFalse(res.data["is_saved"])

    def test_save_then_reconnect_keeps_the_name(self):
        self._connect()
        res = self._connect(first_name="Riya", last_name="College", save=True)
        self.assertTrue(res.data["is_saved"])
        self.assertEqual(res.data["name"], "Riya College")

        # Starting a chat by exi ID again posts their exi name: ignored now.
        res = self._connect()
        self.assertTrue(res.data["is_saved"])
        self.assertEqual(res.data["name"], "Riya College")

    def test_rename_saves_it(self):
        contact_id = self._connect().data["id"]
        res = self.client.patch(
            f"/api/contacts/{contact_id}/",
            {"first_name": "Riya", "last_name": "Gym"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data["contact"]["is_saved"])
        self.assertEqual(res.data["contact"]["name"], "Riya Gym")
        self.assertEqual(res.data["contact"]["addition_method"], "exi_id")

    def test_exi_id_connect_keeps_a_phone_contact(self):
        self.friend.phone = "+919876500001"
        self.friend.save()
        self.client.post(
            "/api/contacts/",
            {"phone_number": "+919876500001", "first_name": "Riya", "last_name": "Phone"},
            format="json",
        )
        res = self._connect()
        self.assertEqual(res.data["addition_method"], "phone")
        self.assertTrue(res.data["is_saved"])
        self.assertEqual(res.data["name"], "Riya Phone")
