import json
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from chats.models import Call, CallParticipant, CallRecording
from chats.test_group_calls import LIVEKIT
from chats.tests import IN_MEMORY_LAYER

from .events import deliver_pending, sign
from .models import ExternalCall, ExternalUser, IntegrationClient, IntegrationEvent

DOCTOR = {"external_id": "doc-1", "name": "Dr Rao"}
PATIENT = {"external_id": "pat-9", "name": "Asha"}


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@override_settings(
    SECURE_SSL_REDIRECT=False, CHANNEL_LAYERS=IN_MEMORY_LAYER,
    CALL_RECORDING_ENABLED=True, **LIVEKIT,
)
@mock.patch("chats.livekit._room_service", return_value=None)
@mock.patch("integrations.events.urllib.request.urlopen", return_value=_Resp())
class IntegrationCallTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.client_row = IntegrationClient(name="health", webhook_url="https://health.test/hooks/exi/")
        self.key = self.client_row.set_new_key()
        self.client_row.save()

    # --- helpers ---
    def _server(self, key=None):
        self.client.credentials(HTTP_AUTHORIZATION=f"Integration {key or self.key}")
        return self.client

    def _as(self, token):
        self.client.credentials(HTTP_AUTHORIZATION=f"Participant {token}")
        return self.client

    def _start(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            r = self._server().post(
                "/api/integrations/calls/",
                {"external_ref": "consult-1", "host": DOCTOR, "guest": PATIENT,
                 "call_type": "video", **extra},
                format="json",
            )
        return r

    def _tokens(self, r):
        t = r.data["participant_tokens"]
        return t["host"]["token"], t["guest"]["token"]

    def _p(self, token, action, data=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self._as(token).post(f"/api/integrations/participant/{action}/", data or {}, format="json")

    def _events(self, type_=None):
        qs = IntegrationEvent.objects.order_by("created_at")
        if type_:
            qs = qs.filter(type=type_)
        return list(qs)

    # --- auth ---
    def test_server_endpoints_need_a_valid_key(self, _post, _lk):
        r = self.client.post("/api/integrations/users/", {"external_id": "x"}, format="json")
        self.assertEqual(r.status_code, 401)
        r = self._server(self.key + "x").post("/api/integrations/users/", {"external_id": "x"}, format="json")
        self.assertEqual(r.status_code, 401)
        self.client_row.is_active = False
        self.client_row.save()
        r = self._server().post("/api/integrations/users/", {"external_id": "x"}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_key_is_stored_only_as_a_hash(self, _post, _lk):
        row = IntegrationClient.objects.get(id=self.client_row.id)
        self.assertNotIn(self.key, (row.key_hash, row.key_lookup))
        self.assertEqual(IntegrationClient.from_key(self.key), row)

    def test_user_upsert_is_idempotent_and_renames(self, _post, _lk):
        s = self._server()
        a = s.post("/api/integrations/users/", {"external_id": "u1", "name": "A"}, format="json").data
        b = s.post("/api/integrations/users/", {"external_id": "u1", "name": "B"}, format="json").data
        self.assertEqual(a["exi_user_id"], b["exi_user_id"])
        eu = ExternalUser.objects.get(external_id="u1")
        self.assertEqual(eu.user.display_name, "B")
        self.assertFalse(eu.user.has_usable_password())
        self.assertIsNone(eu.user.email)

    # --- calls ---
    def test_start_rings_the_guest_and_is_idempotent_per_ref(self, _post, _lk):
        r = self._start()
        self.assertEqual(r.status_code, 201, r.data)
        call = Call.objects.get(id=r.data["call_id"])
        self.assertTrue(call.is_group)
        self.assertEqual(call.status, "ringing")
        states = {p["role"]: p["state"] for p in r.data["participants"]}
        self.assertEqual(states, {"host": "joined", "guest": "ringing"})

        again = self._start()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data["call_id"], r.data["call_id"])

    def test_guest_joins_gets_livekit_and_call_goes_active(self, _post, _lk):
        host, guest = self._tokens(self._start())
        r = self._p(guest, "join")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["url"], LIVEKIT["LIVEKIT_URL"])
        self.assertTrue(r.data["token"])
        self.assertEqual(r.data["status"], "active")
        [ev] = self._events("call.active")
        self.assertEqual(ev.payload["data"]["external_ref"], "consult-1")
        self.assertIsNotNone(IntegrationEvent.objects.get(id=ev.id).delivered_at)

    def test_hanging_up_ends_the_call_and_reports_it(self, _post, _lk):
        host, guest = self._tokens(self._start())
        self._p(guest, "join")
        r = self._p(host, "leave")
        self.assertEqual(r.data["status"], "ended")
        [ev] = self._events("call.ended")
        data = ev.payload["data"]
        self.assertEqual(data["status"], "ended")
        ids = {p["external_id"]: p["state"] for p in data["participants"]}
        self.assertEqual(ids, {"doc-1": "left", "pat-9": "left"})
        # The token dies with the call.
        self.assertEqual(self._p(host, "join").status_code, 409)

    def test_guest_declining_rejects_the_call(self, _post, _lk):
        host, guest = self._tokens(self._start())
        self._p(guest, "decline")
        [ev] = self._events("call.ended")
        self.assertEqual(ev.payload["data"]["status"], "rejected")

    def test_server_can_end_the_call(self, _post, _lk):
        r = self._start()
        with self.captureOnCommitCallbacks(execute=True):
            e = self._server().post(f"/api/integrations/calls/{r.data['call_id']}/end/")
        self.assertEqual(e.status_code, 200)
        self.assertEqual(Call.objects.get(id=r.data["call_id"]).status, "cancelled")

    def test_a_participant_token_is_for_one_call_only(self, _post, _lk):
        host, _ = self._tokens(self._start())
        # Not a server credential.
        r = self._as(host).get("/api/integrations/calls/")
        self.assertIn(r.status_code, (401, 403, 405))
        r = self._as(host + "x").post("/api/integrations/participant/join/")
        self.assertEqual(r.status_code, 401)

    def test_clients_cannot_see_each_others_calls(self, _post, _lk):
        r = self._start()
        other = IntegrationClient(name="other")
        other_key = other.set_new_key()
        other.save()
        g = self._server(other_key).get(f"/api/integrations/calls/{r.data['call_id']}/")
        self.assertEqual(g.status_code, 404)

    def test_heartbeat_keeps_a_participant_in(self, _post, _lk):
        host, guest = self._tokens(self._start())
        self._p(guest, "join")
        r = self._p(guest, "heartbeat")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["me"], "joined")
        self.assertIsNone(r.data["recording"])

    # --- transcript ---
    def _connected(self, **extra):
        r = self._start(**extra)
        host, guest = self._tokens(r)
        self._p(guest, "join")
        return r.data["call_id"], host, guest

    def test_transcript_lines_come_back_by_webhook_with_speaker_ids(self, _post, _lk):
        call_id, host, guest = self._connected()
        with self.captureOnCommitCallbacks(execute=True):
            t = self._server().post(f"/api/integrations/calls/{call_id}/transcript/start/")
        self.assertEqual(t.status_code, 200, t.data)
        self.assertEqual(self._p(host, "captions", {"text": "Any fever?", "final": True}).status_code, 204)
        self._p(guest, "captions", {"text": "Since two days", "final": True})
        self._p(guest, "captions", {"text": "partial words", "final": False})
        with self.captureOnCommitCallbacks(execute=True):
            self._server().post(f"/api/integrations/calls/{call_id}/transcript/stop/")
        [ev] = self._events("transcript.ready")
        lines = ev.payload["data"]["lines"]
        self.assertEqual(
            [(l["speaker_external_id"], l["text"]) for l in lines],
            [("doc-1", "Any fever?"), ("pat-9", "Since two days")],
        )

    def test_auto_transcribe_starts_when_both_are_in(self, _post, _lk):
        call_id, host, guest = self._connected(transcribe=True)
        r = self._p(guest, "heartbeat")
        self.assertIsNotNone(r.data["transcript"])
        self._p(guest, "captions", {"text": "Hello doctor", "final": True})
        self._p(host, "leave")  # call over: transcript closes itself
        [ev] = self._events("transcript.ready")
        self.assertEqual(ev.payload["data"]["lines"][0]["text"], "Hello doctor")

    # --- recording ---
    def test_finished_recording_is_reported(self, _post, _lk):
        call_id, host, guest = self._connected()
        call = Call.objects.get(id=call_id)
        rec = CallRecording.objects.create(
            call=call, room_name=call.room_name, file_name="call_recordings/x.mp4",
            audio_only=False, state="stopping",
        )
        rec.state, rec.file_size, rec.duration_seconds = "ready", 1234, 61
        with self.captureOnCommitCallbacks(execute=True):
            rec.save()
        [ev] = self._events("recording.ready")
        self.assertEqual(ev.payload["data"]["recording"]["duration_seconds"], 61)
        self.assertTrue(ev.payload["data"]["recording"]["url"])
        d = self._server().get(f"/api/integrations/calls/{call_id}/recordings/{rec.id}/")
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.data["state"], "ready")

    def test_recording_needs_a_connected_call(self, _post, _lk):
        r = self._start()
        with mock.patch("chats.call_recordings._s3_target", return_value={"bucket": "b"}):
            s = self._server().post(f"/api/integrations/calls/{r.data['call_id']}/recording/start/")
        self.assertEqual(s.status_code, 409, s.data)
        self.assertEqual(s.data["code"], "call_not_active")


@override_settings(SECURE_SSL_REDIRECT=False)
class WebhookDeliveryTests(APITestCase):
    def setUp(self):
        self.c = IntegrationClient(name="health", webhook_url="https://health.test/hooks/")
        self.c.set_new_key()
        self.c.save()

    def test_signed_request_then_retry_with_backoff(self):
        from . import events

        with mock.patch("integrations.events.urllib.request.urlopen", side_effect=OSError("down")):
            with self.captureOnCommitCallbacks(execute=True):
                ev = events.emit(self.c, "call.ended", {"x": 1})
        ev.refresh_from_db()
        self.assertEqual(ev.attempts, 1)
        self.assertIsNone(ev.delivered_at)
        self.assertEqual(ev.last_error, "down")
        self.assertGreater(ev.next_attempt_at, timezone.now())

        # Not due yet: nothing sent.
        with mock.patch("integrations.events.urllib.request.urlopen") as post:
            deliver_pending()
            post.assert_not_called()

        IntegrationEvent.objects.filter(id=ev.id).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        with mock.patch("integrations.events.urllib.request.urlopen", return_value=_Resp()) as post:
            self.assertEqual(deliver_pending(), (1, 0))
        req = post.call_args[0][0]
        body = req.data
        ts = req.get_header("X-exi-timestamp")
        self.assertEqual(req.get_header("X-exi-signature"), sign(self.c.webhook_secret, ts, body))
        self.assertEqual(json.loads(body)["id"], str(ev.id))
        self.assertEqual(req.get_header("X-exi-delivery"), str(ev.id))
        ev.refresh_from_db()
        self.assertIsNotNone(ev.delivered_at)

    def test_no_webhook_url_no_event(self):
        from . import events

        self.c.webhook_url = ""
        self.c.save()
        self.assertIsNone(events.emit(self.c, "call.ended", {}))
        self.assertFalse(IntegrationEvent.objects.exists())
