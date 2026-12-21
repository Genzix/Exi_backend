import base64
import hashlib
import json
import time
import uuid
from datetime import timedelta
from unittest import mock

import jwt
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from chats.models import Call, CallParticipant, Conversation, ConversationParticipant, Message
from chats.tests import IN_MEMORY_LAYER, _token, _user

LIVEKIT = dict(
    LIVEKIT_URL="wss://lk.example.com",
    LIVEKIT_API_URL="",
    LIVEKIT_API_KEY="APIkey",
    LIVEKIT_API_SECRET="secret-" + "x" * 32,
    GROUP_CALL_MAX_VOICE=32,
    GROUP_CALL_MAX_VIDEO=16,
)


def _group(*users):
    chat = Conversation.objects.create(type="group")
    for u in users:
        ConversationParticipant.objects.create(conversation=chat, user=u)
    return chat


def _signed(body, secret=LIVEKIT["LIVEKIT_API_SECRET"], key=LIVEKIT["LIVEKIT_API_KEY"]):
    raw = json.dumps(body).encode()
    claims = {
        "iss": key,
        "nbf": int(time.time()) - 5,
        "exp": int(time.time()) + 60,
        "sha256": base64.b64encode(hashlib.sha256(raw).digest()).decode(),
    }
    return raw, jwt.encode(claims, secret, algorithm="HS256")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, **LIVEKIT)
@mock.patch("chats.livekit._room_service", return_value=None)
class GroupCallTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b, self.c, self.d = (_user(n) for n in ("ann", "bob", "cat", "dan"))
        self.group = _group(self.a, self.b, self.c, self.d)

    # --- helpers ---
    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        return self.client

    def _start(self, user=None, call_type="voice"):
        return self._as(user or self.a).post(
            "/api/calls/", {"chat_id": str(self.group.id), "call_type": call_type}, format="json"
        )

    def _post(self, user, call_id, action, data=None):
        return self._as(user).post(f"/api/calls/{call_id}/{action}/", data or {}, format="json")

    def _state(self, call_id, user):
        return CallParticipant.objects.get(call_id=call_id, user=user).state

    def _status(self, call_id):
        return Call.objects.get(id=call_id).status

    # --- starting ---
    def test_start_rings_every_member_and_returns_a_room_token(self, _lk):
        r = self._start()
        self.assertEqual(r.status_code, 201, r.data)
        call_id = r.data["id"]
        self.assertTrue(r.data["is_group"])
        self.assertIsNone(r.data["signaling_url"])
        self.assertEqual(r.data["status"], "ringing")
        self.assertEqual(self._state(call_id, self.a), "joined")
        for u in (self.b, self.c, self.d):
            self.assertEqual(self._state(call_id, u), "ringing")

        lk = r.data["livekit"]
        self.assertEqual(lk["url"], LIVEKIT["LIVEKIT_URL"])
        claims = jwt.decode(lk["token"], LIVEKIT["LIVEKIT_API_SECRET"], algorithms=["HS256"])
        self.assertEqual(claims["iss"], "APIkey")
        self.assertEqual(claims["sub"], str(self.a.id))
        self.assertEqual(claims["video"]["room"], f"call-{call_id}")
        self.assertTrue(claims["video"]["roomJoin"])
        # Voice call: the SFU won't take a camera track.
        self.assertEqual(claims["video"]["canPublishSources"], ["microphone"])

    def test_video_token_allows_camera(self, _lk):
        r = self._start(call_type="video")
        claims = jwt.decode(r.data["livekit"]["token"], LIVEKIT["LIVEKIT_API_SECRET"],
                            algorithms=["HS256"])
        self.assertIn("camera", claims["video"]["canPublishSources"])

    def test_second_start_in_same_group_joins_the_existing_call(self, _lk):
        call_id = self._start().data["id"]
        r = self._start(self.b)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["id"], call_id)
        self.assertEqual(Call.objects.filter(conversation=self.group).count(), 1)
        self.assertEqual(self._status(call_id), "active")
        self.assertIsNotNone(r.data["livekit"])

    @override_settings(LIVEKIT_URL="")
    def test_group_calls_off_without_livekit(self, _lk):
        r = self._start()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.data["code"], "group_calls_unavailable")

    def test_blocked_member_is_not_rung(self, _lk):
        from accounts.models import BlockedUser

        BlockedUser.objects.create(blocker=self.d, blocked=self.a)
        call_id = self._start().data["id"]
        self.assertFalse(CallParticipant.objects.filter(call_id=call_id, user=self.d).exists())

    # --- joining / leaving ---
    def test_leaving_is_not_ending(self, _lk):
        call_id = self._start().data["id"]
        self.assertEqual(self._post(self.b, call_id, "accept").status_code, 200)
        self.assertEqual(self._post(self.c, call_id, "join").status_code, 200)

        self._post(self.a, call_id, "end")  # the starter leaves
        self.assertEqual(self._status(call_id), "active")
        self.assertEqual(self._state(call_id, self.a), "left")

        # d is still ringing; b and c talk on. Then b leaves: c alone, but
        # d is still being rung, so the call waits.
        self._post(self.b, call_id, "end")
        self.assertEqual(self._status(call_id), "active")

        self._post(self.d, call_id, "reject")
        self.assertEqual(self._status(call_id), "ended")
        self.assertEqual(self._state(call_id, self.c), "left")

    def test_rejoin_after_leaving(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "join")
        self._post(self.b, call_id, "end")
        r = self._post(self.b, call_id, "join")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self._state(call_id, self.b), "joined")

    def test_everyone_declines(self, _lk):
        call_id = self._start().data["id"]
        for u in (self.b, self.c, self.d):
            self._post(u, call_id, "reject")
        self.assertEqual(self._status(call_id), "rejected")

    def test_starter_gives_up_before_anyone_answers(self, _lk):
        call_id = self._start().data["id"]
        with self.captureOnCommitCallbacks(execute=True):
            self._post(self.a, call_id, "cancel")
        self.assertEqual(self._status(call_id), "cancelled")
        for u in (self.b, self.c, self.d):
            self.assertEqual(self._state(call_id, u), "missed")

    @override_settings(GROUP_CALL_MAX_VOICE=2)
    def test_full_call_refuses_more(self, _lk):
        call_id = self._start().data["id"]
        self.assertEqual(self._post(self.b, call_id, "join").status_code, 200)
        r = self._post(self.c, call_id, "join")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data["code"], "call_full")

    def test_outsider_cannot_join_or_see(self, _lk):
        call_id = self._start().data["id"]
        stranger = _user("eve")
        self.assertEqual(self._post(stranger, call_id, "join").status_code, 403)
        self.assertEqual(self._as(stranger).get(f"/api/calls/{call_id}/").status_code, 403)

    def test_member_who_was_not_rung_can_join_from_banner(self, _lk):
        call_id = self._start().data["id"]
        late = _user("fay")
        ConversationParticipant.objects.create(conversation=self.group, user=late)
        banner = self._as(late).get(f"/api/chats/{self.group.id}/active-call/")
        self.assertEqual(banner.data["call"]["id"], call_id)
        self.assertEqual(self._post(late, call_id, "join").status_code, 200)

    def test_token_only_for_people_in_the_call(self, _lk):
        call_id = self._start().data["id"]
        self.assertEqual(self._post(self.b, call_id, "token").status_code, 403)
        self._post(self.b, call_id, "join")
        r = self._post(self.b, call_id, "token")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["identity"], str(self.b.id))

    def test_invite_rings_someone_again(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "reject")
        r = self._post(self.b, call_id, "invite", {"user_ids": [self.c.id]})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["invited_user_ids"], [self.c.id])
        self.assertEqual(self._state(call_id, self.c), "ringing")
        # Only someone in the call may invite.
        self.assertEqual(self._post(self.d, call_id, "invite", {"user_ids": [self.c.id]}).status_code, 403)

    def test_someone_added_late_gets_a_full_ring(self, _lk):
        """The push's expiry runs from when *they* were rung, not from when
        the call started: else a push for someone added minutes into the
        call has expired before it is sent, and their phone drops it."""
        from chats.utils import _ring_seconds_left

        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "reject")
        Call.objects.filter(id=call_id).update(started_at=timezone.now() - timedelta(minutes=5))

        sent = []
        with mock.patch("chats.utils.send_push_to_user", side_effect=lambda *a, **k: sent.append(k) or 1), \
                mock.patch("chats.utils._send_call_voip", return_value=0), \
                self.captureOnCommitCallbacks(execute=True):
            r = self._post(self.b, call_id, "invite", {"user_ids": [self.c.id]})
        self.assertEqual(r.status_code, 200, r.data)

        call = Call.objects.get(id=call_id)
        expires, ttl = _ring_seconds_left(call, self.c)
        self.assertGreater(expires, timezone.now() + timedelta(seconds=50))
        self.assertGreater(ttl, 50)
        rings = [k for k in sent if k.get("data", {}).get("type") == "incoming_call"]
        self.assertEqual(len(rings), 1)
        self.assertGreater(int(rings[0]["data"]["expires_at"]), int(timezone.now().timestamp() * 1000))
        self.assertGreater(rings[0]["ttl_seconds"], 50)
        # A 1:1 call (or no recipient) still rings from when it was placed.
        stale, _ = _ring_seconds_left(call)
        self.assertLess(stale, timezone.now())

    def test_removed_member_leaves_the_call(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "join")
        from chats.group_calls import remove_member_from_live_call

        ConversationParticipant.objects.filter(conversation=self.group, user=self.c).update(
            deleted_at=timezone.now()
        )
        remove_member_from_live_call(self.group.id, self.c.id)
        self.assertEqual(self._state(call_id, self.c), "removed")
        self.assertEqual(self._post(self.c, call_id, "join").status_code, 403)

    # --- chat log / history ---
    def test_chat_log_counts_unread_only_for_who_missed_it(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "reject")
        self._post(self.b, call_id, "end")
        with self.captureOnCommitCallbacks(execute=True):
            # a alone, d still ringing: a hangs up -> over, d missed.
            self._post(self.a, call_id, "end")
        self.assertEqual(self._status(call_id), "ended")
        self.assertEqual(self._state(call_id, self.d), "missed")

        msg = Message.objects.get(call_id=call_id)
        self.assertIn("Group voice call", msg.content)
        unread = dict(
            ConversationParticipant.objects.filter(conversation=self.group)
            .values_list("user_id", "unread_count")
        )
        self.assertEqual(unread[self.d.id], 1)
        self.assertEqual(unread[self.b.id], 0)
        self.assertEqual(unread[self.c.id], 0)

    def test_history_lists_group_calls_for_invitees(self, _lk):
        call_id = self._start().data["id"]
        r = self._as(self.c).get("/api/calls/history/")
        rows = r.data["results"] if isinstance(r.data, dict) else r.data
        ids = [c["id"] for c in rows]
        self.assertIn(call_id, ids)

    # --- liveness ---
    def test_reaper_misses_unanswered_and_drops_silent_people(self, _lk):
        from chats.call_lifecycle import expire_stale_calls

        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        old = timezone.now() - timedelta(minutes=5)
        CallParticipant.objects.filter(call_id=call_id, state="ringing").update(ringing_since=old)
        expire_stale_calls()
        self.assertEqual(self._state(call_id, self.c), "missed")
        self.assertEqual(self._status(call_id), "active")

        CallParticipant.objects.filter(call_id=call_id, user=self.b).update(last_seen_at=old)
        expire_stale_calls()
        self.assertEqual(self._state(call_id, self.b), "left")
        self.assertEqual(self._status(call_id), "ended")

    def test_heartbeat_keeps_a_participant_in(self, _lk):
        from chats.call_lifecycle import expire_stale_calls

        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        old = timezone.now() - timedelta(minutes=5)
        CallParticipant.objects.filter(call_id=call_id).update(last_seen_at=old)
        self._post(self.a, call_id, "heartbeat")
        self._post(self.b, call_id, "heartbeat")
        expire_stale_calls()
        self.assertEqual(self._state(call_id, self.b), "joined")

    def test_one_to_one_dial_while_in_a_live_group_call_is_409(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        direct = Conversation.objects.create(type="direct")
        for u in (self.a, self.d):
            ConversationParticipant.objects.create(conversation=direct, user=u)
        r = self._as(self.a).post(
            "/api/calls/", {"chat_id": str(direct.id), "call_type": "voice"}, format="json"
        )
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(r.data["code"], "already_in_call")

    # --- LiveKit webhooks ---
    def _webhook(self, body, secret=LIVEKIT["LIVEKIT_API_SECRET"]):
        raw, token = _signed(body, secret=secret)
        self.client.credentials()
        return self.client.post(
            "/api/calls/livekit/webhook/", raw, content_type="application/webhook+json",
            HTTP_AUTHORIZATION=token,
        )

    def _event(self, kind, call_id, user, sid="PA_1", event_id=None):
        return {
            "event": kind,
            "id": event_id or f"EV_{uuid.uuid4().hex}",
            "createdAt": str(int(time.time()) + 1),
            "room": {"name": f"call-{call_id}"},
            "participant": {"identity": str(user.id), "sid": sid},
        }

    def test_webhook_rejects_bad_signature(self, _lk):
        call_id = self._start().data["id"]
        r = self._webhook(self._event("participant_left", call_id, self.a), secret="wrong" * 8)
        self.assertEqual(r.status_code, 401)

    def test_webhook_left_drops_the_participant(self, lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "join")
        self._webhook(self._event("participant_joined", call_id, self.b, sid="PA_b1"))
        lk.return_value = None  # GetParticipant: LiveKit unreachable -> trust the event
        r = self._webhook(self._event("participant_left", call_id, self.b, sid="PA_b1"))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self._state(call_id, self.b), "left")

    def test_webhook_left_for_an_old_session_is_ignored(self, lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        self._webhook(self._event("participant_joined", call_id, self.b, sid="PA_new"))
        r = self._webhook(self._event("participant_left", call_id, self.b, sid="PA_old"))
        self.assertEqual(r.data["result"], "stale")
        self.assertEqual(self._state(call_id, self.b), "joined")

    def test_webhook_left_ignored_while_livekit_still_has_them(self, lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        lk.return_value = {"sid": "PA_other_device"}
        r = self._webhook(self._event("participant_left", call_id, self.b, sid="PA_b1"))
        self.assertEqual(r.data["result"], "stale")
        self.assertEqual(self._state(call_id, self.b), "joined")

    def test_webhook_join_by_someone_not_in_the_call_is_kicked(self, lk):
        call_id = self._start().data["id"]
        lk.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            r = self._webhook(self._event("participant_joined", call_id, self.c))
        self.assertEqual(r.data["result"], "kicked")
        methods = [c.args[0] for c in lk.call_args_list]
        self.assertIn("RemoveParticipant", methods)

    def test_webhook_is_idempotent(self, _lk):
        call_id = self._start().data["id"]
        self._post(self.b, call_id, "join")
        ev = self._event("participant_joined", call_id, self.b, event_id="EV_same")
        self.assertEqual(self._webhook(ev).data["result"], "ok")
        self.assertEqual(self._webhook(ev).data["result"], "duplicate")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, **LIVEKIT)
@mock.patch("chats.livekit._room_service", return_value=None)
class UpgradeDirectCallTests(APITestCase):
    """Adding people to a 1:1 call turns it into a group call in place."""

    def setUp(self):
        from django.core.cache import cache
        from chats.tests import _chat

        cache.clear()
        self.a, self.b, self.c, self.d = (_user(n) for n in ("ann", "bob", "cat", "dan"))
        self.dm = _chat(self.a, self.b)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        return self.client

    def _post(self, user, call_id, action, data=None):
        return self._as(user).post(f"/api/calls/{call_id}/{action}/", data or {}, format="json")

    def _live_call(self, status="active"):
        now = timezone.now()
        return Call.objects.create(
            conversation=self.dm, caller=self.a, callee=self.b, call_type="voice",
            status=status, answered_at=now if status == "active" else None,
            last_heartbeat_at=now,
        )

    def _state(self, call, user):
        return CallParticipant.objects.get(call=call, user=user).state

    def test_upgrade_keeps_the_call_and_rings_the_new_people(self, _lk):
        call = self._live_call()
        r = self._post(self.b, call.id, "upgrade", {"user_ids": [self.c.id, self.d.id]})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["id"], str(call.id))
        self.assertTrue(r.data["is_group"])
        self.assertTrue(r.data["upgraded"])
        self.assertEqual(sorted(r.data["invited_user_ids"]), sorted([self.c.id, self.d.id]))
        self.assertIsNotNone(r.data["livekit"])
        self.assertEqual(r.data["livekit"]["room"], f"call-{call.id}")
        for u in (self.a, self.b):
            self.assertEqual(self._state(call, u), "joined")
        for u in (self.c, self.d):
            self.assertEqual(self._state(call, u), "ringing")
        call.refresh_from_db()
        self.assertEqual(call.status, "active")
        # The other original side can get its room token straight away.
        self.assertEqual(self._as(self.a).post(f"/api/calls/{call.id}/token/").status_code, 200)

    def test_someone_added_can_join_though_not_in_the_chat(self, _lk):
        call = self._live_call()
        self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        r = self._post(self.c, call.id, "join")
        self.assertIn(r.status_code, (200, 201), r.data)
        self.assertEqual(self._state(call, self.c), "joined")
        # But a stranger can't.
        self.assertEqual(self._post(self.d, call.id, "join").status_code, 403)

    def test_name_lists_the_others_not_you(self, _lk):
        call = self._live_call()
        self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        r = self._as(self.c).get(f"/api/calls/{call.id}/")
        self.assertEqual(r.data["group_name"], "ann & bob")

    def test_only_a_connected_call_can_be_upgraded(self, _lk):
        call = self._live_call(status="ringing")
        r = self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.data["code"], "not_connected")
        call.refresh_from_db()
        self.assertFalse(call.is_group)

    def test_blocked_people_are_not_rung(self, _lk):
        from accounts.models import BlockedUser

        BlockedUser.objects.create(blocker=self.c, blocked=self.a)
        call = self._live_call()
        r = self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "no_one_to_call")

    def test_outsider_cannot_upgrade(self, _lk):
        call = self._live_call()
        r = self._post(self.c, call.id, "upgrade", {"user_ids": [self.d.id]})
        self.assertEqual(r.status_code, 403)

    def test_second_upgrade_just_invites(self, _lk):
        call = self._live_call()
        self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        r = self._post(self.b, call.id, "upgrade", {"user_ids": [self.d.id]})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["invited_user_ids"], [self.d.id])
        self.assertEqual(CallParticipant.objects.filter(call=call, user=self.a).count(), 1)

    def test_call_goes_on_when_one_original_side_leaves(self, _lk):
        call = self._live_call()
        self._post(self.a, call.id, "upgrade", {"user_ids": [self.c.id]})
        self._post(self.c, call.id, "join")
        self._post(self.a, call.id, "end")
        call.refresh_from_db()
        self.assertEqual(call.status, "active")
        self.assertEqual(self._state(call, self.a), "left")
