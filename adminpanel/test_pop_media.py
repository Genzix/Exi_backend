"""EXI Pop media: an admin adds, hides and deletes it; the app lists and sends it."""
import json
import shutil
import tempfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from accounts.admin_roles import ADMIN_CLAIM, SUPER_ADMIN, set_role
from adminpanel.services import POP_MEDIA_KEY
from chats.test_media_retention import _chat, _token, _user

LOTTIE = {"w": 600, "h": 600, "ip": 0, "op": 60, "fr": 30, "layers": [{"ty": 4}], "assets": []}
ADMIN = "/api/admin/pops/media/"


class PopMediaTests(APITestCase):
    def setUp(self):
        folder = tempfile.mkdtemp(prefix="exi-test-pops-")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=folder, SECURE_SSL_REDIRECT=False)
        override.enable()
        self.addCleanup(override.disable)
        cache.delete(POP_MEDIA_KEY)
        self.alice, self.bob = _user("alice"), _user("bob")
        self.chat = _chat(self.alice, self.bob)
        staff = _user("staff")
        set_role(staff, SUPER_ADMIN)
        token = AccessToken.for_user(staff)
        token[ADMIN_CLAIM] = True
        self.admin, self.app = APIClient(), APIClient()
        self.admin.force_authenticate(staff, token)
        self.app.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.alice)}")

    def _add(self):
        file = SimpleUploadedFile("a.json", json.dumps(LOTTIE).encode(), "application/json")
        res = self.admin.post(ADMIN, {
            "kind": "reaction", "name": "Eye Roll", "category": "reactions",
            "tags": "cat whatever", "position": 10, "file": file,
        }, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def _listed(self):
        return self.app.get("/api/pops/media/").data["results"]

    def _send(self, media_id):
        return self.app.post(
            f"/api/chats/{self.chat.id}/attachments/exi-pop/",
            {"pop_type": "clap", "media_id": media_id}, format="json",
        )

    def test_added_one_is_listed_and_sent(self):
        item = self._add()
        [listed] = self._listed()
        self.assertEqual((listed["id"], listed["tags"]), (item["id"], "cat whatever"))
        res = self._send(item["id"])
        self.assertIn(res.status_code, (200, 201), res.data)
        res = self.app.get(f"/api/chats/{self.chat.id}/messages/")
        self.assertIn("Eye Roll", json.dumps(res.data, default=str))

    def test_hidden_one_cannot_be_sent(self):
        item = self._add()
        self.admin.patch(f"{ADMIN}{item['id']}/", {"is_active": False}, format="json")
        self.assertEqual(self._listed(), [])
        self.assertEqual(self._send(item["id"]).status_code, 400)

    def test_file_is_for_admins_only(self):
        item = self._add()
        path = f"{ADMIN}{item['id']}/file/"
        res = self.admin.get(path)
        self.assertEqual(json.loads(b"".join(res.streaming_content)), LOTTIE)
        self.assertEqual(self.app.get(path).status_code, 403)
        self.assertEqual(self.admin.get(f"{ADMIN}999999/file/").status_code, 404)
