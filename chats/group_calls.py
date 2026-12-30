"""
Group calls: who is in a call, and when the call is over.

Media runs through LiveKit (chats/livekit.py). This module owns the state:
one `Call(is_group=True)` per call, one `CallParticipant` per person.

Rules
-----
* One call per group at a time. "Start call" in a group that already has one
  joins it instead (the conversation row is locked while deciding, and a
  partial unique index backs that up).
* Leaving is not ending. The call ends when nobody is left in it, or when
  one person is left and nobody is still being rung.
* The call is `ringing` until a second person joins, then `active`.
* Each invitee rings for RING_TIMEOUT on their own; then they are `missed`.
* Anyone still in the group can join a live call (the "Join" banner), up to
  the size cap; people can be invited mid-call.
* Someone removed from the group is removed from its call and kicked out of
  the LiveKit room.
* A 1:1 call can become a group call in place (`upgrade_direct_call`): same
  id, its media moves from peer-to-peer to LiveKit. Such a call has no
  group behind it: its people are whoever it rang (`may_take_part`), and
  anyone either side may call can be added.

Every state change happens under a row lock on the Call (always taken
before any CallParticipant lock), and every socket event / push / LiveKit
admin call is sent after commit, so nobody hears about a change that was
rolled back.

Sources of truth for "is this person still there": the app's heartbeat
(`POST calls/<id>/heartbeat/` every ~15s, or `GET calls/<id>/`), and
LiveKit's participant_joined / participant_left webhooks. Whichever says
they're gone first wins; a later join undoes it.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, models, transaction
from django.db.models import Count
from django.utils import timezone
from rest_framework import status as http

from . import livekit
from .call_lifecycle import HEARTBEAT_STALE, HEARTBEAT_WRITE_EVERY, LIVE_STATUSES, RING_TIMEOUT

logger = logging.getLogger('chats.calls')

LIVE_PARTICIPANT_STATES = ('ringing', 'joined')


class GroupCallError(Exception):
    def __init__(self, detail, code, status=http.HTTP_400_BAD_REQUEST, call=None):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = status
        self.call = call


# --- Lookups -----------------------------------------------------------------

def max_participants(call_type):
    if call_type == 'video':
        return int(getattr(settings, 'GROUP_CALL_MAX_VIDEO', 16))
    return int(getattr(settings, 'GROUP_CALL_MAX_VOICE', 32))


def group_name(conversation_id):
    try:
        from .group_views import _get_group_meta

        return (_get_group_meta(conversation_id) or {}).get('name') or 'Group'
    except Exception:
        return 'Group'


def is_group_member(conversation_id, user_id):
    from .models import ConversationParticipant

    return ConversationParticipant.objects.filter(
        conversation_id=conversation_id, user_id=user_id, deleted_at__isnull=True
    ).exists()


def may_take_part(call, user_id):
    """[user_id] may join (or be rung into) group [call]: a member of its
    group; for an upgraded 1:1 call, someone it rang."""
    if call.upgraded_at is not None:
        from .models import CallParticipant

        return CallParticipant.objects.filter(
            call_id=call.id, user_id=user_id
        ).exclude(state='removed').exists()
    return is_group_member(call.conversation_id, user_id)


def call_display_name(call, viewer_id=None):
    """What a group call is called: its group's name; for an upgraded 1:1
    call (no group), its people, e.g. "Ann, Bob & 2 others" — never the
    viewer themselves."""
    if call.upgraded_at is None:
        return group_name(call.conversation_id)
    from .models import CallParticipant

    rows = (
        CallParticipant.objects.filter(call_id=call.id, state__in=LIVE_PARTICIPANT_STATES)
        .exclude(user_id=viewer_id)
        .select_related('user')
        .order_by('invited_at', 'id')
    )
    names = []
    for p in rows:
        u = p.user
        full = (getattr(u, 'display_name', '') or getattr(u, 'full_name', '')
                or u.username or '').strip()
        names.append(full.split(' ')[0] if full else 'exi user')
    if not names:
        return 'Group call'
    if len(names) <= 2:
        return ' & '.join(names)
    if len(names) == 3:
        return f'{names[0]}, {names[1]} & {names[2]}'
    return f'{names[0]}, {names[1]} & {len(names) - 2} others'


def _can_ring_adhoc(inviter, user):
    """[inviter] may ring [user] into an upgraded 1:1 call: the same rule as
    phoning them directly (not blocked, their "who can call me")."""
    from accounts.utils import can_call
    from .utils import is_blocked

    if not getattr(user, 'is_active', True):
        return False
    if is_blocked(inviter, user):
        return False
    try:
        return bool(can_call(inviter, user))
    except Exception:
        return False


def live_group_call(conversation_id, *, lock=False):
    from .models import Call

    qs = Call.objects.filter(
        conversation_id=conversation_id, is_group=True, status__in=LIVE_STATUSES
    )
    if lock:
        qs = qs.select_for_update(of=('self',))
    return qs.select_related('conversation', 'caller').first()


def participant(call, user_id):
    from .models import CallParticipant

    return CallParticipant.objects.filter(call=call, user_id=user_id).first()


def _lock_call(call_id):
    from .models import Call

    return Call.objects.select_for_update(of=('self',)).select_related('conversation', 'caller').get(id=call_id)


def _lock_participant(call, user_id):
    from .models import CallParticipant

    return CallParticipant.objects.select_for_update().filter(call=call, user_id=user_id).first()


def _can_be_rung(conversation_id, inviter, user):
    """[inviter] may ring [user] in this group."""
    from .chat_permissions import get_chat_permissions
    from .utils import is_blocked

    if is_blocked(inviter, user):
        return False
    try:
        if not get_chat_permissions(conversation_id, user.id).get('calls_enabled', True):
            return False
    except Exception:
        pass
    return True


# --- After-commit side effects ----------------------------------------------

def _serialize(call):
    from .models import Call
    from .serializers import CallSerializer

    call = (
        Call.objects.select_related('conversation', 'caller', 'callee')
        .prefetch_related('participants__user')
        .get(id=call.id)
    )
    return CallSerializer(call).data


def _audience(call, states=LIVE_PARTICIPANT_STATES):
    from .models import CallParticipant

    qs = CallParticipant.objects.filter(call_id=call.id)
    if states is not None:
        qs = qs.filter(state__in=states)
    return list(qs.values_list('user_id', flat=True))


def _broadcast(call, event, *, actor_id=None, states=LIVE_PARTICIPANT_STATES, extra_user_ids=()):
    """Socket event to everyone in (or ringing for) the call."""
    from .utils import broadcast_to_user

    data = {**_serialize(call), 'actor_id': actor_id}
    for uid in set(_audience(call, states)) | set(extra_user_ids):
        try:
            broadcast_to_user(uid, event, data)
        except Exception:
            logger.exception('group call %s: %s to user %s failed', call.id, event, uid)


def _dismiss_push(call, event, user_ids):
    """Silent push so a ringing screen raised from a push (CallKit /
    ConnectionService) goes away on every device of these users."""
    from django.contrib.auth import get_user_model
    from .utils import notify_call_status_push

    for user in get_user_model().objects.filter(id__in=list(user_ids)):
        try:
            notify_call_status_push(call, event, recipient=user)
        except Exception:
            logger.exception('group call %s: dismiss push to %s failed', call.id, user.id)


def _missed_notices(call, user_ids):
    from django.contrib.auth import get_user_model
    from .utils import notify_missed_call

    _dismiss_push(call, 'call_missed', user_ids)
    for user in get_user_model().objects.filter(id__in=list(user_ids)):
        try:
            notify_missed_call(call, recipient=user)
        except Exception:
            logger.exception('group call %s: missed notice to %s failed', call.id, user.id)


def _ring(call, user_ids, inviter_id):
    """incoming_call on sockets + wake-up push, for each new invitee."""
    from django.contrib.auth import get_user_model
    from .utils import broadcast_to_user, notify_incoming_call

    data = {**_serialize(call), 'actor_id': inviter_id}
    for user in get_user_model().objects.filter(id__in=list(user_ids)):
        try:
            broadcast_to_user(user.id, 'incoming_call', data)
            # Pushed even with a socket open, as for 1:1 calls: a
            # backgrounded app with a stale socket must still ring.
            notify_incoming_call(call, recipient=user)
        except Exception:
            logger.exception('group call %s: ringing %s failed', call.id, user.id)


def _after_commit(fn, *args, **kwargs):
    def run():
        try:
            fn(*args, **kwargs)
        except Exception:  # a failed notice must never surface as an error
            logger.exception('group call side effect %s failed', getattr(fn, '__name__', fn))

    transaction.on_commit(run)


# --- State changes (call these with the Call row locked) --------------------

def _leave_locked(call, p, now, new_state='left'):
    if p.state == 'joined':
        since = p.last_joined_at or p.joined_at or now
        p.seconds_in_call += max(0, int((now - since).total_seconds()))
        p.left_at = now
    p.state = new_state
    p.hand_raised_at = None
    p.save(update_fields=['state', 'left_at', 'seconds_in_call', 'hand_raised_at'])


def _join_locked(call, user, now):
    from .models import CallParticipant

    if call.is_terminal:
        raise GroupCallError('This call has ended.', 'call_ended', http.HTTP_409_CONFLICT, call)
    if not may_take_part(call, user.id):
        raise GroupCallError(
            'You are not in this call.' if call.upgraded_at else 'You are not in this group.',
            'not_member', http.HTTP_403_FORBIDDEN,
        )

    p = _lock_participant(call, user.id)
    if p is not None and p.state == 'joined':
        p.last_seen_at = now
        p.save(update_fields=['last_seen_at'])
        return p, False

    joined = CallParticipant.objects.filter(call=call, state='joined').count()
    cap = max_participants(call.call_type)
    if joined >= cap:
        raise GroupCallError(
            f'This call is full ({cap} people).', 'call_full', http.HTTP_409_CONFLICT, call
        )

    if p is None:
        p = CallParticipant(call=call, user=user)
    p.state = 'joined'
    p.joined_at = p.joined_at or now
    p.last_joined_at = now
    p.last_seen_at = now
    p.left_at = None
    p.livekit_sid = ''
    p.save()

    fields = ['last_heartbeat_at']
    call.last_heartbeat_at = now
    if call.status == 'ringing' and joined >= 1:
        call.status = 'active'
        call.answered_at = now
        fields += ['status', 'answered_at']
    call.save(update_fields=fields)
    return p, True


def _settle_locked(call, now):
    """End [call] if nobody is left in it. Returns the final status, or
    None while the call goes on."""
    counts = dict(
        call.participants.values('state').annotate(n=Count('id')).values_list('state', 'n')
    )
    joined = counts.get('joined', 0)
    ringing = counts.get('ringing', 0)

    if joined >= 2 or (joined == 1 and ringing > 0):
        return None

    if call.answered_at is not None:
        final = 'ended'
    elif joined == 0 and ringing > 0:
        final = 'cancelled'  # the starter gave up before anyone answered
    elif counts.get('declined', 0) and not counts.get('missed', 0):
        final = 'rejected'  # everyone said no
    else:
        final = 'missed'
    _finalize_locked(call, final, now)
    return final


def _finalize_locked(call, final, now):
    from .models import CallParticipant

    if call.is_terminal:
        return
    rung_out = list(
        CallParticipant.objects.filter(call=call, state='ringing').values_list('user_id', flat=True)
    )
    for p in CallParticipant.objects.select_for_update().filter(call=call, state='joined'):
        _leave_locked(call, p, now)
    CallParticipant.objects.filter(call=call, state='ringing').update(state='missed')

    call.finalize(final)  # also writes the call into the chat, after commit

    event = {
        'missed': 'call_missed',
        'cancelled': 'call_cancelled',
        'rejected': 'call_rejected',
    }.get(final, 'call_ended')
    _after_commit(_broadcast, call, event, states=None)
    if rung_out:
        _after_commit(_missed_notices, call, rung_out)
    _after_commit(livekit.delete_room, call.room_name)
    logger.info('group call %s: over (%s)', call.id, final)


# --- Public operations -------------------------------------------------------

def start_group_call(user, conversation, call_type):
    """Start a call in [conversation], or join the one already going.

    Returns (call, created). Raises GroupCallError.
    """
    if not livekit.is_configured():
        raise GroupCallError(
            'Group calls are not available right now.', 'group_calls_unavailable',
            http.HTTP_503_SERVICE_UNAVAILABLE,
        )
    try:
        return _start(user, conversation, call_type)
    except IntegrityError:
        # Lost a race the lock didn't cover (e.g. SQLite has no row locks):
        # the other request's call exists now, so join that one.
        return _start(user, conversation, call_type)


def _start(user, conversation, call_type):
    from .call_lifecycle import supersede_own_calls
    from .models import Call, CallParticipant, Conversation, ConversationParticipant
    from .utils import GROUP_DISABLED, group_is_disabled

    now = timezone.now()
    with transaction.atomic():
        Conversation.objects.select_for_update().filter(id=conversation.id).first()
        if group_is_disabled(conversation.id):
            raise GroupCallError(GROUP_DISABLED, 'group_disabled', http.HTTP_403_FORBIDDEN)
        existing = live_group_call(conversation.id, lock=True)

        busy = supersede_own_calls(user, exclude_call_id=existing.id if existing else None)
        if busy is not None:
            raise GroupCallError(
                'You are already in a call on another device.', 'already_in_call',
                http.HTTP_409_CONFLICT, busy,
            )

        if existing is not None:
            p, changed = _join_locked(existing, user, now)
            if changed:
                _after_commit(_broadcast, existing, 'participant_joined', actor_id=user.id)
                _after_commit(_dismiss_push, existing, 'call_accepted', [user.id])
            return existing, False

        members = list(
            ConversationParticipant.objects.filter(
                conversation=conversation, deleted_at__isnull=True
            )
            .exclude(user_id=user.id)
            .select_related('user')
        )
        invitees = [m.user for m in members if _can_be_rung(conversation.id, user, m.user)]
        if not invitees:
            raise GroupCallError('Nobody in this group can be called.', 'no_one_to_call')

        call = Call.objects.create(
            conversation=conversation,
            caller=user,
            callee=None,
            is_group=True,
            call_type=call_type,
            status='ringing',
            last_heartbeat_at=now,
        )
        CallParticipant.objects.create(
            call=call, user=user, invited_by=user, state='joined',
            joined_at=now, last_joined_at=now, last_seen_at=now,
        )
        CallParticipant.objects.bulk_create([
            CallParticipant(
                call=call, user=u, invited_by=user, state='ringing', ringing_since=now,
            )
            for u in invitees
        ])

    _after_commit(livekit.create_room, call.room_name,
                  max_participants=max_participants(call_type))
    _after_commit(_ring, call, [u.id for u in invitees], user.id)
    logger.info('group call %s: started by %s in %s, ringing %s',
                call.id, user.id, conversation.id, [u.id for u in invitees])
    return call, True


def join_group_call(call, user):
    """[user] answers, or joins from the chat banner. Returns the call."""
    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        from .call_lifecycle import supersede_own_calls

        busy = supersede_own_calls(user, exclude_call_id=call.id)
        if busy is not None:
            raise GroupCallError(
                'You are already in a call on another device.', 'already_in_call',
                http.HTTP_409_CONFLICT, busy,
            )
        p, changed = _join_locked(call, user, now)
        if changed:
            _after_commit(_broadcast, call, 'participant_joined', actor_id=user.id)
            # Stop the ringing on this person's other devices.
            _after_commit(_dismiss_push, call, 'call_accepted', [user.id])
    logger.info('group call %s: user %s joined', call.id, user.id)
    return call


def decline_group_call(call, user):
    """[user] turns down the ring (or hangs up, if they were in)."""
    return _leave(call, user, ringing_state='declined', event='participant_declined')


def leave_group_call(call, user):
    """[user] hangs up. The call goes on for the others."""
    return _leave(call, user, ringing_state='declined', event='participant_left')


def _leave(call, user, *, ringing_state, event):
    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            return call
        p = _lock_participant(call, user.id)
        if p is None or p.state not in LIVE_PARTICIPANT_STATES:
            return call
        was = p.state
        _leave_locked(call, p, now, 'left' if was == 'joined' else ringing_state)
        final = _settle_locked(call, now)
        if final is None:
            _after_commit(
                _broadcast, call,
                'participant_left' if was == 'joined' else 'participant_declined',
                actor_id=user.id, extra_user_ids=[user.id],
            )
        if was == 'ringing':
            _after_commit(_dismiss_push, call, 'call_rejected', [user.id])
        else:
            _after_commit(livekit.remove_participant, call.room_name, user.id)
    logger.info('group call %s: user %s %s', call.id, user.id, event)
    call.refresh_from_db()
    return call


def end_group_call(call):
    """End [call] for everyone at once (a server decision, not one person
    hanging up). Idempotent. Returns the call as it now is."""
    with transaction.atomic():
        call = _lock_call(call.id)
        if not call.is_terminal:
            _finalize_locked(call, 'ended' if call.answered_at else 'cancelled', timezone.now())
    logger.info('group call %s: ended by the server', call.id)
    call.refresh_from_db()
    return call


def invite_to_group_call(call, inviter, user_ids):
    """Ring more group members into a live call. Returns the ids rung."""
    from django.contrib.auth import get_user_model
    from .models import CallParticipant

    now = timezone.now()
    rung = []
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            raise GroupCallError('This call has ended.', 'call_ended', http.HTTP_409_CONFLICT, call)
        me = _lock_participant(call, inviter.id)
        if me is None or me.state != 'joined':
            raise GroupCallError('Join the call to invite people.', 'not_in_call',
                                 http.HTTP_403_FORBIDDEN)
        users = get_user_model().objects.filter(id__in=list(user_ids)).exclude(id=inviter.id)
        cap = max_participants(call.call_type)
        live = call.participants.filter(state__in=LIVE_PARTICIPANT_STATES).count()
        for user in users:
            if call.upgraded_at is not None:
                if not _can_ring_adhoc(inviter, user):
                    continue
            else:
                if not is_group_member(call.conversation_id, user.id):
                    continue
                if not _can_be_rung(call.conversation_id, inviter, user):
                    continue
            p = _lock_participant(call, user.id)
            if p is not None and p.state in LIVE_PARTICIPANT_STATES:
                continue
            if p is not None and p.state == 'removed':
                continue
            if live >= cap:
                break
            live += 1
            if p is None:
                p = CallParticipant(call=call, user=user)
            p.state = 'ringing'
            p.ringing_since = now
            p.invited_by = inviter
            p.save()
            rung.append(user.id)
        if rung:
            _after_commit(_ring, call, rung, inviter.id)
            _after_commit(_broadcast, call, 'participant_invited', actor_id=inviter.id,
                          states=('joined',))
    return rung


def upgrade_direct_call(call, user, user_ids):
    """[user] adds [user_ids] to their live 1:1 [call]: it becomes a group
    call in place (same id) and rings them.

    Both people already in it are marked joined, so the call never looks
    empty while their apps move the media from peer-to-peer to LiveKit
    (each hears `call_upgraded` and connects with a room token). Returns
    (call, rung_ids). Raises GroupCallError.

    If the other side upgraded it a moment earlier, this adds people to
    that group call instead: two taps on "Add" never fight.
    """
    from django.contrib.auth import get_user_model
    from .call_recordings import live_recording
    from .models import CallParticipant

    if not livekit.is_configured():
        raise GroupCallError(
            'Adding people to calls is not available right now.', 'group_calls_unavailable',
            http.HTTP_503_SERVICE_UNAVAILABLE,
        )
    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            raise GroupCallError('This call has ended.', 'call_ended', http.HTTP_409_CONFLICT, call)
        if call.is_group:
            upgraded = False
        else:
            upgraded = True
            if user.id not in (call.caller_id, call.callee_id):
                raise GroupCallError('You are not in this call.', 'not_in_call',
                                     http.HTTP_403_FORBIDDEN)
            if call.status != 'active' or call.answered_at is None:
                raise GroupCallError('You can add people once the call connects.',
                                     'not_connected', http.HTTP_409_CONFLICT, call)
            if live_recording(call) is not None:
                raise GroupCallError('Stop recording to add people.', 'recording_on',
                                     http.HTTP_409_CONFLICT, call)
            pair = {call.caller_id, call.callee_id}
            wanted = [
                u for u in get_user_model().objects.filter(id__in=list(user_ids))
                .exclude(id__in=pair)
                if _can_ring_adhoc(user, u)
            ]
            if not wanted:
                raise GroupCallError("You can't call the people you picked.", 'no_one_to_call')
            cap = max_participants(call.call_type)
            if len(wanted) + 2 > cap:
                raise GroupCallError(f'A call can have up to {cap} people.', 'call_full',
                                     http.HTTP_409_CONFLICT, call)

            call.is_group = True
            call.upgraded_at = now
            call.last_heartbeat_at = now
            try:
                with transaction.atomic():
                    call.save(update_fields=['is_group', 'upgraded_at', 'last_heartbeat_at'])
            except IntegrityError:
                # Another live group call in this chat (one per chat).
                raise GroupCallError('There is already a group call in this chat.',
                                     'already_in_call', http.HTTP_409_CONFLICT)
            since = call.answered_at
            CallParticipant.objects.bulk_create([
                CallParticipant(
                    call=call, user_id=uid, invited_by_id=call.caller_id, state='joined',
                    joined_at=since, last_joined_at=since, last_seen_at=now,
                )
                for uid in (call.caller_id, call.callee_id)
            ])
            CallParticipant.objects.bulk_create([
                CallParticipant(
                    call=call, user=u, invited_by=user, state='ringing', ringing_since=now,
                )
                for u in wanted
            ])
            rung = [u.id for u in wanted]
            _after_commit(livekit.create_room, call.room_name,
                          max_participants=max_participants(call.call_type))
            _after_commit(_broadcast, call, 'call_upgraded', actor_id=user.id,
                          states=('joined',))
            _after_commit(_ring, call, rung, user.id)
    if not upgraded:
        rung = invite_to_group_call(call, user, user_ids)
    else:
        logger.info('call %s: upgraded to a group call by %s, ringing %s', call.id, user.id, rung)
    call.refresh_from_db()
    return call, rung


def remove_member_from_live_call(conversation_id, user_id):
    """[user_id] left / was removed from the group: out of its call too."""
    call = live_group_call(conversation_id)
    if call is None or call.upgraded_at is not None:
        return call
    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            return call
        p = _lock_participant(call, user_id)
        if p is None or p.state not in LIVE_PARTICIPANT_STATES:
            return call
        was = p.state
        _leave_locked(call, p, now, 'removed')
        if _settle_locked(call, now) is None:
            _after_commit(_broadcast, call, 'participant_removed', actor_id=user_id,
                          extra_user_ids=[user_id])
        if was == 'ringing':
            _after_commit(_dismiss_push, call, 'call_ended', [user_id])
        _after_commit(livekit.remove_participant, call.room_name, user_id)
    return call


def set_hand_raised(call, user, raised):
    """[user] raises or lowers their hand in group [call]. Everyone in the
    call hears `hand_raised` / `hand_lowered`; the roster's
    `hand_raised_at` orders the queue (first raised, first asked).
    Raising an already raised hand keeps its place in the queue."""
    if not call.is_group:
        raise GroupCallError('Raise hand is for group calls.', 'not_group_call')
    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            raise GroupCallError('This call has ended.', 'call_ended', http.HTTP_409_CONFLICT, call)
        p = _lock_participant(call, user.id)
        if p is None or p.state != 'joined':
            raise GroupCallError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
        if bool(raised) == (p.hand_raised_at is not None):
            return call  # already so: no event
        p.hand_raised_at = now if raised else None
        p.save(update_fields=['hand_raised_at'])
        _after_commit(_broadcast, call, 'hand_raised' if raised else 'hand_lowered',
                      actor_id=user.id)
    return call


def report_ringing(call, user):
    """[user]'s device is showing the ring: tell the people in the call
    once, so they see "Ringing" next to that name instead of "Calling"."""
    p = participant(call, user.id)
    if call.is_terminal or p is None or p.state != 'ringing':
        return False
    if not cache.add(f'group_call_ringing:{call.id}:{user.id}', 1, 120):
        return False
    _broadcast(call, 'participant_ringing', actor_id=user.id, states=('joined',))
    return True


def pending_rings(user_id, now=None):
    """Group calls ringing for [user_id] right now (delivered when their
    call socket connects, for rings sent while they were offline)."""
    from .models import Call

    now = now or timezone.now()
    return list(
        Call.objects.filter(
            is_group=True, status__in=LIVE_STATUSES,
            participants__user_id=user_id,
            participants__state='ringing',
            participants__ringing_since__gte=now - RING_TIMEOUT,
        ).select_related('conversation', 'caller', 'callee').prefetch_related('participants__user')
    )


def token_for(call, user):
    """LiveKit connection details for someone who is in [call]."""
    p = participant(call, user.id)
    if call.is_terminal or p is None or p.state != 'joined':
        raise GroupCallError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    name = getattr(user, 'display_name', '') or getattr(user, 'full_name', '') or user.username
    token, ttl = livekit.room_token(
        room=call.room_name,
        identity=user.id,
        name=name,
        metadata={'user_id': user.id, 'call_id': str(call.id)},
        can_publish_video=call.call_type == 'video',
    )
    return {
        'url': settings.LIVEKIT_URL,
        'room': call.room_name,
        'identity': str(user.id),
        'token': token,
        'expires_in': ttl,
    }


# --- Liveness ----------------------------------------------------------------

def touch_participant(call_id, user_id, now=None):
    """Heartbeat from [user_id] in group call [call_id]. Throttled."""
    from .models import Call, CallParticipant

    now = now or timezone.now()
    n = CallParticipant.objects.filter(
        call_id=call_id, user_id=user_id, state='joined', call__status__in=LIVE_STATUSES,
    ).filter(
        models.Q(last_seen_at__isnull=True)
        | models.Q(last_seen_at__lt=now - HEARTBEAT_WRITE_EVERY)
    ).update(last_seen_at=now)
    if n:
        Call.objects.filter(id=call_id, status__in=LIVE_STATUSES).update(last_heartbeat_at=now)
    return n


def _stale_participants_q(now):
    return (
        models.Q(state='ringing', ringing_since__lt=now - RING_TIMEOUT)
        | models.Q(state='joined', last_seen_at__lt=now - HEARTBEAT_STALE)
        | models.Q(state='joined', last_seen_at__isnull=True)
    )


def expire_stale_group_calls(user_ids=None, now=None):
    """Ring timeouts -> missed, silent joiners -> left, empty calls -> over.

    Returns how many calls were closed. Safe to run concurrently.
    """
    from .models import Call, CallParticipant

    now = now or timezone.now()
    stale = CallParticipant.objects.filter(
        call__is_group=True, call__status__in=LIVE_STATUSES,
    ).filter(_stale_participants_q(now))
    call_ids = Call.objects.filter(id__in=stale.values('call_id'))
    if user_ids is not None:
        call_ids = call_ids.filter(
            participants__user_id__in=list(user_ids)
        )
    closed = 0
    for call_id in list(call_ids.values_list('id', flat=True).distinct()[:500]):
        with transaction.atomic():
            call = _lock_call(call_id)
            if call.is_terminal:
                continue
            missed, dropped = [], []
            for p in CallParticipant.objects.select_for_update().filter(call=call).filter(
                _stale_participants_q(now)
            ):
                if p.state == 'ringing':
                    p.state = 'missed'
                    p.save(update_fields=['state'])
                    missed.append(p.user_id)
                else:
                    # Count time up to their last sign of life, not now.
                    _leave_locked(call, p, p.last_seen_at or now)
                    dropped.append(p.user_id)
            final = _settle_locked(call, now)
            if missed:
                _after_commit(_missed_notices, call, missed)
            if final is None:
                for uid in missed:
                    _after_commit(_broadcast, call, 'participant_missed', actor_id=uid)
                for uid in dropped:
                    _after_commit(_broadcast, call, 'participant_left', actor_id=uid,
                                  extra_user_ids=[uid])
                    _after_commit(livekit.remove_participant, call.room_name, uid)
            else:
                closed += 1
    return closed


def supersede_group_participation(user, now, exclude_call_id=None):
    """Like call_lifecycle.supersede_own_calls, for group calls: [user] is
    starting another call, so group calls they walked away from let go of
    them. Returns a group call they're really still in (fresh heartbeat),
    or None. Runs inside the caller's transaction."""
    from .models import CallParticipant

    fresh = now - timedelta(seconds=30)
    rows = (
        CallParticipant.objects.filter(
            user=user, state__in=LIVE_PARTICIPANT_STATES,
            call__is_group=True, call__status__in=LIVE_STATUSES,
        )
        .exclude(call_id=exclude_call_id)
        .values_list('call_id', flat=True)
    )
    still_in = None
    for call_id in list(rows):
        call = _lock_call(call_id)
        p = _lock_participant(call, user.id)
        if p is None or p.state not in LIVE_PARTICIPANT_STATES:
            continue
        if p.state == 'joined' and p.last_seen_at and p.last_seen_at >= fresh:
            still_in = call
            continue
        was = p.state
        _leave_locked(call, p, now, 'left' if was == 'joined' else 'declined')
        if _settle_locked(call, now) is None:
            _after_commit(_broadcast, call,
                          'participant_left' if was == 'joined' else 'participant_declined',
                          actor_id=user.id)
        if was == 'joined':
            _after_commit(livekit.remove_participant, call.room_name, user.id)
    return still_in


def user_busy_in_group_call(user_id):
    from .models import CallParticipant

    return CallParticipant.objects.filter(
        user_id=user_id, state='joined', call__is_group=True, call__status__in=LIVE_STATUSES,
    ).exists()


# --- LiveKit webhooks --------------------------------------------------------

def _event_time(event):
    try:
        return datetime.fromtimestamp(float(event.get('createdAt')), tz=dt_timezone.utc)
    except (TypeError, ValueError):
        return timezone.now()


def _call_id_from_room(name):
    if not isinstance(name, str) or not name.startswith('call-'):
        return None
    try:
        return uuid.UUID(name[len('call-'):])
    except ValueError:
        return None


def handle_livekit_event(event):
    """Apply one verified LiveKit webhook. Idempotent (LiveKit retries)."""
    event_id = event.get('id')
    key = f'livekit_event:{event_id}'
    if event_id and not cache.add(key, 1, 3600):
        return 'duplicate'
    try:
        return _handle_livekit_event(event)
    except Exception:
        if event_id:
            cache.delete(key)  # let LiveKit's retry through
        raise


def _handle_livekit_event(event):
    from django.contrib.auth import get_user_model
    from .models import Call

    kind = event.get('event')
    if isinstance(kind, str) and kind.startswith('egress_'):
        from .call_recordings import handle_egress_event

        return handle_egress_event(event)
    call_id = _call_id_from_room((event.get('room') or {}).get('name'))
    if call_id is None:
        return 'ignored'
    call = Call.objects.filter(id=call_id, is_group=True).first()
    if call is None:
        return 'ignored'

    if kind == 'room_finished':
        with transaction.atomic():
            call = _lock_call(call.id)
            if not call.is_terminal:
                _finalize_locked(call, 'ended' if call.answered_at else 'missed', timezone.now())
        return 'ok'

    if kind not in ('participant_joined', 'participant_left'):
        return 'ignored'
    info = event.get('participant') or {}
    try:
        user_id = int(info.get('identity'))
    except (TypeError, ValueError):
        return 'ignored'
    user = get_user_model().objects.filter(id=user_id).first()
    if user is None:
        livekit.remove_participant(call.room_name, user_id)
        return 'kicked'
    sid = str(info.get('sid') or '')
    at = _event_time(event)
    if kind == 'participant_joined':
        return _webhook_joined(call, user, sid, at)
    return _webhook_left(call, user, sid, at)


def _webhook_joined(call, user, sid, at):
    """LiveKit confirms a media session. Joining happens through the API
    (`join/` hands out the token), so a session for someone who isn't
    `joined` here — they hung up, were dropped or removed, or the call is
    over — is kicked."""
    with transaction.atomic():
        call = _lock_call(call.id)
        p = _lock_participant(call, user.id)
        if call.is_terminal or p is None or p.state != 'joined':
            _after_commit(livekit.remove_participant, call.room_name, user.id)
            return 'kicked'
        fields = ['last_seen_at']
        p.last_seen_at = timezone.now()
        # A delayed event from a session older than their latest join must
        # not take over the session id.
        if not (p.last_joined_at and at < p.last_joined_at - timedelta(seconds=2)):
            p.livekit_sid = sid
            fields.append('livekit_sid')
        p.save(update_fields=fields)
    return 'ok'


def _webhook_left(call, user, sid, at):
    """A media session ended. They're only out of the call if it was their
    current session and LiveKit has no other one for them (a device switch
    or reconnect replaces the session under the same identity, and its
    events can arrive in either order)."""
    p = participant(call, user.id)
    if p is None or p.state != 'joined':
        return 'ok'
    if p.livekit_sid and sid and sid != p.livekit_sid:
        return 'stale'
    live = livekit.get_participant(call.room_name, user.id)
    if isinstance(live, dict) and live.get('sid') and live.get('sid') != sid:
        return 'stale'

    now = timezone.now()
    with transaction.atomic():
        call = _lock_call(call.id)
        if call.is_terminal:
            return 'ok'
        p = _lock_participant(call, user.id)
        if p is None or p.state != 'joined':
            return 'ok'
        if p.livekit_sid and sid and sid != p.livekit_sid:
            return 'stale'
        if p.last_joined_at and at < p.last_joined_at:
            return 'stale'  # they joined again after this session ended
        _leave_locked(call, p, now)
        if _settle_locked(call, now) is None:
            _after_commit(_broadcast, call, 'participant_left', actor_id=user.id,
                          extra_user_ids=[user.id])
    return 'ok'
