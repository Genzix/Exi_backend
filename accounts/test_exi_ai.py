"""EXI's AI endpoints: the words of a chat never come to the server."""
import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from accounts.models import normalize_phone
from accounts.serializers import get_tokens
from accounts.user_preferences import get_section_preferences


class ChatTextStaysOnPhoneTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="ai", phone=normalize_phone("9876500012"), password="x", display_name="Ai"
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {get_tokens(self.user)['access']}")

    def test_endpoints_that_took_chat_text_are_gone(self):
        for path in ("detect", "check-completion"):
            res = self.client.post(
                f"/api/exi-ai/promises/{path}/", {"text": "I'll call Mom tonight"}, format="json"
            )
            self.assertEqual(res.status_code, 410, path)

    def test_confirm_does_not_keep_the_message(self):
        res = self.client.post(
            "/api/exi-ai/promises/confirm/",
            {"confirm": True, "task": "Call Mom", "original_message": "secret words"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertNotIn("original_message", res.data["commitment"])
        self.assertNotIn("secret words", json.dumps(get_section_preferences(self.user.id, "exi_ai")))

    def test_needs_a_login(self):
        self.client.credentials()
        self.assertEqual(self.client.get("/api/exi-ai/noticed/").status_code, 401)
