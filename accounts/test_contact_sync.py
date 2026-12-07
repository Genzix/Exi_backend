from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.contact_discovery import phone_key
from accounts.models import BlockedUser
from accounts.user_preferences import update_section_preferences

User = get_user_model()


def _user(name, phone):
    return User.objects.create_user(
        username=name,
        email=f"{name}@example.com",
        password="Password123!",
        display_name=name.title(),
        phone=phone,
    )


@override_settings(SECURE_SSL_REDIRECT=False)
class ContactSyncTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = _user("me", "+919000000001")
        self.open = _user("open", "+919876543210")
        self.private = _user("private", "+919876543211")
        self.contacts_only = _user("friendly", "+919876543212")
        update_section_preferences(self.private.id, "privacy", {"find_by_phone": "nobody"})
        update_section_preferences(
            self.contacts_only.id, "privacy", {"find_by_phone": "contacts"}
        )
        self.client.force_authenticate(self.me)

    def _sync(self, phones):
        return self.client.post(
            "/api/contacts/sync/",
            {"contacts": [{"phone": p} for p in phones]},
            format="json",
        )

    def test_phone_key(self):
        self.assertEqual(phone_key("+91 98765-43210"), "9876543210")
        self.assertEqual(phone_key("098765 43210"), "9876543210")
        self.assertIsNone(phone_key("12345"))

    def test_matches_any_format_and_echoes_input(self):
        res = self._sync(["098765 43210", "+1 555 000 1111"])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["count"], 1)
        match = res.data["matches"][0]
        self.assertEqual(match["phone"], "098765 43210")
        self.assertEqual(match["user"]["exi_id"], self.open.exi_id)

    def test_respects_privacy(self):
        res = self._sync(["+919876543211", "+919876543212"])
        self.assertEqual(res.data["count"], 0)
        # Once *they* have my number saved, "contacts" lets me find them.
        update_section_preferences(
            self.contacts_only.id,
            "privacy",
            {"find_by_phone": "contacts"},
        )
        update_section_preferences(
            self.contacts_only.id,
            "contacts",
            {"contact_list": [{"id": "x", "first_name": "Me", "phone_number": "9000000001"}]},
        )
        res = self._sync(["+919876543212"])
        self.assertEqual(res.data["count"], 1)

    def test_blocked_hidden_and_self_excluded(self):
        BlockedUser.objects.create(blocker=self.open, blocked=self.me)
        res = self._sync(["+919876543210", "+919000000001"])
        self.assertEqual(res.data["count"], 0)

    def test_find_by_phone_returns_profile(self):
        res = self.client.get("/api/users/find/", {"phone": "9876543210"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["found"])
        self.assertEqual(res.data["user"]["exi_id"], self.open.exi_id)

    def test_validation(self):
        self.assertEqual(self.client.post("/api/contacts/sync/", {}, format="json").status_code, 400)


@override_settings(SECURE_SSL_REDIRECT=False)
class AppLinkTests(APITestCase):
    def test_well_known_files(self):
        res = self.client.get("/.well-known/assetlinks.json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()[0]["target"]["namespace"], "android_app")
        res = self.client.get("/.well-known/apple-app-site-association")
        self.assertEqual(res.status_code, 200)
        self.assertIn("applinks", res.json())

    def test_profile_landing(self):
        user = _user("lander", "+919811111111")
        res = self.client.get(f"/{user.exi_id.lower()}")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, f"exi://user/{user.exi_id}")
        self.assertContains(res, "Lander")
