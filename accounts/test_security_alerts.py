"""Show Security Notifications: the switch is saved, and alerts follow it."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.models import OTPVerification, normalize_phone
from accounts.serializers import get_tokens
from accounts.utils import send_security_alert

URL = "/api/security/alerts/"
PHONE = "9876500012"


class SecurityAlertsTests(APITestCase):
    def setUp(self):
        cache.clear()
        # Preferences are files named by user id: keep them in memory here.
        self.prefs = {}

        def save(user_id, section, data, *args, **kwargs):
            self.prefs.update(data)
            return dict(self.prefs)

        for name, fake in (
            ("accounts.user_preferences.get_section_preferences", lambda *a, **k: dict(self.prefs)),
            ("accounts.user_preferences.update_section_preferences", save),
        ):
            patcher = mock.patch(name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("chats.utils.create_notification")
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)

        self.phone = normalize_phone(PHONE)
        self.user = get_user_model().objects.create_user(
            username="alerts", phone=self.phone, password="x", display_name="Alerts"
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {get_tokens(self.user)['access']}"
        )

    def enabled(self):
        return self.client.get(URL).data["show_security_notifications"]["enabled"]

    def switch(self, on):
        response = self.client.patch(
            URL, {"show_security_notifications": on}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["show_security_notifications"]["enabled"], on)

    def login(self, device_id):
        OTPVerification.objects.create(
            email_or_phone=self.phone,
            otp_code=make_password("111111"),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        response = APIClient().post(
            "/api/auth/login/",
            {"phone": PHONE, "otp": "111111", "device_id": device_id},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_the_switch_is_saved(self):
        self.assertTrue(self.enabled())
        self.switch(False)
        self.assertFalse(self.enabled())
        self.switch(True)
        self.assertTrue(self.enabled())

    def test_a_new_login_is_told_only_while_on(self):
        self.login("one")
        self.assertEqual(self.notify.call_count, 1)
        self.switch(False)
        self.login("two")
        self.assertEqual(self.notify.call_count, 1)

    def test_other_alerts_follow_it_except_the_vital_ones(self):
        self.switch(False)
        send_security_alert(self.user, "phone_change_alert", "t", "b")
        self.notify.assert_not_called()
        send_security_alert(self.user, "two_step_change_alert", "t", "b", always=True)
        self.notify.assert_called_once()

    def test_encryption_is_not_overstated(self):
        info = self.client.get("/api/security/encryption/").data
        self.assertIn("not end-to-end", info["description"])
        self.assertFalse(info["verified"])
