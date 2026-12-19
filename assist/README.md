# AI Assist Hub (`/api/assist/`)

Server side of Promise Keeper, Relationship Intelligence, Silent Helper and
I Noticed. All endpoints need the usual `Authorization: Bearer` token.

## Who does what

| Phone | Server |
|---|---|
| Reads chats and finds promises (`lib/utils/promise_detector.dart`) | Never sees chat text |
| Encrypts each record before sending | Stores the ciphertext, plus times, category and confidence |
| Ask EXI search (chats are end-to-end encrypted) | – |
| Rings its own alarms (`remind_via: "device"`, the default) | Pushes only for `remind_via: "server"` |
| Writes the words on the card | Merges duplicates, ranks cards, applies limits |
| – | Missed-call and keep-in-touch cards, from EXI calls only |

## Records

`POST items/` with one record, or `{"items": [...]}` with up to 50 for an
offline queue. Needs `sync_enabled` (off by default), else `403`.

```json
{
  "client_id": "c-182",
  "dedupe_key": "<HMAC-SHA256 hex of the normalised task + person>",
  "engine": "promise",
  "category": "money",
  "reason": "payment_due",
  "payload": "<base64 of the encrypted title, note and original message>",
  "confidence": 90,
  "confirmed": true,
  "due_at": "2026-12-24T18:00:00+05:30",
  "due_exact": true,
  "remind_at": "2026-12-24T17:30:00+05:30",
  "remind_via": "device",
  "repeat": "monthly",
  "conversation_id": "…", "message_id": "…", "contact_id": 42
}
```

- **engine**: `promise`, `silent`
- **category**: `promise` `appointment` `travel` `health` `money` `document` `home` `work` `relationship` `occasion`. Health and money are always `sensitive`.
- **reason**: `promise_made` `call_promise` `request_received` `appointment` `departure` `payment_due` `renewal_due` `expiry` `follow_up` `refill` `occasion` `waiting_on` `manual`
- **direction**: `mine` (default) or `waiting` (they owe you)
- **repeat**: `none` `daily` `weekly` `monthly` `yearly` (birthdays: `occasion` + `yearly`)
- **payload**: at most 4096 characters. Encrypt with a key shared by the
  person's own phones, and use the same key scheme for `dedupe_key`. Keep
  dates out of it: the server may move `due_at`.

The answer is `{"decision", "item"}`:

| decision | Meaning |
|---|---|
| `active` | Kept as a card: confirmed, or confidence 85 and up |
| `suggested` | Kept under "Should I remind you?": 50 to 84 (the 50 rises as similar cards are dismissed) |
| `updated` | Same event as an existing item, which now has the new date |
| `unchanged` | Already sent, or not sure enough to change what is there |
| `quiet` | Not kept: too unsure, declined in the last 7 days, or switched off |

In a batch, a record can also answer `invalid` or `not_allowed`.

| Call | Does |
|---|---|
| `GET items/?cursor=` | What changed since. Store `cursor`; repeat while `has_more`; on `reset: true` replace the local copy. Drop items in state `deleted`. An item may come twice: keep the higher `version`. |
| `PATCH items/<id>/` | Edit or add notes (new `payload`), dates, repeat |
| `DELETE items/<id>/` | Forget it |
| `POST items/<id>/action/` | `{"action": …}`, see below |

Send the `version` you hold with PATCH and actions. If another phone was
first you get `409` with the current `item`.

Each item lists the `actions` it allows: `confirm` `decline` `complete`
`snooze` (`minutes` or `until`) `reschedule` (`due_at`, `remind_at`) `dismiss`
`never_suggest` `disable_similar` `call` `called_another_way`. `edit` means
PATCH. `call` only records the tap: the app places the call, and the card
closes when it does. Completing a repeating item moves it to its next date.

## Screens

- `GET hub/`: `noticed` (up to 3), `more_noticed`, `should_i_remind`, `today`,
  `coming_up` (30 days), `any_time`, `waiting_on`. `clashes_with` lists
  appointments or trips less than 30 minutes apart.
- `GET digest/`: the morning summary.
- `GET | POST contacts/`, `PATCH | DELETE contacts/<id>/`: Stay Connected.
  `contact_id`, `label`, `missed_calls`, `missed_call_threshold` (2),
  `interval_days` (null: never suggest), `push` (false).
- `GET | PATCH controls/`: consent, engines, `categories_off`, `timezone`,
  `quiet_from`/`quiet_to` (22:00–08:00), `max_push_per_day` (3; 0 is no limit),
  `paused_until` (Focus/Driving), `digest_push`, `digest_at`. Send the phone's
  `timezone` on first use; the default is Asia/Kolkata.
- `PUT controls/chats/<chat_id>/` `{"enabled": false}`
- `GET controls/muted/`, `DELETE controls/muted/<id>/`
- `GET data/`: what EXI knows. `DELETE data/`: forget all of it.

Turning off sync, or a chat, deletes its records on the server. The phone
decides about its own copy.

## Pushes

`type` in the push data: `assist_reminder` (`item_id`, `private`),
`assist_reconnect` (`item_id`, `contact_id`, `conversation_id`) or `assist_digest`. Reminder text
is neutral, as the server can't read the record. No `type` may contain
"call": the app dials on a tap for those. The app may show the title
itself when `private` is `0`.

A reminder that falls in quiet hours goes out 30 minutes before they start,
or when they end if that has passed. Phone alarms synced here count towards
the daily limit.

Cron, every minute: `python manage.py run_assist`

## Phases

| Phase | Server | Still to do |
|---|---|---|
| 0 Proof | Nothing needed | Accuracy and battery test on a mid-range Android phone |
| 1 Core | Done, in this app | App: Stay Connected is in (`lib/state/assist_store.dart`). Left: a key shared between a person's phones, then record sync; Ask EXI on the phone |
| 2 Life areas | `health`, `money`, `document`, `work` items already work | Health consent flow, Vault warranties, calendar sync, Knowledge Cards |
| 3 Family | Not started | Shared promises, caregiver mode, Family Safety with both people's consent, ABHA |
