"""Ready to send: a business's saved location, files and messages."""

import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from . import ready_to_send

User = get_user_model()
_MEDIA = tempfile.mkdtemp(prefix="ready-to-send-")

URL = "/api/business/ready-to-send/"


def _user(name, business=True):
    user = User.objects.create_user(
        username=name, email=f"{name}@example.com", password="Password123!"
    )
    if business:
        user.is_business = True
        user.business_name = "Gift Box Co"
        user.save(update_fields=["is_business", "business_name"])
    return user


@override_settings(SECURE_SSL_REDIRECT=False, MEDIA_ROOT=_MEDIA)
class ReadyToSendTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.biz = _user("rtsbiz")
        self._as(self.biz)

    def _as(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _add_location(self, **extra):
        body = {
            "kind": "location",
            "title": "Shop location",
            "latitude": 12.9784,
            "longitude": 77.6408,
            "address": "Indiranagar, Bengaluru",
            **extra,
        }
        return self.client.post(URL, body, format="json")

    def test_personal_accounts_are_refused(self):
        self._as(_user("rtsperson", business=False))
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.data["code"], "not_business")
        self.assertEqual(self._add_location().status_code, 403)

    def test_empty_list_carries_the_limits(self):
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["items"], [])
        self.assertEqual(r.data["max_items"], ready_to_send.MAX_ITEMS)
        self.assertIn("pdf", r.data["allowed_extensions"])

    def test_add_location_then_list_it(self):
        r = self._add_location()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["kind"], "location")
        self.assertEqual(r.data["location"]["address"], "Indiranagar, Bengaluru")
        items = self.client.get(URL).data["items"]
        self.assertEqual([i["title"] for i in items], ["Shop location"])

    def test_location_needs_real_coordinates(self):
        r = self._add_location(latitude=200)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["field"], "latitude")

    def test_title_is_required_and_bounded(self):
        self.assertEqual(self._add_location(title="  ").data["field"], "title")
        r = self._add_location(title="x" * (ready_to_send.MAX_TITLE_LENGTH + 1))
        self.assertEqual(r.data["code"], "too_long")

    def test_text_item(self):
        r = self.client.post(
            URL,
            {"kind": "text", "title": "Hours", "text": "Open 10am to 9pm, all week."},
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["text"], "Open 10am to 9pm, all week.")

    def test_document_upload_download_and_delete(self):
        pdf = SimpleUploadedFile(
            "catalogue.pdf", b"%PDF-1.4 gift boxes", content_type="application/pdf"
        )
        r = self.client.post(
            URL,
            {"kind": "document", "title": "Gift box catalogue", "file": pdf},
            format="multipart",
        )
        self.assertEqual(r.status_code, 201, r.data)
        doc = r.data["document"]
        self.assertEqual(doc["name"], "catalogue.pdf")
        self.assertNotIn("path", doc)

        file = self.client.get(f"/api/{doc['download_url']}")
        self.assertEqual(file.status_code, 200)
        self.assertEqual(b"".join(file.streaming_content), b"%PDF-1.4 gift boxes")

        gone = self.client.delete(f"{URL}{r.data['id']}/")
        self.assertEqual(gone.status_code, 204)
        self.assertEqual(self.client.get(f"/api/{doc['download_url']}").status_code, 404)

    def test_document_type_is_checked(self):
        exe = SimpleUploadedFile("setup.exe", b"MZ", content_type="application/x-msdownload")
        r = self.client.post(
            URL, {"kind": "document", "title": "Nope", "file": exe}, format="multipart"
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "file_type")

    def test_patch_changes_only_what_is_sent(self):
        item = self._add_location().data
        r = self.client.patch(
            f"{URL}{item['id']}/", {"title": "Main store"}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["title"], "Main store")
        self.assertEqual(r.data["location"], item["location"])

    def test_limit(self):
        for i in range(ready_to_send.MAX_ITEMS):
            self.assertEqual(self._add_location(title=f"Shop {i}").status_code, 201)
        r = self._add_location(title="One more")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "limit_reached")

    def test_reorder_keeps_unmentioned_items(self):
        a = self._add_location(title="A").data["id"]
        b = self._add_location(title="B").data["id"]
        c = self._add_location(title="C").data["id"]
        r = self.client.post(f"{URL}reorder/", {"ids": [c, a]}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([i["id"] for i in r.data["items"]], [c, a, b])

    def test_items_are_private_to_their_business(self):
        item = self._add_location().data
        self._as(_user("rtsother"))
        self.assertEqual(self.client.get(URL).data["items"], [])
        self.assertEqual(self.client.get(f"{URL}{item['id']}/").status_code, 404)
