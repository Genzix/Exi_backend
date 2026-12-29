"""Staff views: a user's devices, bans and warnings, and ban appeals.

Users, reports, analytics and the activity log are in accounts/views.py
("Module 10"). What the mobile app calls is in public_views.py.
"""
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import business_card
from accounts.admin_auth import LOGIN_FAILED, SESSION
from accounts.admin_roles import AdminPermission, refuse_target
from accounts.models import AdminActivityLog
from accounts.serializers import AdminActivityLogSerializer, DeviceSerializer
from accounts.user_preferences import get_section_preferences
from accounts.utils import log_admin_action

from .models import BanAppeal, UserBan, UserWarning
from .pagination import AdminPagination
from .serializers import (
    AppealDecisionSerializer,
    AppealSerializer,
    BanSerializer,
    WarningSerializer,
    person,
)
from .services import unban_user

User = get_user_model()

_BAN_PEOPLE = ("user", "issued_by", "ended_by")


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
