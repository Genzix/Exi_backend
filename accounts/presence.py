"""Who is in the app right now, and telling the people who may see it.

`User.is_online` / `last_seen` change only through [mark_online] and
[mark_offline]. A real change (not a heartbeat) is pushed at once, as a
`presence_update` frame, to the `ws/calls/` socket of everyone with a direct
chat with the person:

    {"type": "presence_update", "chat_id", "user_id",
     "status": "online" | "offline", "is_online": bool, "last_seen": iso | null}

Each viewer gets only what the person's privacy settings let them see.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

# `is_online` older than this is not believed: the server may have stopped
# before it could mark the person offline. Heartbeats keep it fresh.
PRESENCE_FRESH = timedelta(minutes=5)


def is_online_now(user):
    return bool(
        user.is_online
        and user.last_seen
        and timezone.now() - user.last_seen <= PRESENCE_FRESH
    )


def mark_online(user_id):
    """In the app, or still in it. Pushed only if they weren't before."""
    from .models import User

    now = timezone.now()
    me = User.objects.filter(pk=user_id)
    # One UPDATE decides who made the change, so two devices arriving
    # together push once.
    came = me.filter(
        Q(is_online=False) | Q(last_seen__isnull=True) | Q(last_seen__lt=now - PRESENCE_FRESH)
    ).update(is_online=True, last_seen=now)
    if came:
        broadcast_presence(user_id)
    else:
        me.update(last_seen=now)


def mark_offline(user_id, at=None):
    """Left the app, at [at]. Already offline: nothing changes, so a repeat
    can't make them look recently active."""
    from .models import User

    left = User.objects.filter(pk=user_id, is_online=True).update(
        is_online=False, last_seen=at or timezone.now()
    )
    if left:
        broadcast_presence(user_id)


def presence_frame(owner, viewer):
    """[owner]'s presence as [viewer] may see it; None when it is hidden."""
    from rest_framework.fields import DateTimeField

    from .utils import visible_profile_fields

    visible = visible_profile_fields(owner, viewer)
    if not visible["online_status"] and not visible["last_seen"]:
        return None
    online = visible["online_status"] and is_online_now(owner)
    return {
        "user_id": owner.id,
        "status": "online" if online else "offline",
        "is_online": online,
        "last_seen": (
            DateTimeField().to_representation(owner.last_seen)
            if owner.last_seen and visible["last_seen"]
            else None
        ),
    }


def partner_presence(conversation_id, viewer):
    """Frame for the other person in a direct chat, for a screen that just
    opened on it. None for groups and hidden presence."""
    from chats.models import ConversationParticipant

    other = (
        ConversationParticipant.objects.filter(
            conversation_id=conversation_id, conversation__type="direct"
        )
        .exclude(user_id=viewer.id)
        .select_related("user")
        .first()
    )
    frame = presence_frame(other.user, viewer) if other else None
    return frame and {"chat_id": str(conversation_id), **frame}


def broadcast_presence(user_id):
    """Pushes the person's presence, once committed. Best effort: a missed
    push is put right by the next inbox load or chat opening."""

    def send():
        try:
            _send_presence(user_id)
        except Exception:
            logger.exception("presence push failed for user %s", user_id)

    transaction.on_commit(send)


def _send_presence(user_id):
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    from chats.models import ConversationParticipant
    from chats.utils import users_with_call_socket

    from .models import User

    layer = get_channel_layer()
    if layer is None:
        return
    mine = ConversationParticipant.objects.filter(
        user_id=user_id, conversation__type="direct"
    ).values("conversation_id")
    partners = list(
        ConversationParticipant.objects.filter(
            conversation_id__in=mine, deleted_at__isnull=True
        )
        .exclude(user_id=user_id)
        .values_list("user_id", "conversation_id")
    )
    # Only people connected now can receive it, and checking privacy costs
    # queries per viewer: skip the rest.
    connected = users_with_call_socket({uid for uid, _ in partners})
    if not connected:
        return
    viewers = User.objects.in_bulk(connected)
    # Read last, so of two quick changes the later push carries the truth.
    owner = User.objects.get(pk=user_id)
    for viewer_id, conversation_id in partners:
        viewer = viewers.get(viewer_id)
        frame = presence_frame(owner, viewer) if viewer else None
        if frame:
            async_to_sync(layer.group_send)(
                f"user_calls_{viewer_id}",
                {"type": "presence_update", "chat_id": str(conversation_id), **frame},
            )
