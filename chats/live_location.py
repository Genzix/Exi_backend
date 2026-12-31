"""Live location: a location message whose pin moves until it ends.

The message is an ordinary `location` attachment with `is_live` set. While it
runs, the sender's app posts each new position; it is written over the last
one (no trail of where someone has been is kept) and passed to open chats as a
`live_location_update` socket event. It ends when the sender stops it or its
time is up. The end time is worked out from when the message was sent, so
nothing has to run for it to end.
"""

import json
import logging
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from .models import Message

logger = logging.getLogger(__name__)

DEFAULT_MINUTES = 60
MAX_MINUTES = 24 * 60
POSITION_FIELDS = ("latitude", "longitude", "accuracy", "heading", "speed")


class LiveLocationEnded(Exception):
    """The share was stopped or ran out."""


def read_live(message):
    """The payload of a live location message; None for anything else."""
    if message.message_type != "location":
        return None
    try:
        data = json.loads(message.content)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("is_live") is True else None


def live_until(message, data):
    try:
        minutes = int(data.get("live_duration_minutes") or DEFAULT_MINUTES)
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES
    return message.created_at + timedelta(minutes=max(1, min(minutes, MAX_MINUTES)))


def live_state(message, data):
    """Whether the share is running, and until when."""
    until = live_until(message, data)
    return {
        "is_active": not data.get("live_ended_at") and timezone.now() < until,
        "live_until": until.isoformat(),
        "live_ended_at": data.get("live_ended_at"),
        "updated_at": data.get("updated_at") or message.created_at.isoformat(),
    }


def live_payload(message, data):
    """One live location, for the API and the socket event."""
    return {
        "chat_id": str(message.conversation_id),
        "message_id": str(message.id),
        "user_id": message.sender_id,
        **{name: data.get(name) for name in POSITION_FIELDS},
        **live_state(message, data),
    }


def without_live(content):
    """A location's payload as a plain pin: a forward of someone's live
    location is where they were, not a share of its own."""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return content
    if not isinstance(data, dict) or not data.get("is_live"):
        return content
    for name in ("live_ended_at", "updated_at", "accuracy", "heading", "speed"):
        data.pop(name, None)
    return json.dumps({**data, "is_live": False, "live_duration_minutes": 0})


def change_live(message_id, *, position=None):
    """Moves the pin to `position`, or stops the share when there is none.

    Raises LiveLocationEnded for a move after the end; stopping twice is fine.
    The row is locked, so a move still on its way can't undo a stop.
    """
    with transaction.atomic():
        message = Message.objects.select_for_update().get(id=message_id)
        data = read_live(message)
        active = data is not None and live_state(message, data)["is_active"]
        if position is not None and not active:
            raise LiveLocationEnded
        if active:
            now = timezone.now().isoformat()
            if position is None:
                data["live_ended_at"] = now
            else:
                data.update({name: position.get(name) for name in POSITION_FIELDS})
                data["updated_at"] = now
            message.content = json.dumps(data)
            message.save(update_fields=["content"])
    payload = live_payload(message, data)
    if active:
        _broadcast(payload)
    return payload


def _broadcast(payload):
    """Best effort: a chat that misses it catches up on the next position."""
    try:
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(
                f"chat_{payload['chat_id']}",
                {"type": "live_location_update", "location": payload},
            )
    except Exception:
        logger.exception("live location broadcast failed for %s", payload["message_id"])


def active_in_chat(participant):
    """Every live location running in the chat that `participant` may see."""
    from .history import visible_messages

    recent = visible_messages(participant).filter(
        message_type="location",
        created_at__gt=timezone.now() - timedelta(minutes=MAX_MINUTES),
    ).order_by("-created_at")
    found = ((message, read_live(message)) for message in recent)
    return [
        live_payload(message, data) for message, data in found
        if data and live_state(message, data)["is_active"]
    ]
