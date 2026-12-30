"""Banning, unbanning and warning people, support tickets, taking down groups
and statuses, the spam scan, the app's settings, announcements, and the GIFs
and animated reactions for EXI Pop."""
import logging
import secrets
from collections import defaultdict
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from accounts.admin_roles import GROUP_PREFIX
from accounts.models import AdminActivityLog, BlockedUser, UserDevice
from accounts.sessions import close_ended_sockets, end_sessions

from .models import (
    AccountFlag,
    Announcement,
    AppSettings,
    ContentReport,
    DisabledGroup,
    PopMedia,
    SupportTicket,
    TicketReply,
    UserBan,
    UserWarning,
)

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


def banned_users():
    """Accounts closed by staff, not those their owners deactivated."""
    last_log = (
        AdminActivityLog.objects.filter(
            target_user=OuterRef("pk"), action__in=("user_ban", "user_unban")
        )
        .order_by("-created_at", "-id")
        .values("action")[:1]
    )
    return (
        get_user_model().objects.filter(is_active=False)
        .annotate(
            has_open_ban=Exists(
                UserBan.objects.filter(user=OuterRef("pk"), ended_at__isnull=True)
            ),
            # Bans from before there were records.
            last_ban_log=Subquery(last_log),
        )
        .filter(Q(has_open_ban=True) | Q(last_ban_log="user_ban"))
    )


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
    # Banned some other way than from the spam queue: nothing left to check.
    AccountFlag.objects.filter(user=locked, status="pending").update(
        status="resolved", decision="ban", decision_note=reason, decided_by=by, decided_at=now
    )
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


# ---------- Support tickets ----------

def open_ticket(user, *, kind, message, subject="", category=""):
    ticket_id = f"EXI-{secrets.token_hex(4).upper()}"
    while SupportTicket.objects.filter(ticket_id=ticket_id).exists():
        ticket_id = f"EXI-{secrets.token_hex(4).upper()}"
    return SupportTicket.objects.create(
        ticket_id=ticket_id,
        user=user,
        kind=kind,
        message=message[:2000],
        subject=subject[:200],
        category=category[:50],
    )


@transaction.atomic
def reply_to_ticket(ticket, *, by, message, from_staff, close=False):
    """Add a reply. A staff one answers the ticket (or closes it) and tells
    the user; the user's own puts it back in the queue."""
    ticket = SupportTicket.objects.select_for_update(of=("self",)).select_related("user").get(
        pk=ticket.pk
    )
    TicketReply.objects.create(ticket=ticket, author=by, from_staff=from_staff, message=message)
    ticket.status = ("closed" if close else "answered") if from_staff else "open"
    ticket.save(update_fields=["status", "updated_at"])
    if from_staff:
        from chats.utils import create_notification

        transaction.on_commit(lambda: create_notification(
            recipient=ticket.user,
            notification_type="system",
            title="EXI Support replied",
            body=message[:255],
            data={"type": "support_reply", "ticket_id": ticket.ticket_id},
        ))
    return ticket


# ---------- Taking down groups and statuses ----------

def _group_changed(conversation_id):
    """Members' open apps fetch the group again (its `is_disabled`)."""
    from chats.models import ConversationParticipant
    from chats.utils import broadcast_inbox_event

    try:
        for user_id in ConversationParticipant.objects.filter(
            conversation_id=conversation_id, deleted_at__isnull=True
        ).values_list("user_id", flat=True):
            broadcast_inbox_event(user_id, "group_info_changed", conversation_id)
    except Exception:
        logger.exception("could not tell the members of group %s", conversation_id)


def _end_group_call(conversation_id):
    from chats.group_calls import end_group_call, live_group_call

    try:
        call = live_group_call(conversation_id)
        if call is not None:
            end_group_call(call)
    except Exception:
        logger.exception("could not end the call in disabled group %s", conversation_id)


@transaction.atomic
def disable_group(conversation, *, by, reason):
    """Nobody can send, call or join any more. False when it already was."""
    # The lock a starting call takes too.
    type(conversation).objects.select_for_update().get(pk=conversation.pk)
    if DisabledGroup.objects.filter(conversation=conversation, ended_at__isnull=True).exists():
        return False
    DisabledGroup.objects.create(conversation=conversation, disabled_by=by, reason=reason)

    def tell():
        _end_group_call(conversation.id)
        _group_changed(conversation.id)

    transaction.on_commit(tell)
    return True


@transaction.atomic
def restore_group(conversation_id, *, by):
    """False when the group isn't disabled."""
    ended = DisabledGroup.objects.filter(
        conversation_id=conversation_id, ended_at__isnull=True
    ).update(ended_at=timezone.now(), ended_by=by)
    if ended:
        transaction.on_commit(lambda: _group_changed(conversation_id))
    return bool(ended)


def take_down(report, *, by, reason):
    """Remove what [report] is about. False when it was gone already."""
    if report.kind == "group":
        return disable_group(report.conversation, by=by, reason=reason)
    from accounts.user_preferences import delete_status

    # As its owner would: it leaves everyone's tray at once.
    return report.owner is not None and delete_status(report.status_id, report.owner)[0]


# ---------- Spam scan ----------

# signal: (how many, within how long). Any one of them flags the account.
SPAM_LIMITS = {
    "new_chats": (30, timedelta(days=1)),  # People written to who never answered.
    "reporters": (3, timedelta(days=7)),  # Different people with an open report.
    "blockers": (5, timedelta(days=7)),  # Different people who blocked them.
}


def _spam_events(now):
    """(signal, suspect's id, who or what it counts, when) within the limits."""
    from chats.models import Conversation, Report

    since = {name: now - window for name, (_, window) in SPAM_LIMITS.items()}

    # New chats in which only one of the two has written: that is the suspect.
    sent = Q(messages__is_scheduled=False)
    chats = (
        Conversation.objects.filter(type="direct", created_at__gte=since["new_chats"])
        .annotate(
            writers=Count("messages__sender", filter=sent, distinct=True),
            writer=Min("messages__sender", filter=sent),
        )
        .filter(writers=1)
        .values_list("writer", "id", "created_at")
    )
    for user_id, chat_id, at in chats.iterator():
        yield "new_chats", user_id, chat_id, at

    # Reports already decided have had their say.
    for rows, suspect in (
        (Report.objects.exclude(status="resolved"), "reported_user_id"),
        (ContentReport.objects.filter(status="pending", owner__isnull=False), "owner_id"),
    ):
        for user_id, reporter_id, at in rows.filter(
            created_at__gte=since["reporters"]
        ).values_list(suspect, "reporter_id", "created_at"):
            yield "reporters", user_id, reporter_id, at

    for user_id, blocker_id, at in BlockedUser.objects.filter(
        created_at__gte=since["blockers"]
    ).values_list("blocked_id", "blocker_id", "created_at"):
        yield "blockers", user_id, blocker_id, at


def _last_looked_at():
    """When staff last decided about each person. What happened before that
    must not flag them again."""
    since = timezone.now() - max(window for _, window in SPAM_LIMITS.values())
    seen = {}
    for rows, when in (
        (AccountFlag.objects.filter(status="resolved"), "decided_at"),
        (UserBan.objects.all(), "created_at"),
        (UserWarning.objects.all(), "created_at"),
    ):
        recent = rows.filter(**{f"{when}__gte": since}).order_by()
        for user_id, at in recent.values_list("user").annotate(Max(when)):
            seen[user_id] = max(at, seen.get(user_id, at))
    return seen


def flag_suspicious_accounts():
    """Flag who is over a limit, or refresh the flag they have. Returns how
    many are new."""
    looked_at = _last_looked_at()
    found = defaultdict(lambda: defaultdict(set))
    for signal, user_id, what, at in _spam_events(timezone.now()):
        if user_id not in looked_at or at > looked_at[user_id]:
            found[user_id][signal].add(what)
    suspects = {}
    for user_id, signals in found.items():
        counts = {name: len(signals.get(name, ())) for name in SPAM_LIMITS}
        if any(counts[name] >= limit for name, (limit, _) in SPAM_LIMITS.items()):
            suspects[user_id] = counts

    # Not staff, and nobody whose account is closed already.
    users = get_user_model().objects.filter(
        pk__in=suspects, is_active=True, is_staff=False, is_superuser=False
    ).exclude(groups__name__startswith=GROUP_PREFIX)
    new = 0
    for user_id in list(users.values_list("pk", flat=True)):
        counts = suspects[user_id]
        flag, created = AccountFlag.objects.get_or_create(
            user_id=user_id, status="pending", defaults={"signals": counts}
        )
        new += created
        highest = {name: max(n, flag.signals.get(name, 0)) for name, n in counts.items()}
        if highest != flag.signals:
            # Only while still pending: it may have been decided just now.
            AccountFlag.objects.filter(pk=flag.pk, status="pending").update(signals=highest)
    return new


# ---------- App settings ----------

SETTINGS_KEY = "admin:app_settings"
SETTINGS_FIELDS = (
    "maintenance_mode", "maintenance_message",
    "min_android_version", "min_ios_version", "force_update",
    "registrations_enabled", "business_registration_enabled",
    "voice_calls_enabled", "video_calls_enabled", "assistant_enabled",
)

# What someone is told when they use a feature that is switched off.
SWITCHED_OFF = {
    "registrations_enabled": "New accounts can't be made right now.",
    "business_registration_enabled": "New business accounts can't be made right now.",
    "voice_calls_enabled": "Voice calls are not available right now.",
    "video_calls_enabled": "Video calls are not available right now.",
    "assistant_enabled": "EXI AI is not available right now.",
}


def app_settings():
    """The settings as a dict. Kept for 30 seconds, as every request asks."""
    values = cache.get(SETTINGS_KEY)
    if values is None:
        row = None
        try:
            with transaction.atomic():
                row = AppSettings.objects.first()
        except DatabaseError:
            # Every request comes through here: a missing table must not take
            # the whole app down.
            logger.exception("could not read the app settings; using the defaults")
        row = row or AppSettings()
        values = {name: getattr(row, name) for name in SETTINGS_FIELDS}
        cache.set(SETTINGS_KEY, values, 30)
    return values


def _off(switch):
    return {"detail": SWITCHED_OFF[switch], "code": "feature_disabled", "feature": switch}


def refuse_if_off(switch):
    """None while the feature is on, else the 403."""
    if app_settings()[switch]:
        return None
    return Response(_off(switch), status=status.HTTP_403_FORBIDDEN)


class AppSettingsMiddleware:
    """Maintenance mode for the whole API, and the switch for EXI AI."""

    # What works during maintenance: the admin panel (its login's SMS code
    # too), the app asking what is going on, and LiveKit closing calls.
    ALWAYS_OPEN = (
        "/api/admin/", "/api/app/config/", "/api/auth/login/send-otp/",
        "/api/calls/livekit/webhook/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path.startswith("/api/") and not path.startswith(self.ALWAYS_OPEN):
            config = app_settings()
            if config["maintenance_mode"]:
                return JsonResponse(
                    {"detail": config["maintenance_message"], "code": "maintenance"}, status=503
                )
            if path.startswith("/api/assist/") and not config["assistant_enabled"]:
                return JsonResponse(_off("assistant_enabled"), status=403)
        return self.get_response(request)


# ---------- Announcements ----------

def audience_of(announcement):
    users = get_user_model().objects.filter(is_active=True)
    if announcement.audience == "business":
        return users.filter(is_business=True)
    if announcement.audience in ("android", "ios"):
        return users.filter(Exists(UserDevice.objects.filter(
            user=OuterRef("pk"), is_active=True, platform=announcement.audience
        )))
    return users


def _send_announcement(announcement):
    from chats.utils import create_notification

    count = 0
    mine = Announcement.objects.filter(pk=announcement.pk, status="sending")
    done_up_to = announcement.last_user_id
    while True:
        batch = list(
            audience_of(announcement).filter(pk__gt=done_up_to).order_by("pk")[:200]
        )
        if not batch:
            mine.filter(last_user_id=done_up_to).update(
                status="sent", finished_at=timezone.now()
            )
            return count
        for user in batch:
            # Claimed first, so nobody is told twice. Not claimed: it was
            # cancelled, or another run is sending it.
            claimed = mine.filter(last_user_id=done_up_to).update(
                last_user_id=user.pk, sent_to=F("sent_to") + 1
            )
            if not claimed:
                return count
            done_up_to = user.pk
            try:
                create_notification(
                    recipient=user,
                    notification_type="system",
                    title=announcement.title,
                    body=announcement.body,
                    data={
                        "type": "announcement",
                        "announcement_id": str(announcement.pk),
                        "kind": announcement.kind,
                    },
                )
                count += 1
            except Exception:
                logger.exception(
                    "announcement %s failed for user %s", announcement.pk, user.pk
                )


def send_due_announcements():
    """Send what is due, and finish what was interrupted. Returns how many
    people were told."""
    Announcement.objects.filter(
        status="scheduled", scheduled_for__lte=timezone.now()
    ).update(status="sending")
    unfinished = Announcement.objects.filter(status="sending").order_by("scheduled_for", "id")
    return sum(_send_announcement(announcement) for announcement in list(unfinished))


# ---------- GIFs and animated reactions for EXI Pop ----------

POP_MEDIA_KEY = "admin:pop_media"


def _pop_media():
    """{id: its details}, hidden ones too: old messages still show them. One
    read for a whole page of messages."""
    items = cache.get(POP_MEDIA_KEY)
    if items is None:
        fields = ("id", "kind", "name", "file_type", "width", "height", "file", "is_active")
        items = {row["id"]: row for row in PopMedia.objects.values(*fields)}
        cache.set(POP_MEDIA_KEY, items, 60)
    return items


def pop_media_changed():
    transaction.on_commit(lambda: cache.delete(POP_MEDIA_KEY))


def can_send_pop_media(media_id):
    return PopMedia.objects.filter(pk=media_id, is_active=True).exists()


def pop_media_payload(media_id, request=None):
    """What a message with this GIF or reaction shows. None when it was
    deleted: the app then plays the message's `pop_type` instead."""
    from exi_chat_backend.media_storage import media_url

    row = _pop_media().get(media_id) if isinstance(media_id, int) else None
    if row is None:
        return None
    return {
        **{key: row[key] for key in ("id", "kind", "name", "file_type", "width", "height")},
        "url": media_url(row["file"], request),
    }
