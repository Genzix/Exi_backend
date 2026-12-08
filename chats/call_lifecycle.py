"""
Call liveness: keeps `Call` rows from getting stuck in `ringing` / `active`.

A call row only leaves `ringing` / `active` when a client asks (`cancel`,
`reject`, `end`). When that request never arrives — the app was killed, the
phone lost network, a hang-up raced an accept — the row stays "live" forever
and every later `POST calls/` from either person fails with
"You already have an active or ringing call."

This module decides when a live row is really dead and closes it:

* ringing longer than RING_TIMEOUT                  -> `missed`
* active with no heartbeat for HEARTBEAT_STALE      -> `ended`
  (clients heartbeat via `GET calls/<id>/`, any `calls/<id>/signal/`, or a
  `{"action": "heartbeat"}` frame on `ws/calls/<id>/`)
* active from a client that never heartbeats, older than UNMONITORED_MAX
                                                   -> `ended`

It runs lazily (before a call is placed, on call detail / history) and from
`manage.py expire_stale_calls` for a cron, so no background worker is needed.

Group calls are the same idea per person (chats/group_calls.py): the 1:1
rules above only ever touch `is_group=False` rows.
"""
from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

RING_TIMEOUT = timedelta(seconds=60)          # clients give up at 45s
HEARTBEAT_STALE = timedelta(seconds=90)       # clients beat every 15s
UNMONITORED_MAX = timedelta(hours=3)          # legacy clients, no heartbeat
HEARTBEAT_WRITE_EVERY = timedelta(seconds=5)  # throttle DB writes

LIVE_STATUSES = ('ringing', 'active')


def _stale_q(now):
    """Live calls that no longer have anyone behind them."""
    ringing_dead = models.Q(status='ringing', started_at__lt=now - RING_TIMEOUT)
    active_heartbeat_dead = models.Q(
        status='active',
        last_heartbeat_at__isnull=False,
        last_heartbeat_at__lt=now - HEARTBEAT_STALE,
    )
    active_unmonitored_dead = models.Q(
        status='active',
        last_heartbeat_at__isnull=True,
    ) & (
        models.Q(answered_at__lt=now - UNMONITORED_MAX)
        | models.Q(answered_at__isnull=True, started_at__lt=now - UNMONITORED_MAX)
    )
    return ringing_dead | active_heartbeat_dead | active_unmonitored_dead


def _user_q(user_ids):
    return models.Q(caller_id__in=user_ids) | models.Q(callee_id__in=user_ids)


def close_call(call, status, *, notify=True):
    """Finalize [call] as [status] and tell both sides (socket + push)."""
    from .utils import broadcast_call_event, notify_call_status_push, notify_missed_call

    call.finalize(status)
    if not notify:
        return call
    event = {
        'missed': 'call_missed',
        'cancelled': 'call_cancelled',
        'rejected': 'call_rejected',
    }.get(status, 'call_ended')

    def _send():
        try:
            broadcast_call_event(call, event)
            notify_call_status_push(call, event)
            if status in ('missed', 'cancelled'):
                notify_missed_call(call)
        except Exception:  # a failed notice must never undo the close
            pass

    # After commit: nobody hears "call ended" before the row says so.
    transaction.on_commit(_send)
    return call


def expire_stale_calls(user_ids=None, now=None):
    """Close every dead live call (of [user_ids] only, when given).

    Returns how many were closed. Safe to run concurrently: each row is
    re-checked under a row lock before it is changed.
    """
    from .models import Call

    from .group_calls import expire_stale_group_calls

    now = now or timezone.now()
    qs = Call.objects.filter(is_group=False, status__in=LIVE_STATUSES).filter(_stale_q(now))
    if user_ids is not None:
        qs = qs.filter(_user_q(list(user_ids)))

    closed = 0
    for call_id in list(qs.values_list('id', flat=True)[:500]):
        with transaction.atomic():
            call = (
                Call.objects.select_for_update(of=('self',))
                .select_related('caller', 'callee', 'conversation')
                .filter(id=call_id)
                .filter(_stale_q(now))
                .first()
            )
            if call is None or call.status not in LIVE_STATUSES:
                continue
            close_call(call, 'missed' if call.status == 'ringing' else 'ended')
            closed += 1
    return closed + expire_stale_group_calls(user_ids=user_ids, now=now)


def supersede_own_calls(user, now=None, exclude_call_id=None):
    """[user] is placing a new call, so their own leftover calls are orphans.

    The app only lets you place a call when you are not in one, so a live
    row still pointing at you is one this person has walked away from:

    * a call you are still ringing out on        -> cancelled
    * a call ringing *for* you that you ignored  -> rejected (busy)
    * an active call whose heartbeat stopped, or an active call from a
      client that doesn't heartbeat, more than 30s old -> ended

    What is left is an active call with a fresh heartbeat: the person really
    is talking on another device. Returns that call, or None.

    Group calls get the same treatment per person (they leave the call, it
    goes on for the others); [exclude_call_id] is the group call they are
    joining right now.
    """
    from .group_calls import supersede_group_participation
    from .models import Call

    now = now or timezone.now()
    fresh = now - timedelta(seconds=30)
    live = (
        Call.objects.select_for_update(of=('self',))
        .select_related('caller', 'callee', 'conversation')
        .filter(is_group=False, status__in=LIVE_STATUSES)
        .filter(_user_q([user.id]))
    )
    still_live = None
    for call in live:
        if call.status == 'ringing':
            close_call(call, 'cancelled' if call.caller_id == user.id else 'rejected')
            continue
        beat = call.last_heartbeat_at or call.answered_at or call.started_at
        if beat and beat >= fresh:
            still_live = call
            continue
        close_call(call, 'ended')
    in_group = supersede_group_participation(user, now, exclude_call_id=exclude_call_id)
    return still_live or in_group


def touch_heartbeat(call_id, user_id=None, now=None):
    """Mark live call [call_id] as still in use. Cheap: at most one UPDATE
    every HEARTBEAT_WRITE_EVERY, and none for calls that aren't live."""
    from .group_calls import touch_participant
    from .models import Call

    now = now or timezone.now()
    if user_id is not None and touch_participant(call_id, user_id, now):
        return 1
    qs = Call.objects.filter(id=call_id, is_group=False, status__in=LIVE_STATUSES).filter(
        models.Q(last_heartbeat_at__isnull=True)
        | models.Q(last_heartbeat_at__lt=now - HEARTBEAT_WRITE_EVERY)
    )
    if user_id is not None:
        qs = qs.filter(_user_q([user_id]))
    return qs.update(last_heartbeat_at=now)
