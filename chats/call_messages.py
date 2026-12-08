"""
Call logs in the chat thread.

When a call ends, however it ends, one `message_type='call'` message is
written into its conversation, so both people see it in the chat:

* caller's side: "Voice call · 2:31", "Voice call · No answer", "Declined"
* callee's side: "Voice call · 2:31", "Missed voice call"

The message is sent by the caller, so it sits on the caller's side of the
thread for them and on the other side for the callee. It is dated to when
the call *ended* (when it is written), not when it rang: history syncs page
with `after=<message id>`, and a row dated into the past could fall behind a
client's cursor and never reach it. `call_log.started_at` keeps the ring time.

The bubble's wording depends on who is reading, so the server does not
choose it. It sends the facts in `call_log` (see `call_log_payload`) and
each client words them. `content` holds a plain fallback line for clients
that don't know `call` yet.

Group calls: one log per call, sent by whoever started it. `call_log`
also carries `participants` (who joined / missed / declined), so each member
words their own bubble; only members who never answered get it as unread.

Push: a missed call already gets its own "Missed call" notification
(`notify_missed_call`), so writing the log sends no second push. It only
updates the socket, the inbox and unread counts.
"""
import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

# How each terminal Call.status reads, before knowing who is looking.
#   answered    – they talked (duration_seconds says how long)
#   missed      – rang out, or the caller gave up: unanswered
#   declined    – the callee turned it down
UNANSWERED = ('missed', 'cancelled')


def call_outcome(call):
    if call.status == 'rejected':
        return 'declined'
    if call.answered_at is not None:
        return 'answered'
    return 'missed'


def _group_rows(call):
    from .models import CallParticipant

    return list(
        CallParticipant.objects.filter(call_id=call.id).values_list('user_id', 'state', 'joined_at')
    )


def call_log_payload(call):
    """The facts a client needs to draw the call's bubble and call back."""
    group = None
    if call.is_group:
        rows = _group_rows(call)
        group = {
            'is_group': True,
            'joined_count': sum(1 for _, _, joined_at in rows if joined_at),
            'participants': [
                {'user_id': uid, 'state': st, 'joined': joined_at is not None}
                for uid, st, joined_at in rows
            ],
        }
    return {
        'call_id': str(call.id),
        'call_type': call.call_type,
        'status': call.status,
        'outcome': call_outcome(call),
        'duration_seconds': call.duration_seconds or 0,
        'caller_id': call.caller_id,
        'callee_id': call.callee_id,
        'started_at': call.started_at.isoformat() if call.started_at else None,
        'answered_at': call.answered_at.isoformat() if call.answered_at else None,
        'ended_at': call.ended_at.isoformat() if call.ended_at else None,
        'is_group': bool(call.is_group),
        **(group or {}),
    }


def _fallback_text(call):
    kind = 'video' if call.call_type == 'video' else 'voice'
    outcome = call_outcome(call)
    if call.is_group:
        if outcome == 'answered':
            mins, secs = divmod(call.duration_seconds or 0, 60)
            joined = sum(1 for _, _, joined_at in _group_rows(call) if joined_at)
            return f'📞 Group {kind} call · {joined} joined · {mins}:{secs:02d}'
        return f'📞 Missed group {kind} call'
    if outcome == 'answered':
        secs = call.duration_seconds or 0
        mins, secs = divmod(secs, 60)
        return f'📞 {kind.capitalize()} call · {mins}:{secs:02d}'
    if outcome == 'declined':
        return f'📞 Declined {kind} call'
    return f'📞 Missed {kind} call'


def log_call_in_chat(call_id):
    """Write finished call [call_id] into its chat, once. Never raises: a
    failed log must not break hanging up."""
    try:
        return _log_call(call_id)
    except Exception:
        logger.exception('logging call %s in chat failed', call_id)
        return None


def _log_call(call_id):
    from .models import Call, ConversationParticipant, Conversation, Message

    call = (
        Call.objects.select_related('conversation', 'caller', 'callee')
        .filter(id=call_id)
        .first()
    )
    if call is None or not call.is_terminal:
        return None

    existing = Message.objects.filter(call_id=call.id).first()
    if existing is not None:
        return existing

    # A missed call is news for the callee: it counts as unread. Anything
    # they took part in (answered, or declined themselves) is not. In a group
    # call that is decided per member: unread for those who were rung and
    # never answered.
    if call.is_group:
        missed_ids = [uid for uid, st, joined_at in _group_rows(call)
                      if st == 'missed' and joined_at is None]
    else:
        missed_ids = [call.callee_id] if call_outcome(call) == 'missed' else []
    missed = bool(missed_ids)
    try:
        with transaction.atomic():
            msg = Message.objects.create(
                conversation=call.conversation,
                sender=call.caller,
                content=_fallback_text(call),
                message_type='call',
                call=call,
                status='sent' if missed else 'read',
            )
    except IntegrityError:
        # Another path logged it first (one-to-one on `call`).
        return Message.objects.filter(call_id=call.id).first()

    Conversation.objects.filter(id=call.conversation_id).update(updated_at=timezone.now())
    # The thread comes back for anyone who had deleted it, like any message.
    if call.is_group:
        # In a group, deleted_at means "no longer a member": leave it alone.
        ConversationParticipant.objects.filter(
            conversation_id=call.conversation_id, user_id__in=missed_ids,
            deleted_at__isnull=True,
        ).update(unread_count=F('unread_count') + 1)
    else:
        ConversationParticipant.objects.filter(
            conversation_id=call.conversation_id
        ).exclude(user_id=call.caller_id).update(
            deleted_at=None,
            **({'unread_count': F('unread_count') + 1} if missed else {}),
        )

    _announce(msg, call, missed_ids)
    return msg


def _announce(msg, call, missed_ids):
    """Socket + inbox, no push (see module docstring)."""
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    from .serializers import MessageSerializer
    from .utils import broadcast_badge_update, broadcast_chat_activity, get_badge_count

    try:
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(
                f'chat_{call.conversation_id}',
                {'type': 'chat_message', 'message': MessageSerializer(msg).data},
            )
    except Exception:
        logger.exception('chat socket broadcast failed for call log %s', msg.pk)

    from django.contrib.auth import get_user_model
    from .models import ConversationParticipant

    if call.is_group:
        inbox = list(
            ConversationParticipant.objects.filter(
                conversation_id=call.conversation_id, deleted_at__isnull=True
            ).values_list('user_id', flat=True)
        )
    else:
        inbox = [call.caller_id, call.callee_id]
    for user_id in inbox:
        try:
            broadcast_chat_activity(user_id, call.conversation_id, msg)
        except Exception:
            logger.exception('inbox update failed for call log %s', msg.pk)

    for user in get_user_model().objects.filter(id__in=missed_ids):
        try:
            broadcast_badge_update(user.id, get_badge_count(user))
        except Exception:
            logger.exception('badge update failed for call log %s', msg.pk)
