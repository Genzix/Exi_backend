"""POST groups/<id>/members/ — admins adding people straight into a group."""
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import BlockedUser
from accounts.user_preferences import update_section_preferences
from chats.models import ConversationParticipant
from chats.tests import IN_MEMORY_LAYER, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupAddMembersTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = _user("admin")
        self.member = _user("member")
        self.newbie = _user("newbie")
        self._as(self.admin)
        res = self.client.post(
            "/api/groups/", {"name": "Trip", "member_ids": [self.member.id]}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.gid = res.json()["group_id"]
        self.url = f"/api/groups/{self.gid}/members/"

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _active(self, user):
        return ConversationParticipant.objects.filter(
            conversation_id=self.gid, user=user, deleted_at__isnull=True
        ).exists()

    def test_admin_adds_directly_and_people_are_told(self):
        with mock.patch("chats.group_views._announce_members_added") as announce, \
                self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["added_user_ids"], [self.newbie.id])
        self.assertEqual(body["member_count"], 3)
        self.assertTrue(self._active(self.newbie))
        announce.assert_called_once()
        self.assertEqual([u.id for u in announce.call_args.args[3]], [self.newbie.id])

    def test_announcement_notifies_the_added_person(self):
        from chats.models import Notification

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        n = Notification.objects.get(recipient=self.newbie)
        self.assertEqual(n.notification_type, "system")
        self.assertIn("added you", n.body)

    def test_by_exi_id_with_duplicates_and_unknowns(self):
        res = self.client.post(
            self.url,
            {"member_ids": [self.newbie.exi_id.lower(), str(self.newbie.id), 999999, "NOPE123"]},
            format="json",
        )
        body = res.json()
        self.assertEqual(body["added_user_ids"], [self.newbie.id])
        self.assertIn(999999, body["not_found"])
        self.assertIn("NOPE123", body["not_found"])

    def test_existing_member_is_reported_not_re_added(self):
        res = self.client.post(self.url, {"member_ids": [self.member.id]}, format="json")
        body = res.json()
        self.assertEqual(body["added_user_ids"], [])
        self.assertEqual(body["already_member_ids"], [self.member.id])

    def test_non_admin_is_refused_unless_group_lets_everyone_add(self):
        self._as(self.member)
        res = self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        self.assertEqual(res.status_code, 403)
        self._as(self.admin)
        self.client.patch(
            f"/api/groups/{self.gid}/permissions/", {"add_members": "everyone"}, format="json"
        )
        self._as(self.member)
        res = self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(self._active(self.newbie))

    def test_privacy_nobody_gets_an_invitation_instead(self):
        update_section_preferences(self.newbie.id, "group_settings", {"who_can_add_to_groups": "nobody"})
        # Preferences outlive the test's DB rollback: don't leak into others.
        self.addCleanup(
            update_section_preferences, self.newbie.id, "group_settings",
            {"who_can_add_to_groups": "everyone"},
        )
        res = self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        body = res.json()
        self.assertEqual(body["invited_user_ids"], [self.newbie.id])
        self.assertFalse(self._active(self.newbie))

    def test_blocked_people_are_not_added(self):
        BlockedUser.objects.create(blocker=self.newbie, blocked=self.admin)
        res = self.client.post(self.url, {"member_ids": [self.newbie.id]}, format="json")
        self.assertEqual(res.json()["blocked_user_ids"], [self.newbie.id])
        self.assertFalse(self._active(self.newbie))

    def test_removed_member_comes_back_without_old_history(self):
        self.client.delete(f"{self.url}{self.member.id}/")
        self.assertFalse(self._active(self.member))
        res = self.client.post(self.url, {"member_ids": [self.member.id]}, format="json")
        self.assertEqual(res.json()["added_user_ids"], [self.member.id])
        row = ConversationParticipant.objects.get(conversation_id=self.gid, user=self.member)
        self.assertIsNone(row.deleted_at)
        self.assertIsNotNone(row.cleared_at)

    def test_cap_counts_only_new_people(self):
        with mock.patch("chats.group_views.MAX_GROUP_MEMBERS", 3):
            res = self.client.post(
                self.url, {"member_ids": [self.member.id, self.newbie.id]}, format="json"
            )
            self.assertEqual(res.status_code, 200, res.content)
            extra = _user("extra")
            res = self.client.post(self.url, {"member_ids": [extra.id]}, format="json")
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.json()["available_slots"], 0)

    def test_empty_or_bad_body(self):
        self.assertEqual(self.client.post(self.url, {"member_ids": []}, format="json").status_code, 400)
        self.assertEqual(self.client.post(self.url, {"member_ids": "1"}, format="json").status_code, 400)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupAdminRoleTests(APITestCase):
    """POST groups/<id>/admins/ and removing admins."""

    def setUp(self):
        cache.clear()
        self.owner, self.a, self.b = _user("owner"), _user("alice"), _user("bob")
        self._as(self.owner)
        res = self.client.post(
            "/api/groups/", {"name": "Team", "member_ids": [self.a.id, self.b.id]}, format="json"
        )
        self.gid = res.json()["group_id"]
        self.admins = f"/api/groups/{self.gid}/admins/"

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _role(self, user, action):
        return self.client.post(self.admins, {"action": action, "user_id": user.id}, format="json")

    def _admin_ids(self):
        return self.client.get(f"/api/groups/{self.gid}/").json()["admin_ids"]

    def test_owner_promotes_and_member_is_notified(self):
        from chats.models import Notification

        res = self._role(self.a, "promote")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn(self.a.id, res.json()["admin_ids"])
        self.assertTrue(
            Notification.objects.filter(recipient=self.a, body__contains="admin").exists()
        )

    def test_non_admin_cannot_promote(self):
        self._as(self.a)
        self.assertEqual(self._role(self.b, "promote").status_code, 403)

    def test_admin_dismisses_another_admin_and_can_step_down(self):
        self._role(self.a, "promote")
        self._role(self.b, "promote")
        self._as(self.a)
        self.assertEqual(self._role(self.b, "demote").status_code, 200)
        self.assertNotIn(self.b.id, self._admin_ids())
        self.assertEqual(self._role(self.a, "demote").status_code, 200)
        self.assertNotIn(self.a.id, self._admin_ids())

    def test_admin_cannot_dismiss_or_remove_the_owner(self):
        self._role(self.a, "promote")
        self._as(self.a)
        self.assertEqual(self._role(self.owner, "demote").status_code, 400)
        res = self.client.delete(f"/api/groups/{self.gid}/members/{self.owner.id}/")
        self.assertEqual(res.status_code, 403)

    def test_admin_removes_another_admin(self):
        self._role(self.a, "promote")
        self._role(self.b, "promote")
        self._as(self.a)
        res = self.client.delete(f"/api/groups/{self.gid}/members/{self.b.id}/")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertNotIn(self.b.id, self._admin_ids())

    def test_member_cannot_dismiss_or_remove(self):
        self._role(self.a, "promote")
        self._as(self.b)
        self.assertEqual(self._role(self.a, "demote").status_code, 403)
        res = self.client.delete(f"/api/groups/{self.gid}/members/{self.a.id}/")
        self.assertEqual(res.status_code, 403)

    def test_removed_admin_comes_back_as_plain_member(self):
        self._role(self.a, "promote")
        self.client.delete(f"/api/groups/{self.gid}/members/{self.a.id}/")
        self.client.post(f"/api/groups/{self.gid}/members/", {"member_ids": [self.a.id]}, format="json")
        self.assertNotIn(self.a.id, self._admin_ids())

    def test_transfer_alias(self):
        res = self._role(self.a, "transfer")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["owner_id"], self.a.id)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupDescriptionTests(APITestCase):
    """PATCH groups/<id>/ with a description, and who may make it."""

    def setUp(self):
        cache.clear()
        self.owner, self.a = _user("owner"), _user("alice")
        self._as(self.owner)
        res = self.client.post(
            "/api/groups/", {"name": "Team", "member_ids": [self.a.id]}, format="json"
        )
        self.gid = res.json()["group_id"]
        self.url = f"/api/groups/{self.gid}/"

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _set(self, text):
        return self.client.patch(self.url, {"description": text}, format="json")

    def test_admin_sets_it_and_is_credited(self):
        res = self._set("  Rules:\r\n\r\n\r\n\r\nbe kind   \n")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["description"], "Rules:\n\nbe kind")
        self.assertEqual(body["description_updated_by"], self.owner.id)
        self.assertTrue(body["description_updated_by_name"])
        self.assertIsNotNone(body["description_updated_at"])
        self.assertTrue(body["can_edit_info"])

    def test_members_are_told_it_changed(self):
        with mock.patch("chats.utils.broadcast_inbox_event") as sent:
            self._set("Hello")
            events = [c.args[1] for c in sent.call_args_list]
            self.assertEqual(events.count("group_info_changed"), 2)
            sent.reset_mock()
            self._set("Hello")  # the same words again: nothing to tell
            self.assertFalse(sent.called)

    def test_member_refused_when_only_admins_edit(self):
        self._as(self.a)
        self.assertFalse(self.client.get(self.url).json()["can_edit_info"])
        self.assertEqual(self._set("Mine now").status_code, 403)

    def test_member_may_edit_when_group_allows_everyone(self):
        self.client.patch(
            f"/api/groups/{self.gid}/permissions/",
            {"change_group_info": "everyone"},
            format="json",
        )
        self._as(self.a)
        self.assertTrue(self.client.get(self.url).json()["can_edit_info"])
        res = self._set("Alice was here")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["description_updated_by"], self.a.id)

    def test_too_long_is_refused_not_cut(self):
        self.assertEqual(self._set("x" * 2049).status_code, 400)
        self.assertEqual(self._set("x" * 2048).status_code, 200)

    def test_clearing_drops_the_credit(self):
        self._set("Something")
        body = self._set("").json()
        self.assertEqual(body["description"], "")
        self.assertIsNone(body["description_updated_by"])

    def test_create_with_description_credits_the_creator(self):
        res = self.client.post(
            "/api/groups/",
            {"name": "Club", "description": "Weekly", "member_ids": [self.a.id]},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["description_updated_by"], self.owner.id)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupRenameTests(APITestCase):
    """PATCH groups/<id>/ with a name: cleaning, credit, who may."""

    def setUp(self):
        cache.clear()
        self.owner, self.a = _user("owner"), _user("alice")
        self._as(self.owner)
        res = self.client.post(
            "/api/groups/", {"name": "Team", "member_ids": [self.a.id]}, format="json"
        )
        self.gid = res.json()["group_id"]
        self.url = f"/api/groups/{self.gid}/"

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")

    def _rename(self, name):
        return self.client.patch(self.url, {"name": name}, format="json")

    def test_rename_is_cleaned_and_credited(self):
        res = self._rename("  Pro\u200b   Developers\t\n 🚀  ")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual(body["name"], "Pro Developers 🚀")
        self.assertEqual(body["name_updated_by"], self.owner.id)
        self.assertTrue(body["name_updated_by_name"])
        self.assertIsNotNone(body["name_updated_at"])

    def test_emoji_sequences_survive(self):
        family = "\U0001F468\u200D\U0001F469\u200D\U0001F467"
        self.assertEqual(self._rename(f"Fam {family}").json()["name"], f"Fam {family}")

    def test_invisible_only_name_is_refused(self):
        self.assertEqual(self._rename("\u200b\u2060 \ufeff").status_code, 400)
        self.assertEqual(self._rename("").status_code, 400)
        self.assertEqual(self.client.get(self.url).json()["name"], "Team")

    def test_too_long_is_refused_not_cut(self):
        self.assertEqual(self._rename("x" * 101).status_code, 400)
        self.assertEqual(self._rename("x" * 100).status_code, 200)

    def test_same_name_after_cleaning_is_not_a_rename(self):
        with mock.patch("chats.utils.broadcast_inbox_event") as sent:
            self._rename("Team  ")
            self.assertFalse(sent.called)
            self._rename("Squad")
            events = [c.args[1] for c in sent.call_args_list]
            self.assertEqual(events.count("group_info_changed"), 2)

    def test_member_refused_unless_group_allows_everyone(self):
        self._as(self.a)
        self.assertEqual(self._rename("Mine").status_code, 403)
        self._as(self.owner)
        self.client.patch(
            f"/api/groups/{self.gid}/permissions/",
            {"change_group_info": "everyone"},
            format="json",
        )
        self._as(self.a)
        res = self._rename("Alice's")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["name_updated_by"], self.a.id)

    def test_create_cleans_the_name(self):
        res = self.client.post(
            "/api/groups/",
            {"name": "  Club\u202e  Night ", "member_ids": [self.a.id]},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["name"], "Club Night")
        res = self.client.post(
            "/api/groups/", {"name": "\u200b", "member_ids": [self.a.id]}, format="json"
        )
        self.assertEqual(res.status_code, 400)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class GroupRuleChangeTests(APITestCase):
    """PATCH groups/<id>/permissions/ tells every member's app."""

    def setUp(self):
        cache.clear()
        self.owner, self.a = _user("owner"), _user("alice")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.owner)}")
        res = self.client.post(
            "/api/groups/", {"name": "Team", "member_ids": [self.a.id]}, format="json"
        )
        self.url = f"/api/groups/{res.json()['group_id']}/permissions/"

    def test_a_real_change_is_announced_once_per_member(self):
        with mock.patch("chats.utils.broadcast_inbox_event") as sent:
            res = self.client.patch(self.url, {"add_members": "everyone"}, format="json")
            self.assertEqual(res.status_code, 200, res.content)
            self.assertEqual(
                [c.args[1] for c in sent.call_args_list].count("group_info_changed"), 2
            )
            sent.reset_mock()
            self.client.patch(self.url, {"add_members": "everyone"}, format="json")
            self.assertFalse(sent.called)
