"""Banning, unbanning and warning people."""
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import AdminActivityLog, UserDevice
from accounts.sessions import close_ended_sockets, end_sessions

from .models import UserBan, UserWarning

logger = logging.getLogger(__name__)


def _lock(user):
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def open_ban(user):
    return UserBan.objects.filter(user=user, ended_at__isnull=True).first()


def _banned_before_records(user):
    """Banned when bans were only noted in the activity log."""
    last = (
        AdminActivityLog.objects.filter(target_user=user, action__in=("user_ban", "user_unban"))
        .order_by("-created_at", "-id")
        .first()
    )
    return last is not None and last.action == "user_ban"


def end_live_calls(user):
    """Take [user] out of any call, ringing or going on. A 1:1 call ends; a
    group call goes on for the others."""
    from chats.call_lifecycle import LIVE_STATUSES, close_call
    from chats.group_calls import leave_group_call
    from chats.models import Call, CallParticipant

    mine = Q(caller=user) | Q(callee=user)
    live = Call.objects.filter(is_group=False, status__in=LIVE_STATUSES)
    for call_id in list(live.filter(mine).values_list("id", flat=True)):
        with transaction.atomic():
            call = (
                Call.objects.select_for_update(of=("self",))
                .select_related("caller", "callee", "conversation")
                .filter(id=call_id, is_group=False, status__in=LIVE_STATUSES)
                .first()
            )
            if call is None:
                continue
            if call.status == "active":
                close_call(call, "ended")
            else:
                close_call(call, "cancelled" if call.caller_id == user.id else "rejected")

    parts = CallParticipant.objects.filter(
        user=user, state__in=("ringing", "joined"), call__status__in=LIVE_STATUSES
    ).select_related("call")
    for part in list(parts):
        leave_group_call(part.call, user)


def _disconnect(user):
    """After the ban is saved: nothing that goes wrong here may undo it."""
    try:
        end_live_calls(user)
    except Exception:
        logger.exception("could not end the calls of banned user %s", user.id)
    close_ended_sockets(user.id)


@transaction.atomic
def ban_user(user, *, by, reason, hours=None, report=None):
    """Close the account for [hours], or for good. Replaces a running ban."""
    locked = _lock(user)
    now = timezone.now()
    old = open_ban(locked)
    if old is not None:
        reopens = old.reopens_account
        old.ended_at, old.ended_by = now, by
        old.save(update_fields=["ended_at", "ended_by"])
    else:
        reopens = locked.is_active or _banned_before_records(locked)
    ban = UserBan.objects.create(
        user=locked,
        reason=reason,
        issued_by=by,
        report=report,
        expires_at=now + timedelta(hours=hours) if hours else None,
        reopens_account=reopens,
    )
    locked.is_active = False
    locked.is_online = False
    locked.last_seen = now
    locked.token_version += 1
    locked.save(update_fields=["is_active", "is_online", "last_seen", "token_version"])
    end_sessions(UserDevice.objects.filter(user=locked))
    transaction.on_commit(lambda: _disconnect(locked))
    user.refresh_from_db()
    return ban


@transaction.atomic
def unban_user(user, *, by):
    """End the ban. False when there is none: a closed account is then one
    its owner deactivated, which isn't staff's to open."""
    locked = _lock(user)
    ban = open_ban(locked)
    if ban is None:
        if locked.is_active or not _banned_before_records(locked):
            return False
        reopens = True
    else:
        reopens = ban.reopens_account
        ban.ended_at, ban.ended_by = timezone.now(), by
        ban.save(update_fields=["ended_at", "ended_by"])
    if reopens:
        locked.is_active = True
        locked.save(update_fields=["is_active"])
    user.refresh_from_db()
    return True


def end_expired_bans(user=None):
    """End bans whose time is up (everyone's, or [user]'s). Returns how many."""
    due = UserBan.objects.filter(ended_at__isnull=True, expires_at__lte=timezone.now())
    if user is not None:
        due = due.filter(user=user)
    count = 0
    for ban_id in list(due.values_list("id", flat=True)):
        with transaction.atomic():
            ban = (
                UserBan.objects.select_for_update()
                .filter(id=ban_id, ended_at__isnull=True)
                .first()
            )
            if ban is None:
                continue
            ban.ended_at = ban.expires_at
            ban.save(update_fields=["ended_at"])
            if ban.reopens_account:
                get_user_model().objects.filter(pk=ban.user_id).update(is_active=True)
            count += 1
    return count


def warn_user(user, *, by, reason, report=None):
    from chats.utils import create_notification

    warning = UserWarning.objects.create(user=user, issued_by=by, reason=reason, report=report)
    transaction.on_commit(lambda: create_notification(
        recipient=user,
        notification_type="system",
        title="Warning from EXI",
        body=reason,
        data={"type": "admin_warning", "warning_id": str(warning.id)},
    ))
    return warning
