"""EXI's AI endpoints: the words of a chat never come to the server."""
import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import normalize_phone
from accounts.serializers import get_tokens
from accounts.user_preferences import get_section_preferences


@override_settings(SECURE_SSL_REDIRECT=False)
class ChatTextStaysOnPhoneTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="ai", phone=normalize_phone("9876500012"), password="x", display_name="Ai"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {get_tokens(self.user)['access']}")

    def test_endpoints_that_took_readable_text_are_gone(self):
        for path in ("detect", "check-completion", "confirm"):
            res = self.client.post(
                f"/api/exi-ai/promises/{path}/",
                {"confirm": True, "task": "Call Mom", "text": "secret words"},
                format="json",
            )
            self.assertEqual(res.status_code, 410, path)
        self.assertNotIn("Call Mom", json.dumps(get_section_preferences(self.user.id, "exi_ai")))

    def test_needs_a_login(self):
        self.client.credentials()
        self.assertEqual(self.client.get("/api/exi-ai/noticed/").status_code, 401)
