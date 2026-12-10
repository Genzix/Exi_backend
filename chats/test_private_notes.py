from django.test import override_settings
from rest_framework.test import APITestCase

from chats.models import Message, MessageClearance, PrivateNote
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class PrivateNoteTests(APITestCase):
    def setUp(self):
        self.me = _user("noter")
        self.them = _user("other")
        self.chat = _chat(self.me, self.them)
        self.url = f"/api/chats/{self.chat.id}/notes/"
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")
        self.msgs = [
            Message.objects.create(conversation=self.chat, sender=self.them, content=f"m{i}")
            for i in range(3)
        ]

    def note(self, msg, content="remember"):
        return self.client.post(
            self.url, {"message_id": str(msg.id), "content": content}, format="json"
        )

    def test_a_note_is_pinned_to_its_message_and_listed(self):
        res = self.note(self.msgs[0])
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["message_id"], str(self.msgs[0].id))
        listed = self.client.get(self.url).json()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["notes"][0]["content"], "remember")

    def test_writing_again_rewrites_the_same_note(self):
        first = self.note(self.msgs[0], "a").json()
        again = self.note(self.msgs[0], "b")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["id"], first["id"])
        self.assertEqual(PrivateNote.objects.count(), 1)

    def test_a_third_note_in_a_chat_is_refused(self):
        self.note(self.msgs[0])
        self.note(self.msgs[1])
        res = self.note(self.msgs[2])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(PrivateNote.objects.count(), 2)

    def test_removing_by_message_frees_the_slot(self):
        self.note(self.msgs[0])
        self.note(self.msgs[1])
        gone = self.client.delete(f"{self.url}?message_id={self.msgs[0].id}")
        self.assertEqual(gone.status_code, 204)
        self.assertEqual(self.note(self.msgs[2]).status_code, 201)

    def test_notes_are_the_authors_alone(self):
        self.note(self.msgs[0])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.them)}")
        self.assertEqual(self.client.get(self.url).json()["count"], 0)

    def test_a_message_from_another_chat_is_refused(self):
        elsewhere = _chat(self.them, _user("stranger"))
        foreign = Message.objects.create(conversation=elsewhere, sender=self.them, content="x")
        self.assertEqual(self.note(foreign).status_code, 400)

    def test_deleting_the_message_deletes_its_note(self):
        self.note(self.msgs[0])
        self.msgs[0].delete()
        self.assertEqual(PrivateNote.objects.count(), 0)

    def test_a_message_deleted_for_you_hides_its_note(self):
        self.note(self.msgs[0])
        MessageClearance.objects.create(message=self.msgs[0], user=self.me, message_hidden=True)
        self.assertEqual(self.client.get(self.url).json()["count"], 0)

    def test_a_bad_note_id_is_a_404_not_a_crash(self):
        self.assertEqual(self.client.delete(f"{self.url}not-a-uuid/").status_code, 404)


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ReactionTests(APITestCase):
    def setUp(self):
        self.me = _user("reactor")
        self.them = _user("author")
        self.chat = _chat(self.me, self.them)
        self.msg = Message.objects.create(conversation=self.chat, sender=self.them, content="hi")
        self.url = f"/api/messages/{self.msg.id}/reaction/"
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.me)}")

    def mine(self):
        return list(self.msg.reactions.filter(user=self.me).values_list("reaction", flat=True))

    def test_a_new_reaction_replaces_yours(self):
        self.client.post(self.url, {"reaction": "❤️"}, format="json")
        res = self.client.post(self.url, {"reaction": "👍"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(self.mine(), ["👍"])

    def test_the_same_reaction_twice_is_one(self):
        self.client.post(self.url, {"reaction": "❤️"}, format="json")
        res = self.client.post(self.url, {"reaction": "❤️"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.mine(), ["❤️"])

    def test_others_reactions_are_untouched(self):
        from chats.models import MessageReaction

        MessageReaction.objects.create(message=self.msg, user=self.them, reaction="😂")
        self.client.post(self.url, {"reaction": "👍"}, format="json")
        self.assertEqual(self.msg.reactions.count(), 2)

    def test_reactions_come_back_with_the_message(self):
        self.client.post(self.url, {"reaction": "🔥"}, format="json")
        page = self.client.get(f"/api/chats/{self.chat.id}/messages/").json()
        rows = page if isinstance(page, list) else (page.get("results") or page.get("messages"))
        reactions = next(m for m in rows if m["id"] == str(self.msg.id))["reactions"]
        self.assertEqual([(r["user"], r["reaction"]) for r in reactions], [(self.me.id, "🔥")])
