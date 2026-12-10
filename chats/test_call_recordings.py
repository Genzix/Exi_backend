import time
import uuid
from unittest import mock

import jwt
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from chats import call_recordings
from chats.models import Call, CallParticipant, CallRecording, Conversation, ConversationParticipant, Message
from chats.test_group_calls import LIVEKIT, _group, _signed
from chats.tests import IN_MEMORY_LAYER, _chat, _token, _user

S3 = dict(
    USE_S3_MEDIA=True,
    DO_SPACES_KEY="spaces-key",
    DO_SPACES_SECRET="spaces-secret",
    DO_SPACES_BUCKET="exi-media",
    DO_SPACES_REGION="sgp1",
    DO_SPACES_ENDPOINT="https://sgp1.digitaloceanspaces.com",
    DO_SPACES_LOCATION="media",
    CALL_RECORDING_ENABLED=True,
)


class FakeLiveKit:
    """Stands in for LiveKit's Twirp API: records every call, hands out
    egress ids, and answers ListEgress from [egresses]."""

    def __init__(self):
        self.calls = []
        self.egresses = {}
        self.refuse_start = False

    def __call__(self, service, method, body, token):
        self.calls.append((service, method, body))
        if method == "StartRoomCompositeEgress":
            if self.refuse_start:
                return None
            egress_id = f"EG_{uuid.uuid4().hex[:8]}"
            self.egresses[egress_id] = {"egressId": egress_id, "status": "EGRESS_ACTIVE"}
            return {"egressId": egress_id, "roomName": body["room_name"], "status": "EGRESS_STARTING"}
        if method == "ListEgress":
            info = self.egresses.get(body["egress_id"])
            return {"items": [info] if info else []}
        return {}

    def methods(self, name):
        return [body for _, method, body in self.calls if method == name]


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, **LIVEKIT, **S3)
class CallRecordingTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.lk = FakeLiveKit()
        patcher = mock.patch("chats.livekit._twirp", side_effect=self.lk)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.a, self.b, self.c = (_user(n) for n in ("ann", "bob", "cat"))

    # --- helpers ---
    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        return self.client

    def _post(self, user, call_id, action, data=None):
        return self._as(user).post(f"/api/calls/{call_id}/{action}/", data or {}, format="json")

    def _group_call(self, call_type="voice"):
        group = _group(self.a, self.b, self.c)
        r = self._as(self.a).post(
            "/api/calls/", {"chat_id": str(group.id), "call_type": call_type}, format="json"
        )
        call_id = r.data["id"]
        self._post(self.b, call_id, "join")
        return call_id

    def _direct_call(self, call_type="voice", status="active"):
        chat = _chat(self.a, self.b)
        return str(Call.objects.create(
            conversation=chat, caller=self.a, callee=self.b, call_type=call_type,
            status=status, answered_at=timezone.now() if status == "active" else None,
        ).id)

    def _webhook(self, body):
        raw, token = _signed(body)
        self.client.credentials()
        return self.client.post(
            "/api/calls/livekit/webhook/", raw, content_type="application/webhook+json",
            HTTP_AUTHORIZATION=token,
        )

    def _ended(self, rec, status="EGRESS_COMPLETE", size=48213, seconds=95):
        return {
            "event": "egress_ended",
            "id": f"EV_{uuid.uuid4().hex}",
            "createdAt": str(int(time.time())),
            "egressInfo": {
                "egressId": rec.egress_id,
                "roomName": rec.room_name,
                "status": status,
                "fileResults": [{
                    "filename": f"media/{rec.file_name}",
                    "size": str(size),
                    "duration": str(seconds * 1_000_000_000),
                }],
            },
        }

    # --- starting ---
    def test_group_recording_records_the_call_room_into_the_bucket(self):
        call_id = self._group_call()
        r = self._post(self.b, call_id, "recording/start")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(r.data["recording_room"])  # group: already in the room
        self.assertEqual(r.data["recording"]["state"], "recording")
        self.assertEqual(r.data["recording"]["started_by_id"], self.b.id)
        self.assertTrue(r.data["can_record"])

        [body] = self.lk.methods("StartRoomCompositeEgress")
        self.assertEqual(body["room_name"], f"call-{call_id}")
        self.assertTrue(body["audio_only"])
        out = body["file_outputs"][0]
        self.assertEqual(out["file_type"], "MP4")
        self.assertTrue(out["filepath"].startswith(f"media/call_recordings/"))
        self.assertTrue(out["filepath"].endswith(".m4a"))
        self.assertEqual(out["s3"]["bucket"], "exi-media")
        self.assertEqual(out["s3"]["endpoint"], "https://sgp1.digitaloceanspaces.com")

        # Everyone sees it on the call itself.
        r = self._as(self.c).get(f"/api/calls/{call_id}/")
        self.assertEqual(r.data["recording"]["started_by_id"], self.b.id)

    def test_video_call_records_video(self):
        call_id = self._group_call("video")
        self._post(self.a, call_id, "recording/start")
        [body] = self.lk.methods("StartRoomCompositeEgress")
        self.assertFalse(body["audio_only"])
        self.assertTrue(body["file_outputs"][0]["filepath"].endswith(".mp4"))

    def test_second_start_returns_the_running_recording(self):
        call_id = self._group_call()
        first = self._post(self.a, call_id, "recording/start").data["recording"]["id"]
        r = self._post(self.b, call_id, "recording/start")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["recording"]["id"], first)
        self.assertEqual(len(self.lk.methods("StartRoomCompositeEgress")), 1)

    def test_cannot_record_before_the_call_connects(self):
        call_id = self._direct_call(status="ringing")
        r = self._post(self.a, call_id, "recording/start")
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(r.data["code"], "call_not_active")

    def test_someone_not_in_the_call_cannot_record(self):
        call_id = self._group_call()  # cat was rung, never joined
        r = self._post(self.c, call_id, "recording/start")
        self.assertEqual(r.status_code, 403, r.data)

    @override_settings(USE_S3_MEDIA=False)
    def test_without_cloud_storage_recording_is_unavailable(self):
        call_id = self._direct_call()
        r = self._post(self.a, call_id, "recording/start")
        self.assertEqual(r.status_code, 503, r.data)
        self.assertEqual(r.data["code"], "recording_unavailable")
        self.assertFalse(self._as(self.a).get(f"/api/calls/{call_id}/").data["can_record"])

    def test_egress_refusal_fails_cleanly_and_can_be_retried(self):
        call_id = self._group_call()
        self.lk.refuse_start = True
        r = self._post(self.a, call_id, "recording/start")
        self.assertEqual(r.status_code, 502, r.data)
        self.assertEqual(CallRecording.objects.get().state, "failed")
        self.lk.refuse_start = False
        self.assertEqual(self._post(self.a, call_id, "recording/start").status_code, 201)

    # --- 1:1 calls ---
    def test_direct_call_records_a_publish_only_side_room(self):
        call_id = self._direct_call()
        r = self._post(self.a, call_id, "recording/start")
        self.assertEqual(r.status_code, 201, r.data)
        room = r.data["recording_room"]
        self.assertEqual(room["room"], f"rec-{call_id}")
        claims = jwt.decode(room["token"], LIVEKIT["LIVEKIT_API_SECRET"], algorithms=["HS256"])
        self.assertEqual(claims["video"]["room"], f"rec-{call_id}")
        self.assertFalse(claims["video"]["canSubscribe"])
        self.assertEqual(claims["video"]["canPublishSources"], ["microphone"])
        self.assertEqual(self.lk.methods("CreateRoom")[0]["name"], f"rec-{call_id}")

        # The other side asks for its own way in.
        r = self._post(self.b, call_id, "recording/token")
        self.assertEqual(r.status_code, 200, r.data)
        claims = jwt.decode(r.data["token"], LIVEKIT["LIVEKIT_API_SECRET"], algorithms=["HS256"])
        self.assertEqual(claims["sub"], str(self.b.id))

    def test_recording_token_needs_a_running_recording(self):
        call_id = self._direct_call()
        r = self._post(self.b, call_id, "recording/token")
        self.assertEqual(r.status_code, 409, r.data)

    # --- stopping ---
    def test_stop_stops_the_egress_and_closes_a_direct_calls_room(self):
        call_id = self._direct_call()
        self._post(self.a, call_id, "recording/start")
        r = self._post(self.b, call_id, "recording/stop")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data["recording"])
        rec = CallRecording.objects.get()
        self.assertEqual(rec.state, "stopping")
        self.assertEqual(rec.stopped_by, self.b)
        self.assertEqual(self.lk.methods("StopEgress"), [{"egress_id": rec.egress_id}])
        self.assertEqual(self.lk.methods("DeleteRoom")[-1]["room"], f"rec-{call_id}")

    def test_ending_the_call_stops_its_recording(self):
        call_id = self._direct_call()
        self._post(self.a, call_id, "recording/start")
        with self.captureOnCommitCallbacks(execute=True):
            self._post(self.b, call_id, "end")
        self.assertEqual(CallRecording.objects.get().state, "stopping")
        self.assertEqual(len(self.lk.methods("StopEgress")), 1)

    # --- the file ---
    def test_finished_recording_is_posted_into_the_chat(self):
        call_id = self._group_call()
        self._post(self.a, call_id, "recording/start")
        self._post(self.a, call_id, "recording/stop")
        rec = CallRecording.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            r = self._webhook(self._ended(rec))
        self.assertEqual(r.status_code, 200, r.data)
        rec.refresh_from_db()
        self.assertEqual(rec.state, "ready")
        self.assertEqual(rec.duration_seconds, 95)
        msg = rec.message
        self.assertEqual(msg.message_type, "audio")
        self.assertEqual(msg.sender, self.a)
        self.assertEqual(msg.attachment.name, rec.file_name)
        self.assertEqual(msg.attachment_mime_type, "audio/mp4")
        self.assertEqual(msg.attachment_size, 48213)
        self.assertEqual(msg.attachment_duration_seconds, 95)
        self.assertIsNotNone(msg.attachment_expires_at)  # retention applies
        self.assertEqual(
            ConversationParticipant.objects.get(conversation=msg.conversation, user=self.b).unread_count, 1,
        )

        # LiveKit retries: still one message.
        self._webhook(self._ended(rec))
        self.assertEqual(Message.objects.filter(message_type="audio").count(), 1)

    def test_failed_egress_posts_nothing(self):
        call_id = self._group_call()
        self._post(self.a, call_id, "recording/start")
        rec = CallRecording.objects.get()
        self._webhook(self._ended(rec, status="EGRESS_FAILED", size=0))
        rec.refresh_from_db()
        self.assertEqual(rec.state, "failed")
        self.assertIsNone(rec.message)
        # The call shows no recording any more, and a new one can start.
        self.assertIsNone(self._as(self.a).get(f"/api/calls/{call_id}/").data["recording"])
        self.assertEqual(self._post(self.a, call_id, "recording/start").status_code, 201)

    def test_sweep_settles_a_recording_whose_webhook_never_came(self):
        call_id = self._direct_call("video")
        self._post(self.a, call_id, "recording/start")
        self._post(self.a, call_id, "recording/stop")
        rec = CallRecording.objects.get()
        CallRecording.objects.filter(id=rec.id).update(
            stopped_at=timezone.now() - call_recordings.WEBHOOK_GRACE * 2,
        )
        self.lk.egresses[rec.egress_id] = self._ended(rec, seconds=30)["egressInfo"]
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(call_recordings.sync_recordings(), 1)
        rec.refresh_from_db()
        self.assertEqual(rec.state, "ready")
        self.assertEqual(rec.message.message_type, "video")
        self.assertEqual(rec.message.attachment_mime_type, "video/mp4")


@override_settings(SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER, **LIVEKIT)
@mock.patch("chats.livekit._room_service", return_value=None)
class RaiseHandTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.a, self.b, self.c = (_user(n) for n in ("ann", "bob", "cat"))
        self.group = _group(self.a, self.b, self.c)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {_token(user)}")
        return self.client

    def _post(self, user, call_id, action, data=None):
        return self._as(user).post(f"/api/calls/{call_id}/{action}/", data or {}, format="json")

    def _call(self):
        r = self._as(self.a).post(
            "/api/calls/", {"chat_id": str(self.group.id), "call_type": "voice"}, format="json"
        )
        call_id = r.data["id"]
        self._post(self.b, call_id, "join")
        self._post(self.c, call_id, "join")
        return call_id

    def _hand(self, call_id, user):
        return CallParticipant.objects.get(call_id=call_id, user=user).hand_raised_at

    def test_raise_and_lower(self, _lk):
        call_id = self._call()
        r = self._post(self.b, call_id, "hand", {"raised": True})
        self.assertEqual(r.status_code, 200, r.data)
        row = next(p for p in r.data["participants"] if p["user"]["id"] == self.b.id)
        self.assertIsNotNone(row["hand_raised_at"])
        first = self._hand(call_id, self.b)

        # Raising again keeps their place in the queue.
        self._post(self.b, call_id, "hand", {"raised": True})
        self.assertEqual(self._hand(call_id, self.b), first)

        self._post(self.b, call_id, "hand", {"raised": False})
        self.assertIsNone(self._hand(call_id, self.b))

    def test_leaving_lowers_the_hand(self, _lk):
        call_id = self._call()
        self._post(self.c, call_id, "hand", {"raised": True})
        self._post(self.c, call_id, "end")
        self.assertIsNone(self._hand(call_id, self.c))

    def test_needs_a_boolean(self, _lk):
        call_id = self._call()
        self.assertEqual(self._post(self.b, call_id, "hand", {"raised": "yes"}).status_code, 400)

    def test_not_in_direct_calls(self, _lk):
        chat = _chat(self.a, self.b)
        call = Call.objects.create(conversation=chat, caller=self.a, callee=self.b,
                                   call_type="voice", status="active")
        r = self._post(self.a, call.id, "hand", {"raised": True})
        self.assertEqual(r.status_code, 400, r.data)
        self.assertEqual(r.data["code"], "not_group_call")

    def test_only_people_in_the_call(self, _lk):
        r = self._as(self.a).post(
            "/api/calls/", {"chat_id": str(self.group.id), "call_type": "voice"}, format="json"
        )
        # cat is still ringing, not in the call.
        self.assertEqual(self._post(self.c, r.data["id"], "hand", {"raised": True}).status_code, 403)
