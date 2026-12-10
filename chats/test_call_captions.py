import json
from unittest import mock

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.files.storage import default_storage
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from chats import call_captions
from chats.call_captions import CaptionError
from chats.models import Call, CallTranscript, Message, TranscriptLine
from chats.test_group_calls import LIVEKIT, _group
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user

MEMORY_STORAGE = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(
    SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, STORAGES=MEMORY_STORAGE,
    USE_S3_MEDIA=False, **LIVEKIT,
)
@mock.patch("chats.livekit._room_service", return_value=None)
class CallCaptionTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b, self.c = (_user(n) for n in ("ann", "bob", "cat"))
        self.captions = []
        self.events = []
        p1 = mock.patch(
            "chats.utils.send_caption_to_user",
            side_effect=lambda uid, cap: self.captions.append((uid, cap)),
        )
        p2 = mock.patch(
            "chats.utils.broadcast_to_user",
            side_effect=lambda uid, event, data: self.events.append((uid, event, data)),
        )
        for p in (p1, p2):
            p.start()
            self.addCleanup(p.stop)

    # --- helpers ---
    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        return self.client

    def _post(self, user, call_id, action, data=None):
        return self._as(user).post(f"/api/calls/{call_id}/{action}/", data or {}, format="json")

    def _direct_call(self, call_type="voice", status="active"):
        chat = _chat(self.a, self.b)
        return str(Call.objects.create(
            conversation=chat, caller=self.a, callee=self.b, call_type=call_type,
            status=status, answered_at=timezone.now() if status == "active" else None,
        ).id)

    def _group_call(self, call_type="video"):
        group = _group(self.a, self.b, self.c)
        r = self._as(self.a).post(
            "/api/calls/", {"chat_id": str(group.id), "call_type": call_type}, format="json"
        )
        call_id = r.data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "join")
        return call_id

    # --- captions on / off ---
    def test_captions_on_is_announced_and_listed(self, _lk):
        call_id = self._direct_call()
        r = self._post(self.b, call_id, "captions", {"enabled": True})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["caption_viewers"], [self.b.id])
        self.assertTrue(r.data["can_caption"])
        told = {(uid, event) for uid, event, _ in self.events}
        self.assertEqual(told, {(self.a.id, "call_captions_changed"), (self.b.id, "call_captions_changed")})

        self.events.clear()
        r = self._post(self.b, call_id, "captions", {"enabled": False})
        self.assertEqual(r.data["caption_viewers"], [])
        self.assertEqual(len(self.events), 2)

    def test_captions_need_a_bool_and_someone_in_the_call(self, _lk):
        call_id = self._direct_call()
        r = self._post(self.b, call_id, "captions", {"enabled": "yes"})
        self.assertEqual(r.status_code, 400)
        r = self._post(self.c, call_id, "captions", {"enabled": True})
        self.assertEqual(r.status_code, 403)

    # --- relaying ---
    def test_caption_goes_only_to_people_with_captions_on(self, _lk):
        call_id = self._direct_call(call_type="video")
        # Nobody wants captions: nothing is sent.
        self.assertEqual(call_captions.relay(call_id, self.a, "hello there"), 0)
        self.assertEqual(self.captions, [])

        self._post(self.b, call_id, "captions", {"enabled": True})
        sent = call_captions.relay(call_id, self.a, "  hello   there ", segment="s1")
        self.assertEqual(sent, 1)
        uid, cap = self.captions[0]
        self.assertEqual(uid, self.b.id)
        self.assertEqual(cap["text"], "hello there")
        self.assertEqual(cap["speaker_id"], self.a.id)
        self.assertEqual(cap["segment"], "s1")
        self.assertFalse(cap["final"])

        # Bob's own words don't come back to him.
        self.captions.clear()
        self.assertEqual(call_captions.relay(call_id, self.b, "hi"), 0)

    def test_caption_from_outside_or_after_the_call_is_refused(self, _lk):
        call_id = self._direct_call()
        with self.assertRaises(CaptionError) as ctx:
            call_captions.relay(call_id, self.c, "sneaky")
        self.assertEqual(ctx.exception.code, "not_in_call")
        Call.objects.filter(id=call_id).update(status="ended")
        with self.assertRaises(CaptionError) as ctx:
            call_captions.relay(call_id, self.a, "late")
        self.assertEqual(ctx.exception.code, "call_ended")
        with self.assertRaises(CaptionError):
            call_captions.relay("not-a-uuid", self.a, "x")

    def test_long_captions_are_cut(self, _lk):
        call_id = self._direct_call()
        self._post(self.b, call_id, "captions", {"enabled": True})
        call_captions.relay(call_id, self.a, "word " * 400)
        self.assertLessEqual(len(self.captions[0][1]["text"]), call_captions.MAX_TEXT)

    def test_group_caption_reaches_every_viewer_but_the_speaker(self, _lk):
        call_id = self._group_call()
        for u in (self.a, self.b, self.c):
            self._post(u, call_id, "captions", {"enabled": True})
        call_captions.relay(call_id, self.b, "from bob", final=True)
        self.assertEqual(sorted(uid for uid, _ in self.captions), sorted([self.a.id, self.c.id]))

    # --- transcript ---
    def test_transcript_keeps_final_lines_and_posts_a_file(self, _lk):
        call_id = self._direct_call()
        r = self._post(self.a, call_id, "transcript/start")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["transcript"]["started_by_id"], self.a.id)
        self.assertIn((self.b.id, "call_transcript_started"), {(u, e) for u, e, _ in self.events})
        # A second start returns the same one.
        r2 = self._post(self.b, call_id, "transcript/start")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data["transcript"]["id"], r.data["transcript"]["id"])

        call_captions.relay(call_id, self.a, "hello bo", final=False)
        call_captions.relay(call_id, self.a, "hello bob", final=True)
        call_captions.relay(call_id, self.b, "hi ann", final=True)
        self.assertEqual(TranscriptLine.objects.count(), 2)

        r = self._post(self.b, call_id, "transcript/stop")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.data["transcript"])
        t = CallTranscript.objects.get()
        self.assertEqual(t.state, "ready")
        self.assertEqual(t.stopped_by, self.b)
        msg = t.message
        self.assertEqual(msg.message_type, "document")
        self.assertEqual(msg.sender, self.a)
        self.assertEqual(msg.attachment_mime_type, "text/plain")
        with default_storage.open(msg.attachment.name) as f:
            text = f.read().decode()
        self.assertIn("ann: hello bob", text)
        self.assertIn("bob: hi ann", text)
        self.assertNotIn("hello bo\n", text)
        # The working copy is gone once the file exists.
        self.assertEqual(TranscriptLine.objects.count(), 0)

    def test_nothing_is_kept_without_a_transcript(self, _lk):
        call_id = self._direct_call()
        self._post(self.b, call_id, "captions", {"enabled": True})
        call_captions.relay(call_id, self.a, "not kept", final=True)
        self.assertEqual(TranscriptLine.objects.count(), 0)

    def test_empty_transcript_posts_nothing(self, _lk):
        call_id = self._direct_call()
        self._post(self.a, call_id, "transcript/start")
        self._post(self.a, call_id, "transcript/stop")
        self.assertEqual(CallTranscript.objects.get().state, "empty")
        self.assertFalse(Message.objects.filter(message_type="document").exists())

    def test_transcript_needs_a_connected_call(self, _lk):
        call_id = self._direct_call(status="ringing")
        r = self._post(self.a, call_id, "transcript/start")
        self.assertEqual(r.status_code, 409)

    def test_ending_the_call_posts_the_transcript_and_clears_captions(self, _lk):
        call_id = self._direct_call()
        self._post(self.b, call_id, "captions", {"enabled": True})
        self._post(self.a, call_id, "transcript/start")
        call_captions.relay(call_id, self.a, "bye now", final=True)
        with self.captureOnCommitCallbacks(execute=True):
            Call.objects.get(id=call_id).finalize("ended", self.a)
        self.assertEqual(CallTranscript.objects.get().state, "ready")
        self.assertTrue(Message.objects.filter(message_type="document").exists())
        Call.objects.filter(id=call_id).update(status="active")
        self.assertEqual(call_captions.viewers(Call.objects.get(id=call_id)), [])

    def test_group_transcript(self, _lk):
        call_id = self._group_call()
        self._post(self.c, call_id, "transcript/start")
        call_captions.relay(call_id, self.a, "group hello", final=True)
        call_captions.relay(call_id, self.b, "group hi", final=True)
        self._post(self.a, call_id, "transcript/stop")
        t = CallTranscript.objects.get()
        self.assertEqual(t.message.sender, self.c)
        with default_storage.open(t.message.attachment.name) as f:
            text = f.read().decode()
        self.assertIn("Group video call", text)
        self.assertIn("ann: group hello", text)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class CaptionSocketTests(TransactionTestCase):
    """`call_caption` from one phone's `ws/calls/` socket reaches the other's."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b = _user("ann"), _user("bob")
        chat = _chat(self.a, self.b)
        self.call = Call.objects.create(
            conversation=chat, caller=self.a, callee=self.b, call_type="voice",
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

    async def test_caption_frame_is_relayed(self):
        await sync_to_async(call_captions.set_captions)(self.call, self.b, True)
        ann = await self._connect(self.a)
        bob = await self._connect(self.b)
        await ann.send_to(text_data=json.dumps({
            "action": "call_caption", "call_id": str(self.call.id),
            "text": "can you hear me", "final": True, "segment": "x1",
        }))
        frame = await self._next(bob, "call_caption")
        self.assertEqual(frame["caption"]["text"], "can you hear me")
        self.assertEqual(frame["caption"]["speaker_id"], self.a.id)
        self.assertTrue(frame["caption"]["final"])

        # Someone outside the call is told no.
        cat = await sync_to_async(_user)("cat")
        cat_sock = await self._connect(cat)
        await cat_sock.send_to(text_data=json.dumps({
            "action": "call_caption", "call_id": str(self.call.id), "text": "hi",
        }))
        err = await self._next(cat_sock, "call_caption_error")
        self.assertEqual(err["code"], "not_in_call")
        for c in (ann, bob, cat_sock):
            await c.disconnect()
