"""Admin panel: login, and who is on the staff (roles: admin_roles.py).

The SMS code comes from the app's own ``POST /api/auth/login/send-otp/``.
"""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from .admin_roles import (
    ADMIN_CLAIM,
    GROUP_PREFIX,
    ROLES,
    AdminPermission,
    permissions_of,
    role_of,
    set_role,
)
from .models import UserDevice, normalize_phone
from .serializers import LoginSerializer
from .sessions import device_for_claims, end_sessions, start_session
from .two_step import check_pin, get_two_step
from .utils import (
    clear_login_failures,
    get_login_lockout,
    log_admin_action,
    record_login_failure,
    register_or_update_device,
    throttle_request,
)

User = get_user_model()

# The admin panel's session sits on a device row of its own, so it can be
# ended like any other. One per person: a new login ends the last one.
ADMIN_DEVICE_ID = "exi-admin-panel"

# `target_type` of the activity log entries about the login itself.
SESSION = "admin_session"
LOGIN_FAILED = "admin_login_failed"


def _staff_payload(user):
    role = role_of(user)
    return {
        "id": user.id,
        "exi_id": user.exi_id,
        "display_name": user.display_name,
        "full_name": user.full_name,
        "phone": user.phone,
        "email": user.email,
        "is_active": user.is_active,
        "role": role,
        "role_label": ROLES[role]["label"] if role else None,
        "permissions": list(permissions_of(role)),
    }


def _log_failed_login(request, phone, reason):
    """For GET /api/admin/security-logs/. The number is cut short: it may be
    a stranger's."""
    log_admin_action(
        request,
        action="other",
        summary=f"Failed admin login: {reason}",
        target_user=User.objects.filter(phone=phone).first() if phone else None,
        target_type=LOGIN_FAILED,
        metadata={"reason": reason, "phone_ending": phone[-4:]},
    )


def _too_many(detail, retry_after):
    return Response(
        {"detail": detail, "retry_after": retry_after},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(retry_after)},
    )


class AdminLoginView(APIView):
    """
    POST /api/admin/auth/login/  {"phone", "otp", "two_step_pin"}
    → {"access", "expires_in", "staff"}

    There is no refresh token: when the session runs out, log in again.
    """
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        allowed, wait = throttle_request(request, "admin-login", limit=10, window_seconds=300)
        if not allowed:
            return _too_many("Too many login attempts. Try again later.", wait)
        phone = normalize_phone(
            str(request.data.get("phone") or request.data.get("phone_number") or "")
        )
        wait = get_login_lockout(phone) if phone else 0
        if wait:
            _log_failed_login(request, phone, "account locked")
            return _too_many("Account temporarily locked after too many failed attempts.", wait)

        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            if phone:
                record_login_failure(phone)
            _log_failed_login(request, phone, "wrong phone number or OTP")
            return Response(
                {"detail": "Invalid phone number or OTP."}, status=status.HTTP_400_BAD_REQUEST
            )
        user = serializer.validated_data["user"]
        if role_of(user) is None:
            _log_failed_login(request, phone, "no admin role")
            return Response(
                {"detail": "This account has no admin access."}, status=status.HTTP_403_FORBIDDEN
            )
        if get_two_step(user) is None:
            _log_failed_login(request, phone, "no PIN set")
            return Response(
                {"detail": "Admin access needs a two-step verification PIN on the account."},
                status=status.HTTP_403_FORBIDDEN,
            )
        pin = request.data.get("two_step_pin") or request.data.get("pin")
        refused = check_pin(user, pin)
        if refused is not None:
            if pin:  # Without one the panel is only asking whether it's needed.
                _log_failed_login(request, phone, "wrong PIN")
            return refused

        serializer.validated_data["otp_obj"].delete()
        clear_login_failures(phone)
        device = start_session(register_or_update_device(user, request, {
            "device_id": ADMIN_DEVICE_ID,
            "device_name": "EXI Admin Panel",
            "platform": "web",
        }))
        lifetime = timedelta(minutes=settings.ADMIN_SESSION_MINUTES)
        token = AccessToken.for_user(user)
        token.set_exp(lifetime=lifetime)
        token["token_version"] = user.token_version
        token["sid"] = device.session_id
        token[ADMIN_CLAIM] = True

        request.user = user  # The one the log entry names.
        log_admin_action(
            request, action="other", summary="Logged in to the admin panel",
            target_type=SESSION,
        )
        return Response({
            "access": str(token),
            "expires_in": int(lifetime.total_seconds()),
            "staff": _staff_payload(user),
        })


class AdminLogoutView(APIView):
    """POST /api/admin/auth/logout/ — ends this admin session only."""
    permission_classes = [AdminPermission]
    admin_permission = None

    def post(self, request):
        device = device_for_claims(request.user, request.auth)
        end_sessions(UserDevice.objects.filter(pk=device.pk))
        log_admin_action(
            request, action="other", summary="Logged out of the admin panel",
            target_type=SESSION,
        )
        return Response({"detail": "Logged out."})


class AdminMeView(APIView):
    """GET /api/admin/auth/me/ — who is logged in and what they may do."""
    permission_classes = [AdminPermission]
    admin_permission = None

    def get(self, request):
        return Response(_staff_payload(request.user))


class AdminRoleListView(APIView):
    """GET /api/admin/roles/"""
    permission_classes = [AdminPermission]
    admin_permission = "staff.manage"

    def get(self, request):
        return Response([
            {"role": role, "label": spec["label"], "permissions": list(spec["permissions"])}
            for role, spec in ROLES.items()
        ])


class AdminStaffListView(APIView):
    """GET /api/admin/staff/ — everyone with a role."""
    permission_classes = [AdminPermission]
    admin_permission = "staff.manage"

    def get(self, request):
        staff = (
            User.objects.filter(groups__name__in=[GROUP_PREFIX + role for role in ROLES])
            .distinct()
            .prefetch_related("groups")
        )
        return Response([_staff_payload(user) for user in staff])


class AdminStaffRoleView(APIView):
    """
    PUT    /api/admin/staff/<user_id>/role/  {"role": "moderator"}
    DELETE /api/admin/staff/<user_id>/role/

    Nobody changes their own role, so there is always a super admin left.
    """
    permission_classes = [AdminPermission]
    admin_permission = "staff.manage"

    def put(self, request, user_id):
        role = request.data.get("role")
        if not isinstance(role, str) or role not in ROLES:
            return Response(
                {"role": [f"Use one of: {', '.join(ROLES)}."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._change(request, user_id, role)

    def delete(self, request, user_id):
        return self._change(request, user_id, None)

    def _change(self, request, user_id, role):
        user = User.objects.filter(id=user_id).first()
        if user is None:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)
        if user.id == request.user.id:
            return Response(
                {"detail": "You cannot change your own role."}, status=status.HTTP_400_BAD_REQUEST
            )
        problem = role and why_not_staff(user)
        if problem:
            return Response({"detail": problem}, status=status.HTTP_400_BAD_REQUEST)

        old = role_of(user)
        set_role(user, role)
        if role is None:
            end_sessions(UserDevice.objects.filter(user=user, device_id=ADMIN_DEVICE_ID))
        if old != role:
            log_admin_action(
                request,
                action="other",
                summary=f"Changed role of {user.exi_id}: {old or 'none'} → {role or 'none'}",
                target_user=user,
                target_type="staff",
                target_id=user.id,
                metadata={"old_role": old, "new_role": role},
            )
        return Response(_staff_payload(user))


def why_not_staff(user):
    """What stops [user] from being given a role, or None.

    The PIN must come first: were it set up after, whoever got hold of an SMS
    code could choose it."""
    if not user.is_active:
        return "This account is disabled."
    if get_two_step(user) is None:
        return "They must first turn on two-step verification in the app."
    return None
