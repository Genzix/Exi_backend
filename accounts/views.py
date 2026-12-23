import hashlib
import os
import re
import secrets
import string
import uuid
from datetime import timedelta
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage

from . import image_thumbs as _image_thumbs
from django.core.validators import validate_email as django_validate_email
from django.db import models
from django.db.models import Count, Q
from django.utils import timezone

from django.contrib.auth import get_user_model
from rest_framework import generics, permissions, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .utils import (
    clear_login_failures,
    get_login_lockout,
    open_device_session,
    record_login_failure,
    register_or_update_device,
    throttle_request,
)
from .presence import mark_offline
from .sessions import (
    close_ended_sockets,
    current_device,
    end_sessions,
    set_device_online,
    was_logged_out,
)
from .two_step import (
    check_login,
    check_pin,
    get_two_step,
    is_valid_pin,
    pending_reset,
    set_pin,
)
from .serializers import (
    ForgotPasswordSerializer,
    LoginSerializer,
    OnlineStatusSerializer,
    ProfileSerializer,
    ProfileSetupSerializer,
    ProfileUpdateSerializer,
    PublicProfileSerializer,
    RegisterSerializer,
    ResetPasswordSerializer,
    SendOTPSerializer,
    VerifyOTPSerializer,
    VersionedTokenRefreshSerializer,
    get_tokens,
)
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.views import TokenRefreshView as BaseTokenRefreshView

User = get_user_model()


def auth_payload(user, request, device=None):
    return {
        **get_tokens(user, device),
        "user": ProfileSerializer(user, context={"request": request}).data,
    }


def too_many_requests(detail, retry_after):
    response = Response(
        {"detail": detail, "retry_after": retry_after},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )
    response["Retry-After"] = str(retry_after)
    return response


# ---------- Screen 1: Login ----------

class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from .models import normalize_phone

        raw_phone = str(request.data.get("phone") or request.data.get("phone_number") or "").strip()
        identifier = normalize_phone(raw_phone) if raw_phone and "@" not in raw_phone else ""

        allowed, retry_after = throttle_request(request, "login", limit=20, window_seconds=300)
        if not allowed:
            return too_many_requests("Too many login attempts. Try again later.", retry_after)

        lockout = get_login_lockout(identifier) if identifier else 0
        if lockout:
            return too_many_requests(
                "Account temporarily locked after too many failed attempts.", lockout
            )

        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            if identifier:
                record_login_failure(identifier)
            first_error = next(iter(serializer.errors.values()))
            detail = first_error[0] if isinstance(first_error, list) and first_error else "Invalid phone number or OTP."
            return Response(
                {"detail": str(detail), **serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.validated_data["user"]

        # 1. Two-step verification: the PIN, after the code. The code is kept
        # until the PIN is right, so the app can send both again.
        refused = check_login(user, request.data)
        if refused is not None:
            return refused

        from .user_preferences import get_section_preferences
        sec_prefs = get_section_preferences(user.id, "security") or {}

        # 2. Detect new device before registering session, for New Device Login Alert
        from .utils import get_client_ip, wants_security_alert
        device_id = str(request.data.get("device_id") or "").strip()
        is_new_device = (
            bool(device_id)
            and not UserDevice.objects.filter(user=user, device_id=device_id).exists()
        )

        serializer.validated_data["otp_obj"].delete()
        if identifier:
            clear_login_failures(identifier)
        device = open_device_session(user, request, request.data)
        set_device_online(user, device, True)

        if is_new_device and wants_security_alert(sec_prefs, "new_login_alert"):
            try:
                from chats.utils import create_notification

                dev_label = (
                    request.data.get("device_name")
                    or request.data.get("platform")
                    or get_client_ip(request)
                    or "a new device"
                )
                create_notification(
                    recipient=user,
                    notification_type="system",
                    title="New device login",
                    body=f"Your EXI account was logged in from {dev_label}.",
                    data={
                        "type": "new_login_alert",
                        "device_id": device_id,
                        "ip": get_client_ip(request) or "",
                    },
                )
            except Exception:
                pass

        return Response(auth_payload(user, request, device))


class VersionedTokenRefreshView(BaseTokenRefreshView):
    """Refresh a JWT access token while its device is still logged in."""
    serializer_class = VersionedTokenRefreshSerializer


class LogoutView(APIView):
    """
    POST /api/auth/logout/
    POST /api/account/logout/
    POST /api/logout/
    Logs out this device only; the account stays logged in on its others:
    - Ends the device's session (its access and refresh tokens, pushes, sockets)
    - Sets the user offline unless another device is in use
    - Ends every session if all_devices=true
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .models import UserDevice

        user = request.user
        device = current_device(request, request.data.get('device_id'))
        set_device_online(user, device, False)
        mine = UserDevice.objects.filter(user=user)
        if request.data.get('all_devices') or request.data.get('revoke_all'):
            user.revoke_all_sessions()
            mark_offline(user.id)
            end_sessions(mine)
        elif device is not None:
            end_sessions(mine.filter(pk=device.pk))
        close_ended_sockets(user.id)
        return Response({"detail": "Logged out successfully."})


class ForgotPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        allowed, retry_after = throttle_request(
            request, "forgot-password", limit=5, window_seconds=900
        )
        if not allowed:
            return too_many_requests("Too many reset requests. Try again later.", retry_after)

        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.save())


class ResetPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        allowed, retry_after = throttle_request(
            request, "reset-password", limit=10, window_seconds=900
        )
        if not allowed:
            return too_many_requests("Too many reset attempts. Try again later.", retry_after)

        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({"detail": "Password updated successfully."})


# ---------- Screen 2: Registration ----------

class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        allowed, retry_after = throttle_request(
            request, "register", limit=5, window_seconds=3600
        )
        if not allowed:
            return too_many_requests("Too many registration attempts.", retry_after)

        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        device = open_device_session(user, request, request.data)
        return Response(auth_payload(user, request, device), status=status.HTTP_201_CREATED)


# ---------- Screen 3: Profile Setup ----------

class ProfileSetupView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(ProfileSerializer(request.user, context={"request": request}).data)

    def post(self, request):
        serializer = ProfileSetupSerializer(
            request.user,
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(ProfileSerializer(user, context={"request": request}).data)


# ---------- Profile ----------

class MyProfileView(generics.RetrieveUpdateAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user

    def get_serializer_class(self):
        if self.request.method in ("PUT", "PATCH"):
            return ProfileUpdateSerializer
        return ProfileSerializer


class ProfileByExiIdView(generics.RetrieveAPIView):
    queryset = User.objects.all()
    serializer_class = PublicProfileSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_field = "exi_id"


class OnlineStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = OnlineStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        set_device_online(
            request.user,
            current_device(request, request.data.get("device_id")),
            serializer.validated_data["is_online"],
        )

        return Response(ProfileSerializer(request.user, context={"request": request}).data)


# ---------- OTP Verification ----------

def _handle_send_otp(request, data):
    serializer = SendOTPSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    return Response(serializer.save())


class SendOTPView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        return _handle_send_otp(request, request.data)


class LoginSendOTPView(APIView):
    """Send a 6-digit login OTP to an already-registered phone number."""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        data["purpose"] = "login"
        if not data.get("phone") and data.get("phone_number"):
            data["phone"] = data["phone_number"]
        data.pop("email", None)
        data["email_or_phone"] = data.get("phone") or ""
        return _handle_send_otp(request, data)


class VerifyOTPView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        allowed, retry_after = throttle_request(request, "verify-otp", limit=15, window_seconds=900)
        if not allowed:
            return too_many_requests("Too many verification attempts.", retry_after)

        serializer = VerifyOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.save())


# --- Appended from security_views.py ---

from django.contrib.auth import get_user_model
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .utils import (
    available_prekey_count,
    get_or_create_privacy_settings,
    get_user_key_bundles,
    register_or_update_device,
    store_device_keys,
    MIN_PREKEY_COUNT,
)
from .models import BlockedUser, UserDevice
from .serializers import (
    BlockUserSerializer,
    BlockedUserSerializer,
    ChangePasswordSerializer,
    ChangePhoneSerializer,
    DeleteAccountSerializer,
    DeviceKeyUploadSerializer,
    DeviceRegisterSerializer,
    DeviceSerializer,
    PhoneChangeRequestSerializer,
    PhoneChangeVerifySerializer,
    PrivacySettingsSerializer,
    UsernameCheckSerializer,
    UsernameUpdateSerializer,
)
from .serializers import get_tokens, ProfileSerializer

User = get_user_model()


# ---------- Account: Username Management ----------

class UsernameCheckView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        username = request.query_params.get("username", "")
        serializer = UsernameCheckSerializer(data={"username": username}, context={"request": request})
        serializer.is_valid(raise_exception=True)
        return Response(serializer.to_representation(serializer.validated_data))

    def post(self, request):
        serializer = UsernameCheckSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        return Response(serializer.to_representation(serializer.validated_data))


class UsernameUpdateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = UsernameUpdateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(ProfileSerializer(user, context={"request": request}).data)

    put = post
    patch = post


# ---------- Account: Phone Number Management ----------

class PhoneChangeRequestView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = PhoneChangeRequestSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        return Response(serializer.save())


class PhoneChangeVerifyView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .utils import send_security_alert

        refused = check_pin(
            request.user, request.data.get("two_step_pin") or request.data.get("pin")
        )
        if refused is not None:
            return refused

        old_phone = request.user.phone
        serializer = PhoneChangeVerifySerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        send_security_alert(
            user,
            "phone_change_alert",
            "Phone number changed",
            f"Your EXI phone number was changed from {old_phone or 'unset'} to {user.phone}.",
            {"old_phone": old_phone or "", "new_phone": user.phone or ""},
        )
        return Response(ProfileSerializer(user, context={"request": request}).data)


class ChangePhoneView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        refused = check_pin(
            request.user, request.data.get("two_step_pin") or request.data.get("pin")
        )
        if refused is not None:
            return refused
        if "otp_code" in request.data:
            serializer = PhoneChangeVerifySerializer(data=request.data, context={"request": request})
        else:
            serializer = ChangePhoneSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(ProfileSerializer(user, context={"request": request}).data)

    put = post
    patch = post


# ---------- Account: Linked Devices ----------

class DeviceRegisterView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .utils import send_security_alert

        serializer = DeviceRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        dev_id = serializer.validated_data.get("device_id")
        if not (request.auth or {}).get("sid") and was_logged_out(request.user, dev_id):
            # A token from before per-device sessions, on a device that was
            # logged out since: it must not bring itself back.
            raise InvalidToken("Token has been revoked.")
        is_new_link = bool(dev_id) and not UserDevice.objects.filter(
            user=request.user, device_id=dev_id
        ).exists()
        device = register_or_update_device(request.user, request, serializer.validated_data)
        if is_new_link:
            send_security_alert(
                request.user,
                "new_login_alert",
                "New device linked",
                f"A new device ({device.device_name or device.platform or device.device_id}) was linked to your EXI account.",
                {"device_id": device.device_id},
            )
        return Response(
            DeviceSerializer(device, context={'current_device_id': device.device_id}).data,
            status=status.HTTP_200_OK,
        )


class DeviceListView(generics.ListAPIView):
    serializer_class = DeviceSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return UserDevice.objects.filter(user=self.request.user, is_active=True)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['current_device_id'] = self.request.query_params.get('device_id', '')
        primary = (
            UserDevice.objects.filter(user=self.request.user, is_active=True)
            .order_by('created_at', 'id')
            .values_list('device_id', flat=True)
            .first()
        )
        context['primary_device_id'] = primary or ''
        return context


class DeviceRemoveView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, device_id):
        try:
            device = UserDevice.objects.get(
                user=request.user,
                device_id=device_id,
            )
        except UserDevice.DoesNotExist:
            return Response({'detail': 'Device not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            DeviceSerializer(device, context={'current_device_id': device_id}).data
        )

    def delete(self, request, device_id):
        try:
            device = UserDevice.objects.get(
                user=request.user,
                device_id=device_id,
            )
        except UserDevice.DoesNotExist:
            return Response({'detail': 'Device not found.'}, status=status.HTTP_404_NOT_FOUND)

        set_device_online(request.user, device, False)
        end_sessions(UserDevice.objects.filter(pk=device.pk))
        close_ended_sockets(request.user.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class LogoutOtherDevicesView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # Also ends tokens from before per-device sessions, so this device
        # needs the new ones in the answer.
        device = current_device(request, request.data.get('device_id'))
        request.user.revoke_all_sessions()
        others = UserDevice.objects.filter(user=request.user, is_active=True)
        if device is not None:
            others = others.exclude(pk=device.pk)
        end_sessions(others)
        close_ended_sockets(request.user.id, keep_sid=device.session_id if device else None)

        tokens = get_tokens(request.user, device)
        return Response(
            {
                'detail': 'Logged out from all other devices.',
                **tokens,
            }
        )


class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        tokens = get_tokens(request.user, current_device(request))
        return Response(
            {
                'detail': 'Password changed successfully. Other sessions have been revoked.',
                **tokens,
            }
        )


# ---------- Privacy: Settings, Last Seen, Online Status, Read Receipts, Typing, Profile Photo ----------

class PrivacySettingsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        settings = get_or_create_privacy_settings(request.user)
        from .privacy_flow import get_privacy_flow_data
        data = PrivacySettingsSerializer(settings).data
        flow_data = get_privacy_flow_data(request.user)
        data["flow"] = flow_data
        data["sections"] = flow_data["sections"]
        return Response(data)

    def patch(self, request):
        settings = get_or_create_privacy_settings(request.user)
        serializer = PrivacySettingsSerializer(settings, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        from .privacy_flow import update_privacy_flow_data
        update_privacy_flow_data(request.user, request.data)
        return self.get(request)

    put = patch


# ---------- Privacy: Blocked Users ----------

class BlockUserView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id=None):
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        if user_id is not None:
            data['user_id'] = user_id

        serializer = BlockUserSerializer(data=data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        blocked = serializer.validated_data['blocked_user']
        reason = serializer.validated_data.get('reason', '')

        block, created = BlockedUser.objects.get_or_create(
            blocker=request.user,
            blocked=blocked,
            defaults={'reason': reason},
        )
        if not created and reason:
            block.reason = reason
            block.save(update_fields=['reason'])

        return Response(
            BlockedUserSerializer(block).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def delete(self, request, user_id):
        try:
            block = BlockedUser.objects.get(
                blocker=request.user,
                blocked_id=user_id,
            )
        except BlockedUser.DoesNotExist:
            return Response({'detail': 'User is not blocked.'}, status=status.HTTP_404_NOT_FOUND)

        block.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class UnblockUserView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id=None):
        target_id = user_id or request.data.get('user_id')
        exi_id = request.data.get('exi_id')
        username = request.data.get('username')

        blocked_user = None
        if target_id:
            blocked_user = User.objects.filter(id=target_id).first()
        elif exi_id:
            blocked_user = User.objects.filter(exi_id=exi_id).first()
        elif username:
            blocked_user = User.objects.filter(username__iexact=username).first()

        if not blocked_user:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        deleted_count, _ = BlockedUser.objects.filter(
            blocker=request.user,
            blocked=blocked_user,
        ).delete()

        if not deleted_count:
            return Response({'detail': 'User is not blocked.'}, status=status.HTTP_404_NOT_FOUND)

        return Response({'detail': 'User unblocked successfully.'}, status=status.HTTP_200_OK)

    delete = post


class BlockedUserListView(generics.ListAPIView):
    serializer_class = BlockedUserSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return BlockedUser.objects.filter(blocker=self.request.user).select_related('blocked')


class DeactivateAccountView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        user.is_active = False
        user.set_offline()
        user.revoke_all_sessions()
        user.save(update_fields=['is_active', 'token_version'])
        end_sessions(UserDevice.objects.filter(user=user))
        close_ended_sockets(user.id)
        return Response({'detail': 'Account deactivated successfully.'})


class DeleteAccountView(APIView):
    """
    DELETE /api/security/delete-account/
    DELETE /api/account/delete/
    POST   /api/security/delete-account/
    POST   /api/account/delete/
    Permanently deletes user account, devices, and associated preferences.
    Requires password confirmation and confirmation: "DELETE".
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        import secrets
        from datetime import timedelta
        from django.utils.dateparse import parse_datetime

        user = request.user
        accept_warning = bool(request.data.get("accept_warning", False)) or (
            str(request.data.get("confirmation", "")).strip().upper() == "DELETE"
        )
        if not accept_warning:
            return Response(
                {"detail": "You must explicitly accept the permanent deletion warning."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        otp_code = str(request.data.get("otp") or request.data.get("otp_code") or request.data.get("code") or "").strip()
        if not otp_code:
            # Step 1: Send 6-digit OTP to registered mobile number
            if not user.phone:
                return Response(
                    {"detail": "No registered mobile number found for this account."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            code = str(secrets.randbelow(900000) + 100000)
            expires_at = (timezone.now() + timedelta(minutes=10)).isoformat()
            update_section_preferences(user.id, "account_deletion_otp", {
                "code": code,
                "expires_at": expires_at,
            })
            try:
                from .sms import send_otp_sms
                send_otp_sms(user.phone, code)
            except Exception:
                pass
            return Response({
                "otp_sent": True,
                "otp": code,
                "detail": "A 6-digit OTP has been sent to your registered mobile number.",
                "expires_in_seconds": 600,
            }, status=status.HTTP_200_OK)

        # Step 2: Verify 6-digit OTP before permanent deletion
        stored = get_section_preferences(user.id, "account_deletion_otp") or {}
        stored_code = stored.get("code")
        exp_dt = parse_datetime(str(stored.get("expires_at") or ""))
        if exp_dt is not None and timezone.is_naive(exp_dt):
            exp_dt = timezone.make_aware(exp_dt, timezone.get_current_timezone())

        otp_valid = bool(stored_code and otp_code == str(stored_code).strip() and exp_dt and exp_dt > timezone.now())

        if not otp_valid:
            return Response(
                {"detail": "Invalid or expired 6-digit OTP."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        uid = user.id
        user.revoke_all_sessions()
        UserDevice.objects.filter(user=user).delete()
        BlockedUser.objects.filter(blocker=user).delete()
        BlockedUser.objects.filter(blocked=user).delete()

        # Clean up user preferences file if exists
        try:
            import os
            from .user_preferences import PREFS_DIR
            prefs_file = os.path.join(PREFS_DIR, f"{uid}.json")
            if os.path.exists(prefs_file):
                os.remove(prefs_file)
        except Exception:
            pass

        user.delete()
        if request.method == "POST":
            return Response({"detail": "Account deleted permanently."}, status=status.HTTP_200_OK)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def post(self, request):
        return self.delete(request)


# ---------- End-to-end encryption key exchange ----------

class DeviceKeyUploadView(APIView):
    """Publish this device's public key bundle so peers can open E2EE sessions."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .utils import send_security_alert

        serializer = DeviceKeyUploadSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        target_device = serializer.context['device']
        old_identity_key = target_device.identity_key
        new_identity_key = serializer.validated_data.get('identity_key', '')

        device = store_device_keys(
            target_device,
            serializer.validated_data,
        )
        if old_identity_key and new_identity_key and old_identity_key != new_identity_key:
            send_security_alert(
                request.user,
                "encryption_key_change_alert",
                "Encryption identity key changed",
                f"Your encryption identity key changed on device {device.device_name or device.device_id}.",
                {"device_id": device.device_id},
            )
        remaining = available_prekey_count(device)
        return Response(
            {
                'detail': 'Encryption keys published.',
                'device_id': device.device_id,
                'prekeys_available': remaining,
                'needs_more_prekeys': remaining < MIN_PREKEY_COUNT,
            }
        )

    def get(self, request):
        device_id = request.query_params.get('device_id', '')
        try:
            device = UserDevice.objects.get(user=request.user, device_id=device_id)
        except UserDevice.DoesNotExist:
            return Response({'detail': 'Device not found.'}, status=status.HTTP_404_NOT_FOUND)

        remaining = available_prekey_count(device)
        return Response(
            {
                'device_id': device.device_id,
                'has_encryption_keys': device.supports_e2ee,
                'prekeys_available': remaining,
                'needs_more_prekeys': remaining < MIN_PREKEY_COUNT,
                'keys_updated_at': device.keys_updated_at,
            }
        )


class UserKeyBundleView(APIView):
    """Fetch a peer's public key bundles (one one-time prekey per device is consumed)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, exi_id):
        from chats.utils import is_blocked

        try:
            other = User.objects.get(exi_id=exi_id, is_active=True)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        if is_blocked(request.user, other):
            return Response(
                {'detail': 'Cannot fetch keys for this user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        bundles = get_user_key_bundles(other)
        if not bundles:
            return Response(
                {'detail': 'This user has no encryption-ready devices.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response({'exi_id': other.exi_id, 'devices': bundles})


# --- Appended: Module 10 — Admin panel APIs ---

from datetime import timedelta

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework.permissions import IsAdminUser

from .models import AdminActivityLog, UserDevice
from .serializers import (
    AdminActivityLogSerializer,
    AdminBanSerializer,
    AdminReportSerializer,
    AdminReportUpdateSerializer,
    AdminUserDetailSerializer,
    AdminUserListSerializer,
    AdminUserUpdateSerializer,
)
from .utils import log_admin_action


def _admin_ban_user(user, reason=''):
    user.is_active = False
    user.set_offline()
    user.revoke_all_sessions()
    user.save(update_fields=['is_active', 'is_online', 'last_seen', 'token_version'])
    end_sessions(UserDevice.objects.filter(user=user))
    close_ended_sockets(user.id)
    return user


def _admin_unban_user(user):
    user.is_active = True
    user.save(update_fields=['is_active'])
    return user


class AdminUserListView(generics.ListAPIView):
    """List / search users for staff."""

    permission_classes = [permissions.IsAuthenticated, IsAdminUser]
    serializer_class = AdminUserListSerializer

    def get_queryset(self):
        qs = User.objects.all().annotate(
            reports_received_count=Count('reports_received', distinct=True),
            reports_filed_count=Count('reports_filed', distinct=True),
        )
        q = (self.request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(
                Q(email__icontains=q)
                | Q(phone__icontains=q)
                | Q(full_name__icontains=q)
                | Q(display_name__icontains=q)
                | Q(exi_id__icontains=q)
                | Q(username__icontains=q)
            )
        is_active = self.request.query_params.get('is_active')
        if is_active in ('true', 'false', '1', '0'):
            qs = qs.filter(is_active=is_active in ('true', '1'))
        is_staff = self.request.query_params.get('is_staff')
        if is_staff in ('true', 'false', '1', '0'):
            qs = qs.filter(is_staff=is_staff in ('true', '1'))
        return qs.order_by('-date_joined')


class AdminUserDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def get(self, request, user_id):
        try:
            user = User.objects.annotate(
                reports_received_count=Count('reports_received', distinct=True),
                reports_filed_count=Count('reports_filed', distinct=True),
            ).get(id=user_id)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        log_admin_action(
            request,
            action='user_view',
            summary=f'Viewed user {user.exi_id}',
            target_user=user,
            target_type='user',
            target_id=user.id,
        )
        return Response(AdminUserDetailSerializer(user, context={'request': request}).data)

    def patch(self, request, user_id):
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        if user.is_superuser and not request.user.is_superuser:
            return Response(
                {'detail': 'Cannot modify a superuser.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = AdminUserUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        changes = {}

        if 'is_staff' in data:
            if not request.user.is_superuser:
                return Response(
                    {'detail': 'Only superusers can change staff status.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if user.id == request.user.id and data['is_staff'] is False:
                return Response(
                    {'detail': 'You cannot remove your own staff access.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.is_staff = data['is_staff']
            changes['is_staff'] = data['is_staff']

        if 'is_active' in data:
            if user.id == request.user.id and data['is_active'] is False:
                return Response(
                    {'detail': 'You cannot deactivate your own account here.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.is_active = data['is_active']
            changes['is_active'] = data['is_active']
            if not data['is_active']:
                user.revoke_all_sessions()
                end_sessions(UserDevice.objects.filter(user=user))
        close_ended_sockets(user.id)

        for field in ('display_name', 'full_name'):
            if field in data:
                setattr(user, field, data[field])
                changes[field] = data[field]

        if changes:
            user.save()
            log_admin_action(
                request,
                action='user_update',
                summary=f'Updated user {user.exi_id}',
                target_user=user,
                target_type='user',
                target_id=user.id,
                metadata={'changes': changes},
            )

        return Response(AdminUserDetailSerializer(user, context={'request': request}).data)


class AdminUserBanView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def post(self, request, user_id):
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        if user.id == request.user.id:
            return Response({'detail': 'You cannot ban yourself.'}, status=status.HTTP_400_BAD_REQUEST)
        if user.is_superuser and not request.user.is_superuser:
            return Response({'detail': 'Cannot ban a superuser.'}, status=status.HTTP_403_FORBIDDEN)

        serializer = AdminBanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reason = serializer.validated_data.get('reason', '')

        _admin_ban_user(user, reason)
        log_admin_action(
            request,
            action='user_ban',
            summary=f'Banned user {user.exi_id}',
            target_user=user,
            target_type='user',
            target_id=user.id,
            metadata={'reason': reason},
        )
        return Response(
            {
                'detail': 'User banned successfully.',
                'user': AdminUserListSerializer(user).data,
            }
        )


class AdminUserUnbanView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def post(self, request, user_id):
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        _admin_unban_user(user)
        log_admin_action(
            request,
            action='user_unban',
            summary=f'Unbanned user {user.exi_id}',
            target_user=user,
            target_type='user',
            target_id=user.id,
        )
        return Response(
            {
                'detail': 'User unbanned successfully.',
                'user': AdminUserListSerializer(user).data,
            }
        )


class AdminUserForceLogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def post(self, request, user_id):
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            return Response({'detail': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        user.revoke_all_sessions()
        end_sessions(UserDevice.objects.filter(user=user))
        close_ended_sockets(user.id)
        log_admin_action(
            request,
            action='user_force_logout',
            summary=f'Forced logout for {user.exi_id}',
            target_user=user,
            target_type='user',
            target_id=user.id,
        )
        return Response({'detail': 'All sessions revoked for this user.'})


class AdminReportListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]
    serializer_class = AdminReportSerializer

    def get_queryset(self):
        from chats.models import Report

        qs = Report.objects.select_related('reporter', 'reported_user').all()
        status_filter = self.request.query_params.get('status')
        if status_filter in ('pending', 'reviewed', 'resolved'):
            qs = qs.filter(status=status_filter)
        reason = self.request.query_params.get('reason')
        if reason:
            qs = qs.filter(reason=reason)
        reported_user = self.request.query_params.get('reported_user')
        if reported_user:
            qs = qs.filter(reported_user_id=reported_user)
        return qs.order_by('-created_at')


class AdminReportDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def get(self, request, report_id):
        from chats.models import Report

        try:
            report = Report.objects.select_related('reporter', 'reported_user').get(id=report_id)
        except Report.DoesNotExist:
            return Response({'detail': 'Report not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(AdminReportSerializer(report).data)

    def patch(self, request, report_id):
        from chats.models import Report

        try:
            report = Report.objects.select_related('reporter', 'reported_user').get(id=report_id)
        except Report.DoesNotExist:
            return Response({'detail': 'Report not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = AdminReportUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        old_status = report.status
        report.status = data['status']
        notes_extra = (data.get('resolution_notes') or '').strip()
        if notes_extra:
            stamp = timezone.now().isoformat()
            addition = f'\n[staff {request.user.exi_id} @ {stamp}] {notes_extra}'
            report.notes = (report.notes or '') + addition
        report.save(update_fields=['status', 'notes'])

        banned = False
        if data.get('ban_user'):
            target = report.reported_user
            if target.id != request.user.id and not (target.is_superuser and not request.user.is_superuser):
                _admin_ban_user(target, reason=f'Report {report.id}')
                banned = True
                log_admin_action(
                    request,
                    action='user_ban',
                    summary=f'Banned user {target.exi_id} via report {report.id}',
                    target_user=target,
                    target_type='report',
                    target_id=report.id,
                    metadata={'report_id': str(report.id)},
                )

        action_map = {
            'reviewed': 'report_review',
            'resolved': 'report_resolve',
            'pending': 'moderation_action',
        }
        log_admin_action(
            request,
            action=action_map.get(report.status, 'moderation_action'),
            summary=f'Report {report.id}: {old_status} → {report.status}',
            target_user=report.reported_user,
            target_type='report',
            target_id=report.id,
            metadata={
                'old_status': old_status,
                'new_status': report.status,
                'banned': banned,
            },
        )

        return Response(
            {
                'detail': 'Report updated.',
                'report': AdminReportSerializer(report).data,
                'user_banned': banned,
            }
        )


class AdminModerationOverviewView(APIView):
    """Basic moderation dashboard counters."""

    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def get(self, request):
        from chats.models import Report

        pending = Report.objects.filter(status='pending').count()
        reviewed = Report.objects.filter(status='reviewed').count()
        resolved = Report.objects.filter(status='resolved').count()
        banned_users = User.objects.filter(is_active=False).count()
        recent_reports = Report.objects.select_related(
            'reporter', 'reported_user'
        ).order_by('-created_at')[:10]

        log_admin_action(
            request,
            action='moderation_action',
            summary='Opened moderation overview',
            target_type='moderation',
        )

        return Response(
            {
                'pending_reports': pending,
                'reviewed_reports': reviewed,
                'resolved_reports': resolved,
                'banned_users': banned_users,
                'active_users': User.objects.filter(is_active=True).count(),
                'online_users': User.objects.filter(is_online=True, is_active=True).count(),
                'recent_reports': AdminReportSerializer(recent_reports, many=True).data,
            }
        )


class AdminActivityLogListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminUser]
    serializer_class = AdminActivityLogSerializer

    def get_queryset(self):
        qs = AdminActivityLog.objects.select_related('actor', 'target_user').all()
        action = self.request.query_params.get('action')
        if action:
            qs = qs.filter(action=action)
        actor_id = self.request.query_params.get('actor')
        if actor_id:
            qs = qs.filter(actor_id=actor_id)
        target_user = self.request.query_params.get('target_user')
        if target_user:
            qs = qs.filter(target_user_id=target_user)
        return qs.order_by('-created_at')


class AdminAnalyticsView(APIView):
    """Usage analytics aggregated from existing tables."""

    permission_classes = [permissions.IsAuthenticated, IsAdminUser]

    def get(self, request):
        from chats.models import Call, Conversation, Message, Report

        days = request.query_params.get('days', '30')
        try:
            days = max(1, min(int(days), 90))
        except (TypeError, ValueError):
            days = 30

        since = timezone.now() - timedelta(days=days)

        users_total = User.objects.count()
        users_active = User.objects.filter(is_active=True).count()
        users_new = User.objects.filter(date_joined__gte=since).count()
        messages_total = Message.objects.count()
        messages_period = Message.objects.filter(created_at__gte=since).count()
        conversations_total = Conversation.objects.count()
        calls_total = Call.objects.count()
        calls_period = Call.objects.filter(started_at__gte=since).count()
        reports_pending = Report.objects.filter(status='pending').count()
        devices_active = UserDevice.objects.filter(is_active=True).count()

        signups_by_day = list(
            User.objects.filter(date_joined__gte=since)
            .annotate(day=TruncDate('date_joined'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        messages_by_day = list(
            Message.objects.filter(created_at__gte=since)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        calls_by_day = list(
            Call.objects.filter(started_at__gte=since)
            .annotate(day=TruncDate('started_at'))
            .values('day')
            .annotate(count=Count('id'))
            .order_by('day')
        )
        reports_by_reason = list(
            Report.objects.values('reason').annotate(count=Count('id')).order_by('-count')
        )
        message_types = list(
            Message.objects.values('message_type').annotate(count=Count('id')).order_by('-count')
        )

        log_admin_action(
            request,
            action='analytics_view',
            summary=f'Viewed analytics ({days}d)',
            target_type='analytics',
            metadata={'days': days},
        )

        return Response(
            {
                'period_days': days,
                'totals': {
                    'users': users_total,
                    'active_users': users_active,
                    'banned_users': users_total - users_active,
                    'new_users': users_new,
                    'messages': messages_total,
                    'messages_in_period': messages_period,
                    'conversations': conversations_total,
                    'calls': calls_total,
                    'calls_in_period': calls_period,
                    'pending_reports': reports_pending,
                    'active_devices': devices_active,
                    'online_users': User.objects.filter(is_online=True, is_active=True).count(),
                },
                'signups_by_day': [
                    {'day': row['day'].isoformat() if row['day'] else None, 'count': row['count']}
                    for row in signups_by_day
                ],
                'messages_by_day': [
                    {'day': row['day'].isoformat() if row['day'] else None, 'count': row['count']}
                    for row in messages_by_day
                ],
                'calls_by_day': [
                    {'day': row['day'].isoformat() if row['day'] else None, 'count': row['count']}
                    for row in calls_by_day
                ],
                'reports_by_reason': reports_by_reason,
                'messages_by_type': message_types,
            }
        )



from .models import normalize_phone
from .user_preferences import (
    clear_user_media,
    create_chat_backup,
    delete_manage_storage_items,
    export_user_chat_history,
    format_file_size,
    get_chat_storage_breakdown,
    get_large_files,
    get_manage_storage_category,
    get_manage_storage_overview,
    get_section_preferences,
    get_storage_usage,
    get_user_preferences,
    replace_section_preferences,
    update_section_preferences,
    update_user_preferences,
)
from .utils import (
    are_contacts,
    get_or_create_privacy_settings,
)
from . import business_card


# ==========================================
# 0. Unified Settings View & Exi Settings Hub
# ==========================================

class ExiSettingsHubView(APIView):
    """
    GET /api/settings/hub/
    GET /api/settings/exi/

    The Master Exi Settings Hub returning the 7 navigation screens and their configurations:
    1. Profile & EXI Card: Profile details, EXI ID, bio, and profile visibility
    2. Chat Settings: Theme, wallpaper, font size, media, message behavior
    3. Notification Settings: Message alerts, group notifications, calls, and sound effects
    4. Privacy Settings: Discovery, online status, last seen, message requests, and profile visibility
    5. Security Settings: App lock, passcode, biometrics, two-step verification, active sessions
    6. Group Settings: Who can add you, invitations, member approvals, admin permissions
    7. Call Settings: Call permissions, video quality, call waiting, and unknown callers
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        user_id = user.id

        prefs = get_user_preferences(user_id) or {}
        notif_prefs = prefs.get("notifications", {})
        chat_prefs = prefs.get("chats", {})
        app_prefs = prefs.get("appearance", {})
        priv_prefs = prefs.get("privacy", {})
        sec_prefs = prefs.get("security", {})
        calls_prefs = prefs.get("calls", {})
        group_prefs = prefs.get("group_settings", {})
        card_prefs = prefs.get("exi_card", {})

        from .privacy_flow import get_privacy_flow_data
        from .user_preferences import get_group_settings_flow, get_call_settings_flow

        privacy_flow = get_privacy_flow_data(user)
        group_flow = get_group_settings_flow(user, request)
        call_flow = get_call_settings_flow(user)

        # 1. Profile & EXI Card
        profile_exi_card = {
            "title": "Profile & EXI Card",
            "endpoint": "/api/profile/exi-card/",
            "exi_id": getattr(user, "exi_id", ""),
            "display_name": getattr(user, "display_name", "") or user.username,
            "bio": getattr(user, "bio", ""),
            "avatar_url": user.avatar.url if getattr(user, "avatar", None) else "",
            "show_exi_id_on_profile": priv_prefs.get("show_exi_id_on_profile", True),
            "theme": card_prefs.get("theme", "classic"),
            "badge_title": card_prefs.get("badge_title", "Verified Member"),
        }

        # 2. Chat Settings
        chat_settings = {
            "title": "Chat Settings",
            "endpoint": "/api/settings/chats/",
            "theme": app_prefs.get("theme_mode", chat_prefs.get("theme", "system")),
            "chat_wallpaper": app_prefs.get("wallpaper", chat_prefs.get("chat_wallpaper", {})),
            "font_size": app_prefs.get("font_size", chat_prefs.get("font_size", "medium")),
            "show_link_previews": chat_prefs.get("show_link_previews", True),
            "auto_download_media": chat_prefs.get("auto_download_media", "wifi_only"),
            "media_quality": chat_prefs.get("media_quality", "standard"),
            "read_receipts": priv_prefs.get("read_receipts", True),
            "typing_indicator": priv_prefs.get("typing_indicator", "everyone"),
            "message_reactions": chat_prefs.get("message_reactions", True),
        }

        # 3. Notification Settings
        notification_settings = {
            "title": "Notification Settings",
            "endpoint": "/api/settings/notifications/",
            "message_alerts": bool(notif_prefs.get("message_alerts", True)),
            "group_notifications": bool(notif_prefs.get("group_notifications", notif_prefs.get("group_alerts", True))),
            "call_alerts_and_ringing": bool(notif_prefs.get("call_alerts", True)),
            "in_app_sound_effects": bool(notif_prefs.get("in_app_sound_effects", notif_prefs.get("sounds", True))),
        }

        # 4. Privacy Settings
        privacy_settings = {
            "title": "Privacy Settings",
            "endpoint": "/api/privacy/flow/",
            "finding_you": privacy_flow["sections"]["finding_you"],
            "activity_privacy": privacy_flow["sections"]["activity_privacy"],
            "profile_privacy": privacy_flow["sections"]["profile_privacy"],
        }

        # 5. Security Settings
        security_settings = {
            "title": "Security Settings",
            "endpoint": "/api/security/flow/",
            "app_lock": bool(sec_prefs.get("app_lock", False)),
            "use_biometrics": bool(sec_prefs.get("use_biometrics", False)),
            "two_step_verification": get_two_step(request.user) is not None,
            "e2ee_enabled": False,  # messages are stored readable by the server
            "security_notifications": bool(sec_prefs.get("security_notifications", True)),
        }

        # 6. Group Settings
        group_settings = {
            "title": "Group Settings",
            "endpoint": "/api/settings/groups/flow/",
            "who_can_add_me_to_groups": group_flow["who_can_add_me_to_groups"]["value"],
            "group_invitations": group_flow["group_privacy"]["group_invitations"]["value"],
            "member_approval": group_flow["group_privacy"]["member_approval"]["require_approval_by_default"],
            "admin_controls_preset": group_flow["group_privacy"]["admin_controls"]["default_preset"],
            "admin_permissions": group_flow["group_privacy"]["admin_controls"]["permissions_matrix"],
            "group_info_visibility": group_flow["group_privacy"]["group_info_visibility"]["value"],
        }

        # 7. Call Settings
        call_settings = {
            "title": "Call Settings",
            "endpoint": "/api/settings/calls/",
            "who_can_call_me": call_flow["call_settings"]["who_can_call"]["value"],
            "video_quality": call_flow["video_call_settings"]["video_quality"]["value"],
            "low_data_mode": call_flow["video_call_settings"]["low_data_mode"]["value"],
            "mirror_my_video": call_flow["video_call_settings"]["mirror_my_video"]["value"],
            "call_waiting": call_flow["call_management"]["call_waiting"]["value"],
            "silence_unknown_callers": call_flow["call_management"]["silence_unknown_callers"]["value"],
        }

        return Response({
            "hub": "Exi Settings",
            "sections": {
                "profile_and_exi_card": profile_exi_card,
                "chat_settings": chat_settings,
                "notification_settings": notification_settings,
                "privacy_settings": privacy_settings,
                "security_settings": security_settings,
                "group_settings": group_settings,
                "call_settings": call_settings,
            }
        })


class UnifiedSettingsView(APIView):
    """Get or update all user settings in one call (notifications, chats, appearance, storage, privacy, exi_settings)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user_id = request.user.id
        prefs = get_user_preferences(user_id)
        privacy = get_or_create_privacy_settings(request.user)

        from .serializers import PrivacySettingsSerializer

        hub_data = ExiSettingsHubView().get(request).data

        return Response({
            "notifications": prefs.get("notifications", {}),
            "chats": prefs.get("chats", {}),
            "appearance": prefs.get("appearance", {}),
            "storage": prefs.get("storage", {}),
            "privacy": PrivacySettingsSerializer(privacy).data,
            "exi_settings": hub_data["sections"],
        })

    def patch(self, request):
        user_id = request.user.id
        data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)

        # Handle privacy if provided
        privacy_data = data.pop("privacy", None)
        if privacy_data:
            from .serializers import PrivacySettingsSerializer
            privacy = get_or_create_privacy_settings(request.user)
            p_serializer = PrivacySettingsSerializer(privacy, data=privacy_data, partial=True)
            p_serializer.is_valid(raise_exception=True)
            p_serializer.save()

        updated_prefs = update_user_preferences(user_id, data)
        privacy = get_or_create_privacy_settings(request.user)
        from .serializers import PrivacySettingsSerializer

        return Response({
            "notifications": updated_prefs.get("notifications", {}),
            "chats": updated_prefs.get("chats", {}),
            "appearance": updated_prefs.get("appearance", {}),
            "storage": updated_prefs.get("storage", {}),
            "privacy": PrivacySettingsSerializer(privacy).data,
            "detail": "Settings updated successfully."
        })

    put = patch


# ==========================================
# 1. Notifications Settings
# ==========================================

class NotificationSettingsView(APIView):
    """
    Manage Notification Settings:
    - Message Alerts, Group Alerts/Notifications, Call Alerts & Ringing, In-App Sound Effects
    - Sounds, Vibration, Preview, Mute All
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "notifications") or {}
        data = dict(prefs)
        data["message_alerts"] = bool(prefs.get("message_alerts", True))
        data["group_notifications"] = bool(prefs.get("group_notifications", prefs.get("group_alerts", True)))
        data["call_alerts_and_ringing"] = bool(prefs.get("call_alerts", True))
        data["call_alerts"] = bool(prefs.get("call_alerts", True))
        data["in_app_sound_effects"] = bool(prefs.get("in_app_sound_effects", prefs.get("sounds", True)))
        data["notification_controls"] = {
            "message_alerts": {
                "value": data["message_alerts"],
                "description": "Direct-message push notifications"
            },
            "group_notifications": {
                "value": data["group_notifications"],
                "description": "Group messages and mentions"
            },
            "call_alerts_and_ringing": {
                "value": data["call_alerts_and_ringing"],
                "description": "Incoming call notifications"
            },
            "in_app_sound_effects": {
                "value": data["in_app_sound_effects"],
                "description": "Sound events inside the application"
            },
        }
        return Response(data)

    def patch(self, request):
        data = dict(request.data)
        if not isinstance(data, dict):
            return Response({"detail": "Invalid data format."}, status=status.HTTP_400_BAD_REQUEST)

        # Aliases
        if "group_notifications" in data:
            data["group_alerts"] = data["group_notifications"]
        if "in_app_sound_effects" in data:
            data["sounds"] = data["in_app_sound_effects"]
        if "call_alerts_and_ringing" in data:
            data["call_alerts"] = data["call_alerts_and_ringing"]

        # Validation for vibration options
        valid_vibrations = ["default", "short", "long", "off"]
        for vib_key in ["message_vibration", "group_vibration", "call_vibration"]:
            if vib_key in data and data[vib_key] not in valid_vibrations:
                return Response(
                    {"detail": f"{vib_key} must be one of: {', '.join(valid_vibrations)}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        updated = update_section_preferences(request.user.id, "notifications", data)
        return Response({
            "detail": "Notification settings updated successfully.",
            "settings": updated
        })

    put = patch


class NotificationMuteView(APIView):
    """Mute or unmute all notifications with predefined duration or custom timestamp."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        action = request.data.get("action", "mute")  # "mute" or "unmute"
        duration = request.data.get("duration")  # "8_hours", "1_week", "always", "off" or minutes (int)
        until = request.data.get("until")

        if action == "unmute" or duration == "off":
            updated = update_section_preferences(request.user.id, "notifications", {
                "mute_all": False,
                "mute_until": None,
            })
            return Response({
                "detail": "Notifications unmuted successfully.",
                "is_muted": False,
                "settings": updated,
            })

        mute_until_iso = None
        if until:
            mute_until_iso = str(until)
        elif duration == "8_hours":
            mute_until_iso = (timezone.now() + timedelta(hours=8)).isoformat()
        elif duration == "1_week":
            mute_until_iso = (timezone.now() + timedelta(days=7)).isoformat()
        elif duration == "always":
            mute_until_iso = None
        elif isinstance(duration, (int, float)):
            mute_until_iso = (timezone.now() + timedelta(minutes=int(duration))).isoformat()

        updated = update_section_preferences(request.user.id, "notifications", {
            "mute_all": True,
            "mute_until": mute_until_iso,
        })
        return Response({
            "detail": "Notifications muted successfully.",
            "is_muted": True,
            "mute_until": mute_until_iso,
            "settings": updated,
        })


# ==========================================
# 2. Chats Settings
# ==========================================

WALLPAPER_PRESETS = [
    {
        "id": "default_classic",
        "name": "Default Classic",
        "color": "#FFFFFF",
        "preview_color": "#F8FAFC",
        "text_color": "#0F172A",
    },
    {
        "id": "graphite_dark",
        "name": "Graphite Dark",
        "color": "#1E293B",
        "preview_color": "#0F172A",
        "text_color": "#FFFFFF",
    },
    {
        "id": "electric_lime",
        "name": "Electric Lime",
        "color": "#ECFCCB",
        "preview_color": "#D9F99D",
        "text_color": "#1E293B",
    },
    {
        "id": "sky_mist",
        "name": "Sky Mist",
        "color": "#E0F2FE",
        "preview_color": "#BAE6FD",
        "text_color": "#0F172A",
    },
    {
        "id": "rose_blossom",
        "name": "Rose Blossom",
        "color": "#FCE7F3",
        "preview_color": "#FBCFE8",
        "text_color": "#0F172A",
    },
    {
        "id": "sage_clean",
        "name": "Sage Clean",
        "color": "#DCFCE7",
        "preview_color": "#D1FAE5",
        "text_color": "#0F172A",
    },
]

THEME_OPTIONS = [
    {"id": "system", "label": "System", "description": "Follows your phone's appearance setting"},
    {"id": "light", "label": "Light", "description": "Always the bright palette"},
    {"id": "dark", "label": "Dark", "description": "Always the graphite palette"},
]


class ChatPreferencesView(APIView):
    """
    Manage Chat Settings matching the 3-section mobile layout:
    1. Appearance:
       - Theme: Light / Dark / System
       - Chat Wallpaper: Presets / custom background palette
       - Font Size: Small / Medium / Large
    2. Media & Links:
       - Show Link Previews: ON / OFF
       - Auto-download Media: Wi-Fi only / Wifi and cellular / Never
       - Media Quality: Data saver / Standard / HD quality
    3. Message Behaviour:
       - Read Receipts: ON / OFF
       - Typing Indicator: ON / OFF
       - Message Reactions: ON / OFF
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user_id = request.user.id
        chat_prefs = get_section_preferences(user_id, "chats") or {}
        app_prefs = get_section_preferences(user_id, "appearance") or {}
        priv_prefs = get_section_preferences(user_id, "privacy") or {}
        stor_prefs = get_section_preferences(user_id, "storage") or {}

        from .privacy_flow import _to_bool

        data = dict(chat_prefs)
        theme = app_prefs.get("theme_mode", chat_prefs.get("theme", "system"))
        wallpaper = app_prefs.get("wallpaper", chat_prefs.get("chat_wallpaper", {
            "preset": "default", "url": "", "color": "#0F172A", "blur": 0, "opacity": 1.0,
        }))
        font_size = app_prefs.get("font_size", chat_prefs.get("font_size", "medium"))
        show_link_previews = _to_bool(chat_prefs.get("show_link_previews", True))

        raw_auto_download = chat_prefs.get("auto_download_media", "wifi_only")
        if str(raw_auto_download).lower().strip() in ("wifi_and_cellular", "cellular", "mobile_data", "wifi and cellular"):
            auto_download_media = "wifi_and_cellular"
        elif str(raw_auto_download).lower().strip() in ("never", "none"):
            auto_download_media = "never"
        else:
            auto_download_media = "wifi_only"

        raw_media_quality = chat_prefs.get("media_quality", stor_prefs.get("upload_quality", "standard"))
        raw_mq_str = str(raw_media_quality).lower().strip()
        if raw_mq_str in ("data_saver", "data saver", "low"):
            media_quality = "data_saver"
        elif raw_mq_str in ("hd_quality", "hd quality"):
            media_quality = "hd_quality"
        elif raw_mq_str == "hd":
            media_quality = "hd"
        else:
            media_quality = "standard"

        read_receipts = _to_bool(priv_prefs.get("read_receipts", True))

        typing_raw = priv_prefs.get("typing_indicator", "everyone")
        typing_indicator_bool = (typing_raw != "nobody" and typing_raw is not False)

        message_reactions = _to_bool(chat_prefs.get("message_reactions", True))

        # Structured controls
        theme_control = {
            "value": theme,
            "options": ["system", "light", "dark"],
            "labels": {"system": "System", "light": "Light", "dark": "Dark"},
            "theme_options": THEME_OPTIONS,
            "description": "Applies to every chat thread on this device.",
        }
        wallpaper_control = {
            "value": wallpaper,
            "presets": WALLPAPER_PRESETS,
            "description": "Select a preset background palette for all your chat threads.",
        }
        font_size_control = {
            "value": font_size,
            "options": ["small", "medium", "large"],
            "labels": {"small": "Small", "medium": "Medium", "large": "Large"},
            "description": "Message text font size",
        }
        show_link_previews_control = {
            "value": show_link_previews,
            "status": "on" if show_link_previews else "off",
            "options": ["on", "off"],
            "labels": {"on": "On", "off": "Off"},
            "description": "Enable or disable link previews",
        }
        auto_download_control = {
            "value": auto_download_media,
            "options": ["wifi_only", "wifi_and_cellular", "never"],
            "labels": {
                "wifi_only": "Wi-Fi only",
                "wifi_and_cellular": "Wifi and cellular",
                "never": "Never",
            },
            "description": "Automatic media download condition",
        }
        media_quality_control = {
            "value": media_quality,
            "options": ["data_saver", "standard", "hd_quality"],
            "labels": {
                "data_saver": "Data saver",
                "standard": "Standard",
                "hd_quality": "HD quality",
                "hd": "HD quality",
            },
            "description": "Media upload quality (Data saver / Standard / HD quality)",
        }
        read_receipts_control = {
            "value": read_receipts,
            "status": "on" if read_receipts else "off",
            "options": ["on", "off"],
            "labels": {"on": "On", "off": "Off"},
            "description": "Send or suppress read status",
        }
        typing_indicator_control = {
            "value": typing_indicator_bool,
            "status": "on" if typing_indicator_bool else "off",
            "options": ["on", "off"],
            "labels": {"on": "On", "off": "Off"},
            "privacy_setting": typing_raw,
            "description": "Show or hide typing status",
        }
        message_reactions_control = {
            "value": message_reactions,
            "status": "on" if message_reactions else "off",
            "options": ["on", "off"],
            "labels": {"on": "On", "off": "Off"},
            "description": "Enable or disable emoji reactions",
        }

        sections = {
            "appearance": {
                "title": "Appearance",
                "theme": theme_control,
                "chat_wallpaper": wallpaper_control,
                "font_size": font_size_control,
            },
            "media_and_links": {
                "title": "Media & Links",
                "show_link_previews": show_link_previews_control,
                "auto_download_media": auto_download_control,
                "media_quality": media_quality_control,
            },
            "message_behaviour": {
                "title": "Message Behaviour",
                "read_receipts": read_receipts_control,
                "typing_indicator": typing_indicator_control,
                "message_reactions": message_reactions_control,
            },
        }

        chat_controls = {
            "theme": theme_control,
            "chat_wallpaper": wallpaper_control,
            "font_size": font_size_control,
            "show_link_previews": show_link_previews_control,
            "auto_download_media": auto_download_control,
            "media_quality": media_quality_control,
            "read_receipts": read_receipts_control,
            "typing_indicator": typing_indicator_control,
            "message_reactions": message_reactions_control,
        }

        data.update({
            "theme": theme,
            "chat_wallpaper": wallpaper,
            "font_size": font_size,
            "show_link_previews": show_link_previews,
            "auto_download_media": auto_download_media,
            "media_quality": media_quality,
            "read_receipts": read_receipts,
            "typing_indicator": typing_indicator_bool,
            "message_reactions": message_reactions,
            "sections": sections,
            "chat_controls": chat_controls,
        })
        return Response(data)

    def patch(self, request):
        data = dict(request.data)
        if not isinstance(data, dict):
            return Response({"detail": "Invalid data format."}, status=status.HTTP_400_BAD_REQUEST)

        valid_frequencies = ["off", "daily", "weekly", "monthly"]
        if "auto_backup_frequency" in data and data["auto_backup_frequency"] not in valid_frequencies:
            return Response(
                {"detail": f"auto_backup_frequency must be one of: {', '.join(valid_frequencies)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_id = request.user.id
        app_updates = {}
        priv_updates = {}
        stor_updates = {}
        from .privacy_flow import _to_bool
        from .models import UserPrivacySettings

        if "theme" in data:
            val = str(data["theme"]).lower().strip()
            if val in ("light", "dark", "system"):
                app_updates["theme_mode"] = val
                app_updates["theme"] = val
                data["theme"] = val

        if "chat_wallpaper" in data or "wallpaper" in data or "preset" in data:
            wall = data.get("chat_wallpaper") or data.get("wallpaper") or data.get("preset")
            if isinstance(wall, str):
                found = next((p for p in WALLPAPER_PRESETS if p["id"] == wall.lower()), None)
                if not found:
                    legacy_map = {
                        "default_canvas": "default_classic",
                        "default": "default_classic",
                        "obsidian_dark": "graphite_dark",
                        "midnight_navy": "graphite_dark",
                        "exi_lime_glow": "electric_lime",
                        "soft_lavender": "rose_blossom",
                    }
                    mapped_id = legacy_map.get(wall.lower())
                    found = next((p for p in WALLPAPER_PRESETS if p["id"] == mapped_id), None)
                if found:
                    wall = {
                        "preset": found["id"],
                        "name": found["name"],
                        "color": found["color"],
                        "blur": 0,
                        "opacity": 1.0,
                    }
                else:
                    wall = {"preset": wall, "color": "#FFFFFF", "blur": 0, "opacity": 1.0}
            app_updates["wallpaper"] = wall
            data["chat_wallpaper"] = wall

        if "font_size" in data:
            fval = str(data["font_size"]).lower().strip()
            if fval in ("small", "medium", "large"):
                app_updates["font_size"] = fval
                data["font_size"] = fval

        if "show_link_previews" in data:
            slp_val = _to_bool(data["show_link_previews"])
            data["show_link_previews"] = slp_val

        if "auto_download_media" in data:
            ad_val = str(data["auto_download_media"]).lower().strip().replace("-", "_").replace(" ", "_")
            if ad_val in ("wifi_only", "wifi"):
                ad_norm = "wifi_only"
            elif ad_val in ("wifi_and_cellular", "wifi_cellular", "cellular", "mobile_data"):
                ad_norm = "wifi_and_cellular"
            elif ad_val in ("never", "none"):
                ad_norm = "never"
            else:
                ad_norm = data["auto_download_media"]
            data["auto_download_media"] = ad_norm

        if "media_quality" in data:
            mq_val = str(data["media_quality"]).lower().strip().replace(" ", "_")
            if mq_val in ("data_saver", "datasaver", "low"):
                mq_norm = "data_saver"
            elif mq_val in ("hd_quality", "hd quality"):
                mq_norm = "hd_quality"
            elif mq_val == "hd":
                mq_norm = "hd"
            elif mq_val == "standard":
                mq_norm = "standard"
            else:
                mq_norm = data["media_quality"]
            data["media_quality"] = mq_norm
            stor_updates["upload_quality"] = mq_norm
            stor_updates["download_quality"] = mq_norm

        if "read_receipts" in data:
            rr_val = _to_bool(data["read_receipts"])
            priv_updates["read_receipts"] = rr_val
            data["read_receipts"] = rr_val
            db_s = UserPrivacySettings.objects.filter(user=request.user).first()
            if db_s:
                db_s.read_receipts_enabled = rr_val
                db_s.save(update_fields=["read_receipts_enabled"])

        if "typing_indicator" in data:
            ti_raw = data["typing_indicator"]
            if isinstance(ti_raw, str) and ti_raw.lower() in ("on", "off"):
                ti_bool = (ti_raw.lower() == "on")
            elif isinstance(ti_raw, bool):
                ti_bool = ti_raw
            else:
                ti_bool = (str(ti_raw).lower() != "nobody")
            priv_updates["typing_indicator"] = "everyone" if ti_bool else "nobody"
            data["typing_indicator"] = ti_bool

        if "message_reactions" in data:
            mr_val = _to_bool(data["message_reactions"])
            data["message_reactions"] = mr_val

        if app_updates:
            update_section_preferences(user_id, "appearance", app_updates)
        if priv_updates:
            update_section_preferences(user_id, "privacy", priv_updates)
        if stor_updates:
            update_section_preferences(user_id, "storage", stor_updates)

        updated = update_section_preferences(user_id, "chats", data)
        return Response({
            "detail": "Chat settings updated successfully.",
            "settings": updated,
        })

    put = patch


class ChatWallpaperView(APIView):
    """
    GET   /api/settings/chats/wallpaper/
    PATCH /api/settings/chats/wallpaper/
    Directly manage Chat Wallpaper presets (Image 1):
    - Default Classic, Graphite Dark, Electric Lime, Sky Mist, Rose Blossom, Sage Clean
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        app_prefs = get_section_preferences(request.user.id, "appearance") or {}
        chat_prefs = get_section_preferences(request.user.id, "chats") or {}
        active_wallpaper = app_prefs.get("wallpaper", chat_prefs.get("chat_wallpaper", {
            "preset": "default_classic", "url": "", "color": "#FFFFFF", "blur": 0, "opacity": 1.0,
        }))
        active_preset = active_wallpaper.get("preset", "default_classic") if isinstance(active_wallpaper, dict) else str(active_wallpaper)

        return Response({
            "title": "Chat Wallpaper",
            "sheet_title": "Chat Wallpaper",
            "description": "Select a preset background palette for all your chat threads.",
            "active_preset": active_preset,
            "wallpaper": active_wallpaper,
            "presets": WALLPAPER_PRESETS,
        })

    def patch(self, request):
        preset_choice = request.data.get("preset") or request.data.get("preset_id") or request.data.get("chat_wallpaper") or request.data.get("wallpaper")
        if isinstance(preset_choice, dict) and "preset" in preset_choice:
            preset_choice = preset_choice["preset"]

        found = next((p for p in WALLPAPER_PRESETS if p["id"] == str(preset_choice).lower()), None)
        if not found:
            legacy_map = {
                "default_canvas": "default_classic",
                "default": "default_classic",
                "obsidian_dark": "graphite_dark",
                "midnight_navy": "graphite_dark",
                "exi_lime_glow": "electric_lime",
                "soft_lavender": "rose_blossom",
            }
            mapped_id = legacy_map.get(str(preset_choice).lower())
            found = next((p for p in WALLPAPER_PRESETS if p["id"] == mapped_id), None)

        if found:
            wallpaper_val = {
                "preset": found["id"],
                "name": found["name"],
                "color": found["color"],
                "blur": 0,
                "opacity": 1.0,
            }
        else:
            wallpaper_val = request.data.get("wallpaper") or {
                "preset": "default_classic",
                "name": "Default Classic",
                "color": "#FFFFFF",
                "blur": 0,
                "opacity": 1.0,
            }

        user_id = request.user.id
        app_prefs = get_section_preferences(user_id, "appearance") or {}
        app_prefs["wallpaper"] = wallpaper_val
        update_section_preferences(user_id, "appearance", app_prefs)

        chat_prefs = get_section_preferences(user_id, "chats") or {}
        chat_prefs["chat_wallpaper"] = wallpaper_val
        update_section_preferences(user_id, "chats", chat_prefs)

        return Response({
            "detail": "Chat wallpaper updated successfully.",
            "active_preset": wallpaper_val.get("preset"),
            "wallpaper": wallpaper_val,
            "presets": WALLPAPER_PRESETS,
        })

    put = patch


class ChatThemeView(APIView):
    """
    GET   /api/settings/chats/theme/
    PATCH /api/settings/chats/theme/
    Directly manage Choose Theme bottom sheet (Image 2):
    - System ("Follows your phone's appearance setting")
    - Light ("Always the bright palette")
    - Dark ("Always the graphite palette")
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        app_prefs = get_section_preferences(request.user.id, "appearance") or {}
        chat_prefs = get_section_preferences(request.user.id, "chats") or {}
        active_theme = app_prefs.get("theme_mode", chat_prefs.get("theme", "system"))

        return Response({
            "title": "Choose Theme",
            "sheet_title": "Choose Theme",
            "description": "Applies to every chat thread on this device.",
            "active_theme": active_theme,
            "theme": active_theme,
            "options": ["system", "light", "dark"],
            "theme_options": THEME_OPTIONS,
        })

    def patch(self, request):
        theme_val = str(request.data.get("theme") or request.data.get("theme_mode", "system")).lower().strip()
        if theme_val not in ("system", "light", "dark"):
            return Response({"detail": "Theme must be 'system', 'light', or 'dark'."}, status=status.HTTP_400_BAD_REQUEST)

        user_id = request.user.id
        app_prefs = get_section_preferences(user_id, "appearance") or {}
        app_prefs["theme_mode"] = theme_val
        app_prefs["theme"] = theme_val
        update_section_preferences(user_id, "appearance", app_prefs)

        chat_prefs = get_section_preferences(user_id, "chats") or {}
        chat_prefs["theme"] = theme_val
        update_section_preferences(user_id, "chats", chat_prefs)

        return Response({
            "detail": "Theme updated successfully.",
            "active_theme": theme_val,
            "theme": theme_val,
            "theme_options": THEME_OPTIONS,
        })

    put = patch


class ChatBackupView(APIView):
    """Get backup status/settings, update backup preferences, or create a manual chat backup (with optional Google Drive upload)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_google_drive_status

        prefs = get_section_preferences(request.user.id, "chats")
        sec_prefs = get_section_preferences(request.user.id, "security")
        gdrive = get_google_drive_status(request.user.id)
        return Response({
            "last_backup_at": prefs.get("last_backup_at"),
            "last_backup_size": prefs.get("last_backup_size", 0),
            "last_backup_size_kb": round(prefs.get("last_backup_size", 0) / 1024, 2),
            "auto_backup_frequency": prefs.get("auto_backup_frequency", "off"),
            "backup_over_wifi_only": prefs.get("backup_over_wifi_only", True),
            "include_videos": prefs.get("include_videos", True),
            "encrypted_backup": bool(sec_prefs.get("encrypted_backup", False)),
            **gdrive,
        })

    def patch(self, request):
        data = request.data
        updates = {}
        if "auto_backup_frequency" in data:
            valid = ("off", "manual_only", "daily", "weekly", "monthly")
            freq = str(data["auto_backup_frequency"]).strip().lower()
            if freq not in valid:
                return Response(
                    {"detail": f"auto_backup_frequency must be one of: {', '.join(valid)}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            updates["auto_backup_frequency"] = freq
        if "backup_over_wifi_only" in data:
            updates["backup_over_wifi_only"] = bool(data["backup_over_wifi_only"])
        if "include_videos" in data:
            updates["include_videos"] = bool(data["include_videos"])
        if updates:
            update_section_preferences(request.user.id, "chats", updates)
        if "encrypted_backup" in data:
            update_section_preferences(request.user.id, "security", {"encrypted_backup": bool(data["encrypted_backup"])})
        return self.get(request)

    put = patch

    def post(self, request):
        from .user_preferences import get_google_drive_status, upload_backup_to_google_drive

        include_videos = request.data.get("include_videos", True)
        gdrive = get_google_drive_status(request.user.id)
        explicit_drive = request.data.get("upload_to_drive")

        if explicit_drive is True and not gdrive["google_drive_connected"]:
            return Response(
                {
                    "detail": "Google Drive is not connected. Connect Google Drive first or omit upload_to_drive for local backup.",
                    "google_drive_connected": False,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = create_chat_backup(request.user, include_videos=bool(include_videos))
        drive_result = {
            "uploaded_to_drive": False,
            "google_drive_connected": gdrive["google_drive_connected"],
            "drive_file_id": gdrive.get("drive_file_id", ""),
            "drive_synced_at": gdrive.get("drive_synced_at"),
        }

        should_upload = gdrive["google_drive_connected"] and explicit_drive is not False
        if should_upload:
            try:
                drive_result.update(upload_backup_to_google_drive(request.user, result["backup_payload"]))
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "Chat backup created successfully.",
            **result["backup_info"],
            **drive_result,
            "backup_payload": result["backup_payload"],
        }, status=status.HTTP_201_CREATED)


class ChatRestoreView(APIView):
    """Restore chat conversations, messages, and preferences from backup JSON or connected Google Drive."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import (
            download_backup_from_google_drive,
            get_google_drive_status,
            restore_chat_backup,
        )

        source = str(request.data.get("source") or "").strip().lower()
        backup_data = request.data.get("backup_payload")
        if backup_data is None and "conversations" in request.data:
            backup_data = request.data

        if source == "google_drive" or (backup_data is None and get_google_drive_status(request.user.id)["google_drive_connected"]):
            try:
                backup_data = download_backup_from_google_drive(request.user)
                source = "google_drive"
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(backup_data, dict) or "conversations" not in backup_data:
            return Response(
                {"detail": "Invalid backup payload format. Provide 'backup_payload' with 'conversations' or use source='google_drive'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        restore_stats = restore_chat_backup(request.user, backup_data)
        return Response({
            "detail": "Chat backup restored successfully.",
            "source": source or "payload",
            **restore_stats,
        })


class ChatHistoryExportView(APIView):
    """Export formatted chat history (all or specific chat)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        chat_id = request.query_params.get("chat_id")
        export_data = export_user_chat_history(request.user, chat_id=chat_id)
        return Response(export_data)


class ChatHistoryClearAllView(APIView):
    """Clear message history across all user conversations."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from chats.models import ConversationParticipant
        count = ConversationParticipant.objects.filter(
            user=request.user,
            deleted_at__isnull=True
        ).update(cleared_at=timezone.now())

        return Response({
            "detail": "All chat histories cleared successfully.",
            "cleared_chats_count": count,
        })


class ChatHistoryDeleteAllView(APIView):
    """Delete all conversations for the user."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from chats.models import ConversationParticipant
        count = ConversationParticipant.objects.filter(
            user=request.user,
            deleted_at__isnull=True
        ).update(
            deleted_at=timezone.now(),
            is_pinned=False,
            is_archived=False,
        )

        return Response({
            "detail": "All chats deleted successfully.",
            "deleted_chats_count": count,
        })


class ChatArchiveAllView(APIView):
    """Archive all active chats for the user."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from chats.models import ConversationParticipant
        count = ConversationParticipant.objects.filter(
            user=request.user,
            deleted_at__isnull=True,
            is_archived=False,
        ).update(is_archived=True)

        return Response({
            "detail": "All active chats archived successfully.",
            "archived_count": count,
        })


class ChatUnarchiveAllView(APIView):
    """Unarchive all archived chats for the user."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from chats.models import ConversationParticipant
        count = ConversationParticipant.objects.filter(
            user=request.user,
            is_archived=True,
        ).update(is_archived=False)

        return Response({
            "detail": "All chats unarchived successfully.",
            "unarchived_count": count,
        })


# ==========================================
# 3. Appearance Settings
# ==========================================

class AppearanceSettingsView(APIView):
    """
    Manage Appearance Settings:
    - Light / Dark / System Theme Mode
    - Chat Theme & Accent Colors
    - Wallpaper Preset / Custom URL / Opacity
    - Font Size
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "appearance")
        return Response(prefs)

    def patch(self, request):
        data = request.data
        if not isinstance(data, dict):
            return Response({"detail": "Invalid data format."}, status=status.HTTP_400_BAD_REQUEST)

        valid_modes = ["light", "dark", "system"]
        theme_val = data.get("theme_mode") or data.get("theme")
        if theme_val and theme_val not in valid_modes:
            return Response(
                {"detail": f"theme_mode must be one of: {', '.join(valid_modes)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_font_sizes = ["small", "medium", "large", "extra_large"]
        if "font_size" in data and data["font_size"] not in valid_font_sizes:
            return Response(
                {"detail": f"font_size must be one of: {', '.join(valid_font_sizes)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_chat_themes = ["classic", "emerald", "ocean", "sunset", "midnight", "rose", "lavender", "custom"]
        if "chat_theme" in data and data["chat_theme"] not in valid_chat_themes:
            return Response(
                {"detail": f"chat_theme must be one of: {', '.join(valid_chat_themes)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        updated = update_section_preferences(request.user.id, "appearance", data)
        return Response({
            "detail": "Appearance settings updated successfully.",
            "settings": updated
        })

    put = patch


# ==========================================
# 4. Storage Settings & Management
# ==========================================

def to_bool(val, default=False):
    """Robustly parse boolean from json, form-data, or query parameters."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return str(val).lower().strip() in ("true", "1", "t", "yes")


class StorageSettingsView(APIView):
    """
    10.4 Auto-Download Preferences & Low Data Usage:
    Separate network conditions:
    - mobile_data: [photos, audio, videos, documents]
    - wifi: [photos, audio, videos, documents]
    - roaming: [photos, audio, videos, documents]
    - low_data_usage_calls: bool
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_storage_data_flow
        prefs = get_section_preferences(request.user.id, "storage")
        usage_summary = get_storage_usage(request.user)
        flow_data = get_storage_data_flow(request.user)
        return Response({
            "settings": prefs,
            "usage_summary": usage_summary,
            "flow": flow_data["flow"],
            "cache_and_temp": flow_data["flow"]["clear_cache_and_temp"],
            "auto_download_wifi": flow_data["flow"]["auto_download_wifi"],
            "auto_download_cellular": flow_data["flow"]["auto_download_cellular"],
        })

    def patch(self, request):
        from .user_preferences import update_storage_data_flow, get_storage_data_flow
        if hasattr(request.data, "getlist"):
            data = {k: request.data.getlist(k) if len(request.data.getlist(k)) > 1 else request.data.get(k) for k in request.data.keys()}
        else:
            data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        if not isinstance(data, dict):
            return Response({"detail": "Invalid data format."}, status=status.HTTP_400_BAD_REQUEST)

        valid_categories = {"photos", "photo", "image", "videos", "video", "documents", "document", "doc", "audio", "voice"}

        # Validate network condition lists
        for net_key in ["mobile_data", "cellular", "wifi", "roaming", "auto_download_mobile", "auto_download_cellular", "auto_download_wifi", "auto_download_roaming"]:
            if net_key in data:
                val = data[net_key]
                if isinstance(val, str):
                    val = [v.strip() for v in val.split(",") if v.strip()]
                    data[net_key] = val
                if not isinstance(val, list):
                    return Response(
                        {"detail": f"{net_key} must be a list of media types (photos, videos, documents, audio)."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                for item in val:
                    if str(item).lower() not in valid_categories:
                        return Response(
                            {"detail": f"Invalid media type '{item}' in {net_key}. Allowed: photos, videos, documents, audio."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

        if "low_data_usage_calls" in data:
            data["low_data_usage_calls"] = to_bool(data["low_data_usage_calls"], False)

        # Sync cellular and mobile_data
        if "cellular" in data and "mobile_data" not in data:
            data["mobile_data"] = data["cellular"]
        elif "mobile_data" in data and "cellular" not in data:
            data["cellular"] = data["mobile_data"]

        updated = update_section_preferences(request.user.id, "storage", data)
        if "low_data_usage_calls" in data:
            # One setting with Call Settings' "low data mode".
            from .user_preferences import set_low_data_calls
            set_low_data_calls(request.user.id, data["low_data_usage_calls"])
        flow_data = get_storage_data_flow(request.user)
        return Response({
            "detail": "Storage settings updated successfully.",
            "settings": updated,
            "flow": flow_data["flow"],
        })

    put = patch


class StorageDataFlowView(APIView):
    """
    Storage & Data backend flow:
    - Clear Cache & Temporary Data
    - Auto-download Media on Wi-Fi
    - Auto-download on Cellular

    GET   /api/settings/storage/flow/  — Get full flow structure
    PATCH /api/settings/storage/flow/  — Update settings or clear cache
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_storage_data_flow
        return Response(get_storage_data_flow(request.user))

    def patch(self, request):
        from .user_preferences import update_storage_data_flow, get_storage_data_flow
        updated = update_storage_data_flow(request.user, request.data)
        return Response({
            "detail": "Storage & Data settings updated successfully.",
            **updated,
        })

    put = patch


class StorageCacheView(APIView):
    """
    Cache & Temporary Data:
    GET  /api/settings/storage/cache/        — Get current cache & temp file usage
    POST /api/settings/storage/clear-cache/   — Clear cache & temporary data
    POST /api/settings/storage/cache/clear/  — Clear cache & temporary data
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_cache_and_temp_usage
        usage = get_cache_and_temp_usage(request.user)
        return Response({
            "title": "Clear Cache & Temporary Data",
            "description": "Frees up storage used by cached files, temporary media, and preview thumbnails without deleting your chat messages or saved media.",
            "can_clear": True,
            **usage,
        })

    def post(self, request):
        from .user_preferences import clear_cache_and_temp_data
        result = clear_cache_and_temp_data(request.user)
        return Response(result)


class StorageWifiAutoDownloadView(APIView):
    """
    Auto-download Media on Wi-Fi:
    GET   /api/settings/storage/wifi/  — Get Wi-Fi auto-download preferences
    PATCH /api/settings/storage/wifi/  — Update Wi-Fi auto-download preferences
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_storage_data_flow
        flow = get_storage_data_flow(request.user)
        return Response(flow["flow"]["auto_download_wifi"])

    def patch(self, request):
        from .user_preferences import update_storage_data_flow, get_storage_data_flow
        # "selected": [] means "none" — not "missing" — so test for the key.
        if "selected" in request.data:
            val = request.data.get("selected")
        elif "media_types" in request.data:
            val = request.data.get("media_types")
        else:
            val = request.data
        updated = update_storage_data_flow(request.user, {
            "auto_download_wifi": val,
        })
        return Response({
            "detail": "Wi-Fi auto-download settings updated successfully.",
            **updated["flow"]["auto_download_wifi"],
        })

    put = patch


class StorageCellularAutoDownloadView(APIView):
    """
    Auto-download on Cellular:
    GET   /api/settings/storage/cellular/  — Get Cellular auto-download preferences
    PATCH /api/settings/storage/cellular/  — Update Cellular auto-download preferences
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_storage_data_flow
        flow = get_storage_data_flow(request.user)
        return Response(flow["flow"]["auto_download_cellular"])

    def patch(self, request):
        from .user_preferences import update_storage_data_flow, get_storage_data_flow
        # "selected": [] means "none" — not "missing" — so test for the key.
        if "selected" in request.data:
            val = request.data.get("selected")
        elif "media_types" in request.data:
            val = request.data.get("media_types")
        else:
            val = request.data
        updated = update_storage_data_flow(request.user, {
            "auto_download_cellular": val,
        })
        return Response({
            "detail": "Cellular auto-download settings updated successfully.",
            **updated["flow"]["auto_download_cellular"],
        })

    put = patch


class StorageUsageView(APIView):
    """
    10.1 Storage Usage:
    Returns categorized breakdown:
    Photos, Videos, Documents, Audio, Total.
    With raw bytes, item counts, and human-readable formatted sizes (e.g. 2.4 GB, 850 MB).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        usage = get_storage_usage(request.user)
        return Response(usage)


class StorageChatsView(APIView):
    """List chats ranked by storage usage with individual stats and formatted sizes."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        chats_breakdown = get_chat_storage_breakdown(request.user)
        return Response({
            "total_chats": len(chats_breakdown),
            "chats": chats_breakdown,
        })


class ManageStorageView(APIView):
    """
    10.2 Manage Storage Overview:
    Summarizes counts, total bytes, and formatted sizes for:
    - Large Files
    - Frequently Forwarded
    - Old Media
    - Unused Media
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        days_threshold = request.query_params.get("days_threshold", "30")
        min_size_mb = request.query_params.get("min_size_mb", "5.0")
        try:
            days_threshold = int(days_threshold)
        except ValueError:
            days_threshold = 30
        try:
            min_size_mb = float(min_size_mb)
        except ValueError:
            min_size_mb = 5.0

        overview = get_manage_storage_overview(
            request.user,
            days_threshold=days_threshold,
            min_size_mb=min_size_mb
        )
        return Response(overview)


class ManageStorageCategoryView(APIView):
    """
    10.2 Manage Storage Category Listing:
    Lists items belonging to one of:
    - large_files
    - frequently_forwarded
    - old_media
    - unused_media
    Supports sorting: 'largest', 'newest', 'oldest'.
    Supports pagination: limit, offset.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        category = request.query_params.get("category", "large_files")
        sort = request.query_params.get("sort", "largest")
        limit = request.query_params.get("limit", "50")
        offset = request.query_params.get("offset", "0")
        days_threshold = request.query_params.get("days_threshold", "30")
        min_size_mb = request.query_params.get("min_size_mb", "5.0")

        try:
            limit = max(1, min(100, int(limit)))
            offset = max(0, int(offset))
            days_threshold = int(days_threshold)
            min_size_mb = float(min_size_mb)
        except ValueError:
            limit = 50
            offset = 0
            days_threshold = 30
            min_size_mb = 5.0

        data = get_manage_storage_category(
            user=request.user,
            category=category,
            sort=sort,
            limit=limit,
            offset=offset,
            days_threshold=days_threshold,
            min_size_mb=min_size_mb,
        )
        return Response(data)


class ManageStorageDeleteView(APIView):
    """
    10.2 Batch Delete Action:
    Allows:
    - Select Multiple: item_ids list
    - Select All: select_all=True with category
    CRITICAL MESSAGE RETENTION:
    Deleting downloaded media does NOT automatically delete the message
    unless delete_message=True is explicitly passed.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        item_ids = request.data.get("item_ids") or []
        select_all = to_bool(request.data.get("select_all", False), False)
        category = request.data.get("category")
        delete_message = to_bool(request.data.get("delete_message", False), False)
        days_threshold = request.data.get("days_threshold", 30)
        min_size_mb = request.data.get("min_size_mb", 5.0)

        if not select_all and not item_ids:
            return Response(
                {"detail": "Either item_ids list or select_all=true with category is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if select_all and not category:
            return Response(
                {"detail": "Category is required when select_all is true."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = delete_manage_storage_items(
            user=request.user,
            item_ids=item_ids,
            select_all=select_all,
            category=category,
            delete_message=delete_message,
            days_threshold=days_threshold,
            min_size_mb=min_size_mb,
        )

        return Response({
            "detail": "Selected items deleted successfully.",
            **result,
        })


class StorageLargeFilesView(APIView):
    """
    10.3 Large Files:
    List files exceeding size threshold (default 5MB or ?min_size_mb=).
    Supports sorting: 'largest', 'newest', 'oldest'.
    Supports media_type filter: 'photos', 'videos', 'documents', 'audio'.
    Supports pagination: page, page_size, limit, offset.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        min_mb = request.query_params.get("min_size_mb", "5.0")
        sort = request.query_params.get("sort", "largest")
        media_type = request.query_params.get("media_type")

        # Pagination parameters
        page = request.query_params.get("page")
        page_size = request.query_params.get("page_size") or request.query_params.get("limit", "50")

        try:
            min_mb_float = float(min_mb)
        except ValueError:
            min_mb_float = 5.0

        try:
            limit = max(1, min(100, int(page_size)))
        except ValueError:
            limit = 50

        if page:
            try:
                page_int = max(1, int(page))
                offset = (page_int - 1) * limit
            except ValueError:
                offset = 0
        else:
            try:
                offset = max(0, int(request.query_params.get("offset", "0")))
            except ValueError:
                offset = 0

        min_bytes = int(min_mb_float * 1024 * 1024)
        result = get_large_files(
            request.user,
            min_size_bytes=min_bytes,
            sort=sort,
            media_type=media_type,
            limit=limit,
            offset=offset,
        )

        return Response(result)


class StorageLargeFilesDeleteView(APIView):
    """
    10.3 Delete selected large media or message attachments.
    CRITICAL: delete_message=False preserves the message text and history.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        file_ids = request.data.get("file_ids") or request.data.get("item_ids") or []
        delete_message = to_bool(request.data.get("delete_message", False), False)

        if not file_ids:
            return Response(
                {"detail": "file_ids list is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = delete_manage_storage_items(
            user=request.user,
            item_ids=file_ids,
            delete_message=delete_message,
        )

        return Response({
            "detail": "Files deleted successfully.",
            **result,
        })


class StorageClearMediaView(APIView):
    """
    10.5 Clear Media:
    Allows clearing:
    - clear_photos: bool
    - clear_videos: bool
    - clear_documents: bool
    - clear_audio: bool
    - media_types: list of categories
    CRITICAL MESSAGE RETENTION:
    Deleting downloaded media should NOT automatically delete the message
    unless the user explicitly chooses that (delete_message=True).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        chat_id = request.data.get("chat_id")
        clear_photos = to_bool(request.data.get("clear_photos", False), False)
        clear_videos = to_bool(request.data.get("clear_videos", False), False)
        clear_documents = to_bool(request.data.get("clear_documents", False), False)
        clear_audio = to_bool(request.data.get("clear_audio", False), False)
        media_types = request.data.get("media_types")
        keep_starred = to_bool(request.data.get("keep_starred", True), True)
        older_than_days = request.data.get("older_than_days")
        delete_message = to_bool(request.data.get("delete_message", False), False)

        result = clear_user_media(
            user=request.user,
            chat_id=chat_id,
            clear_photos=clear_photos,
            clear_videos=clear_videos,
            clear_documents=clear_documents,
            clear_audio=clear_audio,
            media_types=media_types,
            keep_starred=keep_starred,
            older_than_days=older_than_days,
            delete_message=delete_message,
            dry_run=False,
        )

        return Response({
            "detail": "Media cleared successfully.",
            **result,
        })


class StorageClearMediaPreviewView(APIView):
    """
    10.5 Clear Media Preview:
    Simulates clearing media and returns estimated freed bytes, formatted sizes,
    and category breakdown without modifying any data.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        chat_id = request.data.get("chat_id")
        clear_photos = to_bool(request.data.get("clear_photos", False), False)
        clear_videos = to_bool(request.data.get("clear_videos", False), False)
        clear_documents = to_bool(request.data.get("clear_documents", False), False)
        clear_audio = to_bool(request.data.get("clear_audio", False), False)
        media_types = request.data.get("media_types")
        keep_starred = to_bool(request.data.get("keep_starred", True), True)
        older_than_days = request.data.get("older_than_days")
        delete_message = to_bool(request.data.get("delete_message", False), False)

        result = clear_user_media(
            user=request.user,
            chat_id=chat_id,
            clear_photos=clear_photos,
            clear_videos=clear_videos,
            clear_documents=clear_documents,
            clear_audio=clear_audio,
            media_types=media_types,
            keep_starred=keep_starred,
            older_than_days=older_than_days,
            delete_message=delete_message,
            dry_run=True,
        )

        return Response({
            "detail": "Media clear preview calculated.",
            **result,
        })


# ============================================================
# SECURITY SECTION
# ============================================================

class SecurityFlowView(APIView):
    """
    Security settings master flow:
    1. App Security (App Lock, Change Passcode, Use Biometrics)
    2. Two-Step Verification (Enable Two-Step Verification)
    3. Encryption (in transit, not end-to-end)
    4. Active Sessions (Manage Devices)
    5. Security Alerts (Show Security Notifications)

    GET   /api/security/flow/  — Full security flow
    PATCH /api/security/flow/  — Master update across sections
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_security_flow_data
        return Response(get_security_flow_data(request.user, request))

    def patch(self, request):
        from .user_preferences import update_security_flow_data
        try:
            updated = update_security_flow_data(request.user, request.data, request)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "detail": "Security settings updated successfully.",
            **updated,
        })

    put = patch


class AppSecurityView(APIView):
    """
    App Security:
    - App Lock
    - Change Passcode
    - Use Biometrics

    GET   /api/security/app-security/
    PATCH /api/security/app-security/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_security_flow_data
        data = get_security_flow_data(request.user, request)
        return Response(data["flow"]["app_security"])

    def patch(self, request):
        from .user_preferences import update_security_flow_data
        try:
            updated = update_security_flow_data(request.user, {
                "app_security": request.data,
                **request.data,
            }, request)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "detail": "App Security settings updated successfully.",
            **updated["flow"]["app_security"],
        })

    put = patch


class ChangePasscodeView(APIView):
    """
    Passcode configuration & verification:
    POST /api/security/passcode/change/ — Set or change passcode (4-8 digits)
    POST /api/security/passcode/verify/ — Verify passcode
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        action = request.data.get("action", "change")
        pin = str(request.data.get("passcode") or request.data.get("pin") or "").strip()

        if action == "verify" or "verify" in request.path:
            from .user_preferences import verify_passcode
            if not pin:
                return Response({"detail": "Passcode is required."}, status=status.HTTP_400_BAD_REQUEST)
            if verify_passcode(pin, request.user.id):
                return Response({"detail": "Passcode verified successfully.", "verified": True})
            return Response({"detail": "Incorrect passcode.", "verified": False}, status=status.HTTP_400_BAD_REQUEST)

        # Set / change
        if not pin.isdigit() or not (4 <= len(pin) <= 8):
            return Response({"detail": "Passcode must be 4–8 digits."}, status=status.HTTP_400_BAD_REQUEST)

        from .user_preferences import update_security_flow_data
        try:
            update_security_flow_data(request.user, {
                "passcode": pin,
                "current_passcode": request.data.get("current_passcode") or request.data.get("current_pin"),
            }, request)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "detail": "Passcode changed successfully.",
            "passcode_set": True,
            "app_lock_enabled": True,
        })


class EncryptionInfoView(APIView):
    """
    Encryption:
    GET /api/security/encryption/ — How messages and calls are protected
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_security_flow_data
        data = get_security_flow_data(request.user, request)
        return Response(data["flow"]["encryption"])


class SecurityDevicesManageView(APIView):
    """
    Active Sessions / Manage Devices:
    GET  /api/security/devices/               — List active sessions
    POST /api/security/devices/logout-others/ — Terminate all other sessions
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_security_flow_data
        data = get_security_flow_data(request.user, request)
        return Response(data["flow"]["active_sessions"])

    def post(self, request):
        from accounts.models import UserDevice
        current_device_id = request.data.get("current_device_id") or request.query_params.get("device_id")
        qs = UserDevice.objects.filter(user=request.user, is_active=True)
        device = current_device(request, current_device_id)
        if device is not None:
            qs = qs.exclude(pk=device.pk)
        terminated_count = end_sessions(qs)
        close_ended_sockets(request.user.id)
        return Response({
            "detail": f"Successfully logged out {terminated_count} other session(s).",
            "terminated_count": terminated_count,
        })


class SecurityAlertsView(APIView):
    """
    Security Alerts:
    GET   /api/security/alerts/  — Get security notifications setting
    PATCH /api/security/alerts/  — Update settings
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_security_flow_data
        data = get_security_flow_data(request.user, request)
        return Response(data["flow"]["security_alerts"])

    def patch(self, request):
        from .user_preferences import update_security_flow_data
        updated = update_security_flow_data(request.user, {
            "security_alerts": request.data,
            **request.data,
        }, request)
        return Response({
            "detail": "Security alerts settings updated successfully.",
            **updated["flow"]["security_alerts"],
        })

    put = patch


# ----------------------------------------
# App Lock — PIN / Biometrics
# ----------------------------------------

class AppLockSettingsView(APIView):
    """
    GET  /api/security/app-lock/  — Get App Lock status
    POST /api/security/app-lock/  — Enable/disable App Lock + set method
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "security")
        return Response({
            "app_lock_enabled": prefs.get("app_lock_enabled", False),
            "app_lock_method": prefs.get("app_lock_method", "pin"),   # "pin" | "biometrics" | "both"
            "lock_after_seconds": prefs.get("lock_after_seconds", 60),
            "lock_on_background": prefs.get("lock_on_background", True),
            "pin_set": bool(prefs.get("app_lock_pin_hash")),
        })

    def post(self, request):
        data = request.data
        prefs = get_section_preferences(request.user.id, "security")

        enabled = data.get("app_lock_enabled")
        if enabled is not None:
            prefs["app_lock_enabled"] = bool(enabled)

        method = data.get("app_lock_method")
        if method is not None:
            if method not in ("pin", "biometrics", "both"):
                return Response(
                    {"detail": "app_lock_method must be 'pin', 'biometrics', or 'both'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            prefs["app_lock_method"] = method

        lock_after = data.get("lock_after_seconds")
        if lock_after is not None:
            try:
                prefs["lock_after_seconds"] = max(0, int(lock_after))
            except (TypeError, ValueError):
                return Response({"detail": "lock_after_seconds must be an integer."}, status=status.HTTP_400_BAD_REQUEST)

        lock_bg = data.get("lock_on_background")
        if lock_bg is not None:
            prefs["lock_on_background"] = bool(lock_bg)

        update_section_preferences(request.user.id, "security", prefs)
        return Response({"detail": "App Lock settings updated.", **{
            k: prefs[k] for k in ("app_lock_enabled", "app_lock_method", "lock_after_seconds", "lock_on_background")
            if k in prefs
        }})


class AppLockPinSetView(APIView):
    """
    POST /api/security/app-lock/pin/
    Set or change the App Lock PIN (4–8 digits).
    Body: { pin: str, current_pin: str (required when changing) }
    """
    permission_classes = [permissions.IsAuthenticated]

    def _hash_pin(self, pin, user_id):
        return hashlib.sha256(f"{user_id}:{pin}".encode()).hexdigest()

    def post(self, request):
        pin = str(request.data.get("pin") or "").strip()
        if not pin.isdigit() or not (4 <= len(pin) <= 8):
            return Response({"detail": "PIN must be 4–8 digits."}, status=status.HTTP_400_BAD_REQUEST)

        prefs = get_section_preferences(request.user.id, "security")
        existing_hash = prefs.get("app_lock_pin_hash")

        if existing_hash:
            current_pin = str(request.data.get("current_pin") or "").strip()
            if not current_pin:
                return Response({"detail": "current_pin is required when changing PIN."}, status=status.HTTP_400_BAD_REQUEST)
            if self._hash_pin(current_pin, request.user.id) != existing_hash:
                return Response({"detail": "Incorrect current PIN."}, status=status.HTTP_400_BAD_REQUEST)

        prefs["app_lock_pin_hash"] = self._hash_pin(pin, request.user.id)
        prefs["app_lock_enabled"] = True
        prefs.setdefault("app_lock_method", "pin")
        update_section_preferences(request.user.id, "security", prefs)
        return Response({"detail": "App Lock PIN set successfully.", "app_lock_enabled": True})


class AppLockPinVerifyView(APIView):
    """
    POST /api/security/app-lock/verify/
    Verify the App Lock PIN.
    Body: { pin: str }
    """
    permission_classes = [permissions.IsAuthenticated]

    def _hash_pin(self, pin, user_id):
        return hashlib.sha256(f"{user_id}:{pin}".encode()).hexdigest()

    def post(self, request):
        pin = str(request.data.get("pin") or "").strip()
        prefs = get_section_preferences(request.user.id, "security")
        stored_hash = prefs.get("app_lock_pin_hash")

        if not stored_hash:
            return Response({"detail": "No PIN configured."}, status=status.HTTP_400_BAD_REQUEST)

        if self._hash_pin(pin, request.user.id) == stored_hash:
            return Response({"detail": "PIN verified.", "verified": True})
        return Response({"detail": "Incorrect PIN.", "verified": False}, status=status.HTTP_400_BAD_REQUEST)


# ----------------------------------------
# Two-Step Verification
# ----------------------------------------

class TwoStepVerificationView(APIView):
    """
    GET  /api/security/two-step/  — whether it is on, and any PIN reset under way
    POST /api/security/two-step/  — {"action": ...}:
        enable       {"pin"}                     turn on (only while off)
        check        {"pin"}                     whether it is the PIN
        change_pin   {"current_pin", "new_pin"}
        disable      {"pin"}
        cancel_reset                             keep the PIN after "Forgot PIN?"
    """
    permission_classes = [permissions.IsAuthenticated]

    def _status(self, user, detail=None):
        row = get_two_step(user)
        reset_at = pending_reset(row)
        return Response({
            **({"detail": detail} if detail else {}),
            "two_step_enabled": row is not None,
            "two_step_pin_set": row is not None,
            "last_changed_at": row.changed_at.isoformat() if row else None,
            "two_step_reset_at": reset_at.isoformat() if reset_at else None,
        })

    def get(self, request):
        return self._status(request.user)

    def post(self, request):
        from .utils import send_security_alert

        user = request.user
        action = request.data.get("action")
        row = get_two_step(user)

        def bad(detail):
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)

        def alert(title, body):
            send_security_alert(user, "two_step_change_alert", title, body)

        if action == "enable":
            # Never replaces a PIN: that takes the current one (change_pin).
            if row is not None:
                return bad("Two-step verification is already on.")
            pin = str(request.data.get("pin") or "").strip()
            if not is_valid_pin(pin):
                return bad("PIN must be a 6-digit number.")
            set_pin(user, pin)
            alert("Two-step verification turned on", "Logging in to your account now takes your PIN.")
            return self._status(user, "Two-step verification enabled.")

        if action not in ("check", "disable", "change_pin", "cancel_reset"):
            return bad("Invalid action.")
        if row is None:
            return bad("Two-step verification is off.")

        if action == "cancel_reset":
            row.reset_at = None
            row.save(update_fields=["reset_at"])
            return self._status(user, "PIN reset cancelled.")

        new_pin = str(request.data.get("new_pin") or "").strip()
        if action == "change_pin" and not is_valid_pin(new_pin):
            return bad("PIN must be a 6-digit number.")
        refused = check_pin(
            user, request.data.get("current_pin") or request.data.get("pin")
        )
        if refused is not None:
            return refused
        if action == "check":
            return self._status(user, "PIN is correct.")
        if action == "change_pin":
            set_pin(user, new_pin)
            alert("PIN changed", "Your two-step verification PIN was changed.")
            return self._status(user, "Two-step verification PIN changed.")
        row.delete()
        alert("Two-step verification turned off", "Logging in no longer takes a PIN.")
        return self._status(user, "Two-step verification disabled.")


# ----------------------------------------
# Security Notifications
# ----------------------------------------

class SecurityNotificationsView(APIView):
    """
    GET  /api/security/notifications/  — Get security notification preferences
    PATCH /api/security/notifications/ — Update preferences
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "security")
        return Response({
            "new_login_alert": prefs.get("new_login_alert", True),
            "password_change_alert": prefs.get("password_change_alert", True),
            "two_step_change_alert": prefs.get("two_step_change_alert", True),
            "suspicious_activity_alert": prefs.get("suspicious_activity_alert", True),
            "alert_email": prefs.get("alert_email", ""),
            "alert_push": prefs.get("alert_push", True),
        })

    def patch(self, request):
        prefs = get_section_preferences(request.user.id, "security")
        bool_fields = ("new_login_alert", "password_change_alert", "two_step_change_alert",
                       "suspicious_activity_alert", "alert_push")
        for field in bool_fields:
            if field in request.data:
                prefs[field] = bool(request.data[field])

        if "alert_email" in request.data:
            prefs["alert_email"] = (request.data.get("alert_email") or "")[:254]

        update_section_preferences(request.user.id, "security", prefs)
        return Response({"detail": "Security notification settings updated.", **{
            k: prefs.get(k) for k in (*bool_fields, "alert_email")
        }})

    put = patch


# ----------------------------------------
# Unknown Caller Protection
# ----------------------------------------

class UnknownCallerProtectionView(APIView):
    """
    GET  /api/security/unknown-caller/  — Get setting
    POST /api/security/unknown-caller/  — Toggle
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "security")
        return Response({
            "silence_unknown_callers": prefs.get("silence_unknown_callers", False),
            "block_unknown_callers": prefs.get("block_unknown_callers", False),
        })

    def post(self, request):
        prefs = get_section_preferences(request.user.id, "security")
        if "silence_unknown_callers" in request.data:
            prefs["silence_unknown_callers"] = bool(request.data["silence_unknown_callers"])
        if "block_unknown_callers" in request.data:
            prefs["block_unknown_callers"] = bool(request.data["block_unknown_callers"])
        update_section_preferences(request.user.id, "security", prefs)
        return Response({
            "detail": "Unknown caller settings updated.",
            "silence_unknown_callers": prefs.get("silence_unknown_callers", False),
            "block_unknown_callers": prefs.get("block_unknown_callers", False),
        })


# ============================================================
# CALL SETTINGS SECTION (Notifications & Low Data Mode)
# ============================================================

class CallSettingsView(APIView):
    """
    Call Settings flow:
    - Call Settings: Everyone / My Contacts / Nobody (Who can call me)
    - Video Call Settings: Video Quality (Auto (Recommended), Full HD (1080p), HD (720p), Data Saver (480p)), Low Data Mode (on/off), Mirror My Video (on/off)
    - Call Management: Call Waiting (on/off), Silence Unknown Callers (on/off)
    - Plus legacy call notification settings (ringtone, alerts, vibration).

    GET   /api/settings/calls/  — Full settings flow
    PATCH /api/settings/calls/  — Update settings
    PUT   /api/settings/calls/  — Update settings
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_call_settings_flow
        return Response(get_call_settings_flow(request.user))

    def patch(self, request):
        from .user_preferences import update_call_settings_flow
        updated = update_call_settings_flow(request.user, request.data)
        return Response({
            "detail": "Call settings updated successfully.",
            **updated,
        })

    put = patch


CallNotificationsView = CallSettingsView


class VideoCallSettingsView(APIView):
    """
    Video Call Settings:
    - Video Quality: Auto, 1080p, 720p, 480p, 360p
    - Low Data Mode: true / false
    - Mirror My Video: true / false

    GET   /api/settings/calls/video/
    PATCH /api/settings/calls/video/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_call_settings_flow
        flow = get_call_settings_flow(request.user)
        return Response(flow["video_call_settings"])

    def patch(self, request):
        from .user_preferences import update_call_settings_flow
        updated = update_call_settings_flow(request.user, {
            "video_call_settings": request.data,
            **request.data,
        })
        return Response({
            "detail": "Video call settings updated successfully.",
            **updated["video_call_settings"],
        })

    put = patch


class CallManagementView(APIView):
    """
    Call Management:
    - Call Waiting: true / false
    - Silence Unknown Callers: true / false

    GET   /api/settings/calls/management/
    PATCH /api/settings/calls/management/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_call_settings_flow
        flow = get_call_settings_flow(request.user)
        return Response(flow["call_management"])

    def patch(self, request):
        from .user_preferences import update_call_settings_flow
        updated = update_call_settings_flow(request.user, {
            "call_management": request.data,
            **request.data,
        })
        return Response({
            "detail": "Call management settings updated successfully.",
            **updated["call_management"],
        })

    put = patch


# ============================================================
# GROUP SETTINGS FLOW & GROUP PRIVACY SECTION
# ============================================================

class GroupSettingsFlowView(APIView):
    """
    Group settings backend flow:
    - Who can add me to groups: Everyone / My Contacts / Nobody
    - Group Privacy:
      - Group Invitations
      - Member Approval
      - Admin Controls
      - Group Info Visibility
      - Recent Groups

    GET   /api/settings/groups/ or /api/settings/groups/flow/
    PATCH /api/settings/groups/ or /api/settings/groups/flow/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        return Response(get_group_settings_flow(request.user, request))

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        updated = update_group_settings_flow(request.user, request.data, request)
        return Response({
            "detail": "Group settings updated successfully.",
            **updated,
        })

    put = patch


class WhoCanAddMeToGroupsView(APIView):
    """
    Who can add me to groups: Everyone / My Contacts / Nobody

    GET   /api/settings/groups/who-can-add/
    PATCH /api/settings/groups/who-can-add/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["who_can_add_me_to_groups"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        val = request.data.get("value") or request.data.get("who_can_add_to_groups") or request.data.get("who_can_add_me_to_groups") or request.data.get("groups")
        updated = update_group_settings_flow(request.user, {
            "who_can_add_to_groups": val,
            **request.data,
        }, request)
        return Response({
            "detail": "Group addition privacy updated successfully.",
            **updated["who_can_add_me_to_groups"],
        })

    put = patch


class GroupPrivacyView(APIView):
    """
    Group Privacy section:
    - Group Invitations
    - Member Approval
    - Admin Controls
    - Group Info Visibility
    - Recent Groups

    GET   /api/settings/groups/privacy/
    PATCH /api/settings/groups/privacy/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["group_privacy"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        updated = update_group_settings_flow(request.user, {
            "group_privacy": request.data,
            **request.data,
        }, request)
        return Response({
            "detail": "Group privacy settings updated successfully.",
            **updated["group_privacy"],
        })

    put = patch


class GroupInvitationsPreferenceView(APIView):
    """
    Group Invitations: allow / review / block, allow_invite_links

    GET   /api/settings/groups/invitations/
    PATCH /api/settings/groups/invitations/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["group_privacy"]["group_invitations"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        val = request.data.get("value") or request.data.get("group_invitations")
        updated = update_group_settings_flow(request.user, {
            "group_invitations": val,
            "allow_invite_links": request.data.get("allow_invite_links"),
            **request.data,
        }, request)
        return Response({
            "detail": "Group invitations settings updated.",
            **updated["group_privacy"]["group_invitations"],
        })

    put = patch


class GroupMemberApprovalPreferenceView(APIView):
    """
    Member Approval: require_approval_by_default

    GET   /api/settings/groups/member-approval/
    PATCH /api/settings/groups/member-approval/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["group_privacy"]["member_approval"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        val = request.data.get("require_approval_by_default") or request.data.get("member_approval_by_default")
        updated = update_group_settings_flow(request.user, {
            "member_approval_by_default": val,
            **request.data,
        }, request)
        return Response({
            "detail": "Member approval settings updated.",
            **updated["group_privacy"]["member_approval"],
        })

    put = patch


class GroupAdminControlsPreferenceView(APIView):
    """
    Admin Controls & Admin Permissions:
    - Edit Group Info: on / off
    - Send Messages: on / off
    - Add Other Members: on / off
    - Pin Messages: on / off
    - Default preset: admins / all_members

    GET   /api/settings/groups/admin-controls/
    PATCH /api/settings/groups/admin-controls/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["group_privacy"]["admin_controls"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        val = request.data.get("default_preset") or request.data.get("admin_controls_preset")
        updated = update_group_settings_flow(request.user, {
            "admin_controls_preset": val,
            "admin_controls": request.data,
            "admin_permissions": request.data,
            **request.data,
        }, request)
        return Response({
            "detail": "Admin permissions updated successfully.",
            **updated["group_privacy"]["admin_controls"],
        })

    put = patch


class GroupInfoVisibilityView(APIView):
    """
    Group Info Visibility: everyone / contacts / nobody, show_groups_on_profile

    GET   /api/settings/groups/visibility/
    PATCH /api/settings/groups/visibility/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_group_settings_flow
        flow = get_group_settings_flow(request.user, request)
        return Response(flow["group_privacy"]["group_info_visibility"])

    def patch(self, request):
        from .user_preferences import update_group_settings_flow
        val = request.data.get("value") or request.data.get("group_info_visibility")
        updated = update_group_settings_flow(request.user, {
            "group_info_visibility": val,
            "show_groups_on_profile": request.data.get("show_groups_on_profile"),
            **request.data,
        }, request)
        return Response({
            "detail": "Group info visibility updated.",
            **updated["group_privacy"]["group_info_visibility"],
        })

    put = patch


class RecentGroupsView(APIView):
    """
    Recent Groups: list active/recent groups for the authenticated user

    GET /api/settings/groups/recent/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_user_recent_groups
        search = request.query_params.get("search")
        role = request.query_params.get("role")
        limit_param = request.query_params.get("limit", 20)
        try:
            limit = int(limit_param)
        except (ValueError, TypeError):
            limit = 20

        groups = get_user_recent_groups(request.user, request=request, search=search, role=role, limit=limit)
        return Response({
            "count": len(groups),
            "groups": groups,
        })


# ============================================================
# DISCOVERY SECTION (Nearby Places, Businesses, Events, Offers)
# ============================================================

# NOTE: Real implementations would integrate an external Places/Events API.
# These endpoints return structured responses that mirror what a production
# integration would return, so the client code is stable regardless.

class NearbyPlacesView(APIView):
    """
    GET /api/discovery/nearby/
    Discover nearby places. Query params: lat, lng, radius_km, category.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        lat = request.query_params.get("lat")
        lng = request.query_params.get("lng")
        radius_km = request.query_params.get("radius_km", "5")
        category = request.query_params.get("category", "all")

        if not lat or not lng:
            return Response(
                {"detail": "lat and lng query parameters are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            lat_f = float(lat)
            lng_f = float(lng)
            radius_f = min(float(radius_km), 50.0)
        except ValueError:
            return Response({"detail": "lat, lng, and radius_km must be numbers."}, status=status.HTTP_400_BAD_REQUEST)

        # Return a structured placeholder — in production connect to Google Places / HERE API
        return Response({
            "location": {"lat": lat_f, "lng": lng_f},
            "radius_km": radius_f,
            "category": category,
            "places": [],
            "total": 0,
            "note": "Connect your Places API key via PLACES_API_KEY setting to enable live results.",
        })


class NearbyBusinessesView(APIView):
    """
    GET /api/discovery/businesses/
    GET /api/business/search/
    Search and discover Exi-registered businesses to recommend or contact (Steps A, B, C in flowchart).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = (request.query_params.get("q") or request.query_params.get("query") or "").strip()
        category_filter = (request.query_params.get("category") or "").strip()

        businesses_qs = User.objects.filter(
            is_business=True, is_active=True
        ).exclude(business_name="")

        if query:
            from django.db.models import Q
            businesses_qs = businesses_qs.filter(
                Q(business_name__icontains=query)
                | Q(display_name__icontains=query)
                | Q(bio__icontains=query)
                | Q(business_address__icontains=query)
            )

        businesses = []
        for biz in businesses_qs[:50]:
            biz_prefs = get_section_preferences(biz.id, "business") or {}
            categories = biz_prefs.get("categories", ["General"])
            if category_filter and not any(category_filter.lower() in c.lower() for c in categories):
                continue

            share_ident = biz.exi_id or str(biz.id)
            share_url = request.build_absolute_uri(f"/biz/{share_ident}")
            card = business_card.public_business_fields(
                request, biz, biz_prefs, viewer_is_owner=biz.id == request.user.id
            )

            businesses.append({
                "user_id": biz.id,
                "business_id": biz.id,
                "exi_id": biz.exi_id,
                "business_name": biz.business_name,
                "display_name": biz.business_name or biz.display_name,
                **card,
                # Search matched on the category, so it is always shown here.
                "category": categories[0] if categories else "General",
                "categories": categories,
                "profile_photo": card["logo_url"],
                "rating": biz_prefs.get("rating", 4.9),
                "review_count": biz_prefs.get("review_count", 0),
                "recommendation_count": biz_prefs.get("recommendation_count", 0),
                "is_verified": business_card.is_verified(biz_prefs),
                "profile_url": f"/api/business/{share_ident}/public/",
                "recommend_url": f"/api/business/{biz.id}/recommend/",
                "enquire_url": f"/api/business/{share_ident}/enquire/",
                "share_url": share_url,
            })

        return Response({
            "query": query,
            "category": category_filter,
            "count": len(businesses),
            "businesses": businesses,
        })


class DiscoveryEventsView(APIView):
    """
    GET /api/discovery/events/
    List upcoming events. Stored in user_preferences keyed per-user (demo).
    In production, events would be a separate DB table.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        # In production: query Events model
        # For now: return structured empty response
        category = request.query_params.get("category", "all")
        return Response({
            "category": category,
            "events": [],
            "total": 0,
            "note": "Events feature — integrate with events DB table for live results.",
        })


class DiscoveryOffersView(APIView):
    """
    GET /api/discovery/offers/
    List active offers/promotions from businesses.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        # In production: query Offer model
        return Response({
            "offers": [],
            "total": 0,
            "note": "Offers feature — integrate with offers DB table for live results.",
        })


class AIRecommendationsView(APIView):
    """
    GET /api/discovery/ai-recommendations/
    AI-powered recommendations based on user activity.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        # In production: call ML recommendation service
        return Response({
            "recommendations": {
                "suggested_contacts": [],
                "trending_businesses": [],
                "nearby_events": [],
                "curated_offers": [],
            },
            "generated_at": timezone.now().isoformat(),
            "note": "AI Recommendations — connect to recommendation engine for live results.",
        })


# ============================================================
# BUSINESS SECTION
# ============================================================

class BusinessProfileView(APIView):
    """
    GET    /api/business/profile/ — the owner's full business record
    PATCH  /api/business/profile/ — change details or ``card_display``
    DELETE /api/business/profile/ — close the business account

    GET is everything the owner's app needs to rebuild the business on a new
    device: every onboarding field, the logo and proof URLs, verification
    state, and what the public card shows (``card_display``).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(_owner_business_payload(request, request.user))

    def patch(self, request):
        user = request.user
        data = request.data
        update_fields = []

        if "business_name" in data:
            name = str(data["business_name"] or "").strip()
            if len(name) < 2:
                return Response(
                    {"business_name": ["Business name must be at least 2 characters."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.business_name = name[:100]
            update_fields.append("business_name")
        if "business_address" in data:
            user.business_address = str(data["business_address"] or "")[:255]
            update_fields.append("business_address")
        if "business_website" in data:
            user.business_website = str(data["business_website"] or "")[:200]
            update_fields.append("business_website")
        if "display_name" in data:
            user.display_name = str(data["display_name"] or "")[:50]
            update_fields.append("display_name")

        if update_fields:
            user.save(update_fields=update_fields)

        prefs = get_section_preferences(user.id, "business") or {}
        if "categories" in data:
            raw = data["categories"]
            if isinstance(raw, str):
                raw = [c for c in raw.split(",")]
            if isinstance(raw, (list, tuple)):
                prefs["categories"] = [str(c).strip()[:50] for c in raw if str(c).strip()][:10]
        if "description" in data:
            prefs["description"] = str(data["description"] or "").strip()[:300]
        if "working_hours" in data and isinstance(data["working_hours"], dict):
            prefs["working_hours"] = data["working_hours"]
        if "social_links" in data and isinstance(data["social_links"], dict):
            prefs["social_links"] = data["social_links"]
        if "card_display" in data:
            if not isinstance(data["card_display"], dict):
                return Response(
                    {"card_display": ["Expected an object of display settings."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            prefs["card_display"] = business_card.normalize_card_display(
                data["card_display"], base=prefs.get("card_display")
            )
        if business_card.PRESENT_AS_BUSINESS in data:
            raw = data[business_card.PRESENT_AS_BUSINESS]
            value = business_card._as_bool(raw, None)
            if value is None:
                return Response(
                    {business_card.PRESENT_AS_BUSINESS: ["Expected true or false."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            prefs[business_card.PRESENT_AS_BUSINESS] = value
        update_section_preferences(user.id, "business", prefs)

        return Response({
            "detail": "Business profile updated.",
            **_owner_business_payload(request, user),
        })

    put = patch

    def delete(self, request):
        """Closes the business: the account is personal again everywhere."""
        user = request.user
        prefs = get_section_preferences(user.id, "business") or {}
        onboarding = prefs.get("onboarding") or {}
        stored_files = [
            prefs.get("logo_path"),
            (onboarding.get("details") or {}).get("logo_path"),
            (onboarding.get("verification") or {}).get("proof_document_path"),
        ]
        for path in {p for p in stored_files if p}:
            try:
                default_storage.delete(path)
            except Exception:
                pass

        user.is_business = False
        user.business_name = ""
        user.business_address = ""
        user.business_website = ""
        user.save(update_fields=["is_business", "business_name", "business_address", "business_website"])
        replace_section_preferences(user.id, "business", {})
        return Response({"detail": "Business account closed.", "is_business": False})


def _owner_business_payload(request, user):
    """The owner's own view of their business: every field, nothing hidden."""
    prefs = get_section_preferences(user.id, "business") or {}
    state = _get_onboarding_state(user)
    details = state["details"]
    contact = state["contact_location"]
    hours = state["business_hours"]
    verification = state["verification"]
    proof_path = verification.get("proof_document_path")
    categories = prefs.get("categories") or details.get("categories") or []
    activated_at = prefs.get("activated_at") or state.get("submitted_at")

    return {
        "is_business": user.is_business,
        "business_id": user.id,
        "exi_id": user.exi_id,
        "business_name": user.business_name or details.get("business_name", ""),
        "display_name": user.display_name,
        "business_address": user.business_address,
        "business_website": user.business_website or contact.get("business_website", ""),
        "description": business_card.description_of(user, prefs),
        "category": categories[0] if categories else "",
        "categories": categories,
        "logo_url": business_card.logo_url(request, user, prefs) if (
            prefs.get("logo_path") or details.get("logo_path")
        ) else None,
        "business_phone": prefs.get("business_phone") or contact.get("business_phone", ""),
        "business_email": prefs.get("business_email") or contact.get("business_email", ""),
        "shop_address": contact.get("shop_address", ""),
        "city": prefs.get("city") or contact.get("city", ""),
        "state": prefs.get("state") or contact.get("state", ""),
        "pin_code": prefs.get("pin_code") or contact.get("pin_code", ""),
        "online_only": bool(prefs.get("online_only", contact.get("online_only", False))),
        "open_24_7": bool(hours.get("open_24_7", prefs.get("open_24_7", False))),
        "open_days": hours.get("open_days", []),
        "open_at": hours.get("open_at", ""),
        "closes_at": hours.get("closes_at", ""),
        "working_hours": prefs.get("working_hours") or hours.get("working_hours", {}),
        "business_type": verification.get("business_type") or prefs.get("business_type", ""),
        "owner_name": verification.get("owner_name", ""),
        "pan": verification.get("pan", ""),
        "pan_masked": _mask_pan(verification.get("pan", "")),
        "gstin": verification.get("gstin", ""),
        "proof_type": verification.get("proof_type", ""),
        "proof_document_url": _build_media_url(request, proof_path) if proof_path else None,
        "onboarding_status": state["status"],
        "verification_status": business_card.verification_status_of(prefs),
        "verification_note": prefs.get("verification_note", ""),
        "verified": business_card.is_verified(prefs) if user.is_business else False,
        "submitted_at": state.get("submitted_at"),
        "activated_at": activated_at,
        "card_display": business_card.card_display_of(prefs),
        "present_as_business": business_card.present_as_business_choice(prefs),
        "social_links": prefs.get("social_links", {}),
        "rating": prefs.get("rating"),
        "review_count": prefs.get("review_count", 0),
        "share_url": request.build_absolute_uri(f"/biz/{user.exi_id or user.id}/"),
    }


class BusinessSetupView(APIView):
    """
    POST /api/business/setup/
    Convert a personal account to a business account.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        business_name = (request.data.get("business_name") or "").strip()
        if not business_name:
            return Response({"detail": "business_name is required."}, status=status.HTTP_400_BAD_REQUEST)

        user.is_business = True
        user.business_name = business_name[:100]
        if request.data.get("business_address"):
            user.business_address = str(request.data["business_address"])[:255]
        if request.data.get("business_website"):
            user.business_website = str(request.data["business_website"])[:200]
        user.save(update_fields=["is_business", "business_name", "business_address", "business_website"])

        return Response({
            "detail": "Business account set up successfully.",
            "is_business": True,
            "business_name": user.business_name,
        })


_PRODUCT_IMAGE_ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
_PRODUCT_IMAGE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


def _save_product_image(user, upload):
    """Store an uploaded product image and return its absolute-path URL fragment."""
    name = os.path.basename(str(upload.name or "")).strip() or "image"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in _PRODUCT_IMAGE_ALLOWED_EXTENSIONS:
        raise ValueError("Image must be a JPG, PNG, or WebP file.")
    if upload.size > _PRODUCT_IMAGE_MAX_BYTES:
        raise ValueError("Image must be under 10 MB.")
    path = default_storage.save(
        f"business/products/{user.id}/{uuid.uuid4().hex}/{name}", upload
    )
    # Lists draw this small: make the small copy now, from the upload in hand.
    _image_thumbs.ensure_thumb(path, source=upload)
    return path


def _product_image_url(request, path):
    if not path:
        return ""
    return _build_media_url(request, path)


def _sync_product_cover(product):
    images = list(product.get("images") or [])
    if not images:
        product["cover_image_id"] = None
        product["image_path"] = ""
        return
    cover_id = product.get("cover_image_id")
    cover = next((img for img in images if img.get("id") == cover_id), None) or images[0]
    for img in images:
        img["is_cover"] = img.get("id") == cover.get("id")
    product["cover_image_id"] = cover.get("id")
    product["image_path"] = cover.get("path") or ""
    product["images"] = images


PRODUCT_UNIT_MAX = 20


def _product_unit(raw):
    """What a product's price is for, as the owner typed it ("kg", "per
    litre", "cft"): one line, without a leading "per" or "/", which the app
    adds. Empty when it's a price for the item."""
    unit = " ".join(str(raw or "").split())
    unit = re.sub(r"^(per\s+|/\s*)", "", unit, flags=re.IGNORECASE)
    return unit[:PRODUCT_UNIT_MAX]


def _serialize_product(request, product):
    """Return the product dict with resolved cover `image_url`, `cover_image_id`, and `images` gallery."""
    out = dict(product)
    raw_images = list(product.get("images") or [])
    cover_id = product.get("cover_image_id")
    gallery = []
    for img in raw_images:
        if not isinstance(img, dict):
            continue
        url = _product_image_url(request, img.get("path") or "") or img.get("url", "")
        # A small copy for lists; the full picture stays for the viewer.
        thumb = _image_thumbs.thumb_url(request, img.get("path")) if img.get("path") else ""
        gallery.append({
            "id": img.get("id"),
            "url": url,
            "thumb_url": thumb or url,
            "is_cover": bool(img.get("id") == cover_id or img.get("is_cover")),
        })

    cover_path = product.get("image_path") or ""
    cover_url = _product_image_url(request, cover_path) or product.get("image_url", "")
    cover_thumb = (_image_thumbs.thumb_url(request, cover_path) if cover_path else "") or cover_url
    if not gallery and cover_url:
        legacy_id = cover_id or "cover"
        gallery = [{"id": legacy_id, "url": cover_url, "thumb_url": cover_thumb, "is_cover": True}]
        cover_id = legacy_id

    out["image_url"] = cover_url
    out["thumbnail_url"] = cover_thumb
    out["cover_image_id"] = cover_id
    out["images"] = gallery
    out.pop("image_path", None)
    return out


class BusinessProductsView(APIView):
    """
    GET  /api/business/products/           — List products/services
                                             ?category=  filter by category
                                             ?available=true/false  filter by availability
                                             ?limit=20&offset=0  pagination
    POST /api/business/products/           — Add product/service (multipart or JSON)
                                             Supports image file upload via `image` field
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])

        # Filter by category
        category_filter = (request.query_params.get("category") or "").strip().lower()
        if category_filter:
            products = [p for p in products if category_filter in (p.get("category") or "").lower()]

        # Filter by availability
        available_param = request.query_params.get("available")
        if available_param in ("true", "1"):
            products = [p for p in products if p.get("is_available", True)]
        elif available_param in ("false", "0"):
            products = [p for p in products if not p.get("is_available", True)]

        total = len(products)

        # Pagination
        try:
            limit = max(1, min(100, int(request.query_params.get("limit", 20))))
            offset = max(0, int(request.query_params.get("offset", 0)))
        except (TypeError, ValueError):
            limit, offset = 20, 0

        page = products[offset: offset + limit]

        # Collect distinct categories for the filter UI
        all_categories = sorted({p.get("category") or "" for p in prefs.get("products", []) if p.get("category")})

        return Response({
            "products": [_serialize_product(request, p) for p in page],
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + limit < total,
            "categories": all_categories,
        })

    def post(self, request):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can add products."}, status=status.HTTP_403_FORBIDDEN)

        name = (request.data.get("name") or "").strip()
        if not name:
            return Response({"detail": "Product/service name is required."}, status=status.HTTP_400_BAD_REQUEST)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])

        uploads = request.FILES.getlist("images") or request.FILES.getlist("image") or request.FILES.getlist("file")
        gallery = []
        image_path = ""
        image_url = (request.data.get("image_url") or "")[:512]
        if uploads:
            try:
                for idx_u, upload in enumerate(uploads):
                    saved_path = _save_product_image(request.user, upload)
                    gallery.append({
                        "id": str(uuid.uuid4()),
                        "path": saved_path,
                        "is_cover": idx_u == 0,
                    })
                image_path = gallery[0]["path"]
                image_url = ""
            except ValueError as exc:
                for item in gallery:
                    try:
                        _image_thumbs.delete_with_thumb(item["path"])
                    except Exception:
                        pass
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        product = {
            "id": str(uuid.uuid4()),
            "name": name[:100],
            "description": (request.data.get("description") or "")[:500],
            "category": (request.data.get("category") or "")[:50],
            "price": str(request.data.get("price") or "")[:50],
            "currency": (request.data.get("currency") or "INR")[:10],
            # What the price is for: "kg", "litre", "cft", "permit"…
            "unit": _product_unit(request.data.get("unit")),
            "image_path": image_path,
            "image_url": image_url,
            "images": gallery,
            "cover_image_id": gallery[0]["id"] if gallery else None,
            "is_available": bool(request.data.get("is_available", True)),
            "created_at": timezone.now().isoformat(),
            "updated_at": timezone.now().isoformat(),
        }
        products.append(product)
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(_serialize_product(request, product), status=status.HTTP_201_CREATED)


class BusinessProductDetailView(APIView):
    """
    GET    /api/business/products/<product_id>/  — Get product
    PATCH  /api/business/products/<product_id>/  — Update product (supports image upload)
    DELETE /api/business/products/<product_id>/  — Delete product (also removes stored image)
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _find(self, products, product_id):
        for i, p in enumerate(products):
            if p.get("id") == product_id:
                return i, p
        return None, None

    def get(self, request, product_id):
        prefs = get_section_preferences(request.user.id, "business")
        _, product = self._find(prefs.get("products", []), product_id)
        if product is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_product(request, product))

    def patch(self, request, product_id):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can update products."}, status=status.HTTP_403_FORBIDDEN)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])
        idx, product = self._find(products, product_id)
        if product is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

        field_limits = {"name": 100, "description": 500, "price": 50, "currency": 10, "image_url": 512, "category": 50}
        for field, maxlen in field_limits.items():
            if field in request.data:
                product[field] = str(request.data[field] or "")[:maxlen]
        if "unit" in request.data:
            product["unit"] = _product_unit(request.data.get("unit"))
        if "is_available" in request.data:
            product["is_available"] = bool(request.data["is_available"])

        # Handle new image upload
        upload = request.FILES.get("image")
        if upload:
            try:
                old_path = product.get("image_path") or ""
                product["image_path"] = _save_product_image(request.user, upload)
                product["image_url"] = ""  # stored path takes precedence
                if old_path:
                    try:
                        _image_thumbs.delete_with_thumb(old_path)
                    except Exception:
                        pass
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        product["updated_at"] = timezone.now().isoformat()
        products[idx] = product
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(_serialize_product(request, product))

    def delete(self, request, product_id):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can delete products."}, status=status.HTTP_403_FORBIDDEN)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])
        idx, product = self._find(products, product_id)
        if idx is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

        # Clean up stored image file
        image_path = (product or {}).get("image_path") or ""
        if image_path:
            try:
                _image_thumbs.delete_with_thumb(image_path)
            except Exception:
                pass

        products.pop(idx)
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(status=status.HTTP_204_NO_CONTENT)


class BusinessProductImageView(APIView):
    """
    POST   /api/business/products/<product_id>/image(s)/ — Add (or replace) one or multiple gallery images
    PATCH  /api/business/products/<product_id>/image(s)/ — Select cover_image_id or replace an image_id
    DELETE /api/business/products/<product_id>/image(s)/ — Remove a specific image_id or all images
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _find(self, products, product_id):
        for i, p in enumerate(products):
            if p.get("id") == product_id:
                return i, p
        return None, None

    def post(self, request, product_id):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can upload product images."}, status=status.HTTP_403_FORBIDDEN)

        uploads = request.FILES.getlist("images") or request.FILES.getlist("image") or request.FILES.getlist("file")
        if not uploads:
            return Response({"detail": "No image file provided."}, status=status.HTTP_400_BAD_REQUEST)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])
        idx, product = self._find(products, product_id)
        if product is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

        replace_all = str(request.data.get("replace", "")).lower() in ("true", "1", "yes")
        set_cover = str(request.data.get("set_cover", "")).lower() in ("true", "1", "yes")
        existing_images = [] if replace_all else list(product.get("images") or [])

        new_entries = []
        try:
            for f in uploads:
                saved_path = _save_product_image(request.user, f)
                new_entries.append({
                    "id": str(uuid.uuid4()),
                    "path": saved_path,
                    "is_cover": False,
                })
        except ValueError as exc:
            for item in new_entries:
                try:
                    _image_thumbs.delete_with_thumb(item["path"])
                except Exception:
                    pass
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if replace_all:
            for old_img in product.get("images") or []:
                if old_img.get("path"):
                    try:
                        _image_thumbs.delete_with_thumb(old_img["path"])
                    except Exception:
                        pass

        product["images"] = existing_images + new_entries
        if set_cover or not product.get("cover_image_id") or replace_all:
            product["cover_image_id"] = new_entries[0]["id"]
        product["image_url"] = ""
        _sync_product_cover(product)
        product["updated_at"] = timezone.now().isoformat()

        products[idx] = product
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(_serialize_product(request, product), status=status.HTTP_200_OK)

    def patch(self, request, product_id):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can update product images."}, status=status.HTTP_403_FORBIDDEN)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])
        idx, product = self._find(products, product_id)
        if product is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

        images = list(product.get("images") or [])
        target_image_id = request.data.get("image_id")
        upload = request.FILES.get("image") or request.FILES.get("file")

        if upload and target_image_id:
            target = next((img for img in images if img.get("id") == target_image_id), None)
            if not target:
                return Response({"detail": "Image not found."}, status=status.HTTP_404_NOT_FOUND)
            try:
                old_path = target.get("path") or ""
                target["path"] = _save_product_image(request.user, upload)
                if old_path:
                    try:
                        _image_thumbs.delete_with_thumb(old_path)
                    except Exception:
                        pass
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        cover_id = request.data.get("cover_image_id")
        if cover_id:
            if not any(img.get("id") == cover_id for img in images):
                return Response({"detail": "Cover image not found in product gallery."}, status=status.HTTP_404_NOT_FOUND)
            product["cover_image_id"] = cover_id

        product["images"] = images
        _sync_product_cover(product)
        product["updated_at"] = timezone.now().isoformat()
        products[idx] = product
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(_serialize_product(request, product), status=status.HTTP_200_OK)

    def delete(self, request, product_id):
        if not request.user.is_business:
            return Response({"detail": "Only business accounts can remove product images."}, status=status.HTTP_403_FORBIDDEN)

        prefs = get_section_preferences(request.user.id, "business")
        products = prefs.get("products", [])
        idx, product = self._find(products, product_id)
        if product is None:
            return Response({"detail": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

        target_id = request.query_params.get("image_id") or (request.data.get("image_id") if isinstance(request.data, dict) else None)
        images = list(product.get("images") or [])

        if target_id:
            remaining = []
            removed = None
            for img in images:
                if img.get("id") == target_id:
                    removed = img
                else:
                    remaining.append(img)
            if not removed:
                return Response({"detail": "Image not found."}, status=status.HTTP_404_NOT_FOUND)
            if removed.get("path"):
                try:
                    _image_thumbs.delete_with_thumb(removed["path"])
                except Exception:
                    pass
            product["images"] = remaining
        else:
            for img in images:
                if img.get("path"):
                    try:
                        _image_thumbs.delete_with_thumb(img["path"])
                    except Exception:
                        pass
            if product.get("image_path"):
                try:
                    _image_thumbs.delete_with_thumb(product["image_path"])
                except Exception:
                    pass
            product["images"] = []
            product["image_url"] = ""

        _sync_product_cover(product)
        product["updated_at"] = timezone.now().isoformat()
        products[idx] = product
        prefs["products"] = products
        update_section_preferences(request.user.id, "business", prefs)
        return Response(_serialize_product(request, product), status=status.HTTP_200_OK)


class BusinessOffersView(APIView):
    """
    GET  /api/business/offers/  — List offers
    POST /api/business/offers/  — Create offer
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "business")
        offers = prefs.get("offers", [])
        # Filter expired
        now = timezone.now().isoformat()
        active = [o for o in offers if not o.get("expires_at") or o["expires_at"] > now]
        return Response({"offers": active, "total": len(active)})

    def post(self, request):
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "Offer title is required."}, status=status.HTTP_400_BAD_REQUEST)

        prefs = get_section_preferences(request.user.id, "business")
        offers = prefs.get("offers", [])

        import uuid
        offer = {
            "id": str(uuid.uuid4()),
            "title": title[:100],
            "description": (request.data.get("description") or "")[:500],
            "discount_percent": request.data.get("discount_percent"),
            "discount_amount": request.data.get("discount_amount"),
            "promo_code": (request.data.get("promo_code") or "")[:30],
            "valid_from": (request.data.get("valid_from") or timezone.now().isoformat()),
            "expires_at": request.data.get("expires_at"),
            "created_at": timezone.now().isoformat(),
        }
        offers.append(offer)
        prefs["offers"] = offers
        update_section_preferences(request.user.id, "business", prefs)
        return Response(offer, status=status.HTTP_201_CREATED)


class BusinessCustomerChatView(APIView):
    """
    GET /api/business/customer-chat/
    Get customer chat settings — e.g., greeting message, away message,
    business hours, auto-reply.
    PATCH /api/business/customer-chat/ — Update settings
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        prefs = get_section_preferences(request.user.id, "business")
        return Response({
            "greeting_message": prefs.get("greeting_message", ""),
            "away_message": prefs.get("away_message", ""),
            "auto_reply_enabled": prefs.get("auto_reply_enabled", False),
            "auto_reply_message": prefs.get("auto_reply_message", ""),
            "response_time_label": prefs.get("response_time_label", "Usually responds within a few hours"),
            "allow_messages_from_non_contacts": prefs.get("allow_messages_from_non_contacts", True),
        })

    def patch(self, request):
        prefs = get_section_preferences(request.user.id, "business")
        text_fields = {
            "greeting_message": 500,
            "away_message": 500,
            "auto_reply_message": 500,
            "response_time_label": 100,
        }
        for field, maxlen in text_fields.items():
            if field in request.data:
                prefs[field] = (request.data[field] or "")[:maxlen]
        if "auto_reply_enabled" in request.data:
            prefs["auto_reply_enabled"] = bool(request.data["auto_reply_enabled"])
        if "allow_messages_from_non_contacts" in request.data:
            prefs["allow_messages_from_non_contacts"] = bool(request.data["allow_messages_from_non_contacts"])

        update_section_preferences(request.user.id, "business", prefs)
        return Response({"detail": "Customer chat settings updated."})

    put = patch


def _calculate_opening_status(working_hours):
    """
    Computes opening status based on working_hours map.
    Example working_hours:
    {
        "monday": {"open": "09:00", "close": "21:00", "is_closed": False},
        ...
    }
    """
    if not working_hours or not isinstance(working_hours, dict):
        return {
            "is_open_now": True,
            "status_text": "Open Now",
            "today_hours": "Open regular hours",
        }

    from django.utils import timezone
    now = timezone.now()
    day_name = now.strftime("%A").lower()
    today_rule = working_hours.get(day_name, {})
    if not today_rule:
        return {
            "is_open_now": True,
            "status_text": "Open Now",
            "today_hours": "Hours not specified",
        }

    if today_rule.get("open_24_7"):
        return {
            "is_open_now": True,
            "status_text": "Open 24/7",
            "today_hours": "Open 24 hours",
        }

    if today_rule.get("is_closed"):
        return {
            "is_open_now": False,
            "status_text": "Closed Today",
            "today_hours": "Closed",
        }

    open_time_str = str(today_rule.get("open", "09:00"))
    close_time_str = str(today_rule.get("close", "21:00"))
    current_time_str = now.strftime("%H:%M")

    is_open = open_time_str <= current_time_str <= close_time_str
    status_text = f"Open now · Closes at {close_time_str}" if is_open else f"Closed · Opens at {open_time_str}"

    return {
        "is_open_now": is_open,
        "status_text": status_text,
        "today_hours": f"{open_time_str} - {close_time_str}",
    }


class BusinessRecommendView(APIView):
    """
    POST /api/business/recommend/
    POST /api/business/<int:business_id>/recommend/
    End-to-end "Recommend a Business" workflow:
    - User selects business
    - Selects phone contacts or chat conversations
    - Adds personal message
    - Saves endorsement, attaches business card to chat messages and notifies recipients
    Payload:
    {
        "business_id": 12,                       # or via URL parameter
        "business_exi_id": "EXI-BIZ-01",          # optional alternative
        "phone_numbers": ["+91 98765 43210"],    # phone contacts
        "contact_ids": [4, 7, ...],               # target user contacts
        "conversation_ids": ["uuid-1", ...],      # existing direct/group chats
        "note": "Great coffee & workspace!",      # personal message
        "personal_message": "..."                 # alias for note
    }
    """
    permission_classes = [permissions.IsAuthenticated]

    def _resolve_business_user(self, request, business_id=None):
        biz_id = business_id or request.data.get("business_id") or request.query_params.get("business_id")
        biz_exi_id = request.data.get("business_exi_id") or request.query_params.get("business_exi_id")

        biz_user = None
        if biz_id:
            biz_user = User.objects.filter(id=biz_id, is_business=True).first()
            if not biz_user:
                biz_user = User.objects.filter(id=biz_id).first()
        if not biz_user and biz_exi_id:
            biz_user = User.objects.filter(exi_id=biz_exi_id).first()
        if not biz_user and not biz_id and not biz_exi_id and getattr(request.user, "is_business", False):
            biz_user = request.user
        return biz_user

    def _active_endorsements(self, biz_prefs):
        from datetime import datetime
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime

        now = timezone.now()
        active = []
        for item in (biz_prefs.get("endorsements") or []):
            exp_raw = item.get("expires_at")
            if exp_raw:
                exp_dt = parse_datetime(str(exp_raw))
                if exp_dt is not None:
                    if timezone.is_naive(exp_dt):
                        exp_dt = timezone.make_aware(exp_dt, timezone.get_current_timezone())
                    if exp_dt <= now:
                        continue
            active.append(item)
        return active

    def get(self, request, business_id=None):
        biz_user = self._resolve_business_user(request, business_id)
        if not biz_user:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)

        biz_prefs = get_section_preferences(biz_user.id, "business") or {}
        active_endorsements = self._active_endorsements(biz_prefs)
        return Response({
            "business_id": biz_user.id,
            "business_exi_id": biz_user.exi_id,
            "recommendations_enabled": bool(biz_prefs.get("recommendations_enabled", True)),
            "recommendation_topics": list(biz_prefs.get("recommendation_topics") or []),
            "visibility_duration_days": biz_prefs.get("visibility_duration_days"),
            "duration_hours": biz_prefs.get("duration_hours"),
            "duration_options_hours": [3, 6, 24],
            "recommendation_count": len(active_endorsements) if active_endorsements else biz_prefs.get("recommendation_count", 0),
            "endorsements": active_endorsements,
        })

    def patch(self, request, business_id=None):
        biz_user = self._resolve_business_user(request, business_id)
        if not biz_user or biz_user.id != request.user.id:
            return Response({"detail": "Only the business owner can update recommendation settings."}, status=status.HTTP_403_FORBIDDEN)

        biz_prefs = get_section_preferences(biz_user.id, "business") or {}
        if "recommendations_enabled" in request.data:
            biz_prefs["recommendations_enabled"] = bool(request.data.get("recommendations_enabled"))
        if "recommendation_topics" in request.data:
            topics = request.data.get("recommendation_topics") or []
            if not isinstance(topics, list):
                return Response({"detail": "recommendation_topics must be a list."}, status=status.HTTP_400_BAD_REQUEST)
            biz_prefs["recommendation_topics"] = [str(t).strip() for t in topics if str(t).strip()]
        if "visibility_duration_hours" in request.data or "duration_hours" in request.data:
            hrs = request.data.get("duration_hours", request.data.get("visibility_duration_hours"))
            if hrs is not None:
                try:
                    hrs = int(hrs)
                    if hrs <= 0:
                        raise ValueError()
                except (TypeError, ValueError):
                    return Response({"detail": "duration_hours must be a positive integer (e.g. 3, 6, 24) or null."}, status=status.HTTP_400_BAD_REQUEST)
            biz_prefs["duration_hours"] = hrs
        if "visibility_duration_days" in request.data:
            days = request.data.get("visibility_duration_days")
            if days is not None:
                try:
                    days = int(days)
                    if days <= 0:
                        raise ValueError()
                except (TypeError, ValueError):
                    return Response({"detail": "visibility_duration_days must be a positive integer or null."}, status=status.HTTP_400_BAD_REQUEST)
            biz_prefs["visibility_duration_days"] = days

        update_section_preferences(biz_user.id, "business", biz_prefs)
        return Response({
            "business_id": biz_user.id,
            "recommendations_enabled": bool(biz_prefs.get("recommendations_enabled", True)),
            "recommendation_topics": list(biz_prefs.get("recommendation_topics") or []),
            "visibility_duration_days": biz_prefs.get("visibility_duration_days"),
        })

    def post(self, request, business_id=None):
        import json
        import uuid
        from datetime import timedelta
        from django.utils import timezone
        from django.db.models import F
        from chats.models import Conversation, ConversationParticipant, Message
        from chats.utils import broadcast_chat_message, notify_new_message

        biz_user = self._resolve_business_user(request, business_id)

        if not biz_user:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)

        biz_prefs = get_section_preferences(biz_user.id, "business") or {}
        if not bool(biz_prefs.get("recommendations_enabled", True)):
            return Response(
                {"detail": "Recommendations are disabled for this business."},
                status=status.HTTP_403_FORBIDDEN,
            )

        conv_ids = request.data.get("conversation_ids") or []
        contact_ids = list(request.data.get("contact_ids") or [])
        raw_phones = list(request.data.get("phone_numbers") or [])
        raw_contacts = request.data.get("contacts") or []

        for item in raw_contacts:
            if isinstance(item, dict):
                if item.get("phone"):
                    raw_phones.append(item.get("phone"))
                elif item.get("id"):
                    contact_ids.append(item.get("id"))
            elif isinstance(item, str):
                raw_phones.append(item)

        if not conv_ids and not contact_ids and not raw_phones:
            return Response(
                {"detail": "Provide at least one phone_number, contact_id, or conversation_id."},
                status=status.HTTP_400_BAD_REQUEST
            )

        topic = (request.data.get("topic") or "").strip()
        configured_topics = list(biz_prefs.get("recommendation_topics") or [])
        if topic and configured_topics:
            topic_map = {t.lower(): t for t in configured_topics}
            if topic.lower() not in topic_map:
                return Response(
                    {"detail": "Invalid recommendation topic."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            topic = topic_map[topic.lower()]

        active_endorsements = self._active_endorsements(biz_prefs)
        if any(e.get("user_id") == request.user.id for e in active_endorsements):
            return Response(
                {"detail": "You have already recommended this business."},
                status=status.HTTP_409_CONFLICT,
            )

        note = (request.data.get("personal_message") or request.data.get("note") or "").strip()
        duration_hours = request.data.get("duration_hours") or biz_prefs.get("duration_hours")
        duration_days = biz_prefs.get("visibility_duration_days")
        if duration_hours:
            expires_at = (timezone.now() + timedelta(hours=int(duration_hours))).isoformat()
        elif duration_days:
            expires_at = (timezone.now() + timedelta(days=int(duration_days))).isoformat()
        else:
            expires_at = None

        # Step 6: Increment business recommendation counter AND save the endorsement
        endorsement_record = {
            "id": f"end-{uuid.uuid4().hex[:8]}",
            "user_id": request.user.id,
            "user_name": getattr(request.user, "display_name", None) or request.user.username,
            "topic": topic or None,
            "note": note,
            "created_at": timezone.now().isoformat(),
            "expires_at": expires_at,
        }
        active_endorsements.insert(0, endorsement_record)
        biz_prefs["endorsements"] = active_endorsements[:50]
        biz_prefs["recommendation_count"] = len(active_endorsements)

        update_section_preferences(biz_user.id, "business", biz_prefs)

        card = business_card.public_business_fields(request, biz_user, biz_prefs)
        avatar_url = card["logo_url"] or ""

        categories = biz_prefs.get("categories", ["General"])
        biz_name = biz_user.business_name or biz_user.username
        share_ident = biz_user.exi_id or str(biz_user.id)
        share_url = request.build_absolute_uri(f"/biz/{share_ident}")
        profile_url = f"/api/business/{share_ident}/public/"
        enquiry_url = f"/api/business/{share_ident}/enquire/"

        card_data = {
            "attachment_type": "business",
            "business_id": biz_user.id,
            "business_exi_id": biz_user.exi_id,
            "business_name": biz_name,
            "display_name": biz_user.display_name or biz_name,
            "category": categories[0] if categories else "General",
            "categories": categories,
            "address": card["business_address"],
            "website": card["business_website"],
            "bio": card["description"],
            "rating": biz_prefs.get("rating", 4.9),
            "review_count": biz_prefs.get("review_count", 0),
            "recommendation_count": biz_prefs.get("recommendation_count", 1),
            "is_verified": business_card.is_verified(biz_prefs),
            "avatar_url": avatar_url,
            "note": note,
            "personal_message": note,
            "share_url": share_url,
            "profile_url": profile_url,
            "enquiry_url": enquiry_url,
            "can_chat": True,
            "can_enquire": True,
            "recommended_by_id": request.user.id,
            "recommended_by_name": getattr(request.user, "display_name", None) or request.user.username,
            "recommended_at": timezone.now().isoformat(),
            "can_view_catalog": len(biz_prefs.get("products", [])) > 0,
            "products_preview": business_card.public_catalog(request, biz_prefs, limit=3),
        }

        delivered_chats = []
        external_shares = []

        # 1. Deliver to existing conversations (direct or group chats)
        for cid in conv_ids:
            try:
                ConversationParticipant.objects.get(
                    conversation_id=cid, user=request.user, deleted_at__isnull=True
                )
                msg = Message.objects.create(
                    conversation_id=cid,
                    sender=request.user,
                    content=json.dumps(card_data),
                    message_type="business",
                    status="sent",
                )
                Conversation.objects.filter(id=cid).update(updated_at=timezone.now())
                ConversationParticipant.objects.filter(conversation_id=cid).exclude(
                    user=request.user
                ).update(unread_count=F("unread_count") + 1, deleted_at=None)
                broadcast_chat_message(cid, msg)
                notify_new_message(msg)
                delivered_chats.append(str(cid))
            except Exception:
                pass

        # 2. Deliver to contact_ids
        for target_uid in contact_ids:
            try:
                other_user = User.objects.filter(id=target_uid).first()
                if not other_user or other_user.id == request.user.id:
                    continue

                direct_conv = Conversation.objects.filter(
                    type="direct",
                    participants=request.user
                ).filter(
                    participants=other_user
                ).first()

                if not direct_conv:
                    direct_conv = Conversation.objects.create(type="direct")
                    ConversationParticipant.objects.create(conversation=direct_conv, user=request.user)
                    ConversationParticipant.objects.create(conversation=direct_conv, user=other_user)

                cid = direct_conv.id
                msg = Message.objects.create(
                    conversation_id=cid,
                    sender=request.user,
                    content=json.dumps(card_data),
                    message_type="business",
                    status="sent",
                )
                Conversation.objects.filter(id=cid).update(updated_at=timezone.now())
                ConversationParticipant.objects.filter(conversation_id=cid).exclude(
                    user=request.user
                ).update(unread_count=F("unread_count") + 1, deleted_at=None)
                broadcast_chat_message(cid, msg)
                notify_new_message(msg)
                delivered_chats.append(str(cid))
            except Exception:
                pass

        # 3. Deliver to phone_numbers
        for raw_p in raw_phones:
            p = str(raw_p).strip()
            if not p:
                continue
            digits_only = "".join(ch for ch in p if ch.isdigit())
            other_user = User.objects.filter(phone=p).first()
            if not other_user and len(digits_only) >= 10:
                other_user = User.objects.filter(phone__icontains=digits_only[-10:]).first()

            if other_user and other_user.id != request.user.id:
                direct_conv = Conversation.objects.filter(
                    type="direct",
                    participants=request.user
                ).filter(
                    participants=other_user
                ).first()

                if not direct_conv:
                    direct_conv = Conversation.objects.create(type="direct")
                    ConversationParticipant.objects.create(conversation=direct_conv, user=request.user)
                    ConversationParticipant.objects.create(conversation=direct_conv, user=other_user)

                cid = direct_conv.id
                msg = Message.objects.create(
                    conversation_id=cid,
                    sender=request.user,
                    content=json.dumps(card_data),
                    message_type="business",
                    status="sent",
                )
                Conversation.objects.filter(id=cid).update(updated_at=timezone.now())
                ConversationParticipant.objects.filter(conversation_id=cid).exclude(
                    user=request.user
                ).update(unread_count=F("unread_count") + 1, deleted_at=None)
                broadcast_chat_message(cid, msg)
                notify_new_message(msg)
                delivered_chats.append(str(cid))
            else:
                msg_body = f"{note + ' ' if note else ''}Check out {biz_name} on EXI: {share_url}".strip()
                external_shares.append({
                    "phone": p,
                    "share_url": share_url,
                    "message": msg_body,
                    "is_registered": False,
                })

        return Response({
            "detail": f"Business recommended successfully to {len(delivered_chats)} conversation(s).",
            "business_name": biz_name,
            "share_url": share_url,
            "delivered_count": len(delivered_chats),
            "delivered_conversations": delivered_chats,
            "external_shares": external_shares,
            "recommendation_count": biz_prefs.get("recommendation_count", 1),
            "card": card_data,
        }, status=status.HTTP_200_OK)


class PublicBusinessProfileView(APIView):
    """
    GET /api/business/<str:business_identifier>/public/
    GET /api/business/<str:business_identifier>/profile/
    GET /biz/<str:business_identifier>/
    Public profile endpoint for a business.
    Shows business information, catalog, opening status, recommendation count, social proof,
    and action triggers: Say hi, Recommend, Share, Send in exi, Enquire, Chat.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, business_identifier):
        biz_user = None
        ident = str(business_identifier).strip()
        if ident.isdigit():
            biz_user = User.objects.filter(id=int(ident)).first()
        if not biz_user:
            biz_user = User.objects.filter(exi_id=ident).first()
        if not biz_user:
            biz_user = User.objects.filter(username=ident).first()

        # A personal account (or a closed business) has no business profile.
        if not biz_user or not biz_user.is_business:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)

        biz_prefs = get_section_preferences(biz_user.id, "business") or {}
        is_owner = bool(request.user and request.user.is_authenticated and request.user.id == biz_user.id)
        card = business_card.public_business_fields(request, biz_user, biz_prefs, viewer_is_owner=is_owner)
        categories = biz_prefs.get("categories", ["General"])
        opening_status = _calculate_opening_status(business_card.working_hours_of(biz_prefs))
        endorsements = biz_prefs.get("endorsements", [])
        from .endorsements import known_recommenders_for, recommendation_count

        rec_count = recommendation_count(biz_user)
        viewer = request.user if request.user and request.user.is_authenticated else None
        known_recommenders = known_recommenders_for(request, viewer, biz_user)
        review_count = biz_prefs.get("review_count", 0)
        rating = biz_prefs.get("rating", 4.9)
        verified = business_card.is_verified(biz_prefs)

        avatar_url = card["logo_url"] or ""

        share_ident = biz_user.exi_id or str(biz_user.id)
        share_url = request.build_absolute_uri(f"/biz/{share_ident}")

        social_proof = {
            "rating": rating,
            "review_count": review_count,
            "recommendation_count": rec_count,
            "endorsements_count": len(endorsements),
            "recent_endorsements": endorsements[:5],
            "badges": [
                b for b in [
                    "Verified EXI Business" if verified else None,
                    "Top Recommended" if rec_count > 0 else None,
                    "Fast Responder",
                ] if b
            ],
        }

        biz_display_name = biz_user.business_name or "EXI Business"
        return Response({
            "exi_id": biz_user.exi_id,
            "business_name": biz_display_name,
            "display_name": biz_display_name,
            **card,
            "business_type": biz_prefs.get("business_type") or "",
            "open_24_7": biz_prefs.get("open_24_7", False) if card["show_hours"] else False,
            "is_verified": verified,
            "opening_status": opening_status if card["show_hours"] else None,
            "rating": rating,
            "review_count": review_count,
            "recommendation_count": rec_count,
            "known_recommenders": known_recommenders,
            "social_proof": social_proof,
            "working_hours": business_card.working_hours_of(biz_prefs) if card["show_hours"] else {},
            "social_links": biz_prefs.get("social_links", {}),
            "catalog": business_card.public_catalog(request, biz_prefs),
            "offers": biz_prefs.get("offers", []),
            "share_url": share_url,
            "actions": {
                "can_say_hi": True,
                "say_hi_endpoint": f"/api/business/{share_ident}/say-hi/",
                "can_recommend": True,
                "recommend_endpoint": f"/api/business/{biz_user.id}/recommend/",
                "can_share": True,
                "share_url": share_url,
                "share_text": f"Check out {biz_user.business_name or biz_user.username} on EXI: {share_url}",
                "can_send_in_exi": True,
                "recipients_endpoint": "/api/business/recommend/recipients/",
                "can_enquire": True,
                "enquire_endpoint": f"/api/business/{share_ident}/enquire/",
                "can_chat": True,
                "chat_endpoint": "/api/chats/start/",
                "chat_payload": {
                    "user_id": biz_user.id,
                    "exi_id": biz_user.exi_id,
                },
            }
        }, status=status.HTTP_200_OK)


class BusinessSayHiView(APIView):
    """
    POST /api/business/<str:business_identifier>/say-hi/
    POST /api/business/say-hi/
    Powers the 'Say hi' 1-click action from Step 4 of the journey.
    Starts/opens 1-to-1 conversation with the business, sends a greeting message,
    and returns active chat conversation details.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, business_identifier=None):
        import json
        from django.utils import timezone
        from django.db.models import F
        from chats.models import Conversation, ConversationParticipant, Message
        from chats.utils import broadcast_chat_message, notify_new_message

        ident = business_identifier or request.data.get("business_id") or request.data.get("business_exi_id")
        if not ident:
            return Response({"detail": "business_identifier is required."}, status=status.HTTP_400_BAD_REQUEST)

        biz_user = None
        ident_str = str(ident).strip()
        if ident_str.isdigit():
            biz_user = User.objects.filter(id=int(ident_str)).first()
        if not biz_user:
            biz_user = User.objects.filter(exi_id=ident_str).first()
        if not biz_user:
            biz_user = User.objects.filter(username=ident_str).first()

        if not biz_user:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)

        if biz_user.id == request.user.id:
            return Response({"detail": "Cannot say hi to your own business."}, status=status.HTTP_400_BAD_REQUEST)

        direct_conv = Conversation.objects.filter(
            type="direct",
            participants=request.user
        ).filter(
            participants=biz_user
        ).first()

        if not direct_conv:
            direct_conv = Conversation.objects.create(type="direct")
            ConversationParticipant.objects.create(conversation=direct_conv, user=request.user)
            ConversationParticipant.objects.create(conversation=direct_conv, user=biz_user)

        greeting = (request.data.get("message") or "Hi! 👋 Excited to connect with your business.").strip()

        msg = Message.objects.create(
            conversation_id=direct_conv.id,
            sender=request.user,
            content=greeting,
            message_type="text",
            status="sent",
        )

        Conversation.objects.filter(id=direct_conv.id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=direct_conv.id).exclude(
            user=request.user
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        broadcast_chat_message(direct_conv.id, msg)
        notify_new_message(msg)

        return Response({
            "detail": f"Said hi to {biz_user.business_name or biz_user.username} successfully!",
            "conversation_id": str(direct_conv.id),
            "business": {
                "id": biz_user.id,
                "name": biz_user.business_name or biz_user.username,
                "exi_id": biz_user.exi_id,
            },
            "message": greeting,
            "chat_endpoint": f"/api/chats/{direct_conv.id}/messages/",
        }, status=status.HTTP_200_OK)


class RecommendRecipientsView(APIView):
    """
    GET /api/business/recommend/recipients/
    GET /api/chats/recipients/
    Powers Step 5: Select recipients.
    Fetches:
    - Exi users (contacts & direct chat counterparts)
    - Business contacts (commercial / business accounts)
    - Groups (group chats user belongs to)
    Allows multiple selections.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from chats.models import ConversationParticipant, Conversation
        query = (request.query_params.get("q") or "").strip().lower()

        # 1. Groups
        group_participants = ConversationParticipant.objects.filter(
            user=request.user,
            conversation__type="group",
            deleted_at__isnull=True
        ).select_related("conversation")

        groups = []
        for gp in group_participants:
            conv = gp.conversation
            from chats.group_views import _get_group_meta
            meta = _get_group_meta(conv.id) or {}
            g_name = meta.get("name") or f"Group {str(conv.id)[:8]}"
            if query and query not in g_name.lower():
                continue
            groups.append({
                "recipient_key": f"group_{conv.id}",
                "type": "group",
                "conversation_id": str(conv.id),
                "name": g_name,
                "description": meta.get("description", ""),
                "icon": meta.get("icon", ""),
                "member_count": len(meta.get("members", [])),
                "can_select": True,
            })

        # 2. Direct Conversations (users & businesses)
        direct_participants = ConversationParticipant.objects.filter(
            user=request.user,
            conversation__type="direct",
            deleted_at__isnull=True
        ).select_related("conversation")

        direct_conv_ids = [dp.conversation_id for dp in direct_participants]
        other_participants = ConversationParticipant.objects.filter(
            conversation_id__in=direct_conv_ids
        ).exclude(user=request.user).select_related("user", "conversation")

        users = []
        businesses = []
        seen_user_ids = set()

        for op in other_participants:
            other = op.user
            if other.id in seen_user_ids or not other.is_active:
                continue
            seen_user_ids.add(other.id)

            d_name = other.display_name or (other.business_name if other.is_business else None) or other.username
            if query and (query not in d_name.lower() and query not in (other.phone or "").lower()):
                continue

            avatar = request.build_absolute_uri(other.profile_photo.url) if other.profile_photo else None
            entry = {
                "recipient_key": f"user_{other.id}",
                "id": other.id,
                "user_id": other.id,
                "exi_id": other.exi_id,
                "conversation_id": str(op.conversation_id),
                "name": d_name,
                "username": other.username,
                "phone": other.phone,
                "avatar_url": avatar,
                "is_business": other.is_business,
                "can_select": True,
            }

            if other.is_business:
                entry["type"] = "business"
                entry["business_name"] = other.business_name or other.username
                businesses.append(entry)
            else:
                entry["type"] = "user"
                users.append(entry)

        # Also include user's address book contacts if not yet in chat
        from accounts.user_preferences import get_section_preferences
        contacts_pref = get_section_preferences(request.user.id, "contacts") or {}
        contact_list = contacts_pref.get("contact_list", [])
        for c in contact_list:
            c_phone = c.get("phone_number") or c.get("phone") or ""
            c_name = c.get("name") or f"{c.get('first_name', '')} {c.get('last_name', '')}".strip() or "Contact"
            if query and query not in c_name.lower() and query not in c_phone:
                continue
            matched = User.objects.filter(phone=c_phone).first() if c_phone else None
            if matched and matched.id in seen_user_ids:
                continue
            if matched:
                seen_user_ids.add(matched.id)

            c_entry = {
                "recipient_key": f"contact_{c.get('id', c_phone)}",
                "id": matched.id if matched else c.get("id"),
                "user_id": matched.id if matched else None,
                "exi_id": matched.exi_id if matched else None,
                "conversation_id": None,
                "name": c_name,
                "phone": c_phone,
                "avatar_url": request.build_absolute_uri(matched.profile_photo.url) if (matched and matched.profile_photo) else None,
                "is_business": matched.is_business if matched else False,
                "type": "business" if (matched and matched.is_business) else "user",
                "can_select": True,
            }
            if matched and matched.is_business:
                businesses.append(c_entry)
            else:
                users.append(c_entry)

        return Response({
            "allow_multiple_selections": True,
            "counts": {
                "users": len(users),
                "businesses": len(businesses),
                "groups": len(groups),
                "total": len(users) + len(businesses) + len(groups),
            },
            "recipients": {
                "users": users,
                "businesses": businesses,
                "groups": groups,
            },
            "all": users + businesses + groups,
        }, status=status.HTTP_200_OK)


class BusinessEnquiryView(APIView):
    """
    POST /api/business/<str:business_identifier>/enquire/
    POST /api/business/enquire/
    Directly initiate contact or send an enquiry to the business (Step K in flowchart).
    Creates or retrieves the 1-to-1 conversation, sends the enquiry message,
    and returns direct chat connection details.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, business_identifier=None):
        import json
        from django.utils import timezone
        from django.db.models import F
        from chats.models import Conversation, ConversationParticipant, Message
        from chats.utils import broadcast_chat_message, notify_new_message

        ident = business_identifier or request.data.get("business_id") or request.data.get("business_exi_id")
        if not ident:
            return Response({"detail": "business_identifier is required."}, status=status.HTTP_400_BAD_REQUEST)

        biz_user = None
        ident_str = str(ident).strip()
        if ident_str.isdigit():
            biz_user = User.objects.filter(id=int(ident_str)).first()
        if not biz_user:
            biz_user = User.objects.filter(exi_id=ident_str).first()
        if not biz_user:
            biz_user = User.objects.filter(username=ident_str).first()

        if not biz_user:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)

        if biz_user.id == request.user.id:
            return Response({"detail": "Cannot enquire with your own business."}, status=status.HTTP_400_BAD_REQUEST)

        direct_conv = Conversation.objects.filter(
            type="direct",
            participants=request.user
        ).filter(
            participants=biz_user
        ).first()

        if not direct_conv:
            direct_conv = Conversation.objects.create(type="direct")
            ConversationParticipant.objects.create(conversation=direct_conv, user=request.user)
            ConversationParticipant.objects.create(conversation=direct_conv, user=biz_user)

        enquiry_text = (request.data.get("message") or request.data.get("note") or "").strip()
        if not enquiry_text:
            product_name = request.data.get("product_name") or ""
            if product_name:
                enquiry_text = f"Hi! I would like to enquire about '{product_name}' from your catalog."
            else:
                enquiry_text = f"Hi! I was recommended your business and would like to enquire about your services."

        msg = Message.objects.create(
            conversation_id=direct_conv.id,
            sender=request.user,
            content=enquiry_text,
            message_type="text",
            status="sent",
        )

        Conversation.objects.filter(id=direct_conv.id).update(updated_at=timezone.now())
        ConversationParticipant.objects.filter(conversation_id=direct_conv.id).exclude(
            user=request.user
        ).update(unread_count=F("unread_count") + 1, deleted_at=None)

        broadcast_chat_message(direct_conv.id, msg)
        notify_new_message(msg)

        return Response({
            "detail": f"Enquiry sent successfully to {biz_user.business_name or biz_user.username}.",
            "conversation_id": str(direct_conv.id),
            "business": {
                "id": biz_user.id,
                "name": biz_user.business_name or biz_user.username,
                "exi_id": biz_user.exi_id,
            },
            "message_id": str(msg.id),
            "enquiry_text": enquiry_text,
            "chat_endpoint": f"/api/chats/{direct_conv.id}/messages/",
        }, status=status.HTTP_201_CREATED)


# ============================================================
# HELP SECTION
# ============================================================

HELP_ARTICLES = [
    {"id": "getting-started", "title": "Getting Started with EXI", "category": "basics",
     "summary": "Learn how to set up your profile, find contacts, and start chatting."},
    {"id": "privacy-controls", "title": "Privacy Controls", "category": "privacy",
     "summary": "Control who can see your last seen, profile photo, and online status."},
    {"id": "two-step-verification", "title": "Two-Step Verification", "category": "security",
     "summary": "Add an extra layer of security to your account with a PIN."},
    {"id": "group-chats", "title": "Creating and Managing Group Chats", "category": "chats",
     "summary": "Learn how to create groups, add members, and manage admin controls."},
    {"id": "calls", "title": "Voice & Video Calls", "category": "calls",
     "summary": "Make high-quality voice and video calls with your contacts."},
    {"id": "media-storage", "title": "Managing Media & Storage", "category": "storage",
     "summary": "Clear old media, manage auto-downloads, and free up storage."},
    {"id": "business-profile", "title": "Setting Up a Business Profile", "category": "business",
     "summary": "Switch to a business account and manage your products and offers."},
    {"id": "blocked-contacts", "title": "Blocking Contacts", "category": "privacy",
     "summary": "Block unwanted contacts and manage your blocked list."},
    {"id": "backup-restore", "title": "Chat Backup & Restore", "category": "chats",
     "summary": "Back up your chats and restore them on a new device."},
    {"id": "disappearing-messages", "title": "Disappearing Messages", "category": "chats",
     "summary": "Set messages to automatically disappear after a set time."},
]

FAQ_ITEMS = [
    {"question": "How do I change my phone number?",
     "answer": "Go to Account > Phone Number > Request Change and follow the verification steps."},
    {"question": "Can I use EXI on multiple devices?",
     "answer": "Yes! You can link up to 5 devices under Account > Linked Devices."},
    {"question": "How do I delete my account?",
     "answer": "Go to Settings > Security > Delete Account. This action is permanent."},
    {"question": "Why are my messages not delivering?",
     "answer": "Check your internet connection. The recipient may have blocked you or turned off notifications."},
    {"question": "How do I report spam?",
     "answer": "Open the chat, tap the three-dot menu, and select 'Report'. You can also block the sender."},
]

TERMS_TEXT = """TERMS OF SERVICE

Last updated: October 2026

1. ACCEPTANCE — By using EXI, you agree to these Terms.
2. ELIGIBILITY — You must be 13 years or older to use EXI.
3. PRIVACY — We respect your privacy. See our Privacy Policy.
4. PROHIBITED USE — Do not use EXI for illegal, harmful, or abusive activities.
5. CONTENT — You own your content. We do not sell it.
6. TERMINATION — We may suspend accounts that violate these Terms.
7. LIMITATION OF LIABILITY — EXI is provided \"as is\" without warranties.
8. GOVERNING LAW — These Terms are governed by applicable law.

For the full Terms of Service, visit our website.
"""

PRIVACY_POLICY_TEXT = """PRIVACY POLICY

Last updated: October 2026

WHAT WE COLLECT
- Account info (email/phone, name, profile photo)
- Device identifiers for push notifications
- Messages and media (stored on our servers to deliver them to your devices)
- Usage data (anonymised analytics)

HOW WE USE IT
- To provide and improve the EXI service
- To send service notifications
- For security and fraud prevention

WHAT WE DON'T DO
- We do not sell your personal data
- We do not read your messages
- We do not share data with advertisers

YOUR RIGHTS
- Access, correct, or delete your data at any time
- Export your chat history under Settings > Chats
- Delete your account under Settings > Security

For the full Privacy Policy, visit our website.
"""


class HelpCenterView(APIView):
    """
    GET /api/help/  — Help Center home (articles + FAQ)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        query = (request.query_params.get("q") or "").strip().lower()
        category = (request.query_params.get("category") or "").strip().lower()

        articles = HELP_ARTICLES
        if query:
            articles = [a for a in articles if query in a["title"].lower() or query in a["summary"].lower()]
        if category:
            articles = [a for a in articles if a["category"] == category]

        faq = FAQ_ITEMS
        if query:
            faq = [f for f in faq if query in f["question"].lower() or query in f["answer"].lower()]

        categories = list({a["category"] for a in HELP_ARTICLES})

        return Response({
            "categories": sorted(categories),
            "articles": articles,
            "faq": faq if not category else [],
            "total_articles": len(articles),
        })


class HelpArticleView(APIView):
    """
    GET /api/help/articles/<article_id>/  — Get full article
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, article_id):
        article = next((a for a in HELP_ARTICLES if a["id"] == article_id), None)
        if not article:
            return Response({"detail": "Article not found."}, status=status.HTTP_404_NOT_FOUND)
        # In production load full content from DB / CMS
        return Response({**article, "content": article["summary"] + "\n\nFull content coming soon."})


class ReportProblemView(APIView):
    """
    POST /api/help/report-problem/
    Submit a problem report.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        category = (request.data.get("category") or "other").strip()
        description = (request.data.get("description") or "").strip()
        if not description:
            return Response({"detail": "description is required."}, status=status.HTTP_400_BAD_REQUEST)

        # Store in cache for demo; production would write to DB or Zendesk
        import uuid
        ticket_id = f"EXI-{str(uuid.uuid4())[:8].upper()}"
        cache.set(f"problem_report:{ticket_id}", {
            "ticket_id": ticket_id,
            "user_id": request.user.id,
            "category": category,
            "description": description[:2000],
            "submitted_at": timezone.now().isoformat(),
            "status": "submitted",
        }, timeout=86400 * 30)

        return Response({
            "detail": "Problem report submitted successfully. Our team will review it.",
            "ticket_id": ticket_id,
            "status": "submitted",
        }, status=status.HTTP_201_CREATED)


class ContactSupportView(APIView):
    """
    GET  /api/help/contact/  — Get support contact options
    POST /api/help/contact/  — Send a support message
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response({
            "support_options": [
                {"type": "chat", "label": "Chat with Support", "available": True,
                 "description": "Get help from our support team in real time."},
                {"type": "email", "label": "Email Support", "available": True,
                 "email": "support@exi.app",
                 "description": "Send us an email and we'll respond within 24 hours."},
                {"type": "faq", "label": "Browse FAQ", "available": True,
                 "url": "/api/help/", "description": "Find answers to common questions."},
            ],
            "business_hours": "Monday–Friday, 9 AM–6 PM IST",
            "average_response_time": "Within 24 hours",
        })

    def post(self, request):
        subject = (request.data.get("subject") or "").strip()
        message = (request.data.get("message") or "").strip()
        if not message:
            return Response({"detail": "message is required."}, status=status.HTTP_400_BAD_REQUEST)

        import uuid
        ticket_id = f"EXI-{str(uuid.uuid4())[:8].upper()}"
        cache.set(f"support_ticket:{ticket_id}", {
            "ticket_id": ticket_id,
            "user_id": request.user.id,
            "subject": subject[:200],
            "message": message[:2000],
            "submitted_at": timezone.now().isoformat(),
            "status": "open",
        }, timeout=86400 * 30)

        return Response({
            "detail": "Support message sent. We'll get back to you within 24 hours.",
            "ticket_id": ticket_id,
            "status": "open",
        }, status=status.HTTP_201_CREATED)


class TermsView(APIView):
    """
    GET /api/help/terms/  — Get Terms of Service
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({
            "title": "Terms of Service",
            "last_updated": "2026-10-01",
            "version": "1.0",
            "content": TERMS_TEXT,
            "url": "https://exi.app/terms",
        })


class PrivacyPolicyView(APIView):
    """
    GET /api/help/privacy/  — Get Privacy Policy
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({
            "title": "Privacy Policy",
            "last_updated": "2026-10-01",
            "version": "1.0",
            "content": PRIVACY_POLICY_TEXT,
            "url": "https://exi.app/privacy",
        })


def _get_direct_conversation_id(user_a, user_b):
    """Return direct conversation UUID if a chat already exists between two users."""
    from chats.models import ConversationParticipant

    return (
        ConversationParticipant.objects.filter(
            conversation__type="direct",
            user=user_a,
            conversation__participants=user_b,
        )
        .values_list("conversation_id", flat=True)
        .first()
    )


def _find_user_by_phone(phone_input):
    """
    Search for an active User matching the phone number.
    Handles international prefixes, whitespace, and 10-digit national formats.
    """
    if not phone_input:
        return None

    clean = normalize_phone(phone_input)
    digits = re.sub(r"\D", "", phone_input)

    # 1. Exact match with normalized phone
    user = User.objects.filter(phone=clean, is_active=True).first()
    if user:
        return user

    # 2. Match without '+' if stored without prefix
    if clean.startswith("+"):
        user = User.objects.filter(phone=clean[1:], is_active=True).first()
        if user:
            return user

    # 3. Match last 10 digits for domestic phone numbers
    if len(digits) >= 10:
        last10 = digits[-10:]
        user = User.objects.filter(phone__endswith=last10, is_active=True).first()
        if user:
            return user

    return None


def _find_user_by_exi_id(exi_id_input):
    """
    Search for an active User by EXI ID, handle, or username.
    Handles leading '@' or trailing '.exi' (e.g. '@habhi.exi' -> 'habhi').
    """
    if not exi_id_input:
        return None

    raw = exi_id_input.strip()
    clean = raw.lstrip("@").strip()
    if clean.endswith(".exi"):
        clean = clean[:-4]

    # 1. Exact match by exi_id (e.g. 'EXI-123456')
    user = User.objects.filter(models.Q(exi_id__iexact=raw) | models.Q(exi_id__iexact=clean), is_active=True).first()
    if user:
        return user

    # 2. Match by username (e.g. 'habhi')
    user = User.objects.filter(models.Q(username__iexact=clean) | models.Q(username__iexact=raw), is_active=True).first()
    if user:
        return user

    return None


def _contact_permission_metadata():
    return [
        {"id": "messages_enabled", "key": "can_message", "label": "Chat / Messages", "phone_default": True, "exi_id_default": True},
        {"id": "calls_enabled", "key": "can_call", "label": "Voice Calls", "phone_default": True, "exi_id_default": False},
        {"id": "video_calls_enabled", "key": "can_video_call", "label": "Video Calls", "phone_default": True, "exi_id_default": False},
        {"id": "media_enabled", "key": "can_media", "label": "Media", "phone_default": True, "exi_id_default": False},
    ]


def _resolve_contact_permissions(addition_method, raw_permissions=None, existing_perms=None):
    from chats.chat_permissions import DEFAULT_PERMISSIONS, EXI_ID_DEFAULT_PERMISSIONS, normalize_permissions

    base = dict(DEFAULT_PERMISSIONS if addition_method == "phone" else EXI_ID_DEFAULT_PERMISSIONS)
    if isinstance(existing_perms, dict):
        for k in ("messages_enabled", "calls_enabled", "video_calls_enabled", "media_enabled"):
            if k in existing_perms:
                base[k] = bool(existing_perms[k])

    norm = normalize_permissions(raw_permissions or {})
    for k in ("messages_enabled", "calls_enabled", "video_calls_enabled", "media_enabled"):
        if k in norm:
            base[k] = norm[k]

    return {
        "messages_enabled": base["messages_enabled"],
        "calls_enabled": base["calls_enabled"],
        "video_calls_enabled": base["video_calls_enabled"],
        "media_enabled": base["media_enabled"],
        "enable_messages": base["messages_enabled"],
        "enable_calls": base["calls_enabled"],
        "enable_video_calls": base["video_calls_enabled"],
        "enable_media": base["media_enabled"],
        "can_message": base["messages_enabled"],
        "can_call": base["calls_enabled"],
        "can_video_call": base["video_calls_enabled"],
        "can_media": base["media_enabled"],
    }


def _resolve_matched_user_for_contact(contact_obj):
    uid = contact_obj.get("matched_user_id")
    if uid:
        user = User.objects.filter(id=uid, is_active=True).first()
        if user:
            return user
    phone = (contact_obj.get("phone_number") or "").strip()
    if phone:
        user = _find_user_by_phone(phone)
        if user:
            return user
    exi_val = (contact_obj.get("exi_id") or "").strip()
    if exi_val:
        return _find_user_by_exi_id(exi_val)
    return None


def _contact_is_saved(contact_obj):
    method = contact_obj.get("addition_method") or (
        "phone" if contact_obj.get("phone_number") else "exi_id"
    )
    return method == "phone" or bool(contact_obj.get("saved"))


def _enrich_contact_entry(request, owner_user, contact_obj):
    matched_user = _resolve_matched_user_for_contact(contact_obj)
    phone = contact_obj.get("phone_number", "")
    addition_method = contact_obj.get("addition_method") or ("phone" if phone else "exi_id")
    exi_id = contact_obj.get("exi_id") or (matched_user.exi_id if matched_user else "")
    perms = _resolve_contact_permissions(addition_method, existing_perms=contact_obj.get("permissions"))

    item = {
        "id": contact_obj.get("id"),
        "first_name": contact_obj.get("first_name", ""),
        "last_name": contact_obj.get("last_name", ""),
        "name": f"{contact_obj.get('first_name', '')} {contact_obj.get('last_name', '')}".strip(),
        "phone_number": phone,
        "exi_id": exi_id,
        "addition_method": addition_method,
        # A number is always saved; an exi-ID connection only once the owner
        # chose "Save to contacts" or named them.
        "is_saved": _contact_is_saved(contact_obj),
        "permissions": perms,
        "is_registered": bool(matched_user),
        "created_at": contact_obj.get("created_at"),
    }

    if matched_user:
        item["user"] = PublicProfileSerializer(matched_user, context={"request": request}).data
        conv_id = _get_direct_conversation_id(owner_user, matched_user)
        item["conversation_id"] = str(conv_id) if conv_id else None
    else:
        item["user"] = None
        item["conversation_id"] = None

    return item


def _upsert_user_contact(
    owner_user,
    *,
    first_name="",
    last_name="",
    phone_number="",
    matched_user=None,
    addition_method="phone",
    raw_permissions=None,
    save=False,
):
    """Adds or updates one of [owner_user]'s contacts.

    [save]: the owner chose to save this exi-ID connection under a name
    (a phone contact is always saved). Without it, connecting by exi ID
    again never renames a contact the owner already saved.
    """
    from chats.chat_permissions import sync_contact_permissions_to_direct_chat

    prefs = get_section_preferences(owner_user.id, "contacts") or {}
    contacts = list(prefs.get("contact_list", []) or [])
    norm_phone = normalize_phone(phone_number) if phone_number else ""
    target_exi = (matched_user.exi_id if matched_user else "").strip().lower()
    target_uid = matched_user.id if matched_user else None

    existing = None
    for c in contacts:
        if not isinstance(c, dict):
            continue
        if target_uid and c.get("matched_user_id") == target_uid:
            existing = c
            break
        c_exi = (c.get("exi_id") or "").strip().lower()
        if target_exi and c_exi and c_exi == target_exi:
            existing = c
            break
        c_phone = normalize_phone(c.get("phone_number") or "")
        if norm_phone and c_phone and c_phone == norm_phone:
            existing = c
            break

    now_iso = timezone.now().isoformat()
    resolved_first = (first_name or "").strip()
    if not resolved_first and matched_user:
        resolved_first = (
            getattr(matched_user, "display_name", "")
            or getattr(matched_user, "full_name", "")
            or matched_user.username
            or "Contact"
        )

    # Reaching a saved number by exi ID doesn't make them exi-ID-only.
    if existing and addition_method == "exi_id" and (
        existing.get("addition_method") or ("phone" if existing.get("phone_number") else "exi_id")
    ) == "phone":
        addition_method = "phone"

    perms = _resolve_contact_permissions(
        addition_method,
        raw_permissions=raw_permissions,
        existing_perms=existing.get("permissions") if existing else None,
    )

    if existing:
        # An explicit save (or a number) names them; a plain exi-ID connect
        # keeps the name the owner gave.
        rename = addition_method == "phone" and phone_number or save or not _contact_is_saved(existing)
        if rename and resolved_first:
            existing["first_name"] = resolved_first
        if rename and last_name is not None:
            existing["last_name"] = last_name
        if save:
            existing["saved"] = True
        if addition_method == "phone" and phone_number:
            existing["phone_number"] = phone_number
        elif "phone_number" not in existing:
            existing["phone_number"] = ""
        if matched_user:
            existing["matched_user_id"] = matched_user.id
            existing["exi_id"] = matched_user.exi_id
        existing["addition_method"] = addition_method
        existing["permissions"] = perms
        existing["updated_at"] = now_iso
        contact_obj = existing
        created = False
    else:
        contact_obj = {
            "id": str(uuid.uuid4()),
            "first_name": resolved_first,
            "last_name": last_name or "",
            "phone_number": phone_number if addition_method == "phone" else "",
            "exi_id": matched_user.exi_id if matched_user else "",
            "matched_user_id": matched_user.id if matched_user else None,
            "addition_method": addition_method,
            "saved": addition_method == "phone" or bool(save),
            "permissions": perms,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        contacts.append(contact_obj)
        created = True

    update_section_preferences(owner_user.id, "contacts", {"contact_list": contacts})

    if matched_user:
        sync_contact_permissions_to_direct_chat(
            owner_user,
            matched_user,
            source=addition_method,
            permissions=perms,
        )

    return contact_obj, created


class ContactsView(APIView):
    """
    Manage user's contacts using two addition methods:
    - Method 1 (phone_number): full access by default (Chat, Voice Calls, Video Calls, Media enabled)
    - Method 2 (exi_id): custom permissions chosen per capability (default Chat=True, Voice=False, Video=False)
    """

    permission_classes = [permissions.IsAuthenticated]

    def _get_contacts(self, user_id):
        prefs = get_section_preferences(user_id, "contacts")
        return prefs.get("contact_list", [])

    def get(self, request):
        contacts = self._get_contacts(request.user.id)
        enriched = [_enrich_contact_entry(request, request.user, c) for c in contacts]
        enriched.sort(key=lambda x: (x["first_name"].lower(), x["last_name"].lower()))

        return Response({
            "count": len(enriched),
            "contacts": enriched,
        })

    def post(self, request):
        first_name = (request.data.get("first_name") or request.data.get("name") or "").strip()
        last_name = (request.data.get("last_name") or "").strip()
        phone_number = (request.data.get("phone_number") or request.data.get("phone") or "").strip()
        exi_id_input = (request.data.get("exi_id") or "").strip()

        if not phone_number and not exi_id_input:
            return Response(
                {"detail": "Provide phone_number or exi_id."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if phone_number:
            addition_method = "phone"
            matched_user = _find_user_by_phone(phone_number)
            if matched_user and matched_user.id == request.user.id:
                return Response(
                    {"detail": "Cannot add yourself as a contact."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not first_name and not matched_user:
                return Response(
                    {"detail": "First name is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            addition_method = "exi_id"
            matched_user = _find_user_by_exi_id(exi_id_input)
            if not matched_user:
                return Response(
                    {"detail": "No EXI user found with this EXI ID."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            if matched_user.id == request.user.id:
                return Response(
                    {"detail": "Cannot add yourself as a contact."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            target_prefs = get_section_preferences(matched_user.id, "privacy")
            by_id_perm = target_prefs.get("find_by_exi_id", target_prefs.get("find_by_id", "everyone"))
            if by_id_perm == "nobody" or (
                by_id_perm == "contacts" and not are_contacts(matched_user, request.user)
            ):
                return Response(
                    {"detail": "User not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        contact_obj, created = _upsert_user_contact(
            request.user,
            first_name=first_name,
            last_name=last_name,
            phone_number=phone_number,
            matched_user=matched_user,
            addition_method=addition_method,
            raw_permissions=request.data,
            # "Save to contacts" on an exi-ID connection: `{"exi_id",
            # "first_name", "save": true}`.
            save=str(request.data.get("save", "")).lower() in ("true", "1"),
        )

        response_data = _enrich_contact_entry(request, request.user, contact_obj)
        response_data["detail"] = "Contact saved successfully."
        return Response(response_data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class ContactDetailView(APIView):
    """
    GET, PATCH, DELETE for a specific saved contact.
    """

    permission_classes = [permissions.IsAuthenticated]

    def _get_contacts(self, user_id):
        return get_section_preferences(user_id, "contacts").get("contact_list", [])

    def _save_contacts(self, user_id, contact_list):
        update_section_preferences(user_id, "contacts", {"contact_list": contact_list})

    def get(self, request, contact_id):
        contacts = self._get_contacts(request.user.id)
        c = next((item for item in contacts if item.get("id") == contact_id), None)
        if not c:
            return Response({"detail": "Contact not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_enrich_contact_entry(request, request.user, c))

    def patch(self, request, contact_id):
        contacts = self._get_contacts(request.user.id)
        c = next((item for item in contacts if item.get("id") == contact_id), None)
        if not c:
            return Response({"detail": "Contact not found."}, status=status.HTTP_404_NOT_FOUND)

        previous_user = None
        if "first_name" in request.data:
            val = (request.data["first_name"] or "").strip()
            if not val:
                return Response({"detail": "First name cannot be empty."}, status=status.HTTP_400_BAD_REQUEST)
            c["first_name"] = val

        if "last_name" in request.data:
            c["last_name"] = (request.data["last_name"] or "").strip()

        # Naming an exi-ID connection saves it to contacts.
        if "first_name" in request.data or "last_name" in request.data:
            c["saved"] = True

        if "phone_number" in request.data:
            phone_val = (request.data["phone_number"] or "").strip()
            if not phone_val and c.get("addition_method", "phone") == "phone" and not c.get("exi_id"):
                return Response({"detail": "Phone number cannot be empty."}, status=status.HTTP_400_BAD_REQUEST)
            number_changed = normalize_phone(phone_val) != normalize_phone(c.get("phone_number") or "")
            if number_changed and c.get("addition_method") == "phone":
                # A different number is a different person: drop the old match.
                previous_user = _resolve_matched_user_for_contact(c)
                new_user = _find_user_by_phone(phone_val) if phone_val else None
                if new_user and new_user.id == request.user.id:
                    return Response(
                        {"detail": "Cannot add yourself as a contact."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                c["matched_user_id"] = new_user.id if new_user else None
                c["exi_id"] = new_user.exi_id if new_user else ""
            c["phone_number"] = phone_val

        addition_method = c.get("addition_method") or ("phone" if c.get("phone_number") else "exi_id")
        updated_perms = _resolve_contact_permissions(
            addition_method,
            raw_permissions=request.data,
            existing_perms=c.get("permissions"),
        )
        c["permissions"] = updated_perms
        c["updated_at"] = timezone.now().isoformat()
        self._save_contacts(request.user.id, contacts)

        matched_user = _resolve_matched_user_for_contact(c)
        if previous_user and (not matched_user or matched_user.id != previous_user.id):
            from chats.chat_permissions import refresh_direct_chat_connection_state
            refresh_direct_chat_connection_state(request.user, previous_user)
        if matched_user:
            from chats.chat_permissions import sync_contact_permissions_to_direct_chat
            sync_contact_permissions_to_direct_chat(
                request.user,
                matched_user,
                source=addition_method,
                permissions=updated_perms,
            )

        return Response({
            "detail": "Contact updated successfully.",
            "contact": _enrich_contact_entry(request, request.user, c),
        })

    def delete(self, request, contact_id):
        contacts = self._get_contacts(request.user.id)
        target_contact = next((c for c in contacts if c.get("id") == contact_id), None)
        if not target_contact:
            return Response({"detail": "Contact not found."}, status=status.HTTP_404_NOT_FOUND)

        matched_user = _resolve_matched_user_for_contact(target_contact)
        contacts = [c for c in contacts if c.get("id") != contact_id]
        self._save_contacts(request.user.id, contacts)

        if matched_user:
            from chats.chat_permissions import refresh_direct_chat_connection_state
            refresh_direct_chat_connection_state(request.user, matched_user)

        return Response(status=status.HTTP_204_NO_CONTENT)


class FindOnExiView(APIView):
    """
    Powers the 'Find on exi' screen:
    - Tab 1: Find by @ exi ID (?exi_id=...)
    - Tab 2: Find by Phone (?phone=...)
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        exi_id_query = request.query_params.get("exi_id") or request.query_params.get("q")
        phone_query = request.query_params.get("phone")

        if not exi_id_query and not phone_query:
            return Response(
                {"detail": "Please provide 'exi_id' or 'phone' query parameter."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_user = None
        search_mode = "exi_id" if exi_id_query else "phone"

        if exi_id_query:
            target_user = _find_user_by_exi_id(exi_id_query)
        elif phone_query:
            target_user = _find_user_by_phone(phone_query)

        if not target_user:
            return Response(
                {
                    "found": False,
                    "search_mode": search_mode,
                    "detail": f"No user found on EXI with this {'EXI ID' if search_mode == 'exi_id' else 'phone number'}.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Check privacy permissions: who can find me by phone / ID
        if target_user.id != request.user.id:
            target_prefs = get_section_preferences(target_user.id, "privacy")
            if search_mode == "phone":
                by_phone_perm = target_prefs.get("find_by_phone", "everyone")
                if by_phone_perm == "nobody":
                    return Response(
                        {"found": False, "detail": "User not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                # The owner's address book decides "contacts", not the
                # searcher's: otherwise saving a number would be enough.
                from .contact_discovery import allows_phone_discovery
                if by_phone_perm == "contacts" and not allows_phone_discovery(
                    target_user,
                    request.user,
                    direct_chat_ids={target_user.id}
                    if _get_direct_conversation_id(request.user, target_user)
                    else set(),
                ):
                    return Response(
                        {"found": False, "detail": "User not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
            else:
                by_id_perm = target_prefs.get("find_by_exi_id", target_prefs.get("find_by_id", "everyone"))
                if by_id_perm == "nobody":
                    return Response(
                        {"found": False, "detail": "User not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                if by_id_perm == "contacts" and not are_contacts(target_user, request.user):
                    return Response(
                        {"found": False, "detail": "User not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )

        serializer = PublicProfileSerializer(target_user, context={"request": request})
        conv_id = _get_direct_conversation_id(request.user, target_user)
        is_contact = are_contacts(request.user, target_user)
        addition_method = "exi_id" if search_mode == "exi_id" else "phone"
        default_permissions = _resolve_contact_permissions(addition_method)

        return Response({
            "found": True,
            "search_mode": search_mode,
            "addition_method": addition_method,
            "user": serializer.data,
            "conversation_id": str(conv_id) if conv_id else None,
            "is_contact": is_contact,
            "default_permissions": default_permissions,
            "permission_options": _contact_permission_metadata(),
            "add_contact_endpoint": "/api/contacts/",
        })


class UserQRCodeView(APIView):
    """
    Powers 'Scan an exi code' and 'Show my code':
    - GET  /api/users/qr/       — Get my QR code data & invite link
    - POST /api/users/qr/scan/  — Scan / resolve someone's EXI code
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        prefs = get_section_preferences(user.id, "privacy")
        invite_link = request.build_absolute_uri(f"/invite/{user.exi_id}")
        # "Show my code" hands out whoever the owner presents as: while that
        # is their business, the code and the name under it are the business.
        identity = business_card.presented_identity(request, user)
        as_business = identity.get("kind") == "business"

        return Response({
            "exi_id": user.exi_id,
            "username": user.username,
            "chosen_exi_id": user.chosen_exi_id,
            "handle": user.public_handle,
            "display_name": (
                identity["name"] if as_business
                else user.display_name or user.full_name or user.username
            ),
            "identity": identity,
            "is_business": as_business,
            "qr_data": f"exi://{'biz' if as_business else 'user'}/{user.exi_id}",
            "invite_link": (
                request.build_absolute_uri(f"/biz/{user.exi_id}") if as_business else invite_link
            ),
            "privacy": {
                "find_by_id": prefs.get("find_by_id", "everyone"),
                "find_by_phone": prefs.get("find_by_phone", "contacts"),
            },
        })

    def post(self, request):
        from urllib.parse import urlparse, parse_qs

        raw_input = (
            request.data.get("qr_data")
            or request.data.get("code")
            or request.data.get("image_data")
            or ""
        )
        if not isinstance(raw_input, str):
            return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)

        qr_data = raw_input.strip()
        if not qr_data:
            return Response({"detail": "qr_data is required."}, status=status.HTTP_400_BAD_REQUEST)

        if any(ch.isspace() or ord(ch) < 32 for ch in qr_data):
            return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)

        # Parse optional expiration from query string (?exp=... or ?expires_at=...)
        exp_raw = None
        if "?" in qr_data:
            base_part, query_part = qr_data.split("?", 1)
            qs = parse_qs(query_part)
            exp_raw = (qs.get("exp") or qs.get("expires_at") or [None])[0]
            qr_data = base_part

        if exp_raw is not None:
            from datetime import datetime, timezone as dt_timezone
            from django.utils.dateparse import parse_datetime
            exp_dt = None
            try:
                exp_ts = float(exp_raw)
                exp_dt = datetime.fromtimestamp(exp_ts, tz=dt_timezone.utc)
            except (TypeError, ValueError, OverflowError):
                exp_dt = parse_datetime(str(exp_raw))
                if exp_dt is not None and timezone.is_naive(exp_dt):
                    exp_dt = timezone.make_aware(exp_dt, dt_timezone.utc)
            if exp_dt is None:
                return Response({"detail": "Malformed EXI code expiration."}, status=status.HTTP_400_BAD_REQUEST)
            if exp_dt <= timezone.now():
                return Response({"detail": "EXI code has expired."}, status=status.HTTP_410_GONE)

        # Resolve the code — parse scanner/gallery EXI URI variations
        raw_code = qr_data
        business_code = False
        if "://" in qr_data:
            parsed = urlparse(qr_data)
            scheme = (parsed.scheme or "").lower()
            if scheme == "exi":
                host = (parsed.netloc or "").lower()
                path_parts = [p for p in (parsed.path or "").split("/") if p]
                if host in ("biz", "business") and len(path_parts) == 1:
                    business_code = True
                    raw_code = path_parts[0]
                elif host == "user" and len(path_parts) == 1:
                    raw_code = path_parts[0]
                else:
                    return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)
            elif scheme in ("http", "https"):
                path_parts = [p for p in (parsed.path or "").split("/") if p]
                if len(path_parts) >= 2 and path_parts[-2] in ("biz", "business", "invite"):
                    business_code = path_parts[-2] in ("biz", "business")
                    raw_code = path_parts[-1]
                else:
                    return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)
            else:
                return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            for prefix in ("/biz/", "/invite/", "/business/"):
                if raw_code.startswith(prefix):
                    raw_code = raw_code[len(prefix):].strip("/")
                    business_code = prefix in ("/biz/", "/business/")
                    break

        if not raw_code or "/" in raw_code or len(raw_code) > 128 or not re.match(r"^[A-Za-z0-9._@-]+$", raw_code):
            return Response({"detail": "Malformed EXI code."}, status=status.HTTP_400_BAD_REQUEST)

        target = _find_user_by_exi_id(raw_code)
        if not target and raw_code.isdigit():
            target = User.objects.filter(id=int(raw_code), is_active=True).first()

        if not target:
            return Response({"detail": "Invalid or unknown EXI code."}, status=status.HTTP_404_NOT_FOUND)

        if target.id != request.user.id:
            if BlockedUser.objects.filter(
                Q(blocker=request.user, blocked=target) | Q(blocker=target, blocked=request.user)
            ).exists():
                return Response({"detail": "Invalid or unknown EXI code."}, status=status.HTTP_404_NOT_FOUND)

            target_privacy = get_section_preferences(target.id, "privacy") or {}
            if target_privacy.get("show_qr") is False:
                return Response(
                    {"detail": "This user has disabled QR code discovery."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            find_by_id = target_privacy.get("find_by_id", "everyone")
            if find_by_id == "nobody":
                return Response(
                    {"detail": "This user cannot be found by EXI ID."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if find_by_id == "contacts" and not are_contacts(target, request.user):
                return Response(
                    {"detail": "This user only allows contacts to find them by EXI ID."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        # A person's code shows whoever they present as right now, so an
        # owner who switched to their personal self is shown as a person. A
        # business code (a printed card, a shared /biz/ link) always opens
        # the business while it is live — that is what was handed out.
        is_biz = business_card.presents_as_business(target) or (
            business_code
            and bool(target.is_business)
            and bool(business_card.business_name_of(
                target, get_section_preferences(target.id, "business") or {}
            ))
        )
        conv_id = _get_direct_conversation_id(request.user, target)
        share_ident = target.exi_id or str(target.id)
        share_url = request.build_absolute_uri(f"/biz/{share_ident}") if is_biz else request.build_absolute_uri(f"/invite/{share_ident}")

        if is_biz:
            # Step 2 & 3: Identified as Business; display profile with catalog, opening status, recommendation count, social proof
            biz_prefs = get_section_preferences(target.id, "business") or {}
            categories = biz_prefs.get("categories", ["General"])
            opening_status = _calculate_opening_status(business_card.working_hours_of(biz_prefs))
            endorsements = biz_prefs.get("endorsements", [])
            rating = biz_prefs.get("rating", 4.9)
            rec_count = biz_prefs.get("recommendation_count", len(endorsements))
            review_count = biz_prefs.get("review_count", 0)

            card = business_card.public_business_fields(
                request, target, biz_prefs, viewer_is_owner=target.id == request.user.id
            )
            verified = business_card.is_verified(biz_prefs)

            biz_data = {
                "business_id": target.id,
                "exi_id": target.exi_id,
                "business_name": target.business_name or target.username,
                "display_name": target.business_name or target.display_name or target.username,
                **card,
                "is_verified": verified,
                "opening_status": opening_status if card["show_hours"] else None,
                "rating": rating,
                "review_count": review_count,
                "recommendation_count": rec_count,
                "social_proof": {
                    "rating": rating,
                    "review_count": review_count,
                    "recommendation_count": rec_count,
                    "endorsements_count": len(endorsements),
                    "recent_endorsements": endorsements[:3],
                    "badges": [
                        b for b in [
                            "Verified EXI Business" if verified else None,
                            "Top Recommended" if rec_count > 0 else None,
                            "Fast Responder",
                        ] if b
                    ],
                },
                "working_hours": business_card.working_hours_of(biz_prefs) if card["show_hours"] else {},
                "catalog": business_card.public_catalog(request, biz_prefs),
                "share_url": share_url,
            }

            # Step 4: Choose an action (Say hi, Recommend, Share, Send in exi)
            actions = {
                "can_say_hi": True,
                "say_hi_endpoint": f"/api/business/{share_ident}/say-hi/",
                "can_recommend": True,
                "recommend_endpoint": f"/api/business/{target.id}/recommend/",
                "can_share": True,
                "share_url": share_url,
                "share_text": f"Check out {target.business_name or target.username} on EXI: {share_url}",
                "can_send_in_exi": True,
                "recipients_endpoint": "/api/business/recommend/recipients/",
                "can_enquire": True,
                "enquire_endpoint": f"/api/business/{share_ident}/enquire/",
                "can_chat": True,
                "chat_endpoint": "/api/chats/start/",
                "chat_payload": {
                    "user_id": target.id,
                    "exi_id": target.exi_id,
                },
            }

            return Response({
                "resolved": True,
                "entity_type": "business",
                "is_business": True,
                "addition_method": "exi_id",
                "business": biz_data,
                "conversation_id": str(conv_id) if conv_id else None,
                "is_contact": are_contacts(request.user, target),
                "default_permissions": _resolve_contact_permissions("exi_id"),
                "permission_options": _contact_permission_metadata(),
                "actions": {
                    **actions,
                    "can_add_contact": target.id != request.user.id,
                    "add_contact_endpoint": "/api/contacts/",
                    "add_contact_payload": {
                        "exi_id": target.exi_id,
                        "first_name": target.business_name or target.display_name or target.username,
                    },
                },
            })

        # Step 2: Identified as Regular User
        auto_add = bool(request.data.get("auto_add", False))
        saved_contact = None
        if auto_add and target.id != request.user.id:
            c_obj, _ = _upsert_user_contact(
                request.user,
                first_name=(request.data.get("first_name") or target.display_name or target.full_name or target.username),
                matched_user=target,
                addition_method="exi_id",
                raw_permissions=request.data,
            )
            saved_contact = _enrich_contact_entry(request, request.user, c_obj)

        serializer = PublicProfileSerializer(target, context={"request": request})
        return Response({
            "resolved": True,
            "entity_type": "user",
            "is_business": False,
            "addition_method": "exi_id",
            "user": serializer.data,
            "conversation_id": str(conv_id) if conv_id else None,
            "is_contact": are_contacts(request.user, target),
            "default_permissions": _resolve_contact_permissions("exi_id"),
            "permission_options": _contact_permission_metadata(),
            "saved_contact": saved_contact,
            "actions": {
                "can_chat": True,
                "chat_endpoint": "/api/chats/start/",
                "can_say_hi": True,
                "can_add_contact": target.id != request.user.id,
                "add_contact_endpoint": "/api/contacts/",
                "add_contact_payload": {
                    "exi_id": target.exi_id,
                    "first_name": target.display_name or target.full_name or target.username,
                },
            }
        })


# ===========================================================================
# Live Notes (Status Notes: in movie, busy, custom note, etc.)
# ===========================================================================

class UserLiveNoteView(APIView):
    """
    Manage user's personal Live Note:
    - GET    /api/profile/note/ - View my current active live note + presets
    - POST   /api/profile/note/ - Set / update live note (preset or custom text)
    - PATCH  /api/profile/note/ - Update live note
    - DELETE /api/profile/note/ - Clear / delete live note
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .live_notes import get_live_note, LIVE_NOTE_PRESETS
        note = get_live_note(request.user.id)
        return Response({
            "live_note": note,
            "has_active_note": note is not None,
            "presets": LIVE_NOTE_PRESETS,
        })

    def post(self, request):
        from .live_notes import set_live_note
        note, err = set_live_note(request.user, request.data)
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "detail": "Live note set successfully.",
            "live_note": note,
        }, status=status.HTTP_201_CREATED)

    def patch(self, request):
        return self.post(request)

    def put(self, request):
        return self.post(request)

    def delete(self, request):
        from .live_notes import clear_live_note
        res = clear_live_note(request.user)
        return Response(res, status=status.HTTP_200_OK)


class LiveNotePresetsView(APIView):
    """
    GET /api/profile/note/presets/ - List all available status note presets
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .live_notes import LIVE_NOTE_PRESETS
        return Response({
            "count": len(LIVE_NOTE_PRESETS),
            "presets": LIVE_NOTE_PRESETS,
        })


class LiveNotesFeedView(APIView):
    """
    Feed of active live notes from user's contacts & chat partners:
    - GET /api/users/notes/ (or /api/contacts/notes/)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .live_notes import get_live_note, get_contacts_live_notes_feed
        my_note = get_live_note(request.user.id)
        feed = get_contacts_live_notes_feed(request.user)
        return Response({
            "my_note": my_note,
            "count": len(feed),
            "feed": feed,
        })


# ============================================================
# STATUS (STORIES) WORKFLOW SECTION
# ============================================================

class StatusCreateView(APIView):
    """
    Status workflow:
    - User clicks Add Status
    - Selects photo, video or text
    - Adds optional caption
    - Selects visibility
    - Uploads media to storage
    - Backend creates status (expires automatically after 24 hours)
    - Followers/contacts can view it

    POST /api/status/ or /api/status/create/ — Create new status
    GET  /api/status/ or /api/status/feed/   — Get status feed
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import create_status, find_status_by_client_id, validate_status_media
        data = request.data

        # Idempotency: the same post sent again (its answer was lost) gets the
        # first one back, with 200 rather than 201, instead of a duplicate.
        client_id = str(data.get("client_id") or request.headers.get("Idempotency-Key") or "").strip()[:64]
        if client_id:
            existing = find_status_by_client_id(request.user.id, client_id)
            if existing is not None:
                return Response(existing, status=status.HTTP_200_OK)

        status_type = data.get("status_type") or data.get("type") or "photo"
        caption = data.get("caption", "")
        text_content = data.get("text_content") or data.get("text", "")
        background_color = data.get("background_color", "#1E293B")
        font_style = data.get("font_style", "default")
        visibility = data.get("visibility") or data.get("audience")
        if visibility:
            from .user_preferences import normalize_status_visibility
            visibility = normalize_status_visibility(visibility, default=None)
            if visibility is None:
                return Response({"detail": "Unknown status audience."}, status=status.HTTP_400_BAD_REQUEST)

        selected_contacts = data.get("selected_contacts")
        if isinstance(selected_contacts, str):
            try:
                selected_contacts = json.loads(selected_contacts)
            except Exception:
                selected_contacts = [int(x.strip()) for x in selected_contacts.split(",") if x.strip().isdigit()]

        excluded_contacts = data.get("excluded_contacts")
        if isinstance(excluded_contacts, str):
            try:
                excluded_contacts = json.loads(excluded_contacts)
            except Exception:
                excluded_contacts = [int(x.strip()) for x in excluded_contacts.split(",") if x.strip().isdigit()]

        media_file = request.FILES.get("file") or request.FILES.get("media") or request.FILES.get("image") or request.FILES.get("video")
        media_url = data.get("media_url", "")
        media_type = data.get("media_type", "")

        media_error = validate_status_media(media_file, status_type)
        if media_error:
            too_big = "too large" in media_error
            return Response(
                {"detail": media_error},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE if too_big else status.HTTP_400_BAD_REQUEST,
            )

        status_type_lower = str(status_type).lower().strip()
        if status_type_lower in ("photo", "video", "image") and not media_file and not media_url:
            if text_content or caption:
                status_type = "text"
                text_content = text_content or caption
            else:
                return Response(
                    {"detail": f"Media file or media_url is required for {status_type} status."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        if str(status_type).lower().strip() in ("text", "caption") and not str(text_content or caption or "").strip():
            return Response({"detail": "Write something to post a text status."}, status=status.HTTP_400_BAD_REQUEST)

        new_status = create_status(
            user=request.user,
            status_type=status_type,
            caption=caption,
            text_content=text_content,
            background_color=background_color,
            font_style=font_style,
            media_file=media_file,
            media_url=media_url,
            media_type=media_type,
            visibility=visibility,
            selected_contacts=selected_contacts,
            excluded_contacts=excluded_contacts,
            request=request,
            client_id=client_id,
        )

        return Response(new_status, status=status.HTTP_201_CREATED)

    def get(self, request):
        from .user_preferences import get_status_feed
        feed = get_status_feed(request.user, request=request)
        return Response(feed, status=status.HTTP_200_OK)


class StatusDetailView(APIView):
    """
    GET    /api/status/<status_id>/ - View single status (records view automatically)
    DELETE /api/status/<status_id>/ - Delete status (owner only)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, status_id):
        from .user_preferences import get_status_by_id, can_view_status, record_status_view
        status_data, owner_uid = get_status_by_id(status_id)
        if not status_data:
            return Response({"detail": "Status not found or expired."}, status=status.HTTP_404_NOT_FOUND)

        try:
            from django.contrib.auth import get_user_model
            User = get_user_model()
            creator = User.objects.get(id=int(owner_uid), is_active=True)
        except Exception:
            return Response({"detail": "Creator user not found."}, status=status.HTTP_404_NOT_FOUND)

        if not can_view_status(creator, request.user, status_data):
            return Response({"detail": "You do not have permission to view this status."}, status=status.HTTP_403_FORBIDDEN)

        record_status_view(status_id, request.user, request=request)

        if request.user.id == creator.id:
            return Response(status_data, status=status.HTTP_200_OK)
        else:
            from .user_preferences import public_status_copy
            safe_copy = public_status_copy(status_data)
            safe_copy["is_viewed"] = True
            return Response(safe_copy, status=status.HTTP_200_OK)

    def delete(self, request, status_id):
        from .user_preferences import delete_status
        success, detail = delete_status(status_id, request.user)
        if not success:
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST if "creator" not in detail else status.HTTP_403_FORBIDDEN)
        return Response({"detail": detail}, status=status.HTTP_200_OK)


class StatusViewRecordView(APIView):
    """
    POST /api/status/<status_id>/view/
    Explicitly record that user viewed the status.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, status_id):
        from .user_preferences import record_status_view
        success, is_new, status_data, err = record_status_view(status_id, request.user, request=request)
        if not success:
            status_code = status.HTTP_403_FORBIDDEN if "permission" in (err or "") else status.HTTP_404_NOT_FOUND
            return Response({"detail": err}, status=status_code)

        return Response({
            "status_id": str(status_id),
            "viewed": True,
            "is_new_view": is_new,
            "view_count": status_data.get("view_count", 0),
            "viewed_at": timezone.now().isoformat(),
        }, status=status.HTTP_200_OK)


class StatusViewersListView(APIView):
    """
    GET /api/status/<status_id>/viewers/
    Backend records viewers and allows the creator to view who viewed it.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, status_id):
        from .user_preferences import get_status_viewers
        success, err, data = get_status_viewers(status_id, request.user)
        if not success:
            status_code = status.HTTP_403_FORBIDDEN if "creator" in (err or "") else status.HTTP_404_NOT_FOUND
            return Response({"detail": err}, status=status_code)

        return Response(data, status=status.HTTP_200_OK)


class UserStatusListView(APIView):
    """
    GET /api/status/user/<user_id>/
    View all active statuses posted by a specific user.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, user_id):
        from django.contrib.auth import get_user_model
        from .user_preferences import get_user_statuses, StatusAccess, public_status_copy
        User = get_user_model()
        try:
            target_user = User.objects.get(id=user_id, is_active=True)
        except User.DoesNotExist:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        active = get_user_statuses(user_id, active_only=True)
        visible = []
        is_owner = request.user.id == target_user.id
        access = StatusAccess(request.user)

        for s in active:
            if access.can_view(target_user, s):
                if is_owner:
                    visible.append(s)
                else:
                    s_copy = public_status_copy(s)
                    s_copy["is_viewed"] = any(v.get("user_id") == request.user.id for v in s.get("viewers", []))
                    visible.append(s_copy)

        return Response({
            "user_id": target_user.id,
            "username": target_user.username,
            "display_name": getattr(target_user, "display_name", None) or getattr(target_user, "full_name", None) or target_user.username,
            "status_count": len(visible),
            "statuses": visible,
        }, status=status.HTTP_200_OK)


class StatusMuteView(APIView):
    """
    POST /api/status/mute/<user_id>/
    POST /api/status/unmute/<user_id>/
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id, action="mute"):
        from .user_preferences import mute_status_user, unmute_status_user
        if action == "unmute":
            success, detail = unmute_status_user(request.user, user_id)
        else:
            success, detail = mute_status_user(request.user, user_id)
        return Response({"detail": detail, "muted": (action == "mute")}, status=status.HTTP_200_OK)


STATUS_AUDIENCE_LABELS = {
    "contacts": "My Contacts",
    "favorites": "Favourites",
    "everyone": "Everyone",
    "contacts_except": "My Contacts Except…",
    "selected": "Only Share With…",
    "nobody": "Only Me",
}


class StatusPrivacySettingsView(APIView):
    """
    GET   /api/status/settings/ - Get default status visibility preference
    PATCH /api/status/settings/ - Update default status visibility preference
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_section_preferences
        prefs = get_section_preferences(request.user.id, "privacy") or {}
        val = prefs.get("status", "contacts")
        selected = prefs.get("status_selected_contacts", [])
        excluded = prefs.get("status_excluded_contacts", [])
        return Response({
            "value": val,
            "recommended_default": "contacts",
            "options": ["contacts", "favorites", "everyone", "contacts_except", "selected"],
            "labels": STATUS_AUDIENCE_LABELS,
            "selected_contacts": selected,
            "excluded_contacts": excluded,
        })

    def patch(self, request):
        from .user_preferences import get_section_preferences, update_section_preferences
        prefs = get_section_preferences(request.user.id, "privacy") or {}
        from .user_preferences import normalize_status_visibility
        val = request.data.get("value") or request.data.get("status")
        if val is not None:
            val = normalize_status_visibility(val, default=None)
            if val is None:
                return Response({"detail": "Unknown status audience."}, status=status.HTTP_400_BAD_REQUEST)
            prefs["status"] = val
        if "selected_contacts" in request.data:
            sel = request.data["selected_contacts"]
            if isinstance(sel, list):
                prefs["status_selected_contacts"] = [int(x) for x in sel if str(x).isdigit()]
        excluded_raw = request.data.get("excluded_contacts") if "excluded_contacts" in request.data else request.data.get("except_contacts")
        if excluded_raw is not None and isinstance(excluded_raw, list):
            prefs["status_excluded_contacts"] = [int(x) for x in excluded_raw if str(x).isdigit()]

        update_section_preferences(request.user.id, "privacy", prefs)
        return Response({
            "detail": "Status privacy updated successfully.",
            "value": prefs.get("status", "contacts"),
            "selected_contacts": prefs.get("status_selected_contacts", []),
            "excluded_contacts": prefs.get("status_excluded_contacts", []),
        })

    put = patch


# ============================================================
# PROFILE & EXI CARD SECTION
# ============================================================

class EXICardView(APIView):
    """
    Digital EXI Card:
    - GET   /api/profile/card/ or /api/profile/exi-card/ — Get my Digital EXI Card
    - PATCH /api/profile/card/ — Update card theme and styling
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_user_exi_card
        card = get_user_exi_card(request.user, request=request, viewer=request.user)
        return Response(card, status=status.HTTP_200_OK)

    def patch(self, request):
        from .user_preferences import update_user_exi_card
        card = update_user_exi_card(request.user, request.data)
        return Response({
            "detail": "Digital EXI Card updated.",
            **card,
        }, status=status.HTTP_200_OK)

    put = patch


class PublicEXICardView(APIView):
    """
    GET /api/profile/card/<exi_id>/
    Public digital card resolution by EXI ID.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, exi_id):
        from .user_preferences import get_user_exi_card
        try:
            target_user = User.objects.get(exi_id=exi_id, is_active=True)
        except User.DoesNotExist:
            return Response({"detail": "User with this EXI ID not found."}, status=status.HTTP_404_NOT_FOUND)

        card = get_user_exi_card(target_user, request=request, viewer=request.user)
        return Response(card, status=status.HTTP_200_OK)


class EditProfileView(APIView):
    """
    PATCH /api/profile/edit/
    Edit profile photo, name, username, bio, and status message.
    """
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request):
        user = request.user
        data = request.data

        if "display_name" in data:
            user.display_name = str(data["display_name"]).strip()[:50]
        if "full_name" in data:
            user.full_name = str(data["full_name"]).strip()[:100]
        if "bio" in data or "about" in data:
            about_val = data.get("about") if "about" in data else data.get("bio")
            user.bio = str(about_val or "").strip()[:160]
        if "status_message" in data:
            user.status_message = str(data["status_message"]).strip()[:100]

        if "username" in data:
            new_u = str(data["username"]).strip().lower()
            if new_u and new_u != user.username:
                if User.objects.filter(username=new_u).exclude(id=user.id).exists():
                    return Response({"detail": "This username is already taken."}, status=status.HTTP_400_BAD_REQUEST)
                user.username = new_u

        photo_file = request.FILES.get("profile_photo") or request.FILES.get("photo") or request.FILES.get("avatar")
        if photo_file:
            ok, err = _save_validated_profile_photo(user, photo_file)
            if not ok:
                return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        user.save()

        # Handle occupation / headline / profession / designation and location / city dynamically in user profile preferences
        profile_updates = {}
        if "profession" in data or "designation" in data:
            prof = str(data.get("designation") if "designation" in data else data.get("profession") or "").strip()[:100]
            profile_updates["profession"] = prof
            profile_updates["designation"] = prof
        if "occupation" in data or "headline" in data or "job_title" in data:
            occ = str(data.get("occupation") or data.get("headline") or data.get("job_title", "")).strip()[:100]
            profile_updates["occupation"] = occ
            profile_updates["headline"] = occ
        if "location" in data or "city" in data:
            loc = str(data.get("location") or data.get("city", "")).strip()[:100]
            profile_updates["location"] = loc
            profile_updates["city"] = loc

        if profile_updates:
            p_prefs = get_section_preferences(user.id, "profile") or {}
            p_prefs.update(profile_updates)
            update_section_preferences(user.id, "profile", p_prefs)
            c_prefs = get_section_preferences(user.id, "exi_card") or {}
            c_prefs.update(profile_updates)
            update_section_preferences(user.id, "exi_card", c_prefs)

        from .serializers import ProfileSerializer
        prof_data = dict(ProfileSerializer(user, context={"request": request}).data)
        prof_data.update(get_section_preferences(user.id, "profile") or {})
        return Response({
            "detail": "Profile updated successfully.",
            "profile": prof_data,
        }, status=status.HTTP_200_OK)

    put = patch


def _save_validated_profile_photo(user, photo_file):
    """
    Validate an uploaded image with Pillow before touching `user.profile_photo`.
    Retains the previous image if validation or storage fails.
    Returns (ok: bool, error_detail: str | None).
    """
    from PIL import Image, UnidentifiedImageError

    max_bytes = 5 * 1024 * 1024
    if getattr(photo_file, "size", 0) > max_bytes:
        return False, "Profile photo must be 5 MB or smaller."

    try:
        pos = photo_file.tell()
    except Exception:
        pos = 0

    try:
        img = Image.open(photo_file)
        img.verify()
    except (UnidentifiedImageError, Exception):
        return False, "Invalid image file."
    finally:
        try:
            photo_file.seek(pos)
        except Exception:
            pass

    previous_photo_name = user.profile_photo.name if user.profile_photo else None
    try:
        user.profile_photo = photo_file
        user.save(update_fields=["profile_photo"])
        from .utils import bump_profile_photo_version
        bump_profile_photo_version(user.id)
    except Exception as exc:
        if previous_photo_name:
            user.profile_photo.name = previous_photo_name
        return False, f"Failed to store profile photo: {exc}"

    return True, None


class ProfilePhotoUploadView(APIView):
    """
    POST / PUT / PATCH /api/profile/photo/ - Upload & validate profile photo
    DELETE /api/profile/photo/               - Remove profile photo
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        photo_file = (
            request.FILES.get("profile_photo")
            or request.FILES.get("photo")
            or request.FILES.get("avatar")
            or request.FILES.get("file")
        )
        if not photo_file:
            return Response(
                {"detail": "An image file (profile_photo, photo, avatar, or file) is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ok, err = _save_validated_profile_photo(request.user, photo_file)
        if not ok:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        profile_data = ProfileSerializer(request.user, context={"request": request}).data
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer

            channel_layer = get_channel_layer()
            if channel_layer is not None:
                async_to_sync(channel_layer.group_send)(
                    f"user_calls_{request.user.id}",
                    {
                        "type": "notification_event",
                        "event_type": "profile_photo_updated",
                        "payload": {
                            "user_id": request.user.id,
                            "profile_photo": profile_data.get("profile_photo"),
                            "profile_photo_thumb": profile_data.get("profile_photo_thumb"),
                        },
                        "badge_count": 0,
                    },
                )
        except Exception:
            pass

        return Response(
            {
                "detail": "Profile photo uploaded successfully.",
                "profile_photo": profile_data.get("profile_photo"),
                "profile_photo_thumb": profile_data.get("profile_photo_thumb"),
                "user": profile_data,
            },
            status=status.HTTP_200_OK,
        )

    put = post
    patch = post

    def delete(self, request):
        if request.user.profile_photo:
            request.user.profile_photo.delete(save=False)
            request.user.profile_photo = None
            request.user.save(update_fields=["profile_photo"])
        from .utils import bump_profile_photo_version
        bump_profile_photo_version(request.user.id)
        return Response(
            {
                "detail": "Profile photo removed.",
                "user": ProfileSerializer(request.user, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# ============================================================
# SHARE PROFILE HEALTH CARD SECTION
# ============================================================

class HealthCardView(APIView):
    """
    Personal Health Identity Card & Emergency information:
    - GET   /api/health/card/ — Get Health Card
    - PATCH /api/health/card/ — Update Health Card details
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_user_health_card
        card = get_user_health_card(request.user, request=request)
        return Response(card, status=status.HTTP_200_OK)

    def patch(self, request):
        from .user_preferences import update_user_health_card
        card = update_user_health_card(request.user, request.data, request=request)
        return Response({
            "detail": "Health Card updated successfully.",
            **card,
        }, status=status.HTTP_200_OK)

    put = patch


class HealthEmergencyContactView(APIView):
    """
    POST   /api/health/card/emergency-contacts/ — Add emergency contact
    DELETE /api/health/card/emergency-contacts/<contact_id>/ — Delete emergency contact
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import add_emergency_contact
        name = request.data.get("name")
        phone = request.data.get("phone_number") or request.data.get("phone")
        if not name or not phone:
            return Response({"detail": "name and phone_number are required."}, status=status.HTTP_400_BAD_REQUEST)

        contact = add_emergency_contact(request.user, request.data)
        return Response({
            "detail": "Emergency contact added.",
            "contact": contact,
        }, status=status.HTTP_201_CREATED)

    def delete(self, request, contact_id):
        from .user_preferences import delete_emergency_contact
        delete_emergency_contact(request.user, contact_id)
        return Response({"detail": "Emergency contact removed."}, status=status.HTTP_200_OK)


class HealthFamilyProfilesView(APIView):
    """
    GET  /api/health/family/ — List family health profiles
    POST /api/health/family/ — Add a family health profile
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_family_profiles
        profiles = get_family_profiles(request.user)
        return Response({"count": len(profiles), "family_profiles": profiles}, status=status.HTTP_200_OK)

    def post(self, request):
        from .user_preferences import add_family_profile
        name = request.data.get("full_name") or request.data.get("name")
        if not name:
            return Response({"detail": "full_name is required."}, status=status.HTTP_400_BAD_REQUEST)

        profile = add_family_profile(request.user, request.data)
        return Response({
            "detail": "Family profile added successfully.",
            "family_profile": profile,
        }, status=status.HTTP_201_CREATED)


class HealthFamilyProfileDetailView(APIView):
    """
    PATCH  /api/health/family/<family_id>/ — Edit family profile
    DELETE /api/health/family/<family_id>/ — Delete family profile
    """
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, family_id):
        from .user_preferences import update_family_profile
        updated = update_family_profile(request.user, family_id, request.data)
        if not updated:
            return Response({"detail": "Family profile not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            "detail": "Family profile updated.",
            "family_profile": updated,
        }, status=status.HTTP_200_OK)

    put = patch

    def delete(self, request, family_id):
        from .user_preferences import delete_family_profile
        delete_family_profile(request.user, family_id)
        return Response({"detail": "Family profile deleted."}, status=status.HTTP_200_OK)


class PublicHealthCardShareView(APIView):
    """
    GET /api/health/card/share/<token>/
    Public emergency health card view for first responders and emergency contacts.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, token):
        from .user_preferences import get_health_card_by_share_token
        card = get_health_card_by_share_token(token, request=request)
        if not card:
            return Response({"detail": "Emergency health card not found or invalid token."}, status=status.HTTP_404_NOT_FOUND)
        return Response(card, status=status.HTTP_200_OK)


# ============================================================
# MY VAULT - SECURE PERSONAL DOCUMENT STORAGE SECTION
# ============================================================

class VaultOverviewView(APIView):
    """
    GET /api/vault/ or /api/vault/overview/
    Vault summary, categories, stats, storage usage, and recent history.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_user_vault_overview
        category = request.query_params.get("category")
        search = request.query_params.get("search")
        file_type = request.query_params.get("file_type")
        overview = get_user_vault_overview(request.user, request=request, category=category, search=search, file_type=file_type)
        return Response(overview, status=status.HTTP_200_OK)


class VaultPinSetView(APIView):
    """
    POST /api/vault/pin/set/
    Set or change PIN for My Vault.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import set_vault_pin
        pin = request.data.get("pin")
        if not pin:
            return Response({"detail": "pin is required (4-8 digits)."}, status=status.HTTP_400_BAD_REQUEST)

        success, detail = set_vault_pin(request.user, pin)
        if not success:
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": detail, "vault_lock_enabled": True}, status=status.HTTP_200_OK)


class VaultUnlockView(APIView):
    """
    POST /api/vault/unlock/ — Unlock vault with PIN or biometrics
    POST /api/vault/lock/   — Lock vault session
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, action="unlock"):
        from .user_preferences import verify_vault_unlock
        if action == "lock":
            return Response({"detail": "Vault locked.", "is_locked": True}, status=status.HTTP_200_OK)

        pin = request.data.get("pin")
        biometric_token = request.data.get("biometric_token")
        success, detail, session_token = verify_vault_unlock(request.user, pin=pin, biometric_token=biometric_token, request=request)
        if not success:
            return Response({"detail": detail}, status=status.HTTP_403_FORBIDDEN)

        return Response({
            "detail": detail,
            "vault_token": session_token,
            "is_unlocked": True,
            "expires_in_seconds": 900,
        }, status=status.HTTP_200_OK)


class VaultDocumentsView(APIView):
    """
    GET  /api/vault/documents/ — List documents (filter by category, file_type, search)
    POST /api/vault/documents/ — Upload document (PDFs, Images, Docs)
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_user_vault_overview
        category = request.query_params.get("category")
        search = request.query_params.get("search")
        file_type = request.query_params.get("file_type")
        overview = get_user_vault_overview(request.user, request=request, category=category, search=search, file_type=file_type)
        return Response({
            "count": len(overview["documents"]),
            "documents": overview["documents"],
            "stats": overview["stats"],
        }, status=status.HTTP_200_OK)

    def post(self, request):
        from .user_preferences import add_vault_document
        title = request.data.get("title")
        category = request.data.get("category", "personal")
        description = request.data.get("description", "")
        tags = request.data.get("tags")
        file_obj = request.FILES.get("file") or request.FILES.get("document")
        file_url = request.data.get("file_url", "")

        if not file_obj and not file_url:
            return Response({"detail": "File or file_url is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not title and file_obj:
            title = file_obj.name

        doc = add_vault_document(
            user=request.user,
            title=title,
            category=category,
            file=file_obj,
            file_url=file_url,
            description=description,
            tags=tags,
            request=request,
        )
        return Response(doc, status=status.HTTP_201_CREATED)


class VaultDocumentDetailView(APIView):
    """
    GET    /api/vault/documents/<doc_id>/ — View document details
    PATCH  /api/vault/documents/<doc_id>/ — Update document metadata
    DELETE /api/vault/documents/<doc_id>/ — Delete document
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, doc_id):
        from .user_preferences import get_vault_document
        doc = get_vault_document(request.user, doc_id, request=request)
        if not doc:
            return Response({"detail": "Document not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(doc, status=status.HTTP_200_OK)

    def patch(self, request, doc_id):
        from .user_preferences import update_vault_document
        updated = update_vault_document(request.user, doc_id, request.data, request=request)
        if not updated:
            return Response({"detail": "Document not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            "detail": "Document updated.",
            "document": updated,
        }, status=status.HTTP_200_OK)

    put = patch

    def delete(self, request, doc_id):
        from .user_preferences import delete_vault_document
        success, detail = delete_vault_document(request.user, doc_id, request=request)
        if not success:
            return Response({"detail": detail}, status=status.HTTP_404_NOT_FOUND)
        return Response({"detail": detail}, status=status.HTTP_200_OK)


class VaultDocumentShareView(APIView):
    """
    POST /api/vault/documents/<doc_id>/share/ — Share document with another user
    GET  /api/vault/shared-with-me/           — Documents shared with current user
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, doc_id):
        from .user_preferences import share_vault_document
        recipient_id = request.data.get("recipient_id") or request.data.get("user_id")
        recipient_exi = request.data.get("recipient_exi_id") or request.data.get("exi_id")
        permissions_level = request.data.get("permissions", "view")
        expires_hours = request.data.get("expires_in_hours", 24)
        try:
            expires_hours = int(expires_hours)
        except (ValueError, TypeError):
            expires_hours = 24

        try:
            if recipient_id:
                rec_user = User.objects.get(id=int(recipient_id), is_active=True)
            elif recipient_exi:
                rec_user = User.objects.get(exi_id=str(recipient_exi).strip(), is_active=True)
            else:
                return Response({"detail": "recipient_id or recipient_exi_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        except (User.DoesNotExist, ValueError):
            return Response({"detail": "Recipient user not found."}, status=status.HTTP_404_NOT_FOUND)

        success, detail, record = share_vault_document(
            user=request.user,
            doc_id=doc_id,
            recipient_user=rec_user,
            permissions=permissions_level,
            expires_in_hours=expires_hours,
            request=request,
        )
        if not success:
            return Response({"detail": detail}, status=status.HTTP_404_NOT_FOUND)
        return Response({"detail": detail, "share": record}, status=status.HTTP_200_OK)

    def get(self, request):
        from .user_preferences import get_shared_with_me_documents
        docs = get_shared_with_me_documents(request.user)
        return Response({
            "count": len(docs),
            "shared_documents": docs,
        }, status=status.HTTP_200_OK)


class VaultHistoryView(APIView):
    """
    GET /api/vault/history/
    Audit log / access history of vault activities.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_vault_history
        limit = request.query_params.get("limit", 50)
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            limit = 50

        history = get_vault_history(request.user, limit=limit)
        return Response({
            "count": len(history),
            "history": history,
        }, status=status.HTTP_200_OK)


# ============================================================
# BUSINESS ONBOARDING (5-STEP FLOW)
# ============================================================

DAYS_OF_WEEK = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

BUSINESS_TYPES = (
    ("sole_proprietorship", "Sole Proprietorship"),
    ("partnership", "Partnership"),
    ("llp", "Limited Liability Partnership (LLP)"),
    ("private_limited", "Private Limited Company"),
    ("public_limited", "Public Limited Company"),
    ("opc", "One Person Company (OPC)"),
    ("freelancer", "Freelancer / Individual Professional"),
    ("other", "Other"),
)

PROOF_TYPES = (
    ("gst_certificate", "GST Registration Certificate"),
    ("shop_establishment_license", "Shop & Establishment License"),
    ("udyam_msme", "Udyam (MSME Registration)"),
    ("incorporation_or_partnership_deed", "Certificate of Incorporation / Partnership Deed"),
    ("fssai_license", "FSSAI Licence (Food Business)"),
)

_BUSINESS_TYPE_KEYS = {k for k, _ in BUSINESS_TYPES}
# Registered firms and companies trade under a GSTIN; a sole proprietor,
# freelancer or unregistered seller may not have one yet.
GSTIN_REQUIRED_TYPES = {"partnership", "llp", "private_limited", "public_limited", "opc"}
_PROOF_TYPE_KEYS = {k for k, _ in PROOF_TYPES}
_PROOF_TYPE_LABELS = dict(PROOF_TYPES)
_BUSINESS_TYPE_LABELS = dict(BUSINESS_TYPES)

PAN_REGEX = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
PIN_CODE_REGEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-\s]{2,9}$")
TIME_24H_REGEX = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
TIME_12H_REGEX = re.compile(r"^(0?[1-9]|1[0-2]):([0-5]\d)\s*(AM|PM)$", re.IGNORECASE)

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_PROOF_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB


def _parse_bool(val, default=False):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on", "t"):
        return True
    if s in ("false", "0", "no", "off", "f"):
        return False
    return default


def _normalize_time_str(val):
    """Parse '09:00', '9:00 AM', '21:30', etc. into 'HH:MM' 24-hour string."""
    s = str(val or "").strip()
    m24 = TIME_24H_REGEX.match(s)
    if m24:
        return f"{m24.group(1)}:{m24.group(2)}"
    m12 = TIME_12H_REGEX.match(s)
    if m12:
        hour = int(m12.group(1))
        minute = m12.group(2)
        ampm = m12.group(3).upper()
        if ampm == "AM":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return f"{hour:02d}:{minute}"
    short_m = re.match(r"^(\d):([0-5]\d)$", s)
    if short_m:
        return f"0{short_m.group(1)}:{short_m.group(2)}"
    return None


def _normalize_choice(value, valid_keys, alias_map=None):
    raw = str(value or "").strip().lower().replace(" ", "_").replace("-", "_").replace("&", "and")
    if raw in valid_keys:
        return raw
    if alias_map and raw in alias_map:
        return alias_map[raw]
    return None


def _build_media_url(request, storage_path):
    if not storage_path:
        return None
    try:
        rel_url = default_storage.url(storage_path)
        return request.build_absolute_uri(rel_url) if request else rel_url
    except Exception:
        return storage_path


def _save_uploaded_file(uploaded_file, subdir, allowed_exts):
    ext = os.path.splitext(uploaded_file.name or "")[1].lower()
    if ext not in allowed_exts:
        allowed_list = ", ".join(sorted(allowed_exts))
        return None, f"Unsupported file format '{ext or 'unknown'}'. Allowed: {allowed_list}."
    if uploaded_file.size and uploaded_file.size > MAX_UPLOAD_BYTES:
        return None, "File size exceeds 10 MB limit."
    filename = f"{uuid.uuid4().hex}{ext}"
    rel_path = os.path.join(subdir, filename).replace("\\", "/")
    saved_path = default_storage.save(rel_path, uploaded_file)
    return saved_path, None


def _get_onboarding_state(user):
    prefs = get_section_preferences(user.id, "business") or {}
    onboarding = dict(prefs.get("onboarding") or {})

    details = dict(onboarding.get("details") or {})
    if not details.get("business_name") and user.business_name:
        details["business_name"] = user.business_name
    if not details.get("categories") and prefs.get("categories"):
        details["categories"] = prefs["categories"]
        details.setdefault("category", prefs["categories"][0])
    if not details.get("short_description") and user.bio:
        details["short_description"] = user.bio

    contact_location = dict(onboarding.get("contact_location") or {})
    if not contact_location.get("shop_address") and user.business_address:
        contact_location["shop_address"] = user.business_address

    business_hours = dict(onboarding.get("business_hours") or {})
    if not business_hours and prefs.get("working_hours"):
        wh = prefs["working_hours"]
        is_24_7 = all(
            isinstance(wh.get(d), dict) and wh[d].get("open_24_7") for d in DAYS_OF_WEEK
        )
        open_days = [
            d for d in DAYS_OF_WEEK
            if isinstance(wh.get(d), dict) and not wh[d].get("is_closed", False)
        ]
        sample_day = next((wh[d] for d in open_days if isinstance(wh.get(d), dict)), {})
        business_hours = {
            "open_24_7": is_24_7,
            "open_days": open_days,
            "open_at": sample_day.get("open", ""),
            "closes_at": sample_day.get("close", ""),
            "working_hours": wh,
        }

    verification = dict(onboarding.get("verification") or {})

    completed_steps = dict(onboarding.get("completed_steps") or {})
    completed_steps.setdefault("details", False)
    completed_steps.setdefault("contact_location", False)
    completed_steps.setdefault("business_hours", False)
    completed_steps.setdefault("verification", False)
    completed_steps.setdefault("submitted", False)

    status_val = onboarding.get("status", "not_started")
    if status_val == "not_started" and any(completed_steps.values()):
        status_val = "draft"

    return {
        "status": status_val,
        "verification_status": onboarding.get("verification_status", "not_submitted"),
        "submitted_at": onboarding.get("submitted_at"),
        "completed_steps": completed_steps,
        "details": details,
        "contact_location": contact_location,
        "business_hours": business_hours,
        "verification": verification,
    }


def _save_onboarding_state(user, state, extra_business_prefs=None):
    prefs = get_section_preferences(user.id, "business") or {}
    prefs["onboarding"] = state
    if extra_business_prefs:
        prefs.update(extra_business_prefs)
    update_section_preferences(user.id, "business", prefs)


def _missing_requirements(state):
    missing = []
    steps = state["completed_steps"]
    if not steps.get("details"):
        missing.append("Step 1 (Business Details): business_name and category are required.")
    if not steps.get("contact_location"):
        missing.append(
            "Step 2 (Contact & Location): business_phone, business_email, shop_address, and pin_code are required."
        )
    if not steps.get("business_hours"):
        missing.append(
            "Step 3 (Business Hours): configure open_24_7 or open_days with open_at and closes_at."
        )
    if not steps.get("verification"):
        missing.append(
            "Step 4 (Verification): business_type, owner_name, pan, proof_type, and proof_document are required."
        )
    return missing


def _mask_pan(pan):
    if not pan or len(pan) != 10:
        return pan or ""
    return f"{pan[:2]}****{pan[6:]}"


def _format_onboarding_response(user, state, request=None):
    details = dict(state["details"])
    if details.get("logo_path"):
        details["logo_url"] = _build_media_url(request, details["logo_path"])
    elif user.profile_photo:
        try:
            details["logo_url"] = (
                request.build_absolute_uri(user.profile_photo.url)
                if request
                else user.profile_photo.url
            )
        except Exception:
            details["logo_url"] = details.get("logo_url")

    verification = dict(state["verification"])
    if verification.get("proof_document_path"):
        verification["proof_document_url"] = _build_media_url(
            request, verification["proof_document_path"]
        )
    if verification.get("pan"):
        verification["pan_masked"] = _mask_pan(verification["pan"])

    missing = _missing_requirements(state)
    steps = state["completed_steps"]
    next_step = 5
    for idx, key in enumerate(("details", "contact_location", "business_hours", "verification"), start=1):
        if not steps.get(key):
            next_step = idx
            break

    return {
        "onboarding_status": state["status"],
        "verification_status": state["verification_status"],
        "is_business": user.is_business,
        "current_step": next_step,
        "completed_steps": steps,
        "missing_requirements": missing,
        "ready_to_submit": len(missing) == 0,
        "submitted_at": state.get("submitted_at"),
        "business_details": details,
        "contact_location": state["contact_location"],
        "business_hours": state["business_hours"],
        "verification": verification,
        "choices": {
            "business_types": [{"value": k, "label": v} for k, v in BUSINESS_TYPES],
            "proof_types": [{"value": k, "label": v} for k, v in PROOF_TYPES],
            "days": list(DAYS_OF_WEEK),
        },
    }


class BusinessOnboardingOverviewView(APIView):
    """
    GET /api/business/onboarding/
    Returns current 5-step onboarding draft, completion status, and allowed choices.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        return Response(_format_onboarding_response(request.user, state, request=request))


class BusinessDetailsStepView(APIView):
    """
    Step 1: Business Details
    GET / POST / PATCH /api/business/onboarding/details/
    Fields: business_name, category (or categories), short_description, logo
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        formatted = _format_onboarding_response(request.user, state, request=request)
        return Response({
            "step": 1,
            "completed": state["completed_steps"]["details"],
            "business_details": formatted["business_details"],
        })

    def post(self, request):
        user = request.user
        data = request.data
        state = _get_onboarding_state(user)
        existing = state["details"]

        business_name = str(
            data.get("business_name") if "business_name" in data else existing.get("business_name", "")
        ).strip()
        if len(business_name) < 2:
            return Response(
                {"business_name": ["Business name must be at least 2 characters."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        business_name = business_name[:100]

        raw_categories = data.get("categories") if "categories" in data else None
        raw_category = data.get("category") if "category" in data else None
        categories = []
        if raw_categories is not None:
            if isinstance(raw_categories, str):
                categories = [c.strip()[:50] for c in raw_categories.split(",") if c.strip()]
            elif isinstance(raw_categories, (list, tuple)):
                categories = [str(c).strip()[:50] for c in raw_categories if str(c).strip()]
        if raw_category:
            cat_str = str(raw_category).strip()[:50]
            if cat_str and cat_str not in categories:
                categories.insert(0, cat_str)
        if not categories and "category" not in data and "categories" not in data:
            categories = list(existing.get("categories") or [])
        if not categories:
            return Response(
                {"category": ["At least one business category is required."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        categories = categories[:10]

        desc_key = next(
            (k for k in ("short_description", "description", "about", "bio") if k in data),
            None,
        )
        short_description = (
            str(data.get(desc_key) or "").strip()[:300]
            if desc_key
            else existing.get("short_description", "")
        )

        logo_file = (
            request.FILES.get("logo")
            or request.FILES.get("business_logo")
            or request.FILES.get("profile_photo")
        )
        logo_path = existing.get("logo_path", "")
        logo_url = existing.get("logo_url")
        if logo_file:
            saved_path, err = _save_uploaded_file(
                logo_file, f"business_logos/{user.id}", ALLOWED_IMAGE_EXTS
            )
            if err:
                return Response({"logo": [err]}, status=status.HTTP_400_BAD_REQUEST)
            old_logo = logo_path
            logo_path = saved_path
            logo_url = _build_media_url(request, saved_path)
            _image_thumbs.ensure_thumb(saved_path, source=logo_file)
            # The replaced logo is no longer referenced anywhere.
            if old_logo and old_logo != saved_path:
                _image_thumbs.delete_with_thumb(old_logo)
        elif _parse_bool(data.get("remove_logo"), default=False):
            if logo_path:
                _image_thumbs.delete_with_thumb(logo_path)
            logo_path = ""
            logo_url = None

        # The logo and description belong to the business. The owner's
        # personal photo and About stay theirs: they come back unchanged if
        # the business is ever closed, and the personal card never shows
        # business copy.
        user.business_name = business_name
        user.save(update_fields=["business_name"])

        state["details"] = {
            "business_name": business_name,
            "category": categories[0],
            "categories": categories,
            "short_description": short_description,
            "logo_path": logo_path,
            "logo_url": logo_url,
        }
        state["completed_steps"]["details"] = True
        if state["status"] == "not_started":
            state["status"] = "draft"

        _save_onboarding_state(
            user,
            state,
            extra_business_prefs={
                "categories": categories,
                "description": short_description,
                "logo_path": logo_path,
            },
        )
        formatted = _format_onboarding_response(user, state, request=request)
        return Response({
            "detail": "Business details saved successfully.",
            "step": 1,
            "completed_steps": state["completed_steps"],
            "business_details": formatted["business_details"],
        })

    patch = post
    put = post


class BusinessContactLocationStepView(APIView):
    """
    Step 2: Contact & Location
    GET / POST / PATCH /api/business/onboarding/contact-location/
    Fields: business_phone, email (or business_email), shop_address, pin_code
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        return Response({
            "step": 2,
            "completed": state["completed_steps"]["contact_location"],
            "contact_location": state["contact_location"],
        })

    def post(self, request):
        from .models import normalize_phone

        user = request.user
        data = request.data
        state = _get_onboarding_state(user)
        existing = state["contact_location"]

        raw_phone = (
            data.get("business_phone")
            if "business_phone" in data
            else data.get("phone")
            if "phone" in data
            else existing.get("business_phone", "")
        )
        phone = normalize_phone(str(raw_phone or ""))
        if len(phone) < 8 or len(phone) > 20:
            return Response(
                {"business_phone": ["Enter a valid business phone number."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_email = (
            data.get("business_email")
            if "business_email" in data
            else data.get("email")
            if "email" in data
            else existing.get("business_email", "")
        )
        email = str(raw_email or "").strip().lower()
        if not email:
            return Response(
                {"email": ["Business email is required."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            django_validate_email(email)
        except DjangoValidationError:
            return Response(
                {"email": ["Enter a valid email address."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        online_only = _parse_bool(
            data.get("online_only") if "online_only" in data else existing.get("online_only"),
            default=False,
        )
        city = str(data.get("city", existing.get("city", "")) or "").strip()[:80]
        state_name = str(data.get("state", existing.get("state", "")) or "").strip()[:80]

        if online_only:
            # Nowhere to visit: city and state say where the business is
            # based, and there is no street or PIN to check.
            if len(city) < 2 or len(state_name) < 2:
                return Response(
                    {"city": ["Enter the city and state your business is based in."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            shop_address = ""
            pin_code = ""
        else:
            raw_address = (
                data.get("shop_address")
                if "shop_address" in data
                else data.get("address")
                if "address" in data
                else data.get("business_address")
                if "business_address" in data
                else existing.get("shop_address", "")
            )
            shop_address = str(raw_address or "").strip()
            if len(shop_address) < 4:
                return Response(
                    {"shop_address": ["Enter a valid shop address."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            shop_address = shop_address[:255]

            raw_pin = next(
                (data.get(k) for k in ("pin_code", "pincode", "postal_code", "zip_code") if k in data),
                existing.get("pin_code", ""),
            )
            pin_code = str(raw_pin or "").strip()
            if not PIN_CODE_REGEX.match(pin_code):
                return Response(
                    {"pin_code": ["Enter a valid PIN / postal code (e.g. 411001)."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        website = str(
            data.get("business_website", data.get("website", existing.get("business_website", ""))) or ""
        ).strip()[:200]

        if online_only:
            full_address = ", ".join(p for p in (city, state_name) if p) + " · Online only"
        else:
            parts = [shop_address]
            for p in (city, state_name):
                if p and p.lower() not in shop_address.lower():
                    parts.append(p)
            if pin_code not in shop_address:
                parts.append(pin_code)
            full_address = ", ".join(parts)
        user.business_address = full_address[:255]
        # Sent empty on purpose to clear it.
        user.business_website = website
        user.save(update_fields=["business_address", "business_website"])

        state["contact_location"] = {
            "business_phone": phone,
            "business_email": email,
            "email": email,
            "shop_address": shop_address,
            "pin_code": pin_code,
            "formatted_address": user.business_address,
            "city": city,
            "state": state_name,
            "online_only": online_only,
            "business_website": website,
        }
        state["completed_steps"]["contact_location"] = True
        if state["status"] == "not_started":
            state["status"] = "draft"

        # Written to the public fields straight away, so an edit to a live
        # business shows on its card without another submission.
        _save_onboarding_state(
            user,
            state,
            extra_business_prefs={
                "business_phone": phone,
                "business_email": email,
                "pin_code": pin_code,
                "city": city,
                "state": state_name,
                "online_only": online_only,
            },
        )
        return Response({
            "detail": "Business contact and location saved successfully.",
            "step": 2,
            "completed_steps": state["completed_steps"],
            "contact_location": state["contact_location"],
        })

    patch = post
    put = post


class BusinessHoursStepView(APIView):
    """
    Step 3: Business Hours
    GET / POST / PATCH /api/business/onboarding/hours/
    Fields: open_24_7 (bool / 'on'|'off'), open_days (list of weekdays), open_at, closes_at
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        return Response({
            "step": 3,
            "completed": state["completed_steps"]["business_hours"],
            "business_hours": state["business_hours"],
        })

    def post(self, request):
        user = request.user
        data = request.data
        state = _get_onboarding_state(user)

        raw_24_7 = (
            data.get("open_24_7")
            if "open_24_7" in data
            else data.get("is_24_7")
            if "is_24_7" in data
            else False
        )
        open_24_7 = _parse_bool(raw_24_7, default=False)

        if open_24_7:
            working_hours = {
                day: {"open": "00:00", "close": "23:59", "is_closed": False, "open_24_7": True}
                for day in DAYS_OF_WEEK
            }
            hours_record = {
                "open_24_7": True,
                "open_days": list(DAYS_OF_WEEK),
                "open_at": "00:00",
                "closes_at": "23:59",
                "working_hours": working_hours,
            }
        else:
            raw_days = (
                data.get("open_days")
                if "open_days" in data
                else data.get("days")
                if "days" in data
                else data.get("working_days")
            )
            if isinstance(raw_days, str):
                raw_days = [d.strip() for d in raw_days.split(",") if d.strip()]
            elif not isinstance(raw_days, (list, tuple)):
                raw_days = []

            day_aliases = {
                "mon": "monday",
                "tue": "tuesday",
                "tues": "tuesday",
                "wed": "wednesday",
                "thu": "thursday",
                "thur": "thursday",
                "thurs": "thursday",
                "fri": "friday",
                "sat": "saturday",
                "sun": "sunday",
            }
            open_days = []
            for d in raw_days:
                key = str(d).strip().lower()
                key = day_aliases.get(key, key)
                if key not in DAYS_OF_WEEK:
                    return Response(
                        {"open_days": [f"Invalid day '{d}'. Valid days: {', '.join(DAYS_OF_WEEK)}."]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if key not in open_days:
                    open_days.append(key)

            if not open_days:
                return Response(
                    {"open_days": ["Select at least one open day or turn open_24_7 on."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            raw_open = data.get("open_at") if "open_at" in data else data.get("opens_at")
            raw_close = data.get("closes_at") if "closes_at" in data else data.get("close_at")
            open_at = _normalize_time_str(raw_open)
            closes_at = _normalize_time_str(raw_close)

            if not open_at:
                return Response(
                    {"open_at": ["Enter a valid opening time (e.g. '09:00' or '09:00 AM')."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not closes_at:
                return Response(
                    {"closes_at": ["Enter a valid closing time (e.g. '21:00' or '09:00 PM')."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if open_at == closes_at:
                return Response(
                    {"closes_at": ["Closing time must differ from opening time (or enable open_24_7)."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            working_hours = {}
            for day in DAYS_OF_WEEK:
                if day in open_days:
                    working_hours[day] = {
                        "open": open_at,
                        "close": closes_at,
                        "is_closed": False,
                    }
                else:
                    working_hours[day] = {"is_closed": True}

            hours_record = {
                "open_24_7": False,
                "open_days": open_days,
                "open_at": open_at,
                "closes_at": closes_at,
                "working_hours": working_hours,
            }

        state["business_hours"] = hours_record
        state["completed_steps"]["business_hours"] = True
        if state["status"] == "not_started":
            state["status"] = "draft"

        _save_onboarding_state(
            user,
            state,
            extra_business_prefs={"working_hours": working_hours, "open_24_7": open_24_7},
        )
        return Response({
            "detail": "Business hours saved successfully.",
            "step": 3,
            "completed_steps": state["completed_steps"],
            "business_hours": state["business_hours"],
        })

    patch = post
    put = post


class BusinessVerificationStepView(APIView):
    """
    Step 4: Verification (Business type, Tax & Identity, Proof of Business)
    GET / POST / PATCH /api/business/onboarding/verification/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        formatted = _format_onboarding_response(request.user, state, request=request)
        return Response({
            "step": 4,
            "completed": state["completed_steps"]["verification"],
            "verification_status": state["verification_status"],
            "verification": formatted["verification"],
            "choices": {
                "business_types": formatted["choices"]["business_types"],
                "proof_types": formatted["choices"]["proof_types"],
            },
        })

    def post(self, request):
        user = request.user
        data = request.data
        state = _get_onboarding_state(user)
        existing = state["verification"]

        btype_aliases = {
            "proprietorship": "sole_proprietorship",
            "sole_proprietor": "sole_proprietorship",
            "individual": "freelancer",
            "pvt_ltd": "private_limited",
            "private_ltd": "private_limited",
            "public_ltd": "public_limited",
            "one_person_company": "opc",
        }
        raw_btype = data.get("business_type") if "business_type" in data else existing.get("business_type")
        business_type = _normalize_choice(raw_btype, _BUSINESS_TYPE_KEYS, btype_aliases)
        if not business_type:
            return Response(
                {
                    "business_type": [
                        f"Select a valid business_type: {', '.join(k for k, _ in BUSINESS_TYPES)}."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        owner_name = str(
            next(
                (
                    data.get(k)
                    for k in (
                        "owner_name",
                        "owner_or_authorised_signatory",
                        "authorised_signatory",
                        "authorized_signatory",
                    )
                    if k in data
                ),
                existing.get("owner_name", ""),
            )
            or ""
        ).strip()
        if len(owner_name) < 2:
            return Response(
                {"owner_name": ["Owner / authorised signatory name is required."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pan = str(
            data.get("pan") if "pan" in data else data.get("pan_number", existing.get("pan", "")) or ""
        ).strip().upper()
        if not PAN_REGEX.match(pan):
            return Response(
                {"pan": ["Enter a valid 10-character PAN (e.g. ABCDE1234F)."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        gstin = str(
            data.get("gstin")
            if "gstin" in data
            else data.get("gst_number", existing.get("gstin", "")) or ""
        ).strip().upper()
        if gstin and not GSTIN_REGEX.match(gstin):
            return Response(
                {"gstin": ["Enter a valid 15-character GSTIN (e.g. 27ABCDE1234F1Z5)."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not gstin and business_type in GSTIN_REQUIRED_TYPES:
            return Response(
                {"gstin": [f"A GSTIN is required for a {_BUSINESS_TYPE_LABELS[business_type]}."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Characters 3-12 of a GSTIN are the holder's PAN.
        if gstin and gstin[2:12] != pan:
            return Response(
                {"gstin": ["This GSTIN doesn't belong to the PAN entered."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        proof_aliases = {
            "gst": "gst_certificate",
            "gst_registration_certificate": "gst_certificate",
            "shop_and_establishment_license": "shop_establishment_license",
            "shop_and_establishment": "shop_establishment_license",
            "shop_act": "shop_establishment_license",
            "udyam": "udyam_msme",
            "msme": "udyam_msme",
            "udyam_registration": "udyam_msme",
            "certificate_of_incorporation": "incorporation_or_partnership_deed",
            "partnership_deed": "incorporation_or_partnership_deed",
            "incorporation": "incorporation_or_partnership_deed",
            "fssai": "fssai_license",
            "fssai_licence": "fssai_license",
        }
        raw_proof = (
            data.get("proof_type")
            if "proof_type" in data
            else data.get("document_type", existing.get("proof_type"))
        )
        proof_type = _normalize_choice(raw_proof, _PROOF_TYPE_KEYS, proof_aliases)
        if not proof_type:
            return Response(
                {
                    "proof_type": [
                        f"Select a valid proof_type: {', '.join(k for k, _ in PROOF_TYPES)}."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        proof_file = (
            request.FILES.get("proof_document")
            or request.FILES.get("proof_file")
            or request.FILES.get("document_file")
            or request.FILES.get("photo")
        )
        proof_path = existing.get("proof_document_path", "")
        proof_url = existing.get("proof_document_url", "")
        if proof_file:
            saved_path, err = _save_uploaded_file(
                proof_file, f"business_verification/{user.id}", ALLOWED_PROOF_EXTS
            )
            if err:
                return Response({"proof_document": [err]}, status=status.HTTP_400_BAD_REQUEST)
            proof_path = saved_path
            proof_url = _build_media_url(request, saved_path)
        elif not proof_path:
            return Response(
                {"proof_document": ["Upload a clear photo/PDF of your proof of business."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A verified business that changes who it legally is goes back to
        # review: the seal vouched for the old details, not the new ones.
        identity_changed = any(
            existing.get(k) != v
            for k, v in (
                ("business_type", business_type),
                ("pan", pan),
                ("gstin", gstin),
                ("proof_type", proof_type),
                ("proof_document_path", proof_path),
            )
        )
        if (
            identity_changed
            and state["status"] == "submitted"
            and state["verification_status"] == business_card.VERIFICATION_VERIFIED
        ):
            if business_card.auto_verify_enabled():
                state["verification_status"] = business_card.VERIFICATION_VERIFIED
            else:
                state["verification_status"] = business_card.VERIFICATION_UNDER_REVIEW

        state["verification"] = {
            "business_type": business_type,
            "business_type_label": _BUSINESS_TYPE_LABELS[business_type],
            "owner_name": owner_name[:120],
            "pan": pan,
            "gstin": gstin,
            "proof_type": proof_type,
            "proof_type_label": _PROOF_TYPE_LABELS[proof_type],
            "proof_document_path": proof_path,
            "proof_document_url": proof_url,
        }
        state["completed_steps"]["verification"] = True
        if state["status"] == "not_started":
            state["status"] = "draft"

        _save_onboarding_state(
            user,
            state,
            extra_business_prefs={
                "business_type": business_type,
                "verified": state["verification_status"] == business_card.VERIFICATION_VERIFIED,
            },
        )
        formatted = _format_onboarding_response(user, state, request=request)
        return Response({
            "detail": "Verification details saved successfully.",
            "step": 4,
            "completed_steps": state["completed_steps"],
            "verification": formatted["verification"],
        })

    patch = post
    put = post


class BusinessReviewView(APIView):
    """
    Step 5 (Review): GET /api/business/onboarding/review/
    Returns complete summary of Steps 1-4 and readiness for final submission.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        state = _get_onboarding_state(request.user)
        return Response({
            "step": 5,
            **_format_onboarding_response(request.user, state, request=request),
        })


class BusinessSubmitView(APIView):
    """
    Step 5 (Submit): POST /api/business/onboarding/submit/
    Checks Steps 1-4 are complete and the declarations accepted, turns the
    account into a business, and starts verification. With
    ``BUSINESS_AUTO_VERIFY`` on, a submission that passed every format check
    is verified at once; otherwise it waits for staff review.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        data = request.data
        state = _get_onboarding_state(user)
        missing = _missing_requirements(state)
        if not _parse_bool(data.get("accepted_terms"), default=True):
            missing.append("Accept the exi Business terms.")
        if not _parse_bool(data.get("confirmed_accuracy"), default=True):
            missing.append("Confirm the details are accurate.")
        if missing:
            return Response(
                {
                    "detail": "Please complete all business onboarding steps before submitting.",
                    "missing_requirements": missing,
                    "completed_steps": state["completed_steps"],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        details = state["details"]
        contact = state["contact_location"]
        hours = state["business_hours"]
        verification = state["verification"]

        user.is_business = True
        user.business_name = details["business_name"][:100]
        user.business_address = contact.get("formatted_address", contact.get("shop_address", ""))[:255]
        user.business_website = (contact.get("business_website") or "")[:200]
        user.save(
            update_fields=[
                "is_business",
                "business_name",
                "business_address",
                "business_website",
            ]
        )

        now_iso = timezone.now().isoformat()
        already_live = state["status"] == "submitted"
        state["completed_steps"]["submitted"] = True
        state["status"] = "submitted"
        # Re-submitting a verified business (an edit) keeps the seal; the
        # verification step already reset it if the legal details changed.
        if not (already_live and state["verification_status"] == business_card.VERIFICATION_VERIFIED):
            state["verification_status"] = (
                business_card.VERIFICATION_VERIFIED
                if business_card.auto_verify_enabled()
                else business_card.VERIFICATION_UNDER_REVIEW
            )
        state["submitted_at"] = state.get("submitted_at") or now_iso

        prefs = get_section_preferences(user.id, "business") or {}
        _save_onboarding_state(
            user,
            state,
            extra_business_prefs={
                "categories": details.get("categories", []),
                "description": details.get("short_description", ""),
                "logo_path": details.get("logo_path", ""),
                "working_hours": hours.get("working_hours", {}),
                "open_24_7": hours.get("open_24_7", False),
                "business_type": verification.get("business_type", ""),
                "business_phone": contact.get("business_phone", ""),
                "business_email": contact.get("business_email", ""),
                "pin_code": contact.get("pin_code", ""),
                "city": contact.get("city", ""),
                "state": contact.get("state", ""),
                "online_only": bool(contact.get("online_only", False)),
                "verified": state["verification_status"] == business_card.VERIFICATION_VERIFIED,
                "activated_at": prefs.get("activated_at") or now_iso,
                "card_display": business_card.card_display_of(prefs),
            },
        )

        return Response(
            {
                "detail": (
                    "Your business is verified and live."
                    if state["verification_status"] == business_card.VERIFICATION_VERIFIED
                    else "Business profile submitted for verification review."
                ),
                **_format_onboarding_response(user, state, request=request),
                **_owner_business_payload(request, user),
            },
            status=status.HTTP_200_OK,
        )


class BusinessVerificationDecisionView(APIView):
    """
    POST /api/business/<user_id>/verification/  (staff only)
    Body: {"decision": "approve" | "reject", "note": "why, for the owner"}

    The step that turns "under review" into the verified seal, after someone
    has looked at the proof document.
    """
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, user_id):
        biz_user = User.objects.filter(id=user_id, is_business=True).first()
        if not biz_user:
            return Response({"detail": "Business not found."}, status=status.HTTP_404_NOT_FOUND)
        decision = str(request.data.get("decision") or "").strip().lower()
        if decision not in ("approve", "reject"):
            return Response(
                {"decision": ["Use 'approve' or 'reject'."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        note = str(request.data.get("note") or "").strip()[:300]
        if decision == "reject" and not note:
            return Response(
                {"note": ["Tell the owner what to fix."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        state = _get_onboarding_state(biz_user)
        state["verification_status"] = (
            business_card.VERIFICATION_VERIFIED if decision == "approve" else business_card.VERIFICATION_REJECTED
        )
        _save_onboarding_state(
            biz_user,
            state,
            extra_business_prefs={
                "verified": decision == "approve",
                "verification_note": "" if decision == "approve" else note,
            },
        )
        return Response({
            "detail": "Business verified." if decision == "approve" else "Business verification rejected.",
            "verification_status": state["verification_status"],
        })


# ============================================================
# OPTIONAL GOOGLE LOGIN & CONNECT GOOGLE DRIVE FOR CHAT BACKUP
# ============================================================

def _connect_drive_from_request(user, data):
    """Exchange auth_code or accept access_token to connect Google Drive for a user."""
    from .user_preferences import (
        exchange_google_auth_code,
        fetch_google_userinfo,
        save_google_drive_connection,
        verify_google_id_token,
    )

    auth_code = str(data.get("auth_code") or data.get("code") or "").strip()
    access_token = str(data.get("access_token") or data.get("google_access_token") or "").strip()
    refresh_token = str(data.get("refresh_token") or "").strip()
    id_token = str(data.get("id_token") or "").strip()
    redirect_uri = str(data.get("redirect_uri") or "").strip() or None

    tokens = {}
    profile_info = None

    if auth_code:
        tokens = exchange_google_auth_code(auth_code, redirect_uri=redirect_uri)
        access_token = tokens.get("access_token", "")
        if tokens.get("id_token"):
            try:
                profile_info = verify_google_id_token(tokens["id_token"])
            except ValueError:
                profile_info = None
    elif access_token:
        tokens = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": data.get("expires_in") or 3600,
            "scope": "https://www.googleapis.com/auth/drive.appdata",
        }
    else:
        raise ValueError("Provide auth_code or access_token to connect Google Drive.")

    if not profile_info and id_token:
        profile_info = verify_google_id_token(id_token)
    if not profile_info:
        profile_info = fetch_google_userinfo(access_token)

    return save_google_drive_connection(user, profile_info, tokens=tokens, drive_connected=True)


class GoogleLoginView(APIView):
    """
    POST /api/auth/google/
    Optional Google Sign-In. Users may skip Google during registration and log in/link later.
    Body: { "id_token": "...", "auth_code": "<optional>", "phone": "<optional>", "device_id": "..." }
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from .models import normalize_phone
        from .user_preferences import (
            exchange_google_auth_code,
            find_user_id_by_google_sub,
            get_google_drive_status,
            save_google_drive_connection,
            verify_google_id_token,
        )

        allowed, retry_after = throttle_request(request, "google-login", limit=20, window_seconds=300)
        if not allowed:
            return too_many_requests("Too many login attempts. Try again later.", retry_after)

        id_token = str(request.data.get("id_token") or "").strip()
        if not id_token:
            return Response({"id_token": ["id_token is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            profile_info = verify_google_id_token(id_token)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        sub = profile_info["sub"]
        email = profile_info["email"]
        is_new_user = False

        user = None
        linked_uid = find_user_id_by_google_sub(sub)
        if linked_uid:
            user = User.objects.filter(id=linked_uid).first()
        if not user:
            user = User.objects.filter(email__iexact=email).first()

        if not user:
            raw_phone = str(request.data.get("phone") or request.data.get("phone_number") or "").strip()
            phone = None
            if raw_phone:
                norm = normalize_phone(raw_phone)
                if len(norm) < 8:
                    return Response({"phone": ["Enter a valid phone number."]}, status=status.HTTP_400_BAD_REQUEST)
                if User.objects.filter(phone=norm).exists():
                    return Response(
                        {"phone": ["Phone number is already registered to another account."]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                phone = norm

            username_base = phone or email
            username = (
                username_base
                if not User.objects.filter(username=username_base).exists()
                else f"{username_base}_{secrets.token_hex(2)}"
            )[:150]
            full_name = (profile_info.get("name") or email.split("@")[0])[:100]
            user = User(
                email=email,
                phone=phone,
                full_name=full_name,
                display_name=full_name[:50],
                username=username,
            )
            user.set_unusable_password()
            user.save()
            is_new_user = True
        elif not user.is_active:
            return Response({"detail": "This account is disabled."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            refused = check_login(user, request.data)
            if refused is not None:
                return refused

        tokens = None
        drive_connected = False
        auth_code = str(request.data.get("auth_code") or "").strip()
        if auth_code:
            try:
                tokens = exchange_google_auth_code(
                    auth_code,
                    redirect_uri=str(request.data.get("redirect_uri") or "").strip() or None,
                )
                drive_connected = "drive" in str(tokens.get("scope") or "drive")
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        save_google_drive_connection(user, profile_info, tokens=tokens, drive_connected=drive_connected)
        device = open_device_session(user, request, request.data)
        set_device_online(user, device, True)
        gdrive = get_google_drive_status(user.id)

        return Response(
            {
                **auth_payload(user, request, device),
                "is_new_user": is_new_user,
                **gdrive,
            },
            status=status.HTTP_201_CREATED if is_new_user else status.HTTP_200_OK,
        )


class GoogleLinkView(APIView):
    """
    POST /api/auth/google/link/
    Link a Google account later to an already-authenticated EXI user.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import (
            find_user_id_by_google_sub,
            save_google_drive_connection,
            verify_google_id_token,
        )

        id_token = str(request.data.get("id_token") or "").strip()
        if not id_token:
            return Response({"id_token": ["id_token is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            profile_info = verify_google_id_token(id_token)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        existing_uid = find_user_id_by_google_sub(profile_info["sub"])
        if existing_uid and existing_uid != request.user.id:
            return Response(
                {"detail": "This Google account is already linked to another EXI user."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.user.email and not User.objects.filter(email__iexact=profile_info["email"]).exclude(id=request.user.id).exists():
            request.user.email = profile_info["email"]
            request.user.save(update_fields=["email"])

        gdrive = save_google_drive_connection(request.user, profile_info, drive_connected=False)
        return Response({"detail": "Google account linked successfully.", **gdrive})


class GoogleSkipView(APIView):
    """
    POST /api/auth/google/skip/
    Mark that user skipped Google login during onboarding; can connect Google Drive later.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import get_google_drive_status

        update_section_preferences(request.user.id, "google_drive", {"google_skipped": True})
        return Response({
            "detail": "Google login skipped. You can connect Google Drive anytime in Chat Backup settings.",
            **get_google_drive_status(request.user.id),
        })


class GoogleDriveAuthUrlView(APIView):
    """
    GET /api/settings/chats/backup/google/auth-url/
    Returns Google OAuth consent URL with drive.appdata scope for connecting Google Drive later.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        import urllib.parse
        from django.conf import settings as django_settings

        client_id = getattr(django_settings, "GOOGLE_OAUTH_CLIENT_ID", "")
        if not client_id:
            return Response(
                {"detail": "GOOGLE_OAUTH_CLIENT_ID is not configured on the server."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        redirect_uri = str(
            request.query_params.get("redirect_uri")
            or getattr(django_settings, "GOOGLE_OAUTH_REDIRECT_URI", "")
        ).strip()
        scopes = getattr(
            django_settings,
            "GOOGLE_DRIVE_SCOPES",
            ["openid", "email", "profile", "https://www.googleapis.com/auth/drive.appdata"],
        )
        state_token = secrets.token_urlsafe(24)
        cache.set(
            f"gdrive_oauth_state:{state_token}",
            {"user_id": request.user.id, "redirect_uri": redirect_uri},
            timeout=600,
        )

        params = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state_token,
        })
        auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
        return Response({
            "auth_url": auth_url,
            "state": state_token,
            "redirect_uri": redirect_uri,
            "scopes": scopes,
        })


class GoogleDriveCallbackView(APIView):
    """
    GET /api/settings/chats/backup/google/callback/
    Web OAuth redirect callback that exchanges ?code=...&state=... and connects Google Drive.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        error = request.query_params.get("error")
        if error:
            return Response({"detail": f"Google OAuth cancelled or failed: {error}"}, status=status.HTTP_400_BAD_REQUEST)

        code = str(request.query_params.get("code") or "").strip()
        state = str(request.query_params.get("state") or "").strip()
        cached_state = cache.get(f"gdrive_oauth_state:{state}") if state else None
        if not code or not isinstance(cached_state, dict):
            return Response({"detail": "Invalid or expired OAuth state or code."}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(id=cached_state.get("user_id"), is_active=True).first()
        if not user:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        cache.delete(f"gdrive_oauth_state:{state}")
        try:
            gdrive = _connect_drive_from_request(
                user,
                {"auth_code": code, "redirect_uri": cached_state.get("redirect_uri")},
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({"detail": "Google Drive connected successfully for chat backup.", **gdrive})


class GoogleDriveConnectView(APIView):
    """
    POST /api/settings/chats/backup/google/connect/
    Connect Google Drive anytime later using auth_code (serverAuthCode) or access_token.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            gdrive = _connect_drive_from_request(request.user, request.data)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"detail": "Google Drive connected successfully for chat backup.", **gdrive})


class GoogleDriveStatusView(APIView):
    """GET /api/settings/chats/backup/google/status/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .user_preferences import get_google_drive_status

        prefs = get_section_preferences(request.user.id, "chats") or {}
        gdrive = get_google_drive_status(request.user.id)
        return Response({
            **gdrive,
            "last_backup_at": prefs.get("last_backup_at"),
            "last_backup_size": prefs.get("last_backup_size", 0),
            "last_backup_size_kb": round(prefs.get("last_backup_size", 0) / 1024, 2),
            "auto_backup_frequency": prefs.get("auto_backup_frequency", "off"),
            "backup_over_wifi_only": prefs.get("backup_over_wifi_only", True),
            "include_videos": prefs.get("include_videos", True),
        })


class GoogleDriveDisconnectView(APIView):
    """
    POST / DELETE /api/settings/chats/backup/google/disconnect/
    Disconnect Google Drive backup (optionally pass unlink_login=true to also unlink Google Sign-In).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .user_preferences import disconnect_google_drive

        unlink_login = bool(request.data.get("unlink_login", False))
        gdrive = disconnect_google_drive(request.user.id, unlink_login=unlink_login)
        return Response({"detail": "Google Drive disconnected.", **gdrive})

    delete = post





# ============================================================
# COMMUNITY: OFFER HELP & GIVEAWAYS
# ============================================================

def _community_viewer(request):
    """The caller, with their position from ``lat``/``lng`` in the query or
    body, for the distances in the answer."""
    from .community import Viewer, parse_position

    position = parse_position(request.query_params) or parse_position(request.data)
    return Viewer(request.user, request, position)


def _community_photos(request):
    """Every file sent, in the order of their field names (photo_1, photo_2…)."""
    return [f for key in sorted(request.FILES) for f in request.FILES.getlist(key)]


class _MessageToPoster:
    """What someone answering a post wrote, sent to its poster in a chat
    tagged with the post (see chats/community_posts.py)."""

    def __init__(self, request, kind):
        self.request = request
        self.kind = kind
        self.text = str(request.data.get("message") or "").strip()[:500]
        self.message = None
        self.error = None

    def send(self, post):
        """True once it is in the chat. An older app sends no words."""
        from chats.community_posts import KIND_HELP, send_about_post

        if not self.text:
            return False
        owner_id = post["creator_id" if self.kind == KIND_HELP else "host_id"]
        owner = User.objects.filter(id=owner_id, is_active=True).first()
        if owner is None:
            self.error = "This person is no longer on exi."
            return False
        self.message, self.error = send_about_post(
            self.request, owner, post, self.kind, self.text,
            client_id=self.request.data.get("client_id") or "",
        )
        return self.message is not None

    @property
    def answer(self):
        """``chat_id`` to open, or ``chat_error`` saying why there is none."""
        return {
            "chat_id": str(self.message.conversation_id) if self.message else None,
            "chat_error": self.error,
        }


class OfferHelpListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .community import BoardFilters, list_help_offers, present_help_offer

        mine = request.query_params.get("mine", "false").lower() == "true"
        viewer = _community_viewer(request)
        offers, has_more = list_help_offers(
            request.user,
            filters=BoardFilters(request.query_params, viewer.position),
            city=request.query_params.get("city"),
            q=request.query_params.get("q"),
            mine=mine,
            board=request.query_params.get("board", "false").lower() == "true",
        )
        viewer.load(o.get("creator_id") for o in offers)
        return Response({
            "count": len(offers),
            "has_more": has_more,
            "offers": [present_help_offer(o, viewer) for o in offers],
        })

    def post(self, request):
        from .community import create_help_offer, present_help_offer

        rec, err = create_help_offer(request.user, request.data, _community_photos(request))
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response(present_help_offer(rec, _community_viewer(request)), status=status.HTTP_201_CREATED)


class OfferHelpDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, offer_id):
        from .community import (
            _blocked, can_see_request, get_help_offer, help_offer_helpers, present_help_offer,
        )

        rec = get_help_offer(offer_id)
        viewer = _community_viewer(request)
        if (
            not rec
            or _blocked(request.user, rec.get("creator_id"))
            or not can_see_request(rec, request.user, viewer.position)
        ):
            return Response({"detail": "Offer not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            **present_help_offer(rec, viewer),
            "helpers": help_offer_helpers(rec, viewer),
        })

    def patch(self, request, offer_id):
        from .community import present_help_offer, update_help_offer

        rec, err, code = update_help_offer(
            offer_id, request.user, request.data, _community_photos(request)
        )
        if err:
            return Response({"detail": err}, status=code)
        return Response(present_help_offer(rec, _community_viewer(request)))

    def delete(self, request, offer_id):
        from .community import delete_help_offer

        ok, msg, code = delete_help_offer(offer_id, request.user)
        if not ok:
            return Response({"detail": msg}, status=code)
        return Response({"detail": msg}, status=status.HTTP_200_OK)


class OfferHelpRespondView(APIView):
    """POST {"message", "client_id", "lat", "lng"} offers to help and starts
    the chat about it; DELETE takes the offer back."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, offer_id):
        from .community import present_help_offer, withdraw_help_response

        rec, err, code = withdraw_help_response(offer_id, request.user)
        if err:
            return Response({"detail": err}, status=code)
        return Response(present_help_offer(rec, _community_viewer(request)))

    def post(self, request, offer_id):
        from .community import parse_position, present_help_offer, respond_help_offer

        chat = _MessageToPoster(request, "help")
        rec, err, code = respond_help_offer(
            offer_id,
            request.user,
            chat.text,
            position=parse_position(request.data),
            deliver=chat.send,
        )
        if err:
            return Response({"detail": err}, status=code)
        return Response({
            **present_help_offer(rec, _community_viewer(request)), **chat.answer,
        })


class OfferHelpResponderView(APIView):
    """POST {"action": "accept" | "decline"} — the person who asked answers
    someone who offered to help. Answers with the remaining ``helpers``."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id, user_id):
        from .community import decide_help_responder, help_offer_helpers, present_help_offer

        action = str(request.data.get("action") or "").strip().lower()
        rec, err, code = decide_help_responder(offer_id, request.user, user_id, action)
        if err:
            return Response({"detail": err}, status=code)
        viewer = _community_viewer(request)
        return Response({
            **present_help_offer(rec, viewer),
            "helpers": help_offer_helpers(rec, viewer),
        })


class OfferHelpAddressView(APIView):
    """POST — the private address on a help request.

    Someone who offered to help: ``{"action": "request"}``.
    The person who asked: ``{"action": "share" | "decline" | "revoke",
    "user_id": <helper>}``. Answers with the request and its ``helpers``.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        from .community import help_address_access, help_offer_helpers, present_help_offer

        action = str(request.data.get("action") or "").strip().lower()
        rec, err, code = help_address_access(
            offer_id, request.user, action, request.data.get("user_id"),
        )
        if err:
            return Response({"detail": err}, status=code)
        viewer = _community_viewer(request)
        return Response({
            **present_help_offer(rec, viewer),
            "helpers": help_offer_helpers(rec, viewer),
        })


class GiveawayListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .community import BoardFilters, list_giveaways, present_giveaway

        mine = request.query_params.get("mine", "false").lower() == "true"
        viewer = _community_viewer(request)
        items, has_more = list_giveaways(
            request.user,
            filters=BoardFilters(request.query_params, viewer.position),
            mine=mine,
            chat_id=request.query_params.get("chat_id"),
            kind=request.query_params.get("kind"),
        )
        viewer.load(i.get("host_id") for i in items)
        return Response({
            "count": len(items),
            "has_more": has_more,
            "giveaways": [present_giveaway(i, viewer) for i in items],
        })

    def post(self, request):
        from .community import create_giveaway, present_giveaway

        rec, err = create_giveaway(request.user, request.data, _community_photos(request))
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)
        return Response(present_giveaway(rec, _community_viewer(request)), status=status.HTTP_201_CREATED)


class GiveawayDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, giveaway_id):
        from .community import _blocked, get_giveaway, giveaway_requesters, present_giveaway

        rec = get_giveaway(giveaway_id)
        if not rec or _blocked(request.user, rec.get("host_id")):
            return Response({"detail": "Giveaway not found."}, status=status.HTTP_404_NOT_FOUND)
        viewer = _community_viewer(request)
        return Response({
            **present_giveaway(rec, viewer),
            "requesters": giveaway_requesters(rec, viewer),
        })

    def patch(self, request, giveaway_id):
        """The owner edits an item, or hands it over with
        {"status": "given" | "active"}."""
        from .community import present_giveaway, update_giveaway

        rec, err, code = update_giveaway(
            giveaway_id, request.user, request.data, _community_photos(request)
        )
        if err:
            return Response({"detail": err}, status=code)
        return Response(present_giveaway(rec, _community_viewer(request)))

    def delete(self, request, giveaway_id):
        from .community import delete_giveaway

        ok, msg, code = delete_giveaway(giveaway_id, request.user)
        if not ok:
            return Response({"detail": msg}, status=code)
        return Response({"detail": msg}, status=status.HTTP_200_OK)


class GiveawayRequesterView(APIView):
    """POST {"action": "accept" | "decline"} — the owner of an item answers
    someone who asked for it. Answers with the remaining ``requesters``."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, giveaway_id, user_id):
        from .community import decide_giveaway_requester, giveaway_requesters, present_giveaway

        action = str(request.data.get("action") or "").strip().lower()
        rec, err, code = decide_giveaway_requester(giveaway_id, request.user, user_id, action)
        if err:
            return Response({"detail": err}, status=code)
        viewer = _community_viewer(request)
        return Response({
            **present_giveaway(rec, viewer),
            "requesters": giveaway_requesters(rec, viewer),
        })


class GiveawayAskView(APIView):
    """POST {"message", "client_id"} — a question about an item, sent to its
    owner in a chat, without asking for the item."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, giveaway_id):
        from .community import giveaway_to_ask_about

        rec, err, code = giveaway_to_ask_about(giveaway_id, request.user)
        if err:
            return Response({"detail": err}, status=code)
        chat = _MessageToPoster(request, "giveaway")
        if not chat.text:
            return Response({"detail": "Write a message first."}, status=status.HTTP_400_BAD_REQUEST)
        if not chat.send(rec):
            return Response({"detail": chat.error}, status=status.HTTP_403_FORBIDDEN)
        return Response(chat.answer)


class GiveawayEnterView(APIView):
    """POST {"message", "client_id", "lat", "lng"} asks for an item and starts
    the chat about it (or enters a raffle); DELETE takes the request back."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, giveaway_id):
        from .community import present_giveaway, withdraw_giveaway_request

        rec, err, code = withdraw_giveaway_request(giveaway_id, request.user)
        if err:
            return Response({"detail": err}, status=code)
        return Response(present_giveaway(rec, _community_viewer(request)))

    def post(self, request, giveaway_id):
        from .community import enter_giveaway, parse_position, present_giveaway

        chat = _MessageToPoster(request, "giveaway")
        rec, err, code = enter_giveaway(
            giveaway_id,
            request.user,
            chat.text,
            position=parse_position(request.data),
            deliver=chat.send,
        )
        if err:
            return Response({"detail": err}, status=code)
        return Response({
            **present_giveaway(rec, _community_viewer(request)),
            **chat.answer,
            "detail": "Entered giveaway.",
            "giveaway_id": giveaway_id,
            "entry_count": len(rec.get("participants") or []),
            "has_entered": True,
        })


class GiveawayDrawView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, giveaway_id):
        from .community import draw_giveaway_winners, present_giveaway

        rec, err, code = draw_giveaway_winners(giveaway_id, request.user)
        if err:
            return Response({"detail": err}, status=code)
        return Response(present_giveaway(rec, _community_viewer(request)))


# ===========================================================================
# EXI Help (Offer Help) — Audience, Radius, Status Flow & Address Privacy
# ===========================================================================

_EXI_HELP_AUDIENCES = ("friends", "friends_of_friends", "everyone")
_EXI_HELP_STATUSES = ("OPEN", "IN_PROGRESS", "AWAITING_CONFIRMATION", "RESOLVED", "CLOSED", "CANCELLED", "EXPIRED")
_EXI_HELP_MAX_ADDR = 2000
_EXI_HELP_STORE_KEY = "exi_help_requests"


def _help_get_all():
    import json, os
    from .user_preferences import PREFS_DIR
    path = os.path.join(PREFS_DIR, "exi_help_requests.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or []
    except Exception:
        return []


def _help_save_all(items):
    import json, os
    from .user_preferences import PREFS_DIR
    os.makedirs(PREFS_DIR, exist_ok=True)
    path = os.path.join(PREFS_DIR, "exi_help_requests.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items[:500], f)


def _help_haversine_km(lat1, lon1, lat2, lon2):
    import math
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _help_friend_ids(user_id):
    contacts = (get_section_preferences(user_id, "contacts") or {}).get("contact_list") or []
    return {c.get("matched_user_id") for c in contacts if c.get("matched_user_id")}


def _help_is_blocked(user_a_id, user_b_id):
    return BlockedUser.objects.filter(
        Q(blocker_id=user_a_id, blocked_id=user_b_id) | Q(blocker_id=user_b_id, blocked_id=user_a_id)
    ).exists()


def _help_can_view(viewer_id, owner_id, audience):
    if viewer_id == owner_id:
        return True
    if _help_is_blocked(viewer_id, owner_id):
        return False
    if audience == "everyone":
        return True
    owner_friends = _help_friend_ids(owner_id)
    if viewer_id in owner_friends:
        return True
    if audience == "friends_of_friends":
        for fid in owner_friends:
            if viewer_id in _help_friend_ids(fid):
                return True
    return False


def _help_serialize(offer, viewer_id):
    is_owner = offer.get("owner_id") == viewer_id
    approved_ids = set(offer.get("approved_address_user_ids") or [])
    can_see_exact = is_owner or (viewer_id in approved_ids)
    out = {
        "id": offer["id"],
        "owner_id": offer["owner_id"],
        "display_name": offer.get("display_name") or offer.get("owner_name") or "Someone",
        "title": offer.get("title", ""),
        "description": offer.get("description", ""),
        "category": offer.get("category", "general"),
        "priority": offer.get("priority", "normal"),
        "audience": offer.get("audience", "everyone"),
        "radius_km": offer.get("radius_km"),
        "approximate_area": offer.get("approximate_area", ""),
        "photos": offer.get("photos") or [],
        "status": offer.get("status", "OPEN"),
        "accepted_helper_id": offer.get("accepted_helper_id"),
        "conversation_id": offer.get("conversation_id"),
        "responders": offer.get("responders") or [],
        "address_access_granted": can_see_exact,
        "created_at": offer.get("created_at"),
        "updated_at": offer.get("updated_at"),
    }
    if can_see_exact:
        out["exact_address"] = offer.get("exact_address", "")
        out["latitude"] = offer.get("latitude")
        out["longitude"] = offer.get("longitude")
    return out


class OfferHelpListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        items = _help_get_all()
        lat_raw = request.query_params.get("lat")
        lng_raw = request.query_params.get("lng")
        viewer_lat = float(lat_raw) if lat_raw is not None else None
        viewer_lng = float(lng_raw) if lng_raw is not None else None
        visible = []
        for offer in items:
            if not _help_can_view(request.user.id, offer.get("owner_id"), offer.get("audience", "everyone")):
                continue
            radius_km = offer.get("radius_km")
            o_lat, o_lng = offer.get("latitude"), offer.get("longitude")
            if (
                offer.get("owner_id") != request.user.id
                and radius_km is not None
                and viewer_lat is not None and viewer_lng is not None
                and o_lat is not None and o_lng is not None
            ):
                if _help_haversine_km(viewer_lat, viewer_lng, float(o_lat), float(o_lng)) > float(radius_km):
                    continue
            visible.append(_help_serialize(offer, request.user.id))
        return Response({"count": len(visible), "items": visible})

    def post(self, request):
        import uuid
        title = (request.data.get("title") or "").strip()
        if not title:
            return Response({"detail": "title is required."}, status=status.HTTP_400_BAD_REQUEST)
        audience = (request.data.get("audience") or "everyone").strip().lower()
        if audience not in _EXI_HELP_AUDIENCES:
            return Response({"detail": "Invalid audience."}, status=status.HTTP_400_BAD_REQUEST)
        exact_address = (request.data.get("exact_address") or request.data.get("address") or "").strip()
        if len(exact_address) > _EXI_HELP_MAX_ADDR:
            return Response({"detail": f"Address must be at most {_EXI_HELP_MAX_ADDR} characters."}, status=status.HTTP_400_BAD_REQUEST)
        radius_km, lat, lng = request.data.get("radius_km"), request.data.get("latitude"), request.data.get("longitude")
        now_iso = timezone.now().isoformat()
        display_name = getattr(request.user, "display_name", None) or getattr(request.user, "full_name", None) or request.user.username
        offer = {
            "id": f"help-{uuid.uuid4().hex[:10]}",
            "owner_id": request.user.id,
            "display_name": display_name,
            "title": title,
            "description": (request.data.get("description") or "").strip(),
            "category": (request.data.get("category") or "general").strip().lower(),
            "priority": (request.data.get("priority") or "normal").strip().lower(),
            "audience": audience,
            "radius_km": float(radius_km) if radius_km is not None else None,
            "approximate_area": (request.data.get("approximate_area") or request.data.get("location") or "").strip(),
            "exact_address": exact_address,
            "latitude": float(lat) if lat is not None else None,
            "longitude": float(lng) if lng is not None else None,
            "photos": list(request.data.get("photos") or []),
            "status": "OPEN",
            "accepted_helper_id": None,
            "conversation_id": None,
            "responders": [],
            "approved_address_user_ids": [],
            "pending_address_user_ids": [],
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        items = _help_get_all()
        items.insert(0, offer)
        _help_save_all(items)
        return Response(_help_serialize(offer, request.user.id), status=status.HTTP_201_CREATED)


class OfferHelpDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, offer_id):
        offer = next((o for o in _help_get_all() if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if not _help_can_view(request.user.id, offer.get("owner_id"), offer.get("audience", "everyone")):
            return Response({"detail": "Not authorized to view this help request."}, status=status.HTTP_403_FORBIDDEN)
        return Response(_help_serialize(offer, request.user.id))

    def patch(self, request, offer_id):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can update this help request."}, status=status.HTTP_403_FORBIDDEN)
        new_status = (request.data.get("status") or "").strip().upper()
        if new_status:
            if new_status not in _EXI_HELP_STATUSES:
                return Response({"detail": "Invalid status."}, status=status.HTTP_400_BAD_REQUEST)
            offer["status"] = new_status
        offer["updated_at"] = timezone.now().isoformat()
        _help_save_all(items)
        return Response(_help_serialize(offer, request.user.id))

    def delete(self, request, offer_id):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can delete this help request."}, status=status.HTTP_403_FORBIDDEN)
        _help_save_all([o for o in items if o.get("id") != offer_id])
        return Response(status=status.HTTP_204_NO_CONTENT)


class OfferHelpRespondView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        import uuid
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("status") != "OPEN":
            return Response({"detail": "Help request is no longer open."}, status=status.HTTP_400_BAD_REQUEST)
        if _help_is_blocked(request.user.id, offer.get("owner_id")):
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        if any(r.get("user_id") == request.user.id for r in (offer.get("responders") or [])):
            return Response({"detail": "You have already offered help for this request."}, status=status.HTTP_409_CONFLICT)
        responder = {
            "id": f"resp-{uuid.uuid4().hex[:8]}",
            "user_id": request.user.id,
            "message": (request.data.get("message") or "").strip(),
            "status": "pending",
            "created_at": timezone.now().isoformat(),
        }
        offer.setdefault("responders", []).append(responder)
        offer["updated_at"] = timezone.now().isoformat()
        _help_save_all(items)
        return Response(responder, status=status.HTTP_201_CREATED)


class OfferHelpResponderView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id, responder_id=None, user_id=None):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer or offer.get("owner_id") != request.user.id:
            return Response({"detail": "Not found or forbidden."}, status=status.HTTP_404_NOT_FOUND)
        decision = (request.data.get("action") or "").strip().lower()
        if decision not in ("accept", "reject"):
            return Response({"detail": "action must be 'accept' or 'reject'."}, status=status.HTTP_400_BAD_REQUEST)
        resp = next(
            (
                r for r in (offer.get("responders") or [])
                if (responder_id is not None and r.get("id") == responder_id)
                or (user_id is not None and r.get("user_id") == int(user_id))
            ),
            None,
        )
        if not resp:
            return Response({"detail": "Responder not found."}, status=status.HTTP_404_NOT_FOUND)
        resp["status"] = "accepted" if decision == "accept" else "rejected"
        if decision == "accept":
            from chats.models import Conversation, ConversationParticipant
            offer["status"] = "IN_PROGRESS"
            offer["accepted_helper_id"] = resp["user_id"]
            conv = (
                Conversation.objects.filter(type="direct", participants=request.user)
                .filter(participants__id=resp["user_id"])
                .first()
            )
            if not conv:
                conv = Conversation.objects.create(type="direct")
                ConversationParticipant.objects.create(conversation=conv, user=request.user)
                ConversationParticipant.objects.create(conversation=conv, user_id=resp["user_id"])
            offer["conversation_id"] = str(conv.id)
        offer["updated_at"] = timezone.now().isoformat()
        _help_save_all(items)
        return Response(_help_serialize(offer, request.user.id))


class OfferHelpAddressAccessView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        action = (request.data.get("action") or "").strip().lower()
        if action == "request":
            pending = offer.setdefault("pending_address_user_ids", [])
            if request.user.id not in pending:
                pending.append(request.user.id)
            _help_save_all(items)
            return Response({"requested": True, "offer_id": offer_id})
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can manage address access."}, status=status.HTTP_403_FORBIDDEN)
        target_uid = request.data.get("user_id")
        if not target_uid:
            return Response({"detail": "user_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        target_uid = int(target_uid)
        approved = offer.setdefault("approved_address_user_ids", [])
        pending = offer.setdefault("pending_address_user_ids", [])
        if target_uid in pending:
            pending.remove(target_uid)
        if action == "approve":
            if target_uid not in approved:
                approved.append(target_uid)
        elif action in ("reject", "revoke"):
            if target_uid in approved:
                approved.remove(target_uid)
        else:
            return Response({"detail": "Invalid action."}, status=status.HTTP_400_BAD_REQUEST)
        _help_save_all(items)
        return Response({"ok": True, "approved_address_user_ids": approved})


class OfferHelpCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("accepted_helper_id") != request.user.id:
            return Response({"detail": "Only the accepted helper can mark help completed."}, status=status.HTTP_403_FORBIDDEN)
        if offer.get("status") != "IN_PROGRESS":
            return Response({"detail": "Help request is not in progress."}, status=status.HTTP_400_BAD_REQUEST)
        offer["status"] = "AWAITING_CONFIRMATION"
        offer["updated_at"] = timezone.now().isoformat()
        _help_save_all(items)
        return Response(_help_serialize(offer, request.user.id))


class OfferHelpConfirmView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, offer_id):
        items = _help_get_all()
        offer = next((o for o in items if o.get("id") == offer_id), None)
        if not offer:
            return Response({"detail": "Help request not found."}, status=status.HTTP_404_NOT_FOUND)
        if offer.get("owner_id") != request.user.id:
            return Response({"detail": "Only the requester can confirm completion."}, status=status.HTTP_403_FORBIDDEN)
        if offer.get("status") != "AWAITING_CONFIRMATION":
            return Response({"detail": "Help request is not awaiting confirmation."}, status=status.HTTP_400_BAD_REQUEST)
        offer["status"] = "CLOSED"
        offer["resolved"] = True
        offer["updated_at"] = timezone.now().isoformat()
        _help_save_all(items)
        helper_id = offer.get("accepted_helper_id")
        if helper_id:
            stats = get_section_preferences(helper_id, "help_stats") or {}
            stats["completed_help_count"] = int(stats.get("completed_help_count", 0)) + 1
            update_section_preferences(helper_id, "help_stats", stats)
        return Response(_help_serialize(offer, request.user.id))
