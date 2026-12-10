import json
from unittest import mock

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from chats import call_reactions
from chats.call_reactions import ReactionError
from chats.models import Call
from chats.test_group_calls import LIVEKIT, _group
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, **LIVEKIT)
@mock.patch("chats.livekit._room_service", return_value=None)
class CallReactionTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b, self.c = (_user(n) for n in ("ann", "bob", "cat"))
        self.sent = []
        p = mock.patch(
            "chats.utils.send_reaction_to_user",
            side_effect=lambda uid, r: self.sent.append((uid, r)),
        )
        p.start()
        self.addCleanup(p.stop)

    def _direct_call(self, status="active"):
        chat = _chat(self.a, self.b)
        return str(Call.objects.create(
            conversation=chat, caller=self.a, callee=self.b, call_type="video",
            status=status, answered_at=timezone.now() if status == "active" else None,
        ).id)

    def _group_call(self):
        group = _group(self.a, self.b, self.c)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(self.a)}")
        call_id = self.client.post(
            "/api/calls/", {"chat_id": str(group.id), "call_type": "video"}, format="json"
        ).data["id"]
        for u in (self.b, self.c):
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(u)}")
            self.client.post(f"/api/calls/{call_id}/join/", {}, format="json")
        return call_id

    def test_reaction_goes_to_the_other_side_only(self, _lk):
        call_id = self._direct_call()
        r = call_reactions.relay(call_id, self.a, "🔥")
        self.assertEqual([uid for uid, _ in self.sent], [self.b.id])
        sent = self.sent[0][1]
        self.assertEqual(sent, r)
        self.assertEqual(sent["emoji"], "🔥")
        self.assertEqual(sent["user_id"], self.a.id)
        self.assertEqual(sent["call_id"], call_id)
        self.assertTrue(sent["id"])

    def test_heart_with_or_without_presentation_selector(self, _lk):
        call_id = self._direct_call()
        self.assertEqual(call_reactions.relay(call_id, self.a, "❤")["emoji"], "❤️")
        self.assertEqual(call_reactions.relay(call_id, self.a, "❤️")["emoji"], "❤️")

    def test_unknown_or_junk_emoji_is_refused(self, _lk):
        call_id = self._direct_call()
        for junk in ("💩", "hello", "", None, 5, "🔥" * 20):
            with self.assertRaises(ReactionError) as ctx:
                call_reactions.relay(call_id, self.a, junk)
            self.assertEqual(ctx.exception.code, "invalid_emoji")
        self.assertEqual(self.sent, [])

    def test_outsider_and_ended_call_are_refused(self, _lk):
        call_id = self._direct_call()
        with self.assertRaises(ReactionError) as ctx:
            call_reactions.relay(call_id, self.c, "👏")
        self.assertEqual(ctx.exception.code, "not_in_call")
        Call.objects.filter(id=call_id).update(status="ended")
        with self.assertRaises(ReactionError) as ctx:
            call_reactions.relay(call_id, self.a, "👏")
        self.assertEqual(ctx.exception.code, "call_ended")
        with self.assertRaises(ReactionError):
            call_reactions.relay("not-a-uuid", self.a, "👏")

    def test_ringing_call_takes_no_reactions(self, _lk):
        call_id = self._direct_call(status="ringing")
        with self.assertRaises(ReactionError) as ctx:
            call_reactions.relay(call_id, self.a, "👏")
        self.assertEqual(ctx.exception.code, "call_ended")

    def test_flood_is_dropped_past_the_limit(self, _lk):
        call_id = self._direct_call()
        results = [call_reactions.relay(call_id, self.a, "🎉") for _ in range(30)]
        delivered = [r for r in results if r is not None]
        # The window may roll over mid-loop, so allow up to two windows' worth.
        self.assertGreaterEqual(len(delivered), call_reactions.RATE_LIMIT)
        self.assertLessEqual(len(delivered), 2 * call_reactions.RATE_LIMIT)
        self.assertIn(None, results)
        # Bob's own reactions have their own budget.
        self.assertIsNotNone(call_reactions.relay(call_id, self.b, "🎉"))

    def test_group_reaction_reaches_everyone_joined_but_the_sender(self, _lk):
        call_id = self._group_call()
        call_reactions.relay(call_id, self.b, "😂")
        self.assertEqual(sorted(uid for uid, _ in self.sent), sorted([self.a.id, self.c.id]))


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ReactionSocketTests(TransactionTestCase):
    """`call_reaction` from one phone's `ws/calls/` socket reaches the other's."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b = _user("ann"), _user("bob")
        chat = _chat(self.a, self.b)
        self.call = Call.objects.create(
            conversation=chat, caller=self.a, callee=self.b, call_type="video",
            status="active", answered_at=timezone.now(),
        )

    async def _connect(self, user):
        from exi_chat_backend.asgi import application

        comm = WebsocketCommunicator(application, f"/ws/calls/?token={_token(user)}")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        return comm

    async def _next(self, comm, wanted):
        for _ in range(10):
            frame = json.loads(await comm.receive_from(timeout=3))
            if frame["type"] == wanted:
                return frame
        self.fail(f"no {wanted} frame")

    async def test_reaction_frame_is_relayed(self):
        ann = await self._connect(self.a)
        bob = await self._connect(self.b)
        await ann.send_to(text_data=json.dumps({
            "action": "call_reaction", "call_id": str(self.call.id), "emoji": "👏",
        }))
        frame = await self._next(bob, "call_reaction")
        self.assertEqual(frame["reaction"]["emoji"], "👏")
        self.assertEqual(frame["reaction"]["user_id"], self.a.id)

        await ann.send_to(text_data=json.dumps({
            "action": "call_reaction", "call_id": str(self.call.id), "emoji": "nope",
        }))
        err = await self._next(ann, "call_reaction_error")
        self.assertEqual(err["code"], "invalid_emoji")

        cat = await sync_to_async(_user)("cat")
        cat_sock = await self._connect(cat)
        await cat_sock.send_to(text_data=json.dumps({
            "action": "call_reaction", "call_id": str(self.call.id), "emoji": "👏",
        }))
        err = await self._next(cat_sock, "call_reaction_error")
        self.assertEqual(err["code"], "not_in_call")
        for c in (ann, bob, cat_sock):
            await c.disconnect()
