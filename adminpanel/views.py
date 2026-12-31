"""The admin panel's views, then the few the mobile app calls.

Users, reports, analytics and the activity log are in accounts/views.py
("Module 10"); the admin login and staff roles in accounts/admin_auth.py.
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import TruncDate
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import business_card
from accounts.admin_auth import LOGIN_FAILED, SESSION
from accounts.admin_roles import AdminPermission, can, refuse_target
from accounts.models import AdminActivityLog, OTPVerification, normalize_phone
from accounts.serializers import (
    AdminActivityLogSerializer,
    DeviceSerializer,
    SendOTPSerializer,
)
from accounts.user_preferences import get_section_preferences
from accounts.utils import log_admin_action, throttle_request
from chats.models import Call, CallParticipant, ConversationParticipant, Message, Report
from exi_chat_backend.media_storage import media_url

from .models import (
    AccountFlag,
    Announcement,
    AppSettings,
    BanAppeal,
    ContentReport,
    DisabledGroup,
    PopMedia,
    ReportEvidence,
    SupportTicket,
    UserBan,
    UserWarning,
)
from .serializers import (
    AccountFlagSerializer,
    AdminPopMediaSerializer,
    AdminTicketSerializer,
    AnnouncementSerializer,
    AppSettingsSerializer,
    AppealDecisionSerializer,
    AppealSerializer,
    BanSerializer,
    ContentDecisionSerializer,
    ContentReportInputSerializer,
    ContentReportSerializer,
    DisabledGroupSerializer,
    EvidenceInputSerializer,
    FlagDecisionSerializer,
    GroupReportInputSerializer,
    PopMediaSerializer,
    TicketReplyInputSerializer,
    TicketSerializer,
    TicketStatusSerializer,
    WarningSerializer,
    person,
    public_ban,
    ticket_replies,
)
from .services import (
    SETTINGS_KEY,
    app_settings,
    audience_of,
    ban_user,
    banned_users,
    end_expired_bans,
    open_ban,
    pop_media_changed,
    reply_to_ticket,
    restore_group,
    take_down,
    unban_user,
    warn_user,
)

User = get_user_model()

_BAN_PEOPLE = ("user", "issued_by", "ended_by")

# Whose midnight "today" starts at.
DAY_ZONE = ZoneInfo("Asia/Kolkata")
CHART_DAYS = 7
BUSINESS_COUNT_SECONDS = 60


class AdminPagination(PageNumberPagination):
    """{"count", "next", "previous", "results"}; ?page= and ?page_size=."""

    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


# ---------- Dashboard ----------

def _business_counts():
    """Verification lives in each owner's preferences file, so counting reads
    them all: done at most once a minute."""
    counts = cache.get("admin:business_counts")
    if counts is None:
        counts = {"verified": 0, "waiting": 0}
        owners = User.objects.filter(is_business=True, is_active=True)
        for user_id in owners.values_list("id", flat=True):
            prefs = get_section_preferences(user_id, "business") or {}
            if business_card.is_verified(prefs):
                counts["verified"] += 1
            elif (
                business_card.verification_status_of(prefs)
                == business_card.VERIFICATION_UNDER_REVIEW
            ):
                counts["waiting"] += 1
        cache.set("admin:business_counts", counts, BUSINESS_COUNT_SECONDS)
    return counts


def _activity(first_day):
    """People who sent a message or took part in a call, by day. (Only the
    latest time someone opened the app is kept, so past days can't count
    those who just looked.)"""
    since = datetime.combine(first_day, time.min, DAY_ZONE)
    sources = (
        (Message.objects.filter(is_scheduled=False), "created_at", "sender_id"),
        (Call.objects.all(), "started_at", "caller_id"),
        (Call.objects.filter(callee__isnull=False), "answered_at", "callee_id"),
        (CallParticipant.objects.all(), "joined_at", "user_id"),
    )
    people = {first_day + timedelta(days=n): set() for n in range(CHART_DAYS)}
    for rows, when, who in sources:
        pairs = (
            rows.filter(**{f"{when}__gte": since})
            .order_by()
            .annotate(day=TruncDate(when, tzinfo=DAY_ZONE))
            .values_list("day", who)
            .distinct()
        )
        for day, user_id in pairs:
            if day in people:
                people[day].add(user_id)
    return [
        {"day": day.isoformat(), "label": day.strftime("%a"), "active_users": len(ids)}
        for day, ids in people.items()
    ]


class DashboardView(APIView):
    """GET /api/admin/dashboard/ — the cards and the week's activity chart."""
    permission_classes = [AdminPermission]
    admin_permission = "dashboard.view"

    def get(self, request):
        users = User.objects
        today = timezone.now().astimezone(DAY_ZONE).date()
        midnight = datetime.combine(today, time.min, DAY_ZONE)
        business = _business_counts()
        return Response({
            "cards": {
                "total_users": users.count(),
                "active_users_today": users.filter(is_active=True)
                .filter(Q(is_online=True) | Q(last_seen__gte=midnight))
                .count(),
                "new_registrations_today": users.filter(date_joined__gte=midnight).count(),
                "pending_reports": Report.objects.filter(status="pending").count(),
                "banned_accounts": banned_users().count(),
                "active_calls": Call.objects.filter(status="active").count(),
                "verified_businesses": business["verified"],
                "support_tickets": SupportTicket.objects.filter(status="open").count(),
            },
            "needs_attention": {
                "pending_appeals": BanAppeal.objects.filter(
                    status="pending", ban__ended_at__isnull=True
                ).count(),
                "pending_businesses": business["waiting"],
                "pending_content_reports": ContentReport.objects.filter(
                    status="pending"
                ).count(),
                "flagged_accounts": AccountFlag.objects.filter(status="pending").count(),
                "failed_admin_logins_today": AdminActivityLog.objects.filter(
                    target_type=LOGIN_FAILED, created_at__gte=midnight
                ).count(),
            },
            "today": {
                "bans": UserBan.objects.filter(created_at__gte=midnight).count(),
                "warnings": UserWarning.objects.filter(created_at__gte=midnight).count(),
            },
            "user_activity": _activity(today - timedelta(days=CHART_DAYS - 1)),
            "timezone": DAY_ZONE.key,
            "generated_at": timezone.now(),
        })


# ---------- Users, business, security log, appeals ----------

class _OfUserView(generics.ListAPIView):
    permission_classes = [AdminPermission]
    admin_permission = "users.view"
    pagination_class = AdminPagination

    def owner(self):
        return get_object_or_404(User, pk=self.kwargs["user_id"])


class UserDevicesView(_OfUserView):
    """GET /api/admin/users/<id>/devices/"""
    serializer_class = DeviceSerializer

    def get_queryset(self):
        return self.owner().devices.order_by("-last_active", "-id")


class UserBansView(_OfUserView):
    """GET /api/admin/users/<id>/bans/ — newest first."""
    serializer_class = BanSerializer

    def get_queryset(self):
        return UserBan.objects.filter(user=self.owner()).select_related(*_BAN_PEOPLE)


class UserWarningsView(_OfUserView):
    """GET /api/admin/users/<id>/warnings/"""
    serializer_class = WarningSerializer

    def get_queryset(self):
        return UserWarning.objects.filter(user=self.owner()).select_related("issued_by")


class SecurityLogView(generics.ListAPIView):
    """GET /api/admin/security-logs/?failed=true — logins to the admin panel,
    refused ones included."""
    permission_classes = [AdminPermission]
    admin_permission = "audit.view"
    pagination_class = AdminPagination
    serializer_class = AdminActivityLogSerializer

    def get_queryset(self):
        failed_only = self.request.query_params.get("failed") in ("true", "1")
        kinds = (LOGIN_FAILED,) if failed_only else (LOGIN_FAILED, SESSION)
        return (
            AdminActivityLog.objects.filter(target_type__in=kinds)
            .select_related("actor", "target_user")
            .order_by("-created_at", "-id")
        )


class BusinessVerificationListView(APIView):
    """GET /api/admin/business/verifications/?status=under_review — longest
    waiting first. `status` may also be verified, rejected or not_submitted.

    Applications are kept in each owner's preferences file, not in a table,
    so this reads every business's."""
    permission_classes = [AdminPermission]
    admin_permission = "business.verify"

    def get(self, request):
        wanted = request.query_params.get("status") or business_card.VERIFICATION_UNDER_REVIEW
        rows = []
        for user in User.objects.filter(is_business=True, is_active=True):
            prefs = get_section_preferences(user.id, "business") or {}
            if business_card.verification_status_of(prefs) != wanted:
                continue
            onboarding = prefs.get("onboarding") or {}
            rows.append({
                "user": person(user),
                "business_name": user.business_name,
                "business_type": (onboarding.get("verification") or {}).get("business_type", ""),
                "verification_status": wanted,
                "submitted_at": onboarding.get("submitted_at"),
            })
        rows.sort(key=lambda row: row["submitted_at"] or "")
        pages = AdminPagination()
        return pages.get_paginated_response(pages.paginate_queryset(rows, request, view=self))


class BusinessVerificationDetailView(APIView):
    """GET /api/admin/business/verifications/<user_id>/ — the application,
    with its proof document. Decide with POST /api/business/<user_id>/verification/."""
    permission_classes = [AdminPermission]
    admin_permission = "business.verify"

    def get(self, request, user_id):
        from accounts.views import _format_onboarding_response, _get_onboarding_state

        user = get_object_or_404(User, pk=user_id, is_business=True)
        data = _format_onboarding_response(user, _get_onboarding_state(user), request=request)
        data.pop("choices")
        # Holds a PAN and identity papers: note who looked.
        log_admin_action(
            request,
            action="other",
            summary=f"Viewed business application of {user.exi_id}",
            target_user=user,
            target_type="business",
            target_id=user.id,
        )
        return Response({"user": person(user), **data})


class AppealListView(generics.ListAPIView):
    """GET /api/admin/appeals/?status=pending — longest waiting first."""
    permission_classes = [AdminPermission]
    admin_permission = "users.ban"
    pagination_class = AdminPagination
    serializer_class = AppealSerializer

    def get_queryset(self):
        qs = BanAppeal.objects.select_related(
            "decided_by", *(f"ban__{name}" for name in _BAN_PEOPLE)
        )
        wanted = self.request.query_params.get("status")
        return qs.filter(status=wanted) if wanted in dict(BanAppeal.STATUSES) else qs


class AppealDecisionView(APIView):
    """POST /api/admin/appeals/<id>/decision/  {"decision": "accept" | "reject", "note"}

    Accepting ends the ban."""
    permission_classes = [AdminPermission]
    admin_permission = "users.ban"

    @transaction.atomic
    def post(self, request, appeal_id):
        serializer = AppealDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        accept = serializer.validated_data["decision"] == "accept"

        appeal = get_object_or_404(BanAppeal.objects.select_for_update(), pk=appeal_id)
        user = appeal.ban.user
        refused = refuse_target(request.user, user)
        if refused is not None:
            return refused
        if appeal.status != "pending":
            return Response(
                {"detail": "This appeal was already decided."}, status=status.HTTP_409_CONFLICT
            )
        if appeal.ban.ended_at is not None:
            return Response(
                {"detail": "This ban has already ended."}, status=status.HTTP_409_CONFLICT
            )
        appeal.status = "accepted" if accept else "rejected"
        appeal.note = serializer.validated_data.get("note", "")
        appeal.decided_by = request.user
        appeal.decided_at = timezone.now()
        appeal.save()
        if accept:
            unban_user(user, by=request.user)
        log_admin_action(
            request,
            action="user_unban" if accept else "moderation_action",
            summary=f"Appeal of {user.exi_id} {appeal.status}",
            target_user=user,
            target_type="appeal",
            target_id=appeal.id,
            metadata={"ban_id": appeal.ban_id, "note": appeal.note},
        )
        appeal.refresh_from_db()
        return Response(AppealSerializer(appeal).data)


# ---------- Support tickets ----------

def _admin_ticket(ticket):
    return {**AdminTicketSerializer(ticket).data, "replies": ticket_replies(ticket, for_staff=True)}


class TicketListView(generics.ListAPIView):
    """GET /api/admin/tickets/?status=open&kind=problem&q=EXI-1A2B — longest
    waiting first."""
    permission_classes = [AdminPermission]
    admin_permission = "tickets.manage"
    pagination_class = AdminPagination
    serializer_class = AdminTicketSerializer

    def get_queryset(self):
        qs = SupportTicket.objects.select_related("user")
        params = self.request.query_params
        if params.get("status") in dict(SupportTicket.STATUSES):
            qs = qs.filter(status=params["status"])
        if params.get("kind") in dict(SupportTicket.KINDS):
            qs = qs.filter(kind=params["kind"])
        q = (params.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(ticket_id__icontains=q) | Q(subject__icontains=q)
                | Q(user__exi_id__icontains=q) | Q(user__phone__icontains=q)
            )
        return qs


class TicketDetailView(APIView):
    """
    GET   /api/admin/tickets/<ticket_id>/ — with its replies
    PATCH /api/admin/tickets/<ticket_id>/  {"status": "closed" | "open"}
    """
    permission_classes = [AdminPermission]
    admin_permission = "tickets.manage"

    def get(self, request, ticket_id):
        ticket = get_object_or_404(
            SupportTicket.objects.select_related("user"), ticket_id=ticket_id
        )
        return Response(_admin_ticket(ticket))

    @transaction.atomic
    def patch(self, request, ticket_id):
        serializer = TicketStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ticket = get_object_or_404(
            SupportTicket.objects.select_for_update(of=("self",)).select_related("user"),
            ticket_id=ticket_id,
        )
        old, ticket.status = ticket.status, serializer.validated_data["status"]
        if old != ticket.status:
            ticket.save(update_fields=["status", "updated_at"])
            _log_ticket(request, ticket, f"{old} → {ticket.status}")
        return Response(_admin_ticket(ticket))


class TicketReplyView(APIView):
    """POST /api/admin/tickets/<ticket_id>/reply/  {"message", "close": false}

    The user gets it as a notification."""
    permission_classes = [AdminPermission]
    admin_permission = "tickets.manage"

    def post(self, request, ticket_id):
        serializer = TicketReplyInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ticket = reply_to_ticket(
            get_object_or_404(SupportTicket, ticket_id=ticket_id),
            by=request.user, from_staff=True, **serializer.validated_data,
        )
        _log_ticket(request, ticket, "replied and closed" if ticket.status == "closed" else "replied")
        return Response(_admin_ticket(ticket), status=status.HTTP_201_CREATED)


def _log_ticket(request, ticket, what):
    log_admin_action(
        request,
        action="other",
        summary=f"Ticket {ticket.ticket_id}: {what}",
        target_user=ticket.user,
        target_type="ticket",
        target_id=ticket.ticket_id,
    )


# ---------- Reported groups and statuses ----------

_REPORT_PEOPLE = ("reporter", "owner", "decided_by")


def _group_now(report):
    from chats.group_views import _get_group_meta
    from chats.utils import group_is_disabled

    meta = _get_group_meta(report.conversation_id) or {}
    return {
        "name": meta.get("name", ""),
        "description": meta.get("description", ""),
        "icon": meta.get("icon", ""),
        "owner": person(User.objects.filter(pk=meta.get("owner_id")).first()),
        "member_count": ConversationParticipant.objects.filter(
            conversation_id=report.conversation_id, deleted_at__isnull=True
        ).count(),
        "created_at": report.conversation.created_at,
        "is_disabled": group_is_disabled(report.conversation_id),
    }


def _content_report(report, request):
    """A report in full: as it was when reported, and as it is now."""
    shot = dict(report.snapshot)
    if report.kind == "group":
        now = _group_now(report)
    else:
        from accounts.user_preferences import get_status_by_id

        now = {"is_live": get_status_by_id(report.status_id)[0] is not None}
        path = shot.pop("media_path", "")
        if path:
            shot["media_url"] = media_url(path, request)
    owner = report.owner
    return {
        **ContentReportSerializer(report).data,
        "reported_content": shot,
        "now": now,
        "other_reports": ContentReportSerializer(
            report.same_target().exclude(pk=report.pk)
            .select_related(*_REPORT_PEOPLE).order_by("-created_at", "-id")[:50],
            many=True,
        ).data,
        "owner_previous_bans": owner.bans.count() if owner else 0,
        "owner_previous_warnings": owner.warnings_received.count() if owner else 0,
    }


class ContentReportListView(generics.ListAPIView):
    """GET /api/admin/content-reports/?kind=group&status=pending&reason=spam —
    longest waiting first."""
    permission_classes = [AdminPermission]
    admin_permission = "reports.view"
    pagination_class = AdminPagination
    serializer_class = ContentReportSerializer

    def get_queryset(self):
        qs = ContentReport.objects.select_related(*_REPORT_PEOPLE)
        for field, choices in (
            ("kind", ContentReport.KINDS),
            ("status", ContentReport.STATUSES),
            ("reason", ContentReport.REASONS),
        ):
            wanted = self.request.query_params.get(field)
            if wanted in dict(choices):
                qs = qs.filter(**{field: wanted})
        return qs


class ContentReportDetailView(APIView):
    """GET /api/admin/content-reports/<id>/"""
    permission_classes = [AdminPermission]
    admin_permission = "reports.view"

    def get(self, request, report_id):
        report = get_object_or_404(
            ContentReport.objects.select_related("conversation", *_REPORT_PEOPLE), pk=report_id
        )
        # Someone's private content: note who looked.
        log_admin_action(
            request,
            action="other",
            summary=f"Viewed {report.kind} report {report.id}",
            target_user=report.owner,
            target_type="content_report",
            target_id=report.id,
        )
        return Response(_content_report(report, request))


class ContentReportDecisionView(APIView):
    """
    POST /api/admin/content-reports/<id>/decision/
    {"action": "dismiss" | "warn" | "remove" | "ban", "reason", "hours"}

    warn    the owner is warned, the content stays
    remove  the content is taken down and the owner warned
    ban     the content is taken down and the owner banned

    Settles every pending report about the same group or status.
    """
    permission_classes = [AdminPermission]
    admin_permission = "reports.manage"

    @transaction.atomic
    def post(self, request, report_id):
        serializer = ContentDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        reason = serializer.validated_data["reason"]
        hours = serializer.validated_data.get("hours")

        report = get_object_or_404(ContentReport, pk=report_id)
        # Locked together, so of two moderators deciding at once, even through
        # different reports, the second waits here and finds them settled.
        settled = list(
            report.same_target().filter(status="pending").order_by("id")
            .select_for_update().values_list("id", flat=True)
        )
        if report.id not in settled:
            return Response(
                {"detail": "This report was already decided."}, status=status.HTTP_409_CONFLICT
            )

        # Before anything is saved: a refused decision changes nothing.
        owner = report.owner
        if action != "dismiss":
            if action == "ban" and not can(request.user, "users.ban"):
                return Response(
                    {"detail": "You cannot ban accounts."}, status=status.HTTP_403_FORBIDDEN
                )
            if owner is None and action != "remove":
                raise ValidationError({"action": "The owner's account no longer exists."})
            if owner == request.user:
                raise ValidationError({"action": "You cannot decide on your own content."})
            refused = refuse_target(request.user, owner) if owner else None
            if refused is not None:
                return refused

        ContentReport.objects.filter(id__in=settled).update(
            status="resolved", decision=action, decision_note=reason,
            decided_by=request.user, decided_at=timezone.now(),
        )
        if action == "ban":
            ban_user(owner, by=request.user, reason=reason, hours=hours)
        elif action != "dismiss" and owner is not None:
            warn_user(owner, by=request.user, reason=reason)
        log_admin_action(
            request,
            action={"dismiss": "report_dismiss", "ban": "user_ban"}.get(action, "report_resolve"),
            summary=f"{report.kind.capitalize()} report {report.id}: {action}",
            target_user=owner,
            target_type="content_report",
            target_id=report.id,
            metadata={"reason": reason, "hours": hours, "settled_reports": settled},
        )
        # Last: a status leaves its file at once, which a rollback can't undo.
        if action in ("remove", "ban"):
            take_down(report, by=request.user, reason=reason)

        report = ContentReport.objects.select_related("conversation", *_REPORT_PEOPLE).get(
            pk=report.pk
        )
        return Response(_content_report(report, request))


class DisabledGroupListView(generics.ListAPIView):
    """GET /api/admin/groups/disabled/ — newest first."""
    permission_classes = [AdminPermission]
    admin_permission = "reports.view"
    pagination_class = AdminPagination
    serializer_class = DisabledGroupSerializer

    def get_queryset(self):
        return DisabledGroup.objects.filter(ended_at__isnull=True).select_related("disabled_by")


class RestoreGroupView(APIView):
    """POST /api/admin/groups/<group_id>/restore/"""
    permission_classes = [AdminPermission]
    admin_permission = "reports.manage"

    @transaction.atomic
    def post(self, request, group_id):
        if not restore_group(group_id, by=request.user):
            return Response(
                {"detail": "This group is not disabled."}, status=status.HTTP_409_CONFLICT
            )
        log_admin_action(
            request,
            action="moderation_action",
            summary=f"Restored group {group_id}",
            target_type="group",
            target_id=group_id,
        )
        return Response({"group_id": str(group_id), "is_disabled": False})


# ---------- Suspicious accounts ----------

def _account_flag(flag):
    user = flag.user
    reports = Report.objects.filter(reported_user=user).order_by("-created_at")[:20]
    return {
        **AccountFlagSerializer(flag).data,
        "account": {
            "is_active": user.is_active,
            "is_business": user.is_business,
            "joined_at": user.date_joined,
            "previous_bans": user.bans.count(),
            "previous_warnings": user.warnings_received.count(),
        },
        # Open one with GET /api/admin/reports/<id>/.
        "recent_reports": [
            {"id": str(r.id), "reason": r.reason, "status": r.status, "created_at": r.created_at}
            for r in reports
        ],
    }


class AccountFlagListView(generics.ListAPIView):
    """GET /api/admin/flags/?status=pending — accounts the spam scan (the
    flag_suspicious_accounts command) found, longest waiting first."""
    permission_classes = [AdminPermission]
    admin_permission = "reports.view"
    pagination_class = AdminPagination
    serializer_class = AccountFlagSerializer

    def get_queryset(self):
        qs = AccountFlag.objects.select_related("user", "decided_by")
        wanted = self.request.query_params.get("status")
        return qs.filter(status=wanted) if wanted in dict(AccountFlag.STATUSES) else qs


class AccountFlagDetailView(APIView):
    """GET /api/admin/flags/<id>/"""
    permission_classes = [AdminPermission]
    admin_permission = "reports.view"

    def get(self, request, flag_id):
        return Response(_account_flag(get_object_or_404(
            AccountFlag.objects.select_related("user", "decided_by"), pk=flag_id
        )))


class AccountFlagDecisionView(APIView):
    """POST /api/admin/flags/<id>/decision/
    {"action": "dismiss" | "warn" | "ban", "reason", "hours"}"""
    permission_classes = [AdminPermission]
    admin_permission = "reports.manage"

    @transaction.atomic
    def post(self, request, flag_id):
        serializer = FlagDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        reason = serializer.validated_data["reason"]
        hours = serializer.validated_data.get("hours")

        user = get_object_or_404(AccountFlag, pk=flag_id).user
        # The person before the flag, the order a ban made elsewhere takes them.
        User.objects.select_for_update().get(pk=user.pk)
        flag = AccountFlag.objects.select_for_update().get(pk=flag_id)
        if flag.status != "pending":
            return Response(
                {"detail": "This account was already checked."}, status=status.HTTP_409_CONFLICT
            )
        if action == "ban" and not can(request.user, "users.ban"):
            return Response(
                {"detail": "You cannot ban accounts."}, status=status.HTTP_403_FORBIDDEN
            )
        # Someone may have joined the staff since.
        refused = refuse_target(request.user, user) if action != "dismiss" else None
        if refused is not None:
            return refused

        flag.status, flag.decision, flag.decision_note = "resolved", action, reason
        flag.decided_by, flag.decided_at = request.user, timezone.now()
        flag.save()
        if action == "ban":
            ban_user(user, by=request.user, reason=reason, hours=hours)
        elif action == "warn":
            warn_user(user, by=request.user, reason=reason)
        log_admin_action(
            request,
            action="user_ban" if action == "ban" else "moderation_action",
            summary=f"Flagged account {user.exi_id}: {action}",
            target_user=user,
            target_type="account_flag",
            target_id=flag.id,
            metadata={"reason": reason, "hours": hours, "signals": flag.signals},
        )
        return Response(_account_flag(
            AccountFlag.objects.select_related("user", "decided_by").get(pk=flag.pk)
        ))


# ---------- App settings and announcements ----------

class AppSettingsView(APIView):
    """GET, PATCH /api/admin/app-settings/ — send only what changes."""
    permission_classes = [AdminPermission]
    admin_permission = "settings.manage"

    def get(self, request):
        return Response(AppSettingsSerializer(AppSettings.objects.first() or AppSettings()).data)

    @transaction.atomic
    def patch(self, request):
        AppSettings.objects.get_or_create(pk=1)
        row = AppSettings.objects.select_for_update().get(pk=1)
        serializer = AppSettingsSerializer(row, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changes = {
            name: {"from": getattr(row, name), "to": value}
            for name, value in serializer.validated_data.items()
            if getattr(row, name) != value
        }
        if changes:
            serializer.save(updated_by=request.user)
            transaction.on_commit(lambda: cache.delete(SETTINGS_KEY))
            log_admin_action(
                request,
                action="other",
                summary=f"Changed app settings: {', '.join(changes)}"[:255],
                target_type="app_settings",
                metadata=changes,
            )
        return Response(serializer.data)


class AnnouncementListView(generics.ListCreateAPIView):
    """
    GET  /api/admin/announcements/?status=sent — newest first
    POST /api/admin/announcements/
         {"title", "body", "kind", "audience", "scheduled_for"}

    The send_announcements command sends it once it is due.
    """
    permission_classes = [AdminPermission]
    admin_permission = "announcements.manage"
    pagination_class = AdminPagination
    serializer_class = AnnouncementSerializer

    def get_queryset(self):
        qs = Announcement.objects.select_related("created_by")
        wanted = self.request.query_params.get("status")
        return qs.filter(status=wanted) if wanted in dict(Announcement.STATUSES) else qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        row = serializer.save(
            created_by=request.user,
            scheduled_for=serializer.validated_data.get("scheduled_for") or timezone.now(),
        )
        _log_announcement(request, row, "created")
        return Response(_announcement(row), status=status.HTTP_201_CREATED)


def _announcement(row):
    return {**AnnouncementSerializer(row).data, "audience_size": audience_of(row).count()}


def _log_announcement(request, row, what):
    log_admin_action(
        request,
        action="other",
        summary=f"Announcement {row.id} {what}: {row.title}",
        target_type="announcement",
        target_id=row.id,
        metadata={"audience": row.audience, "body": row.body},
    )


class AnnouncementDetailView(APIView):
    """GET /api/admin/announcements/<id>/ — with how many people it is for."""
    permission_classes = [AdminPermission]
    admin_permission = "announcements.manage"

    def get(self, request, announcement_id):
        return Response(_announcement(get_object_or_404(
            Announcement.objects.select_related("created_by"), pk=announcement_id
        )))


class AnnouncementCancelView(APIView):
    """POST /api/admin/announcements/<id>/cancel/ — stops one being sent too;
    who already has it keeps it."""
    permission_classes = [AdminPermission]
    admin_permission = "announcements.manage"

    def post(self, request, announcement_id):
        row = get_object_or_404(Announcement, pk=announcement_id)
        if not Announcement.objects.filter(
            pk=row.pk, status__in=("scheduled", "sending")
        ).update(status="cancelled"):
            return Response(
                {"detail": "This announcement was already sent or cancelled."},
                status=status.HTTP_409_CONFLICT,
            )
        _log_announcement(request, row, "cancelled")
        row.refresh_from_db()
        return Response(_announcement(row))


# ---------- GIFs and animated reactions for EXI Pop ----------

def _find_pop_media(request, rows):
    """?kind=gif&category=fun&q=party"""
    params = request.query_params
    if params.get("kind") in dict(PopMedia.KINDS):
        rows = rows.filter(kind=params["kind"])
    if params.get("category") in dict(PopMedia.CATEGORIES):
        rows = rows.filter(category=params["category"])
    q = (params.get("q") or "").strip()
    if q:
        rows = rows.filter(Q(name__icontains=q) | Q(tags__icontains=q))
    return rows


def _log_pop_media(request, item, what, **details):
    log_admin_action(
        request,
        action="other",
        summary=f"{item.get_kind_display()} {item.name}: {what}",
        target_type="pop_media",
        target_id=item.pk,
        metadata=details,
    )


class AdminPopMediaListView(generics.ListCreateAPIView):
    """
    GET  /api/admin/pops/media/?kind=gif&category=fun&q=party&is_active=true
    POST /api/admin/pops/media/ — as form data:
         kind, name, file; optional category, tags, position, is_active
    """
    permission_classes = [AdminPermission]
    admin_permission = "pops.manage"
    pagination_class = AdminPagination
    serializer_class = AdminPopMediaSerializer

    def get_queryset(self):
        rows = _find_pop_media(self.request, PopMedia.objects.select_related("created_by"))
        shown = self.request.query_params.get("is_active")
        return rows.filter(is_active=shown == "true") if shown in ("true", "false") else rows

    @transaction.atomic
    def perform_create(self, serializer):
        item = serializer.save(created_by=self.request.user)
        pop_media_changed()
        _log_pop_media(self.request, item, "added")


class AdminPopMediaDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET, PATCH /api/admin/pops/media/<id>/ — {"is_active": false} hides it:
        nobody can send it, but messages that have it keep it
    DELETE — gone from old messages too
    """
    http_method_names = ["get", "patch", "delete", "options"]
    permission_classes = [AdminPermission]
    admin_permission = "pops.manage"
    serializer_class = AdminPopMediaSerializer
    queryset = PopMedia.objects.select_related("created_by")
    lookup_url_kwarg = "media_id"

    @transaction.atomic
    def perform_update(self, serializer):
        item = serializer.save()
        pop_media_changed()
        _log_pop_media(self.request, item, "changed", **serializer.validated_data)

    @transaction.atomic
    def perform_destroy(self, item):
        _log_pop_media(self.request, item, "deleted")
        file = item.file
        item.delete()
        pop_media_changed()
        # After the row is gone for good; a failure only leaves a stray file.
        transaction.on_commit(lambda: file.storage.delete(file.name), robust=True)


class AdminPopMediaFileView(APIView):
    """GET /api/admin/pops/media/<id>/file/ — a Lottie file itself. The panel
    has to read it to play it, which a browser doesn't allow straight from the
    media storage."""
    permission_classes = [AdminPermission]
    admin_permission = "pops.manage"

    def get(self, request, media_id):
        item = get_object_or_404(PopMedia, pk=media_id, file_type="lottie")
        try:
            file = item.file.open("rb")
        except OSError:  # The storage has lost it.
            raise Http404 from None
        return FileResponse(file, content_type="application/json")


# ---------- Mobile app ----------
#
# A banned person can't log in, so they prove the number is theirs with an SMS
# code of their own (the login's refuses closed accounts).

def _phone(data):
    return normalize_phone(str(data.get("phone") or data.get("phone_number") or ""))


def _user_with(phone):
    return User.objects.filter(phone=phone).first() if phone else None


def _slow_down(request, scope, limit, seconds=900):
    allowed, wait = throttle_request(request, scope, limit=limit, window_seconds=seconds)
    if allowed:
        return None
    return Response(
        {"detail": "Too many attempts. Try again later.", "retry_after": wait},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(wait)},
    )


class _BanOTPSerializer(SendOTPSerializer):
    """The usual SMS code, for a number whose account is banned."""

    def validate(self, data):
        phone = normalize_phone(data["email_or_phone"])
        user = _user_with(phone)
        if user is None or open_ban(user) is None:
            raise ValidationError({"phone": "No banned account with this phone number."})
        data["email_or_phone"] = phone
        return data


class BanSendOTPView(APIView):
    """POST /api/bans/send-otp/  {"phone"}"""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-otp", 5)
        if slow:
            return slow
        serializer = _BanOTPSerializer(data={"email_or_phone": _phone(request.data)})
        serializer.is_valid(raise_exception=True)
        return Response(serializer.save())


def _check_code(request):
    """The user whose phone and SMS code these are, and the code's row."""
    phone = _phone(request.data)
    row = OTPVerification.objects.filter(email_or_phone=phone).first() if phone else None
    if row is None or row.expires_at < timezone.now() or row.is_locked:
        raise ValidationError({"otp": "Request a new OTP."})
    if not check_password(str(request.data.get("otp") or "").strip(), row.otp_code):
        row.attempts += 1
        row.save(update_fields=["attempts"])
        raise ValidationError({"otp": "Invalid OTP."})
    user = _user_with(phone)
    if user is None:
        raise ValidationError({"phone": "No account found with this phone number."})
    return user, row


class BanStatusView(APIView):
    """POST /api/bans/status/  {"phone", "otp"} — why, and until when.

    The code stays good for the appeal."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-status", 15)
        if slow:
            return slow
        user, _ = _check_code(request)
        end_expired_bans(user)
        ban = open_ban(user)
        return Response(public_ban(ban) if ban else {"banned": False})


class BanAppealView(APIView):
    """POST /api/bans/appeal/  {"phone", "otp", "message"} — "Request a review"."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        slow = _slow_down(request, "ban-appeal", 10)
        if slow:
            return slow
        message = str(request.data.get("message") or "").strip()[:2000]
        if not message:
            raise ValidationError({"message": "Tell us why the ban should be reviewed."})
        user, code = _check_code(request)
        end_expired_bans(user)
        ban = open_ban(user)
        if ban is None:
            return Response({"banned": False})
        _, created = BanAppeal.objects.get_or_create(ban=ban, defaults={"message": message})
        if not created:
            return Response(
                {"detail": "You already asked for a review of this ban.", **public_ban(ban)},
                status=status.HTTP_409_CONFLICT,
            )
        code.delete()
        return Response(public_ban(ban), status=status.HTTP_201_CREATED)


class ReportEvidenceView(APIView):
    """
    POST /api/reports/<report_id>/evidence/
    {"messages": [{"id": "<message id>", "text": "..."}]}   up to 5, once

    Called by the reporter's app right after POST /api/chats/report/ (sent
    with its `conversation`). `text` is only used for encrypted messages,
    which the server can't read; for the rest its own copy is kept.
    """
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, report_id):
        serializer = EvidenceInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rows = {row["id"]: row for row in serializer.validated_data["messages"]}

        report = get_object_or_404(
            Report.objects.select_for_update(), pk=report_id, reporter=request.user
        )
        if report.status != "pending":
            return Response(
                {"detail": "This report was already reviewed."}, status=status.HTTP_409_CONFLICT
            )
        if ReportEvidence.objects.filter(report=report).exists():
            return Response(
                {"detail": "Messages were already sent for this report."},
                status=status.HTTP_409_CONFLICT,
            )
        in_chat = report.conversation_id and ConversationParticipant.objects.filter(
            user=request.user, conversation_id=report.conversation_id
        ).exists()
        # Only the two people the report is about, and nothing not sent yet.
        messages = list(Message.objects.filter(
            id__in=rows,
            conversation_id=report.conversation_id,
            sender_id__in=(report.reporter_id, report.reported_user_id),
            is_scheduled=False,
        )) if in_chat else []
        if len(messages) != len(rows):
            raise ValidationError({"messages": "Some messages are not part of the reported chat."})

        ReportEvidence.objects.bulk_create([
            ReportEvidence(
                report=report,
                message_id=m.id,
                sender_id=m.sender_id,
                message_type=m.message_type,
                text=rows[m.id].get("text", "") if m.is_encrypted else m.content,
                attachment_name=m.attachment_name,
                verified=not m.is_encrypted,
                sent_at=m.created_at,
            )
            for m in messages
        ])
        return Response({"detail": "Messages added to the report.", "count": len(messages)},
                        status=status.HTTP_201_CREATED)


class MyTicketsView(generics.ListAPIView):
    """GET /api/help/tickets/ — the user's own, latest first. (They are made
    with POST /api/help/contact/ and /api/help/report-problem/.)"""
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = AdminPagination
    serializer_class = TicketSerializer

    def get_queryset(self):
        return SupportTicket.objects.filter(user=self.request.user).order_by("-updated_at", "-id")


def _my_ticket_payload(ticket):
    return {**TicketSerializer(ticket).data, "replies": ticket_replies(ticket, for_staff=False)}


class MyTicketView(APIView):
    """
    GET  /api/help/tickets/<ticket_id>/ — with its replies
    POST /api/help/tickets/<ticket_id>/  {"message"} — write back; opens a
         closed ticket again
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, ticket_id):
        ticket = get_object_or_404(SupportTicket, ticket_id=ticket_id, user=request.user)
        return Response(_my_ticket_payload(ticket))

    def post(self, request, ticket_id):
        slow = _slow_down(request, "ticket-reply", 20)
        if slow:
            return slow
        ticket = get_object_or_404(SupportTicket, ticket_id=ticket_id, user=request.user)
        serializer = TicketReplyInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ticket = reply_to_ticket(
            ticket, by=request.user, from_staff=False,
            message=serializer.validated_data["message"],
        )
        return Response(_my_ticket_payload(ticket), status=status.HTTP_201_CREATED)


def _file_content_report(request, data, *, kind, owner, snapshot, **target):
    report, created = ContentReport.objects.get_or_create(
        reporter=request.user, kind=kind, status="pending", **target,
        defaults={
            "owner": owner, "reason": data["reason"], "notes": data["notes"],
            "snapshot": snapshot,
        },
    )
    if not created:
        return Response(
            {"detail": f"You already reported this {kind}.", "report_id": report.id},
            status=status.HTTP_409_CONFLICT,
        )
    return Response(
        {"report_id": report.id, "status": report.status}, status=status.HTTP_201_CREATED
    )


class ReportGroupView(APIView):
    """
    POST /api/groups/<group_id>/report/
    {"reason", "notes", "messages": [{"id": "<message id>", "text": "..."}]}

    For members. `messages` (up to 5) is optional proof; `text` is only used
    for encrypted ones, which the server can't read.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, group_id):
        from chats.group_views import _get_group_meta

        slow = _slow_down(request, "content-report", 20, 86400)
        if slow:
            return slow
        member = get_object_or_404(
            ConversationParticipant.objects.select_related("conversation"),
            user=request.user, conversation_id=group_id, conversation__type="group",
            deleted_at__isnull=True,
        )
        serializer = GroupReportInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        meta = _get_group_meta(group_id) or {}
        if meta.get("owner_id") == request.user.id:
            raise ValidationError({"detail": "You cannot report your own group."})

        rows = {row["id"]: row for row in serializer.validated_data.get("messages", [])}
        messages = list(
            Message.objects.filter(id__in=rows, conversation_id=group_id, is_scheduled=False)
            .select_related("sender").order_by("created_at")
        )
        if len(messages) != len(rows):
            raise ValidationError({"messages": "Some messages are not part of this group."})

        return _file_content_report(
            request, serializer.validated_data, kind="group",
            conversation=member.conversation,
            owner=User.objects.filter(pk=meta.get("owner_id")).first(),
            snapshot={
                "name": meta.get("name", ""),
                "description": meta.get("description", ""),
                "icon": meta.get("icon", ""),
                "messages": [
                    {
                        "message_id": str(m.id),
                        "sender": person(m.sender),
                        "message_type": m.message_type,
                        "text": rows[m.id].get("text", "") if m.is_encrypted else m.content,
                        "attachment_name": m.attachment_name,
                        "verified": not m.is_encrypted,
                        "sent_at": m.created_at.isoformat(),
                    }
                    for m in messages
                ],
            },
        )


class ReportStatusView(APIView):
    """POST /api/status/<status_id>/report/  {"reason", "notes"} — for anyone
    who can see it."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, status_id):
        from accounts.user_preferences import can_view_status, get_status_by_id

        slow = _slow_down(request, "content-report", 20, 86400)
        if slow:
            return slow
        shown, owner_id = get_status_by_id(status_id)
        owner = User.objects.filter(pk=owner_id, is_active=True).first() if shown else None
        # Not allowed to see it: answered as if it weren't there.
        if owner is None or not can_view_status(owner, request.user, shown):
            return Response(
                {"detail": "This status is no longer available."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if owner == request.user:
            raise ValidationError({"detail": "You cannot report your own status."})
        serializer = ContentReportInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return _file_content_report(
            request, serializer.validated_data, kind="status",
            status_id=shown["id"], owner=owner,
            snapshot={
                key: shown.get(key) or ""
                for key in (
                    "status_type", "caption", "text_content", "background_color", "media_url",
                    "media_path", "media_type", "created_at", "expires_at",
                )
            },
        )


def _version(text):
    """"1.10.2" as (1, 10, 2, 0), to compare. None when it isn't one."""
    parts = text.split("+")[0].split("-")[0].strip().split(".")
    if len(parts) > 4 or not all(part.isdecimal() for part in parts):
        return None
    return tuple(int(part) for part in parts) + (0,) * (4 - len(parts))


class AppConfigView(APIView):
    """GET /api/app/config/?platform=android&version=1.1.0 — asked when the
    app opens, before any login. Answers during maintenance too.

    `update`: "none", "recommended" or "required"."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        config = app_settings()
        platform = (request.query_params.get("platform") or "").lower()
        oldest = config.get(f"min_{platform}_version") if platform in ("android", "ios") else ""
        using = _version(request.query_params.get("version") or "")
        update = "none"
        if oldest and using and using < _version(oldest):
            update = "required" if config["force_update"] else "recommended"
        return Response({
            "maintenance": {
                "on": config["maintenance_mode"],
                "message": config["maintenance_message"] if config["maintenance_mode"] else "",
            },
            "update": update,
            "min_version": oldest or "",
            "features": {
                "registrations": config["registrations_enabled"],
                "business_registration": config["business_registration_enabled"],
                "voice_calls": config["voice_calls_enabled"],
                "video_calls": config["video_calls_enabled"],
                "assistant": config["assistant_enabled"],
            },
        })


class PopMediaListView(generics.ListAPIView):
    """GET /api/pops/media/?kind=gif&category=fun&q=party — what can be sent
    as an EXI Pop. Send one with its id as `media_id`:
    POST /api/chats/<chat_id>/attachments/exi-pop/  {"media_id": 12}"""
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = AdminPagination
    serializer_class = PopMediaSerializer

    def get_queryset(self):
        return _find_pop_media(self.request, PopMedia.objects.filter(is_active=True))
