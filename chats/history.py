"""Which messages of a conversation a participant may see, and paging over them.

One place for the rules, so `GET chats/<id>/` (recent messages) and
`GET chats/<id>/messages/` (history) never disagree:

* nothing from before the participant cleared the chat;
* nothing older than the chat's disappearing timer;
* someone else's scheduled message stays hidden until it goes out —
  except a time capsule, which is meant to show as a locked card.
"""
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .models import ConversationParticipant, Message, MessageClearance

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100


def visible_messages(participant):
    """Messages `participant.user` may see in `participant.conversation`."""
    qs = Message.objects.filter(conversation_id=participant.conversation_id)
    if participant.cleared_at:
        qs = qs.filter(created_at__gt=participant.cleared_at)
    return _visible_to(qs, participant.user_id)


def visible_everywhere(user):
    """Messages `user` may see across all their chats, by the same rules.

    Locked chats are left out: their content only shows inside the chat.
    """
    from .chat_lock import get_chat_lock_state

    mine = ConversationParticipant.objects.filter(
        Q(cleared_at__isnull=True) | Q(cleared_at__lt=OuterRef('created_at')),
        conversation_id=OuterRef('conversation_id'),
        user=user,
        deleted_at__isnull=True,
    )
    qs = Message.objects.filter(Exists(mine))
    locked = get_chat_lock_state(user.id)["locked_chat_ids"]
    if locked:
        qs = qs.exclude(conversation_id__in=locked)
    return _visible_to(qs, user.id)


def _visible_to(qs, user_id):
    """The rules that are the same whichever chats `qs` covers."""
    qs = qs.select_related('reply_to', 'reply_to__sender')
    qs = qs.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))

    hidden_scheduled = (
        Q(is_scheduled=True, status='scheduled')
        & ~Q(sender_id=user_id)
        & ~Q(message_type='capsule')
    )
    # Deleted for this person only ("delete for me", or clearing media with
    # its messages): gone from their history, still there for everyone else.
    hidden_for_me = MessageClearance.objects.filter(
        message_id=OuterRef('pk'), user_id=user_id, message_hidden=True
    )
    # Files this person cleared from their own view.
    cleared_for_me = MessageClearance.objects.filter(
        message_id=OuterRef('pk'), user_id=user_id
    )
    return (
        qs.exclude(hidden_scheduled)
        .exclude(Exists(hidden_for_me))
        .annotate(cleared_for_me=Exists(cleared_for_me))
    )


def page_size_from(raw):
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE
    return max(1, min(size, MAX_PAGE_SIZE))


def page(qs, *, before=None, after=None, limit=DEFAULT_PAGE_SIZE):
    """One page of `qs`, oldest first, plus whether more lie beyond it.

    * `before` (a message in `qs`): the `limit` messages just older than it —
      scrolling up through history.
    * `after` (a message in `qs`): the messages newer than it, oldest first —
      catching up after a socket reconnect.
    * neither: the newest `limit` messages.

    Ordered by (created_at, id) so messages sharing a timestamp page stably.
    """
    if after is not None:
        newer = qs.filter(
            Q(created_at__gt=after.created_at)
            | Q(created_at=after.created_at, id__gt=after.id)
        ).order_by('created_at', 'id')
        rows = list(newer[: limit + 1])
        has_more = len(rows) > limit
        return rows[:limit], has_more

    if before is not None:
        qs = qs.filter(
            Q(created_at__lt=before.created_at)
            | Q(created_at=before.created_at, id__lt=before.id)
        )
    rows = list(qs.order_by('-created_at', '-id')[: limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return rows, has_more
