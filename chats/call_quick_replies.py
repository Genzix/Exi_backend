"""Decline a call with a quick message ("I'm in a meeting", …).

While a 1:1 call rings, the callee can turn it down *and* tell the caller why
in one tap, like the phone's own "Respond with text". The text lands in the
direct chat as an ordinary message, right under the call's "Declined" log.

How it fits in, without changing how a plain decline works:

* ``POST calls/<id>/reject/`` keeps taking no body. With
  ``{"message": "...", "client_id": "..."}`` it rejects the call exactly as
  before and then sends the message; the response is the call as always,
  plus ``quick_reply`` saying whether the message went out (see
  ``send_decline_message``). The native notification's push action
  (``calls/<id>/push-action/`` with ``action=decline``) forwards the same
  body, so "Reply with message" can work from a locked phone too.
* The decline never depends on the message. A message that is empty, too
  long, blocked or rate limited still declines the call; only
  ``quick_reply.sent`` is false, with a ``code`` the app can word.
* Ordering: the call is closed (and its log written, on commit) before the
  message is created, so the chat reads "Declined" then the reason.
* One reply per call: a double tap, a retry on a flaky network, or the app
  and the notification both answering produce a single message. A
  ``client_id`` from the app makes the retry return the same message.
* The message runs the normal send guards (flood limits, blocks, "who can
  message me") and fan-out (sockets, inbox, unread, push), so the caller is
  notified like for any message.
* A reply may still go out shortly after the ring ends (typing a custom
  reason takes time; the call may ring out meanwhile), but not long after:
  ``REPLY_WINDOW``.

Presets live with the person's call settings (``calls.quick_replies``), so
they follow them to a new phone: ``GET / PUT / DELETE calls/quick-replies/``.
"""

import logging
import re
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .call_lifecycle import RING_TIMEOUT

logger = logging.getLogger(__name__)

# What the app offers before the person writes their own.
DEFAULT_QUICK_REPLIES = (
    "Can't talk now. What's up?",
    "I'm in a meeting. I'll call you back.",
    "I'll call you right back.",
    "Can I call you later?",
    "Driving right now. I'll call you soon.",
    "Please text me instead.",
)

# A saved preset: short enough to read at a glance on a ringing screen.
MAX_QUICK_REPLIES = 8
MAX_QUICK_REPLY_LENGTH = 120
# A reply typed on the spot may say a little more.
MAX_DECLINE_MESSAGE_LENGTH = 500

# How long after the call started a reply may still be sent.
REPLY_WINDOW = RING_TIMEOUT + timedelta(minutes=10)
# One reply per call and person; remembered past REPLY_WINDOW.
_ONCE_TTL = int(REPLY_WINDOW.total_seconds()) + 60 * 60

_PREFS_SECTION = "calls"
_PREFS_KEY = "quick_replies"

_SPACES = re.compile(r"\s+")

# Why a reply wasn't sent, for the app to word.
CODE_EMPTY = "empty"
CODE_TOO_LONG = "too_long"
CODE_NOT_CALLEE = "not_callee"
CODE_GROUP_CALL = "group_call"
CODE_TOO_LATE = "too_late"
CODE_NOT_ALLOWED = "not_allowed"
CODE_RATE_LIMITED = "rate_limited"
CODE_IN_FLIGHT = "in_flight"
CODE_FAILED = "failed"


def _clean(text):
    """[text] on one line, trimmed: what a preset or a reply says."""
    return _SPACES.sub(" ", str(text or "")).strip()


# ── Presets ──────────────────────────────────────────────────────────────


def normalize_quick_replies(raw):
    """[raw] as a list of presets ready to store, or raises ValueError with
    a message for the person. Blank entries go; repeats (ignoring case) keep
    their first place."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("Send quick replies as a list.")
    cleaned, seen = [], set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("Each quick reply must be text.")
        text = _clean(item)
        if not text:
            continue
        if len(text) > MAX_QUICK_REPLY_LENGTH:
            raise ValueError(
                f"Keep each quick reply under {MAX_QUICK_REPLY_LENGTH} characters."
            )
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    if len(cleaned) > MAX_QUICK_REPLIES:
        raise ValueError(f"You can keep up to {MAX_QUICK_REPLIES} quick replies.")
    return cleaned


def _stored_quick_replies(user):
    from accounts.user_preferences import get_section_preferences

    prefs = get_section_preferences(user.id, _PREFS_SECTION) or {}
    stored = prefs.get(_PREFS_KEY)
    if not isinstance(stored, list):
        return None
    try:
        return normalize_quick_replies(stored) or None
    except ValueError:
        # Written by an older build with other limits: show the defaults
        # rather than a broken list; the next save replaces it.
        return None


def quick_replies_payload(user):
    """[user]'s presets, and the rules a client needs to edit them."""
    stored = _stored_quick_replies(user)
    return {
        "replies": list(stored or DEFAULT_QUICK_REPLIES),
        "is_default": stored is None,
        "defaults": list(DEFAULT_QUICK_REPLIES),
        "max_replies": MAX_QUICK_REPLIES,
        "max_length": MAX_QUICK_REPLY_LENGTH,
        "max_message_length": MAX_DECLINE_MESSAGE_LENGTH,
    }


def save_quick_replies(user, replies):
    """Stores [replies] (already normalized). An empty list, or the defaults
    themselves, goes back to following the defaults."""
    from accounts.user_preferences import (
        get_section_preferences,
        replace_section_preferences,
    )

    calls = dict(get_section_preferences(user.id, _PREFS_SECTION) or {})
    if not replies or list(replies) == list(DEFAULT_QUICK_REPLIES):
        calls.pop(_PREFS_KEY, None)
    else:
        calls[_PREFS_KEY] = list(replies)
    replace_section_preferences(user.id, _PREFS_SECTION, calls)


class CallQuickRepliesView(APIView):
    """``GET calls/quick-replies/`` — your presets (the defaults until you
    change them). ``PUT``/``PATCH`` ``{"replies": [...]}`` — replaces them, in
    the order given. ``DELETE`` — back to the defaults."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(quick_replies_payload(request.user))

    def put(self, request):
        try:
            replies = normalize_quick_replies(request.data.get("replies"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        save_quick_replies(request.user, replies)
        return Response(quick_replies_payload(request.user))

    patch = put

    def delete(self, request):
        save_quick_replies(request.user, [])
        return Response(quick_replies_payload(request.user))


# ── Declining with a message ─────────────────────────────────────────────


def read_decline_message(data):
    """``(text, client_id)`` from a reject body; text is None when the body
    asks for a plain decline (no ``message`` key at all)."""
    if data is None or not hasattr(data, "get") or "message" not in data:
        return None, ""
    text = data.get("message")
    if isinstance(text, dict):  # {"message": {"text": "..."}} from newer apps
        text = text.get("text")
    client_id = str(data.get("client_id") or "").strip()[:64]
    return ("" if text is None else str(text)), client_id


def _refused(code, detail):
    return {"sent": False, "code": code, "detail": detail}


def send_decline_message(request, call, text, client_id=""):
    """Sends [text] from [request.user] (the callee) into [call]'s chat after
    they declined it. Never raises: the call is already declined, so a reply
    that can't go out is reported, not fatal. Answers
    ``{"sent": True, "message": {...}, "duplicate": bool}`` or
    ``{"sent": False, "code": ..., "detail": ...}``."""
    try:
        return _send_decline_message(request, call, text, client_id)
    except Exception:  # The decline already went through.
        logger.exception("Could not send the decline message for call %s", call.id)
        return _refused(CODE_FAILED, "Your message couldn't be sent.")


def _send_decline_message(request, call, text, client_id):
    from .models import Conversation, ConversationParticipant, Message
    from .utils import broadcast_chat_message
    from .views import (
        _SEND_PENDING,
        _await_idempotent_send,
        _send_response,
        guard_message_send,
    )

    user = request.user
    if call.is_group:
        return _refused(CODE_GROUP_CALL, "Quick replies are for 1:1 calls.")
    if call.callee_id != user.id:
        return _refused(CODE_NOT_CALLEE, "Only the person called can reply.")

    text = str(text or "").strip()
    if not text:
        return _refused(CODE_EMPTY, "Write a message first.")
    if len(text) > MAX_DECLINE_MESSAGE_LENGTH:
        return _refused(CODE_TOO_LONG, "That message is too long.")
    if call.started_at and timezone.now() - call.started_at > REPLY_WINDOW:
        return _refused(CODE_TOO_LATE, "This call was too long ago to reply to.")

    conversation = call.conversation
    blocked = guard_message_send(request, conversation)
    if blocked is not None:
        code = (
            CODE_RATE_LIMITED
            if blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            else CODE_NOT_ALLOWED
        )
        detail = (blocked.data or {}).get("detail") or "Your message couldn't be sent."
        return _refused(code, str(detail))

    # One reply per call and person, whichever path (app, notification,
    # retry) gets here first. Claimed atomically before the row is written.
    once_key = f"call-decline-reply:{call.id}:{user.id}"
    if not cache.add(once_key, _SEND_PENDING, _ONCE_TTL):
        existing = _await_idempotent_send(once_key)
        if existing is None:
            return _refused(CODE_IN_FLIGHT, "Your message is already being sent.")
        message = _send_response(request, existing, client_id, status.HTTP_200_OK).data
        return {"sent": True, "duplicate": True, "message": message}

    # The chat must read "Declined" then the reason. The log is normally
    # written on commit of the decline already; writing it here (once: it is
    # unique per call) keeps that order inside an outer transaction too.
    from .call_messages import log_call_in_chat

    log_call_in_chat(call.id)

    try:
        with transaction.atomic():
            msg = Message.objects.create(
                conversation=conversation,
                sender=user,
                content=text,
                message_type="text",
            )
            Conversation.objects.filter(id=conversation.id).update(updated_at=timezone.now())
            ConversationParticipant.objects.filter(conversation=conversation).exclude(
                user=user
            ).update(unread_count=F("unread_count") + 1, deleted_at=None)
    except Exception:
        cache.delete(once_key)  # Nothing saved: let a retry through.
        raise
    cache.set(once_key, str(msg.id), _ONCE_TTL)

    # Fan-out is best effort: the message is saved either way.
    broadcast_chat_message(conversation.id, msg, client_id=client_id)
    message = _send_response(request, msg, client_id, status.HTTP_201_CREATED).data
    return {"sent": True, "duplicate": False, "message": message}
