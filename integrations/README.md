# Exi calls for other apps (`/api/integrations/`)

Lets another backend (e.g. Healthcare Diagnostics) use Exi's video and voice calls,
recording and transcripts. Its users never sign up to Exi: each one gets a
"shadow" Exi user that can't log in.

## Setup

```bash
python manage.py migrate
python manage.py create_integration_client healthcare --webhook-url https://<healthcare-host>/api/exi/webhook/
# prints the API key and the webhook secret ONCE: store both in Healthcare's .env
```

Cron, next to `expire_stale_calls`:

```
* * * * * python manage.py deliver_integration_events   # webhook retries
```

You need LiveKit (`LIVEKIT_*`), plus DO Spaces (`DO_SPACES_*`) for recording.
Point LiveKit's webhook at `/api/calls/livekit/webhook/`. Optional:
`INTEGRATION_RATE` (default `3000/min` per client).

## Two kinds of caller

| Who | Header | Can |
|---|---|---|
| Client backend | `Authorization: Integration <api key>` | everything under `users/` and `calls/` |
| One person's app | `Authorization: Participant <token>` | only `participant/*`, for one call |

The client backend creates the call, gets one participant token per person, and
hands each app its own token (e.g. in its push notification or API response).
Never give the API key to an app.

## Call lifecycle

1. `POST calls/` — the host (doctor) is in the call at once; the guest (patient)
   rings for **60 s**, then the call is `missed`. To ring them again, POST again.
2. Guest app: `POST participant/join/` → LiveKit `url` + `token` → connect with the LiveKit SDK.
   The host app does the same.
3. Both apps: `POST participant/heartbeat/` **every 15 s**. Anyone silent for 90 s
   is dropped. The answer says whether a recording or transcript is running:
   **show that on screen** (that notice is how people consent).
4. The call ends when either person leaves (`participant/leave/`), on
   `participant/decline/`, or on `POST calls/<id>/end/`.

## Server endpoints

```
POST calls/
{
  "external_ref": "consultation-123",        // your id; a live call for it is returned, not duplicated
  "host":  {"external_id": "doctor-7",  "name": "Dr Rao"},
  "guest": {"external_id": "patient-42", "name": "Asha"},
  "call_type": "video",                       // or "voice"
  "record": true,                             // start recording once both are in
  "transcribe": true,                         // start a transcript once both are in
  "metadata": {"any": "json"}                 // echoed back in webhooks
}
→ 201 {call_id, status, participants, recording, transcript, recordings, transcripts,
       participant_tokens: {host: {external_id, token}, guest: {external_id, token}}}

GET  calls/<id>/                              full state, with signed recording / transcript URLs
POST calls/<id>/end/
POST calls/<id>/participant-token/            {external_id} → new token (app restarted)
POST calls/<id>/recording/start|stop/         {by?: external_id, default host} (needs a connected call)
POST calls/<id>/transcript/start|stop/        {by?: external_id}
GET  calls/<id>/recordings/<rid>/             fresh signed download URL
POST users/                                   {external_id, name} create / rename (optional: calls/ does it)
```

Errors: `{"detail": "...", "code": "..."}`, e.g. `already_in_call` (409),
`call_not_active` (409), `recording_unavailable` (503).

## Participant endpoints

```
POST participant/join/           → {url, room, identity, token, expires_in, status, recording, transcript}
POST participant/livekit-token/  → a fresh LiveKit token (they last LIVEKIT_TOKEN_TTL)
POST participant/heartbeat/      → {status, recording, transcript, me}
GET  participant/call/           → same, read only
POST participant/leave/  |  participant/decline/
POST participant/captions/       {text, final: true, segment}
```

**Captions and transcript.** Each app turns its own user's speech into text
on the device. Show live captions to the other person over LiveKit's data
channel. POST only `final: true` lines here: while a transcript is running,
they are kept and arrive in the `transcript.ready` webhook.

## Webhooks

`POST <webhook_url>` with JSON `{id, type, created_at, data}` and these headers:

```
X-Exi-Event: call.ended
X-Exi-Delivery: <event id: the same on retries, so dedupe on it>
X-Exi-Timestamp: <unix seconds>
X-Exi-Signature: v1=<hex HMAC-SHA256(webhook_secret, "<timestamp>.<raw body>")>
```

Verify the signature and reject timestamps older than ~5 minutes. Answer 2xx;
anything else is retried with backoff, up to 8 times.

| type | data (plus `call_id`, `external_ref`, `metadata`) |
|---|---|
| `call.active` | `answered_at` |
| `call.ended` | `status` (ended / missed / rejected / cancelled), times, `duration_seconds`, `participants[]` |
| `recording.ready` / `recording.failed` | `recording` {id, url (signed, expires), duration_seconds, file_size, error} |
| `transcript.ready` / `transcript.empty` | `lines[]` {speaker_external_id, speaker_name, text, spoken_at} |

Recording URLs expire after `MEDIA_URL_EXPIRE_SECONDS`. Download the file
straight away, or fetch a fresh URL with `GET calls/<id>/recordings/<rid>/`.
