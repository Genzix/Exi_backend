import io
import os
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts import user_preferences
from accounts.business_card import normalize_card_display, CARD_DISPLAY_DEFAULTS

User = get_user_model()

_MEDIA = tempfile.mkdtemp(prefix="exi-test-media-")


def _png(name="logo.png"):
    # A 1×1 PNG: enough for the upload checks, which look at the extension.
    data = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f"
        b"\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    return SimpleUploadedFile(name, data, content_type="image/png")


@override_settings(SECURE_SSL_REDIRECT=False, MEDIA_ROOT=_MEDIA, BUSINESS_AUTO_VERIFY=False)
class BusinessOnboardingTests(APITestCase):
    def setUp(self):
        cache.clear()
        shutil.rmtree(user_preferences.PREFS_DIR, ignore_errors=True)
        os.makedirs(user_preferences.PREFS_DIR, exist_ok=True)
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.com", password="Password123!",
            display_name="Venkki", bio="I'm into plywoods", phone="+919800000001",
        )
        self.viewer = User.objects.create_user(
            username="viewer", email="viewer@example.com", password="Password123!",
            phone="+919800000002",
        )
        self.staff = User.objects.create_user(
            username="staff", email="staff@example.com", password="Password123!",
            phone="+919800000003", is_staff=True,
        )

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _onboard(self, online_only=False, business_type="sole_proprietorship", gstin=""):
        self._as(self.owner)
        r = self.client.post("/api/business/onboarding/details/", {
            "business_name": "Teak House",
            "category": "Retail & Shopping",
            "short_description": "Plywood, teak and hardwood for homes and builders.",
            "logo": _png(),
        }, format="multipart")
        self.assertEqual(r.status_code, 200, r.content)
        contact = {
            "business_phone": "9876543210",
            "business_email": "hello@teakhouse.in",
            "city": "Bengaluru",
            "state": "Karnataka",
            "online_only": online_only,
        }
        if not online_only:
            contact.update({"shop_address": "12, Mysore Road", "pin_code": "560026"})
        r = self.client.post("/api/business/onboarding/contact-location/", contact, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.post("/api/business/onboarding/hours/", {
            "open_days": ["monday", "tuesday"], "open_at": "09:00", "closes_at": "19:00",
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.post("/api/business/onboarding/verification/", {
            "business_type": business_type,
            "owner_name": "Venkki Rao",
            "pan": "ABCDE1234F",
            "gstin": gstin,
            "proof_type": "shop_establishment_license",
            "proof_document": _png("proof.png"),
        }, format="multipart")
        return r

    def test_full_flow_keeps_personal_photo_and_bio(self):
        self.assertEqual(self._onboard().status_code, 200)
        r = self.client.post("/api/business/onboarding/submit/", {
            "accepted_terms": True, "confirmed_accuracy": True,
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertTrue(body["is_business"])
        self.assertEqual(body["verification_status"], "under_review")
        self.assertFalse(body["verified"])
        self.assertTrue(body["logo_url"])

        self.owner.refresh_from_db()
        self.assertEqual(self.owner.bio, "I'm into plywoods")
        self.assertFalse(self.owner.profile_photo)

        profile = self.client.get("/api/business/profile/").json()
        self.assertEqual(profile["description"], "Plywood, teak and hardwood for homes and builders.")
        self.assertEqual(profile["city"], "Bengaluru")
        self.assertEqual(profile["open_days"], ["monday", "tuesday"])
        self.assertEqual(profile["pan"], "ABCDE1234F")
        self.assertEqual(profile["proof_type"], "shop_establishment_license")
        self.assertEqual(profile["card_display"], CARD_DISPLAY_DEFAULTS)

    def test_online_only_needs_no_address(self):
        self.assertEqual(self._onboard(online_only=True).status_code, 200)

    def test_gstin_rules(self):
        r = self._onboard(business_type="llp")
        self.assertEqual(r.status_code, 400)
        self.assertIn("gstin", r.json())
        r = self._onboard(business_type="llp", gstin="29ZZZZZ9999Z1Z5")
        self.assertEqual(r.status_code, 400)
        r = self._onboard(business_type="llp", gstin="29ABCDE1234F1Z5")
        self.assertEqual(r.status_code, 200, r.content)

    def test_submit_requires_declarations(self):
        self._onboard()
        r = self.client.post("/api/business/onboarding/submit/", {
            "accepted_terms": False, "confirmed_accuracy": True,
        }, format="json")
        self.assertEqual(r.status_code, 400)

    def test_card_display_redacts_public_profile(self):
        self._onboard()
        self.client.post("/api/business/onboarding/submit/", {}, format="json")

        r = self.client.patch("/api/business/profile/", {"card_display": {
            "show_phone": False, "location": "hidden", "show_owner": True, "junk": 1,
        }}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        display = r.json()["card_display"]
        self.assertFalse(display["show_phone"])
        self.assertEqual(display["location"], "hidden")
        self.assertNotIn("junk", display)
        # Keys left out of the PATCH keep their value.
        self.assertTrue(display["show_website"])

        self._as(self.viewer)
        pub = self.client.get(f"/api/business/{self.owner.exi_id}/public/").json()
        self.assertEqual(pub["phone"], "")
        self.assertEqual(pub["business_address"], "")
        self.assertEqual(pub["owner_name"], "Venkki Rao")
        self.assertNotIn("9876543210", str(pub))

        # The owner always sees everything.
        self._as(self.owner)
        own = self.client.get(f"/api/business/{self.owner.exi_id}/public/").json()
        self.assertEqual(own["phone"], "9876543210")

    def test_city_only_location(self):
        self._onboard()
        self.client.post("/api/business/onboarding/submit/", {}, format="json")
        self._as(self.viewer)
        pub = self.client.get(f"/api/business/{self.owner.exi_id}/public/").json()
        self.assertEqual(pub["business_address"], "Bengaluru, Karnataka")
        self.assertEqual(pub["pin_code"], "")

    def test_personal_account_has_no_public_business(self):
        self._as(self.viewer)
        r = self.client.get(f"/api/business/{self.owner.exi_id}/public/")
        self.assertEqual(r.status_code, 404)

    def test_staff_verification_and_rereview(self):
        self._onboard()
        self.client.post("/api/business/onboarding/submit/", {}, format="json")

        self._as(self.viewer)
        r = self.client.post(f"/api/business/{self.owner.id}/verification/", {"decision": "approve"}, format="json")
        self.assertIn(r.status_code, (401, 403))

        self._as(self.staff)
        r = self.client.post(f"/api/business/{self.owner.id}/verification/", {"decision": "approve"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

        self._as(self.owner)
        self.assertTrue(self.client.get("/api/business/profile/").json()["verified"])

        # A new PAN is a different legal identity: back to review.
        r = self.client.post("/api/business/onboarding/verification/", {
            "business_type": "sole_proprietorship", "owner_name": "Venkki Rao",
            "pan": "ZYXWV9876K", "proof_type": "shop_establishment_license",
        }, format="multipart")
        self.assertEqual(r.status_code, 200, r.content)
        profile = self.client.get("/api/business/profile/").json()
        self.assertEqual(profile["verification_status"], "under_review")
        self.assertFalse(profile["verified"])

    @override_settings(BUSINESS_AUTO_VERIFY=True)
    def test_auto_verify(self):
        self._onboard()
        body = self.client.post("/api/business/onboarding/submit/", {}, format="json").json()
        self.assertEqual(body["verification_status"], "verified")
        self.assertTrue(body["verified"])

    def test_close_business(self):
        self._onboard()
        self.client.post("/api/business/onboarding/submit/", {}, format="json")
        r = self.client.delete("/api/business/profile/")
        self.assertEqual(r.status_code, 200)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.is_business)
        profile = self.client.get("/api/business/profile/").json()
        self.assertFalse(profile["is_business"])
        self.assertEqual(profile["onboarding_status"], "not_started")


class CardDisplayNormalizeTests(APITestCase):
    def test_bad_values_fall_back(self):
        d = normalize_card_display({"show_phone": "off", "location": "moon", "show_email": "yes"})
        self.assertFalse(d["show_phone"])
        self.assertTrue(d["show_email"])
        self.assertEqual(d["location"], CARD_DISPLAY_DEFAULTS["location"])
