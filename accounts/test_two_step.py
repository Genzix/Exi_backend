"""Two-step verification: the PIN after the SMS code."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts import two_step
from accounts.models import OTPVerification, TwoStepPin
from accounts.serializers import get_tokens

User = get_user_model()
URL = "/api/security/two-step/"
PHONE = "9876500011"
PIN = "482913"


class TwoStepTests(APITestCase):
    def setUp(self):
        cache.clear()
        # Preferences are files named by user id: keep these tests off them.
        for name in ("get_section_preferences", "update_section_preferences"):
            patcher = mock.patch(f"accounts.user_preferences.{name}", return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)
        from accounts.models import normalize_phone

        self.phone = normalize_phone(PHONE)
        self.user = User.objects.create_user(
            username="two", phone=self.phone, password="x", display_name="Two"
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {get_tokens(self.user)['access']}"
        )

    def act(self, action, **data):
        return self.client.post(URL, {"action": action, **data}, format="json")

    def login(self, **data):
        OTPVerification.objects.get_or_create(
            email_or_phone=self.phone,
            defaults={
                "otp_code": make_password("111111"),
                "expires_at": timezone.now() + timedelta(minutes=10),
            },
        )
        return APIClient().post(
            "/api/auth/login/",
            {"phone": PHONE, "otp": "111111", "device_id": "d", **data},
            format="json",
        )

    def test_login_takes_the_pin_once_it_is_on(self):
        self.assertFalse(self.client.get(URL).data["two_step_enabled"])
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.act("enable", pin="12345").status_code, 400)
        self.assertTrue(self.act("enable", pin=PIN).data["two_step_enabled"])

        asked = self.login()
        self.assertEqual(asked.status_code, 403)
        self.assertTrue(asked.data["two_step_required"])
        self.assertNotIn("access", asked.data)
        wrong = self.login(two_step_pin="000000")
        self.assertEqual(wrong.status_code, 403)
        self.assertIn("4 attempts left", wrong.data["detail"])
        # The same SMS code still works with the right PIN.
        self.assertIn("access", self.login(two_step_pin=PIN).data)

    def test_the_pin_is_never_replaced_or_removed_without_it(self):
        self.act("enable", pin=PIN)
        self.assertEqual(self.act("enable", pin="111111").status_code, 400)
        self.assertEqual(
            self.act("change_pin", current_pin="000000", new_pin="111111").status_code, 403
        )
        self.assertEqual(self.act("disable", pin="000000").status_code, 403)
        self.assertEqual(self.act("disable").status_code, 403)
        for path in ("/api/security/flow/", "/api/security/settings/"):
            self.client.patch(
                path, {"two_step_enabled": False, "two_step_pin": "111111"}, format="json"
            )
        self.assertIsNone(two_step.check_pin(self.user, PIN))

    def test_change_then_turn_off(self):
        self.act("enable", pin=PIN)
        self.assertEqual(self.act("check", pin="000000").status_code, 403)
        self.assertEqual(self.act("check", pin=PIN).status_code, 200)
        self.assertEqual(
            self.act("change_pin", current_pin=PIN, new_pin="777111").status_code, 200
        )
        self.assertEqual(self.login(two_step_pin=PIN).status_code, 403)
        self.assertFalse(self.act("disable", pin="777111").data["two_step_enabled"])
        self.assertEqual(self.login().status_code, 200)

    def test_five_wrong_pins_lock_it_even_for_the_right_one(self):
        self.act("enable", pin=PIN)
        for _ in range(4):
            self.assertEqual(self.login(two_step_pin="000000").status_code, 403)
        self.assertEqual(self.login(two_step_pin="000000").status_code, 429)
        locked = self.login(two_step_pin=PIN)
        self.assertEqual(locked.status_code, 429)
        self.assertGreater(locked.data["retry_after"], 0)
        TwoStepPin.objects.update(locked_until=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.login(two_step_pin=PIN).status_code, 200)

    def test_forgot_pin_lets_you_in_after_the_wait(self):
        self.act("enable", pin=PIN)
        with mock.patch("accounts.utils.send_security_alert") as alert:
            asked = self.login(two_step_reset=True)
            self.login(two_step_reset=True)
        self.assertEqual(alert.call_count, 1)
        self.assertEqual(asked.status_code, 403)
        self.assertIsNotNone(asked.data["two_step_reset_at"])
        # Not yet; and asking again doesn't move the date.
        self.assertEqual(self.login().status_code, 403)
        self.assertEqual(
            self.login(two_step_reset=True).data["two_step_reset_at"],
            asked.data["two_step_reset_at"],
        )
        TwoStepPin.objects.update(reset_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.login().status_code, 200)
        self.assertFalse(self.client.get(URL).data["two_step_enabled"])

    def test_the_owner_can_stop_a_reset(self):
        self.act("enable", pin=PIN)
        self.login(two_step_reset=True)
        self.assertIsNotNone(self.client.get(URL).data["two_step_reset_at"])
        self.assertIsNone(self.act("cancel_reset").data["two_step_reset_at"])
        # Logging in with the PIN stops one too.
        self.login(two_step_reset=True)
        self.login(two_step_pin=PIN)
        self.assertIsNone(TwoStepPin.objects.get().reset_at)
        # One nobody used lapses.
        TwoStepPin.objects.update(reset_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.login().status_code, 403)

    def test_google_login_takes_the_pin_too(self):
        User.objects.filter(pk=self.user.pk).update(email="two@example.com")
        self.act("enable", pin=PIN)
        with (
            mock.patch(
                "accounts.user_preferences.verify_google_id_token",
                return_value={"sub": "g-two", "email": "two@example.com"},
            ),
            mock.patch("accounts.user_preferences.find_user_id_by_google_sub", return_value=None),
        ):
            answer = APIClient().post("/api/auth/google/", {"id_token": "t"})
        self.assertEqual(answer.status_code, 403)
        self.assertTrue(answer.data["two_step_required"])

    def test_changing_the_number_takes_the_pin_on_both_routes(self):
        self.act("enable", pin=PIN)
        for path in ("/api/account/phone/verify-change/", "/api/account/phone/"):
            answer = self.client.post(path, {"new_phone": "9876500022", "otp_code": "1"})
            self.assertEqual(answer.status_code, 403)
            self.assertTrue(answer.data["two_step_required"])

    def test_a_pin_from_the_preferences_file_still_counts(self):
        import hashlib

        old = hashlib.sha256(f"2sv:{self.user.id}:{PIN}".encode()).hexdigest()
        with mock.patch(
            "accounts.user_preferences.get_section_preferences",
            return_value={"two_step_enabled": True, "two_step_pin_hash": old},
        ):
            self.assertEqual(self.login().status_code, 403)
        self.assertEqual(self.login(two_step_pin="000000").status_code, 403)
        self.assertEqual(self.login(two_step_pin=PIN).status_code, 200)
        self.assertNotIn("legacy", TwoStepPin.objects.get().pin_hash)
