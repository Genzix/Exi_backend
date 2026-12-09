"""Posting a status: idempotent retries, upload checks, live pushes."""

from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase

from accounts import user_preferences
from chats.test_media_retention import _chat, _token, _user


def _clear_statuses():
    """Statuses live in files and the cache, not the test database: clear
    them, or the next test's users (same ids) inherit them."""
    import os
    from django.core.cache import cache
    for name in os.listdir(user_preferences.STATUSES_DIR):
        os.remove(os.path.join(user_preferences.STATUSES_DIR, name))
    cache.clear()


class StatusPostingTests(APITestCase):
    def tearDown(self):
        _clear_statuses()

    def setUp(self):
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.carol = _user("carol")
        _chat(self.alice, self.bob)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _post(self, expect=201, fmt="json", **fields):
        res = self.client.post("/api/status/", fields, format=fmt)
        self.assertEqual(res.status_code, expect, res.content)
        return res.json()

    def test_same_client_id_twice_gives_back_the_first(self):
        first = self._post(status_type="text", text_content="hi", client_id="c-1")
        again = self._post(expect=200, status_type="text", text_content="hi", client_id="c-1")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(first["client_id"], "c-1")
        self.assertEqual(len(user_preferences.get_user_statuses(self.alice.id)), 1)

    def test_different_client_ids_are_different_posts(self):
        self._post(status_type="text", text_content="a", client_id="c-1")
        self._post(status_type="text", text_content="b", client_id="c-2")
        self.assertEqual(len(user_preferences.get_user_statuses(self.alice.id)), 2)

    def test_an_empty_text_status_is_refused(self):
        self._post(expect=400, status_type="text", text_content="   ")

    def test_a_non_image_upload_is_refused(self):
        self._post(
            expect=400,
            fmt="multipart",
            status_type="photo",
            media=SimpleUploadedFile("x.pdf", b"%PDF", content_type="application/pdf"),
        )

    def test_an_oversized_photo_is_refused(self):
        with mock.patch.object(user_preferences, "STATUS_PHOTO_MAX_BYTES", 3):
            self._post(
                expect=413,
                fmt="multipart",
                status_type="photo",
                media=SimpleUploadedFile("p.jpg", b"\xff\xd8jpeg", content_type="image/jpeg"),
            )

    def test_the_audience_is_chat_partners_minus_excluded_and_blocked(self):
        status = {"visibility": "contacts"}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [self.bob.id])
        status = {"visibility": "contacts_except", "excluded_contacts": [self.bob.id]}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [])
        status = {"visibility": "selected", "selected_contacts": [self.carol.id]}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [self.carol.id])
        self.assertEqual(user_preferences.status_audience_ids(self.alice, {"visibility": "nobody"}), [])

        from accounts.models import BlockedUser
        BlockedUser.objects.create(blocker=self.bob, blocked=self.alice)
        status = {"visibility": "contacts"}
        self.assertEqual(user_preferences.status_audience_ids(self.alice, status), [])

    def test_posting_and_deleting_push_to_the_audience(self):
        sent = []
        layer = mock.Mock()

        async def group_send(group, event):
            sent.append((group, event))

        layer.group_send = group_send
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            body = self._post(status_type="text", text_content="hi", visibility="contacts")
            res = self.client.delete(f"/api/status/{body['id']}/")
            self.assertEqual(res.status_code, 200, res.content)

        self.assertEqual(
            [(g, e["event_type"]) for g, e in sent],
            [(f"user_calls_{self.bob.id}", "status_posted"), (f"user_calls_{self.bob.id}", "status_deleted")],
        )
        self.assertEqual(sent[0][1]["status_id"], body["id"])


def _jpeg_upload(size=(1600, 1200), name="p.jpg"):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, (200, 80, 40)).save(out, format="JPEG", quality=90)
    return SimpleUploadedFile(name, out.getvalue(), content_type="image/jpeg")


class StatusAudienceAndPreviewTests(APITestCase):
    """Favourites as an audience, per-post visibility, and photo previews."""

    def setUp(self):
        import tempfile
        from django.test import override_settings
        self._media = tempfile.mkdtemp()
        self._settings = override_settings(MEDIA_ROOT=self._media)
        self._settings.enable()
        self.alice = _user("alice")
        self.bob = _user("bob")
        self.carol = _user("carol")
        self.bob_chat = _chat(self.alice, self.bob)
        _chat(self.alice, self.carol)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def tearDown(self):
        import shutil
        _clear_statuses()
        self._settings.disable()
        shutil.rmtree(self._media, ignore_errors=True)

    def _favourite_bob(self):
        from chats.models import ConversationParticipant
        ConversationParticipant.objects.filter(conversation=self.bob_chat, user=self.alice).update(is_pinned=True)

    def _feed_as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        res = self.client.get("/api/status/")
        self.assertEqual(res.status_code, 200, res.content)
        return [c["user_id"] for c in res.json()["recent_updates"]]

    def test_a_favourites_status_reaches_only_favourites(self):
        self._favourite_bob()
        res = self.client.post("/api/status/", {"status_type": "text", "text_content": "hi", "visibility": "favourites"}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["visibility"], "favorites")
        self.assertEqual(user_preferences.status_audience_ids(self.alice, res.json()), [self.bob.id])
        self.assertEqual(self._feed_as(self.bob), [self.alice.id])
        self.assertEqual(self._feed_as(self.carol), [])

    def test_starring_someone_later_lets_them_in(self):
        res = self.client.post("/api/status/", {"status_type": "text", "text_content": "hi", "visibility": "favorites"}, format="json")
        self.assertEqual(self._feed_as(self.bob), [])
        self._favourite_bob()
        self.assertEqual(self._feed_as(self.bob), [self.alice.id])

    def test_an_unknown_audience_is_refused(self):
        res = self.client.post("/api/status/", {"status_type": "text", "text_content": "hi", "visibility": "martians"}, format="json")
        self.assertEqual(res.status_code, 400, res.content)

    def test_settings_offer_favourites(self):
        res = self.client.patch("/api/status/settings/", {"value": "favorites"}, format="json")
        self.assertEqual(res.json()["value"], "favorites")
        body = self.client.get("/api/status/settings/").json()
        self.assertIn("favorites", body["options"])
        self.assertEqual(body["labels"]["favorites"], "Favourites")

    def test_a_photo_status_carries_its_previews(self):
        res = self.client.post("/api/status/", {"status_type": "photo", "media": _jpeg_upload()}, format="multipart")
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual((body["width"], body["height"]), (1600, 1200))
        import base64
        self.assertTrue(base64.b64decode(body["thumbnail"]).startswith(b"\xff\xd8"))
        self.assertLess(len(body["thumbnail"]), 3000)
        self.assertTrue(body["preview_url"])

    def test_others_never_see_the_audience_lists_or_paths(self):
        self.client.post(
            "/api/status/",
            {"status_type": "text", "text_content": "hi", "visibility": "contacts_except", "excluded_contacts": [self.carol.id]},
            format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.bob)}")
        status = self.client.get("/api/status/").json()["recent_updates"][0]["statuses"][0]
        for hidden in ("excluded_contacts", "selected_contacts", "viewers", "media_path", "client_id"):
            self.assertNotIn(hidden, status)
