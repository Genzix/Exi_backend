import os
import shutil

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import BlockedUser
from accounts import user_preferences
from accounts.user_preferences import update_section_preferences
from chats.models import Conversation, ConversationParticipant

User = get_user_model()


@override_settings(SECURE_SSL_REDIRECT=False)
class ProfileVisibilityTests(APITestCase):
    def setUp(self):
        # Preferences are kept per user id, in the cache and in files, and
        # ids repeat between tests: start each test with none.
        cache.clear()
        shutil.rmtree(user_preferences.PREFS_DIR, ignore_errors=True)
        os.makedirs(user_preferences.PREFS_DIR, exist_ok=True)
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.com", password="Password123!",
            display_name="Owner", bio="Hey there", phone="+919800000001",
        )
        self.contact = User.objects.create_user(
            username="contact", email="contact@example.com", password="Password123!",
            phone="+919800000002",
        )
        self.stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="Password123!",
            phone="+919800000003",
        )
        chat = Conversation.objects.create(type="direct")
        ConversationParticipant.objects.create(conversation=chat, user=self.owner)
        ConversationParticipant.objects.create(conversation=chat, user=self.contact)
        update_section_preferences(
            self.owner.id, "profile", {"profession": "Designer", "location": "Pune"}
        )

    def _as(self, user):
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _public(self, viewer):
        self._as(viewer)
        return self.client.get(f"/api/profile/{self.owner.exi_id}/").json()

    def _card(self, viewer):
        self._as(viewer)
        return self.client.get(f"/api/profile/card/{self.owner.exi_id}/").json()

    def test_defaults(self):
        self._as(self.owner)
        body = self.client.get("/api/profile/visibility/").json()
        self.assertEqual(body["settings"], {
            "profile_photo": "everyone",
            "about": "everyone",
            "profession": "everyone",
            "location": "everyone",
            "show_exi_id_on_profile": True,
            "show_phone": False,
            "show_email": False,
        })
        self.assertEqual(body["options"], ["everyone", "contacts", "nobody"])

    def test_patch_saves_and_returns_settings(self):
        self._as(self.owner)
        res = self.client.patch(
            "/api/profile/visibility/",
            {"location": "contacts", "show_phone": True, "about": "My Contacts"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["settings"]["location"], "contacts")
        self.assertEqual(res.json()["settings"]["about"], "contacts")
        self.assertTrue(res.json()["settings"]["show_phone"])
        again = self.client.get("/api/profile/visibility/").json()["settings"]
        self.assertEqual(again["location"], "contacts")

    def test_invalid_patch_saves_nothing(self):
        self._as(self.owner)
        res = self.client.patch(
            "/api/profile/visibility/",
            {"location": "nobody", "profession": "aliens"},
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("profession", res.json()["errors"])
        settings = self.client.get("/api/profile/visibility/").json()["settings"]
        self.assertEqual(settings["location"], "everyone")

    def test_unknown_key_rejected(self):
        self._as(self.owner)
        res = self.client.patch("/api/profile/visibility/", {"shoe_size": "everyone"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_contacts_audience_hides_from_strangers_only(self):
        self._as(self.owner)
        self.client.patch(
            "/api/profile/visibility/",
            {"profession": "contacts", "location": "contacts", "about": "contacts"},
            format="json",
        )
        seen_by_contact = self._public(self.contact)
        self.assertEqual(seen_by_contact["profession"], "Designer")
        self.assertEqual(seen_by_contact["location"], "Pune")
        self.assertEqual(seen_by_contact["bio"], "Hey there")

        seen_by_stranger = self._public(self.stranger)
        self.assertEqual(seen_by_stranger["profession"], "")
        self.assertEqual(seen_by_stranger["designation"], "")
        self.assertEqual(seen_by_stranger["location"], "")
        self.assertEqual(seen_by_stranger["bio"], "")

    def test_nobody_hides_from_contacts_but_not_from_self(self):
        self._as(self.owner)
        self.client.patch("/api/profile/visibility/", {"location": "nobody"}, format="json")
        self.assertEqual(self._public(self.contact)["location"], "")
        self._as(self.owner)
        self.assertEqual(self.client.get("/api/profile/card/").json()["location"], "Pune")

    def test_card_follows_the_same_rules(self):
        self._as(self.owner)
        self.client.patch(
            "/api/profile/visibility/",
            {"profession": "contacts", "about": "nobody"},
            format="json",
        )
        self.assertEqual(self._card(self.contact)["profession"], "Designer")
        self.assertEqual(self._card(self.contact)["bio"], "")
        self.assertEqual(self._card(self.stranger)["profession"], "")

    def test_hidden_exi_id(self):
        self._as(self.owner)
        self.client.patch("/api/profile/visibility/", {"show_exi_id_on_profile": False}, format="json")
        self.assertIsNone(self._public(self.stranger)["exi_id"])

    def test_blocked_viewer_sees_nothing_optional(self):
        BlockedUser.objects.create(blocker=self.owner, blocked=self.contact)
        seen = self._public(self.contact)
        self.assertEqual(seen["profession"], "")
        self.assertEqual(seen["location"], "")

    # --- The chat's profile card, and telling the other side at once -------

    def _chat_card(self, viewer):
        self._as(viewer)
        chat = ConversationParticipant.objects.get(user=self.owner).conversation
        return self.client.get(f"/api/chats/{chat.id}/profile-card/").json()

    def test_chat_card_sends_hidden_fields_empty(self):
        self._as(self.owner)
        self.client.patch("/api/profile/visibility/", {
            "about": "nobody", "profession": "nobody", "location": "nobody",
            "show_exi_id_on_profile": False,
        }, format="json")
        card = self._chat_card(self.contact)
        # Sent, but empty: the app reads that as hidden.
        for key in ("bio", "occupation", "location"):
            self.assertIn(key, card)
            self.assertEqual(card[key], "")
        self.assertIsNone(card["exi_id"])
        self.assertIsNone(card["username"])

    def test_chat_card_hides_phone_and_email_by_default(self):
        card = self._chat_card(self.contact)
        self.assertIn("phone", card)
        self.assertIsNone(card["phone"])
        self.assertIn("email", card)
        self.assertIsNone(card["email"])

    def test_chat_card_shows_phone_and_email_when_switched_on(self):
        self._as(self.owner)
        self.client.patch(
            "/api/profile/visibility/", {"show_phone": True, "show_email": True}, format="json"
        )
        card = self._chat_card(self.contact)
        self.assertEqual(card["phone"], "+919800000001")
        self.assertEqual(card["email"], "owner@example.com")

    def test_chat_card_never_shows_phone_to_blocked(self):
        self._as(self.owner)
        self.client.patch(
            "/api/profile/visibility/", {"show_phone": True, "show_email": True}, format="json"
        )
        BlockedUser.objects.create(blocker=self.owner, blocked=self.contact)
        card = self._chat_card(self.contact)
        self.assertIsNone(card["phone"])
        self.assertIsNone(card["email"])

    def test_chat_card_shows_profession_from_profile_edit(self):
        card = self._chat_card(self.contact)
        self.assertEqual(card["occupation"], "DESIGNER")
        self.assertEqual(card["location"], "Pune")
        self.assertEqual(card["bio"], "Hey there")

    def test_visibility_change_pushes_profile_updated_to_chat_partners(self):
        from unittest import mock

        self._as(self.owner)
        with mock.patch("chats.utils.get_channel_layer") as layer, \
                self.captureOnCommitCallbacks(execute=True):
            layer.return_value.group_send = mock.AsyncMock()
            self.client.patch("/api/profile/visibility/", {"about": "nobody"}, format="json")
        sends = [c.args for c in layer.return_value.group_send.call_args_list]
        self.assertIn(
            (f"user_calls_{self.contact.id}", {"type": "profile_updated", "user_id": str(self.owner.id)}),
            sends,
        )
        # Only people who share a chat with them.
        self.assertFalse(any(group == f"user_calls_{self.stranger.id}" for group, _ in sends))
