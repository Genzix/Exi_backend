import re
import secrets
from datetime import timedelta

from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password as check_hash, make_password
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import TokenRefreshSerializer as BaseTokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from .models import OTPVerification, UserDevice, normalize_phone
from .sessions import session_is_live, start_session, was_logged_out

User = get_user_model()
reset_tokens = PasswordResetTokenGenerator()

MAX_RESET_CODE_ATTEMPTS = 5


def get_tokens(user, device=None):
    """JWTs for the session on [device] (see accounts/sessions.py)."""
    refresh = RefreshToken.for_user(user)
    refresh["exi_id"] = user.exi_id
    refresh["display_name"] = user.display_name
    refresh["token_version"] = user.token_version
    if device is not None and device.session_id:
        refresh["sid"] = device.session_id
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
    }


class VersionedTokenRefreshSerializer(BaseTokenRefreshSerializer):
    """Reject refresh tokens of a session that has ended. A token from before
    per-device sessions is tied to the `device_id` sent along."""

    device_id = serializers.CharField(max_length=64, required=False, allow_blank=True)

    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        user_id = refresh.get("user_id")
        user = User.objects.filter(id=user_id, is_active=True).first()
        if not user or not session_is_live(user, refresh):
            raise InvalidToken("Token has been revoked.")
        device_id = attrs.pop("device_id", "").strip()
        if device_id and not refresh.get("sid"):
            refresh["sid"] = self._bind(user, device_id).session_id
            attrs["refresh"] = str(refresh)
        return super().validate(attrs)

    def _bind(self, user, device_id):
        if was_logged_out(user, device_id):
            raise InvalidToken("Token has been revoked.")
        device = UserDevice.objects.filter(user=user, device_id=device_id).first()
        if device is None or not device.is_active:
            from .utils import register_or_update_device

            device = register_or_update_device(
                user, self.context["request"], self.context["request"].data
            )
        return device if device.session_id else start_session(device)


def split_email_or_phone(value):
    """Return (email, phone) — exactly one is set."""
    value = value.strip()
    if "@" in value:
        return value.lower(), None
    phone = normalize_phone(value)
    if len(phone) < 8:
        raise serializers.ValidationError({"email_or_phone": "Enter a valid email or phone number."})
    return None, phone


# ---------- Profile responses ----------

def _get_profile_profession(user):
    from .user_preferences import get_section_preferences

    prefs = get_section_preferences(user.id, "profile") or {}
    return (
        prefs.get("designation")
        or prefs.get("profession")
        or prefs.get("occupation")
        or prefs.get("headline")
        or ""
    )


def _get_profile_location(user):
    from .user_preferences import get_section_preferences

    prefs = get_section_preferences(user.id, "profile") or {}
    return prefs.get("location") or prefs.get("city") or ""


class ProfileSerializer(serializers.ModelSerializer):
    live_note = serializers.SerializerMethodField()
    profession = serializers.SerializerMethodField()
    designation = serializers.SerializerMethodField()
    about = serializers.CharField(source="bio", read_only=True)
    google_connected = serializers.SerializerMethodField()
    google_drive_connected = serializers.SerializerMethodField()
    profile_photo = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "phone",
            "full_name",
            "display_name",
            "profile_photo",
            "exi_id",
            "is_online",
            "last_seen",
            "bio",
            "about",
            "profession",
            "designation",
            "status_message",
            "live_note",
            "is_business",
            "business_name",
            "business_address",
            "business_website",
            "profile_setup_complete",
            "google_connected",
            "google_drive_connected",
            "date_joined",
        ]
        read_only_fields = fields

    def get_profession(self, obj):
        return _get_profile_profession(obj)

    def get_designation(self, obj):
        return _get_profile_profession(obj)

    def get_live_note(self, obj):
        from .live_notes import get_live_note
        return get_live_note(obj.id)

    def get_google_connected(self, obj):
        from .user_preferences import get_google_drive_status
        return get_google_drive_status(obj.id)["google_connected"]

    def get_google_drive_connected(self, obj):
        from .user_preferences import get_google_drive_status
        return get_google_drive_status(obj.id)["google_drive_connected"]

    def get_profile_photo(self, obj):
        from .utils import get_profile_photo_url
        return get_profile_photo_url(obj, self.context.get("request"))


class PrivacyMaskedProfileMixin(serializers.Serializer):
    """Hides online status, last seen, photo, exi_id, and bio per the profile owner's settings."""

    profile_photo = serializers.SerializerMethodField()
    # 256 px copy of the photo for lists (chat rows, group clusters); null
    # exactly when profile_photo is.
    profile_photo_thumb = serializers.SerializerMethodField()
    is_online = serializers.SerializerMethodField()
    last_seen = serializers.SerializerMethodField()
    exi_id = serializers.SerializerMethodField()
    # The exi ID they picked (``madhu.exi``) and how to show them
    # (``@madhu.exi``, else ``@EXI-UBR2A8``). Hidden with exi_id.
    chosen_exi_id = serializers.SerializerMethodField()
    handle = serializers.SerializerMethodField()
    bio = serializers.SerializerMethodField()
    # Who this person is to the viewer: their business while they present
    # as it, otherwise themselves. See business_card.presented_identity.
    identity = serializers.SerializerMethodField()

    def _visible(self, obj):
        from .utils import visible_profile_fields

        cache = self.context.setdefault("_privacy_cache", {})
        if obj.id not in cache:
            request = self.context.get("request")
            viewer = getattr(request, "user", None) if request else None
            if viewer is not None and not viewer.is_authenticated:
                viewer = None
            cache[obj.id] = visible_profile_fields(obj, viewer)
        return cache[obj.id]

    def get_profile_photo(self, obj):
        if not obj.profile_photo or not self._visible(obj)["profile_photo"]:
            return None
        from .utils import get_profile_photo_url

        return get_profile_photo_url(obj, self.context.get("request"))

    def get_profile_photo_thumb(self, obj):
        if not obj.profile_photo or not self._visible(obj)["profile_photo"]:
            return None
        from .avatar_thumbs import thumb_url

        return thumb_url(obj.profile_photo, self.context.get("request"))

    def get_is_online(self, obj):
        if not self._visible(obj)["online_status"]:
            return None
        from .presence import is_online_now

        return is_online_now(obj)

    def get_last_seen(self, obj):
        # Return a string, like every other DateTimeField: this data is also
        # sent over the Redis channel layer (msgpack), which can't encode a
        # raw datetime and made POST /api/calls/ fail with a 500.
        if not obj.last_seen or not self._visible(obj)["last_seen"]:
            return None
        return serializers.DateTimeField().to_representation(obj.last_seen)

    def get_exi_id(self, obj):
        return obj.exi_id if self._visible(obj).get("exi_id", True) else None

    def get_chosen_exi_id(self, obj):
        return obj.chosen_exi_id if self._visible(obj).get("exi_id", True) else None

    def get_handle(self, obj):
        return obj.public_handle if self._visible(obj).get("exi_id", True) else None

    def get_bio(self, obj):
        return obj.bio if self._visible(obj).get("bio", True) else ""

    def get_identity(self, obj):
        from .business_card import presented_identity

        return presented_identity(self.context.get("request"), obj)


class PublicProfileSerializer(PrivacyMaskedProfileMixin, serializers.ModelSerializer):
    """Public view of a profile, masked according to the owner's privacy settings."""
    live_note = serializers.SerializerMethodField()
    profession = serializers.SerializerMethodField()
    designation = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    about = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "display_name",
            "full_name",
            "profile_photo",
            "profile_photo_thumb",
            "exi_id",
            "chosen_exi_id",
            "handle",
            "is_online",
            "last_seen",
            "bio",
            "about",
            "profession",
            "designation",
            "location",
            "status_message",
            "live_note",
            "is_business",
            "business_name",
            "business_address",
            "business_website",
            "identity",
        ]

    def get_profession(self, obj):
        if not self._visible(obj).get("profession", True):
            return ""
        return _get_profile_profession(obj)

    def get_designation(self, obj):
        return self.get_profession(obj)

    def get_location(self, obj):
        if not self._visible(obj).get("location", True):
            return ""
        return _get_profile_location(obj)

    def get_about(self, obj):
        return self.get_bio(obj)

    def get_live_note(self, obj):
        from .live_notes import get_live_note
        return get_live_note(obj.id)


# ---------- Screen 1: Login ----------

class LoginSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)
    otp = serializers.CharField(max_length=6)

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if not data.get("phone") and data.get("phone_number"):
            data["phone"] = data["phone_number"]
        if not data.get("otp") and data.get("otp_code"):
            data["otp"] = data["otp_code"]
        return super().to_internal_value(data)

    def validate(self, data):
        raw_phone = str(data["phone"]).strip()
        if "@" in raw_phone:
            raise serializers.ValidationError({"phone": "Enter a valid phone number."})
        phone = normalize_phone(raw_phone)
        if len(phone) < 8:
            raise serializers.ValidationError({"phone": "Enter a valid phone number."})

        user = User.objects.filter(phone=phone).first()
        if not user:
            raise serializers.ValidationError({"phone": "No account found with this phone number."})
        if not user.is_active:
            raise serializers.ValidationError({"phone": "This account is disabled."})

        otp_code = str(data["otp"]).strip()
        try:
            otp_obj = OTPVerification.objects.get(email_or_phone=phone)
        except OTPVerification.DoesNotExist:
            raise serializers.ValidationError(
                {"otp": "No OTP found for this phone number. Request an OTP first."}
            )

        if otp_obj.expires_at < timezone.now():
            raise serializers.ValidationError({"otp": "OTP has expired. Request a new OTP."})

        if otp_obj.is_locked:
            raise serializers.ValidationError(
                {"otp": "Too many incorrect attempts. Request a new OTP."}
            )

        if not check_hash(otp_code, otp_obj.otp_code):
            otp_obj.attempts += 1
            otp_obj.save(update_fields=["attempts"])
            raise serializers.ValidationError({"otp": "Invalid OTP."})

        data["phone"] = phone
        data["user"] = user
        data["otp_obj"] = otp_obj
        return data


class ForgotPasswordSerializer(serializers.Serializer):
    email_or_phone = serializers.CharField()

    def save(self):
        user = User.find_by_login(self.validated_data["email_or_phone"])
        # Same response whether or not the account exists, so the endpoint
        # cannot be used to enumerate registered users.
        message = {"detail": "If an account exists, reset instructions were sent."}

        if not user or not user.is_active:
            return message

        identifier = self.validated_data["email_or_phone"].strip()

        # Email → uid + token
        if "@" in identifier and user.email:
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = reset_tokens.make_token(user)
            print(f"[reset email] uid={uid} token={token}")
            if django_settings.DEBUG or getattr(django_settings, "RETURN_DEBUG_OTP", False):
                message["uid"] = uid
                message["token"] = token
            return message

        # Phone → 6-digit OTP (15 min), stored hashed
        code = f"{secrets.randbelow(1_000_000):06d}"
        user.reset_code = make_password(code)
        user.reset_code_expires = timezone.now() + timedelta(minutes=15)
        user.reset_code_attempts = 0
        user.save(
            update_fields=["reset_code", "reset_code_expires", "reset_code_attempts"]
        )
        print(f"[reset phone] code={code}")
        if django_settings.DEBUG or getattr(django_settings, "RETURN_DEBUG_OTP", False):
            message["code"] = code
        return message


class ResetPasswordSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, min_length=8)
    password_confirm = serializers.CharField(write_only=True)

    # email reset
    uid = serializers.CharField(required=False, allow_blank=True)
    token = serializers.CharField(required=False, allow_blank=True)

    # phone reset
    email_or_phone = serializers.CharField(required=False, allow_blank=True)
    code = serializers.CharField(required=False, allow_blank=True)

    def validate(self, data):
        if data["password"] != data["password_confirm"]:
            raise serializers.ValidationError({"password_confirm": "Passwords do not match."})
        validate_password(data["password"])

        uid = data.get("uid") or ""
        token = data.get("token") or ""
        code = data.get("code") or ""
        login = (data.get("email_or_phone") or "").strip()

        if uid and token:
            data["user"] = self._user_from_email_token(uid, token)
        elif login and code:
            data["user"] = self._user_from_phone_code(login, code)
        else:
            raise serializers.ValidationError("Provide uid+token or email_or_phone+code.")

        return data

    def _user_from_email_token(self, uid, token):
        try:
            user = User.objects.get(pk=force_str(urlsafe_base64_decode(uid)))
        except (User.DoesNotExist, ValueError, TypeError, OverflowError):
            raise serializers.ValidationError("Invalid or expired reset link.")
        if not reset_tokens.check_token(user, token):
            raise serializers.ValidationError("Invalid or expired reset link.")
        return user

    def _user_from_phone_code(self, login, code):
        invalid = serializers.ValidationError("Invalid or expired reset code.")

        user = User.find_by_login(login)
        if not user or not user.reset_code or not user.reset_code_expires:
            raise invalid
        if user.reset_code_expires < timezone.now():
            raise invalid
        if user.reset_code_attempts >= MAX_RESET_CODE_ATTEMPTS:
            raise serializers.ValidationError(
                "Too many incorrect codes. Request a new reset code."
            )

        if not check_hash(code, user.reset_code):
            user.reset_code_attempts += 1
            user.save(update_fields=["reset_code_attempts"])
            raise invalid

        return user

    def save(self):
        user = self.validated_data["user"]
        user.set_password(self.validated_data["password"])
        user.reset_code = ""
        user.reset_code_expires = None
        user.reset_code_attempts = 0
        # Force every existing session to re-authenticate with the new password.
        user.token_version += 1
        user.save(
            update_fields=[
                "password",
                "reset_code",
                "reset_code_expires",
                "reset_code_attempts",
                "token_version",
            ]
        )
        return user


# ---------- Screen 2: Registration ----------

class RegisterSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)
    full_name = serializers.CharField(max_length=100)
    display_name = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True, default=None)
    password = serializers.CharField(
        write_only=True, required=False, allow_blank=True, allow_null=True, default=None
    )
    password_confirm = serializers.CharField(
        write_only=True, required=False, allow_blank=True, allow_null=True, default=None
    )
    designation = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    profession = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    about = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    bio = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if not data.get("phone"):
            if data.get("phone_number"):
                data["phone"] = data["phone_number"]
            elif data.get("email_or_phone") and "@" not in str(data["email_or_phone"]):
                data["phone"] = data["email_or_phone"]
        return super().to_internal_value(data)

    def validate_phone(self, value):
        phone = normalize_phone(value)
        if len(phone) < 8:
            raise serializers.ValidationError("Enter a valid phone number.")
        if User.objects.filter(phone=phone).exists():
            raise serializers.ValidationError("Phone already registered.")
        return phone

    def validate_email(self, value):
        if not value or not str(value).strip():
            return None
        email = str(value).strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("Email already registered.")
        return email

    def validate_full_name(self, value):
        value = (value or "").strip()
        if len(value) < 2:
            raise serializers.ValidationError("Enter your full name.")
        return value

    def validate(self, data):
        password = data.get("password") or None
        password_confirm = data.get("password_confirm") or None

        if password_confirm and not password:
            raise serializers.ValidationError(
                {"password": "Password is required when password_confirm is provided."}
            )
        if password:
            if len(password) < 8:
                raise serializers.ValidationError(
                    {"password": "Ensure this field has at least 8 characters."}
                )
            if password_confirm is not None and password != password_confirm:
                raise serializers.ValidationError({"password_confirm": "Passwords do not match."})
            validate_password(password)
        data["password"] = password

        phone = data["phone"]
        try:
            otp_obj = OTPVerification.objects.get(email_or_phone=phone)
        except OTPVerification.DoesNotExist:
            raise serializers.ValidationError(
                {"phone": "Please verify OTP before registering."}
            )
        if not otp_obj.is_verified:
            raise serializers.ValidationError(
                {"phone": "Please verify OTP before registering."}
            )
        if otp_obj.expires_at < timezone.now():
            raise serializers.ValidationError(
                {"phone": "OTP verification expired. Request a new OTP."}
            )

        data["profession"] = (data.get("designation") or data.get("profession") or "").strip()[:100]
        data["bio"] = (data.get("about") or data.get("bio") or "").strip()[:160]
        full_name = data.get("full_name", "")
        data["display_name"] = ((data.get("display_name") or "").strip() or full_name)[:50]
        data["otp_obj"] = otp_obj
        return data

    def create(self, data):
        from .user_preferences import update_section_preferences

        phone = data["phone"]
        username = phone if not User.objects.filter(username=phone).exists() else f"{phone}_{secrets.token_hex(2)}"
        user = User(
            email=data.get("email"),
            phone=phone,
            full_name=data.get("full_name", ""),
            display_name=data.get("display_name", ""),
            bio=data.get("bio", ""),
            username=username,
        )
        if data.get("password"):
            user.set_password(data["password"])
        else:
            user.set_unusable_password()
        user.save()

        profession = data.get("profession", "")
        if profession:
            update_section_preferences(
                user.id,
                "profile",
                {"profession": profession, "designation": profession},
            )

        data["otp_obj"].delete()
        return user


# ---------- Screen 3: Profile Setup ----------

class ProfileSetupSerializer(serializers.ModelSerializer):
    display_name = serializers.CharField(max_length=50, required=True)
    is_online = serializers.BooleanField(required=False, default=True)

    class Meta:
        model = User
        fields = ["display_name", "profile_photo", "is_online"]

    def validate_display_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Display name is required.")
        return value

    def update(self, user, data):
        user.display_name = data["display_name"]
        if "profile_photo" in data:
            user.profile_photo = data["profile_photo"]
        user.is_online = data.get("is_online", True)
        user.last_seen = timezone.now()
        user.profile_setup_complete = True
        user.save()
        return user


# ---------- Edit profile later ----------

class ProfileUpdateSerializer(serializers.ModelSerializer):
    profession = serializers.CharField(max_length=100, required=False, allow_blank=True, write_only=True)
    designation = serializers.CharField(max_length=100, required=False, allow_blank=True, write_only=True)

    class Meta:
        model = User
        fields = [
            "username",
            "phone",
            "full_name",
            "display_name",
            "profile_photo",
            "bio",
            "profession",
            "designation",
            "status_message",
            "is_business",
            "business_name",
            "business_address",
            "business_website",
        ]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if "about" in data and "bio" not in data:
            data["bio"] = data["about"]
        return super().to_internal_value(data)

    def update(self, instance, validated_data):
        has_prof = False
        prof_val = ""
        if "designation" in validated_data:
            prof_val = validated_data.pop("designation")
            has_prof = True
        if "profession" in validated_data:
            prof_val = validated_data.pop("profession")
            has_prof = True

        if validated_data.get("is_business") and not instance.is_business:
            from .business_card import start_unverified
            start_unverified(instance)
        user = super().update(instance, validated_data)
        if has_prof:
            from .user_preferences import update_section_preferences
            clean_prof = str(prof_val or "").strip()[:100]
            update_section_preferences(
                user.id,
                "profile",
                {"profession": clean_prof, "designation": clean_prof},
            )
        from chats.utils import broadcast_profile_updated

        broadcast_profile_updated(user)
        return user

    def validate_is_business(self, value):
        if value and not getattr(self.instance, "is_business", False):
            from adminpanel.services import SWITCHED_OFF, app_settings
            if not app_settings()["business_registration_enabled"]:
                raise serializers.ValidationError(SWITCHED_OFF["business_registration_enabled"])
        return value

    def validate_username(self, value):
        if not value:
            return value
        value = value.strip().lower()
        if not re.match(r"^[a-zA-Z0-9_]{3,30}$", value):
            raise serializers.ValidationError(
                "Username must be 3-30 characters and contain only letters, numbers, and underscores."
            )
        user = self.instance
        if User.objects.filter(username__iexact=value).exclude(id=getattr(user, "id", None)).exists():
            raise serializers.ValidationError("This username is already taken.")
        return value

    def validate_phone(self, value):
        if not value:
            return value
        normalized = normalize_phone(value)
        if len(normalized) < 8:
            raise serializers.ValidationError("Enter a valid phone number.")
        user = self.instance
        if User.objects.filter(phone=normalized).exclude(id=getattr(user, "id", None)).exists():
            raise serializers.ValidationError("This phone number is already registered.")
        return normalized

    def validate_display_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Display name cannot be empty.")
        return value


# ---------- Account: Username Management ----------

class UsernameCheckSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=30)

    def validate_username(self, value):
        value = value.strip().lower()
        if not re.match(r"^[a-zA-Z0-9_]{3,30}$", value):
            raise serializers.ValidationError(
                "Username must be 3-30 characters and contain only letters, numbers, and underscores."
            )
        request = self.context.get("request")
        current_user_id = request.user.id if request and request.user.is_authenticated else None
        is_taken = User.objects.filter(username__iexact=value).exclude(id=current_user_id).exists()
        return value

    def to_representation(self, instance):
        username = self.validated_data.get("username", "")
        request = self.context.get("request")
        current_user_id = request.user.id if request and request.user.is_authenticated else None
        is_taken = User.objects.filter(username__iexact=username).exclude(id=current_user_id).exists()
        return {
            "username": username,
            "available": not is_taken,
        }


class UsernameUpdateSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=30)

    def validate_username(self, value):
        value = value.strip().lower()
        if not re.match(r"^[a-zA-Z0-9_]{3,30}$", value):
            raise serializers.ValidationError(
                "Username must be 3-30 characters and contain only letters, numbers, and underscores."
            )
        request = self.context.get("request")
        current_user = request.user if request else None
        if User.objects.filter(username__iexact=value).exclude(id=getattr(current_user, "id", None)).exists():
            raise serializers.ValidationError("This username is already taken.")
        return value

    def save(self):
        user = self.context["request"].user
        user.username = self.validated_data["username"]
        user.save(update_fields=["username"])
        return user


# ---------- Account: Phone Number Management ----------

class PhoneChangeRequestSerializer(serializers.Serializer):
    new_phone = serializers.CharField(max_length=20)

    def validate_new_phone(self, value):
        phone = normalize_phone(value)
        if len(phone) < 8:
            raise serializers.ValidationError("Enter a valid phone number.")
        request = self.context.get("request")
        current_user = request.user if request else None
        if User.objects.filter(phone=phone).exclude(id=getattr(current_user, "id", None)).exists():
            raise serializers.ValidationError("Phone number already registered to another account.")
        return phone

    def save(self):
        phone = self.validated_data["new_phone"]
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires = timezone.now() + timedelta(minutes=10)
        OTPVerification.objects.update_or_create(
            email_or_phone=phone,
            defaults={
                "otp_code": make_password(code),
                "expires_at": expires,
                "is_verified": False,
                "attempts": 0,
            },
        )
        print(f"[phone change OTP] phone={phone} code={code}")
        response_data = {"detail": "Verification code sent to new phone number."}
        if django_settings.DEBUG or getattr(django_settings, "RETURN_DEBUG_OTP", False):
            response_data["code"] = code
        return response_data


class PhoneChangeVerifySerializer(serializers.Serializer):
    new_phone = serializers.CharField(max_length=20)
    otp_code = serializers.CharField(max_length=6)

    def validate(self, data):
        phone = normalize_phone(data["new_phone"])
        code = str(data["otp_code"]).strip()
        data["new_phone"] = phone

        try:
            otp_obj = OTPVerification.objects.get(email_or_phone=phone)
        except OTPVerification.DoesNotExist:
            raise serializers.ValidationError({"otp_code": "No verification requested for this phone number."})

        if otp_obj.expires_at < timezone.now():
            raise serializers.ValidationError({"otp_code": "Verification code has expired."})

        if not check_hash(code, otp_obj.otp_code):
            otp_obj.attempts += 1
            otp_obj.save(update_fields=["attempts"])
            raise serializers.ValidationError({"otp_code": "Invalid verification code."})

        data["otp_obj"] = otp_obj
        return data

    def save(self):
        user = self.context["request"].user
        phone = self.validated_data["new_phone"]
        user.phone = phone
        user.save(update_fields=["phone"])
        self.validated_data["otp_obj"].delete()
        return user


class ChangePhoneSerializer(serializers.Serializer):
    new_phone = serializers.CharField(max_length=20)
    password = serializers.CharField(write_only=True, required=False)

    def validate(self, data):
        phone = normalize_phone(data["new_phone"])
        if len(phone) < 8:
            raise serializers.ValidationError({"new_phone": "Enter a valid phone number."})
        user = self.context["request"].user
        if User.objects.filter(phone=phone).exclude(id=user.id).exists():
            raise serializers.ValidationError({"new_phone": "Phone number already in use."})
        
        password = data.get("password")
        if password and not user.check_password(password):
            raise serializers.ValidationError({"password": "Password is incorrect."})
            
        data["new_phone"] = phone
        return data

    def save(self):
        user = self.context["request"].user
        user.phone = self.validated_data["new_phone"]
        user.save(update_fields=["phone"])
        return user


class OnlineStatusSerializer(serializers.Serializer):
    is_online = serializers.BooleanField()


# ---------- OTP Verification ----------

class SendOTPSerializer(serializers.Serializer):
    email_or_phone = serializers.CharField(max_length=255)
    purpose = serializers.ChoiceField(choices=["register", "login"], required=False, default="register")

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if not data.get("email_or_phone"):
            data["email_or_phone"] = data.get("phone") or data.get("phone_number") or data.get("email") or ""
        if not data.get("purpose"):
            alias_purpose = data.get("type") or data.get("flow")
            if alias_purpose in ("register", "login"):
                data["purpose"] = alias_purpose
        return super().to_internal_value(data)

    def validate(self, data):
        purpose = data.get("purpose", "register")
        email, phone = split_email_or_phone(data["email_or_phone"])
        identifier = email or phone
        data["email_or_phone"] = identifier

        if purpose == "login":
            if email or not phone:
                raise serializers.ValidationError({"phone": "Enter a valid phone number for login OTP."})
            user = User.objects.filter(phone=phone).first()
            if not user:
                raise serializers.ValidationError({"phone": "No account found with this phone number."})
            if not user.is_active:
                raise serializers.ValidationError({"phone": "This account is disabled."})
            return data

        # Registration flow: reject if already registered
        if email and User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError({"email_or_phone": "Email already registered."})
        if phone and User.objects.filter(phone=phone).exists():
            raise serializers.ValidationError({"email_or_phone": "Phone already registered."})

        return data

    def save(self):
        identifier = self.validated_data["email_or_phone"]
        code = f"{secrets.randbelow(1_000_000):06d}"
        expires = timezone.now() + timedelta(minutes=10)

        OTPVerification.objects.update_or_create(
            email_or_phone=identifier,
            defaults={
                "otp_code": make_password(code),
                "expires_at": expires,
                "is_verified": False,
                "attempts": 0,
            },
        )

        # In production, send via SMS/Email here
        print(f"[Send OTP] To {identifier}: {code}")

        response = {"detail": "OTP sent successfully."}
        if django_settings.DEBUG or getattr(django_settings, "RETURN_DEBUG_OTP", False):
            response["otp_code"] = code
        return response


class VerifyOTPSerializer(serializers.Serializer):
    email_or_phone = serializers.CharField(max_length=255)
    otp_code = serializers.CharField(max_length=6)

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if not data.get("email_or_phone"):
            data["email_or_phone"] = data.get("phone") or data.get("phone_number") or data.get("email") or ""
        return super().to_internal_value(data)

    def validate(self, data):
        email, phone = split_email_or_phone(data["email_or_phone"])
        identifier = email or phone

        try:
            otp_obj = OTPVerification.objects.get(email_or_phone=identifier)
        except OTPVerification.DoesNotExist:
            raise serializers.ValidationError("No OTP found for this email/phone.")

        if otp_obj.expires_at < timezone.now():
            raise serializers.ValidationError("OTP has expired.")

        if otp_obj.is_locked:
            raise serializers.ValidationError(
                "Too many incorrect attempts. Request a new OTP."
            )

        if not check_hash(data["otp_code"], otp_obj.otp_code):
            otp_obj.attempts += 1
            otp_obj.save(update_fields=["attempts"])
            raise serializers.ValidationError("Invalid OTP.")

        data["otp_obj"] = otp_obj
        return data

    def save(self):
        otp_obj = self.validated_data["otp_obj"]
        otp_obj.is_verified = True
        otp_obj.attempts = 0
        otp_obj.save(update_fields=["is_verified", "attempts"])
        return {"detail": "OTP verified successfully."}


# --- Appended from security_serializers.py ---

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers

from .models import AdminActivityLog, BlockedUser, UserDevice, UserPrivacySettings

User = get_user_model()


class DeviceRegisterSerializer(serializers.Serializer):
    device_id = serializers.CharField(max_length=64)
    device_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    platform = serializers.ChoiceField(
        choices=['ios', 'android', 'web', 'desktop', 'unknown'],
        default='unknown',
    )
    push_token = serializers.CharField(max_length=512, required=False, allow_blank=True)
    voip_token = serializers.CharField(max_length=256, required=False, allow_blank=True)
    app_version = serializers.CharField(max_length=32, required=False, allow_blank=True)
    rich_push = serializers.BooleanField(required=False)


class DeviceSerializer(serializers.ModelSerializer):
    is_current = serializers.SerializerMethodField()
    is_primary = serializers.SerializerMethodField()
    has_encryption_keys = serializers.BooleanField(source='supports_e2ee', read_only=True)

    class Meta:
        model = UserDevice
        fields = [
            'id', 'device_id', 'device_name', 'platform', 'app_version',
            'ip_address', 'is_active', 'is_current', 'is_primary', 'has_encryption_keys',
            'keys_updated_at', 'last_active', 'created_at',
        ]
        read_only_fields = fields

    def get_is_current(self, obj):
        current_id = self.context.get('current_device_id')
        return bool(current_id and obj.device_id == current_id)

    def get_is_primary(self, obj):
        primary_id = self.context.get('primary_device_id')
        if primary_id:
            return obj.device_id == primary_id
        first_active = (
            UserDevice.objects.filter(user_id=obj.user_id, is_active=True)
            .order_by('created_at', 'id')
            .values_list('device_id', flat=True)
            .first()
        )
        return bool(first_active and obj.device_id == first_active)


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=8)
    new_password_confirm = serializers.CharField(write_only=True)

    def validate(self, data):
        user = self.context['request'].user
        if not user.check_password(data['current_password']):
            raise serializers.ValidationError({'current_password': 'Current password is incorrect.'})
        if data['new_password'] != data['new_password_confirm']:
            raise serializers.ValidationError({'new_password_confirm': 'Passwords do not match.'})
        validate_password(data['new_password'], user=user)
        return data

    def save(self):
        user = self.context['request'].user
        user.set_password(self.validated_data['new_password'])
        user.revoke_all_sessions()
        user.save(update_fields=['password', 'token_version'])
        return user


class PrivacySettingsSerializer(serializers.ModelSerializer):
    show_typing_status = serializers.BooleanField(required=False)
    # Aliases
    last_seen_visibility = serializers.CharField(required=False, write_only=True)
    online_status_visibility = serializers.CharField(required=False, write_only=True)
    profile_photo_visibility = serializers.CharField(required=False, write_only=True)
    typing_indicator_enabled = serializers.BooleanField(required=False, write_only=True)
    read_receipts = serializers.BooleanField(required=False, write_only=True)

    class Meta:
        model = UserPrivacySettings
        fields = [
            'show_last_seen',
            'show_online_status',
            'show_profile_photo',
            'allow_calls_from',
            'allow_messages_from',
            'read_receipts_enabled',
            'show_typing_status',
            'searchable',
            'push_notifications_enabled',
            'in_app_notifications_enabled',
            'updated_at',
            # Aliases
            'last_seen_visibility',
            'online_status_visibility',
            'profile_photo_visibility',
            'typing_indicator_enabled',
            'read_receipts',
        ]
        read_only_fields = ['updated_at']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from .utils import get_typing_privacy
        ret['show_typing_status'] = get_typing_privacy(instance.user)
        ret['last_seen_visibility'] = 'everyone' if instance.show_last_seen else 'nobody'
        ret['online_status_visibility'] = 'everyone' if instance.show_online_status else 'nobody'
        ret['profile_photo_visibility'] = 'everyone' if instance.show_profile_photo else 'nobody'
        ret['typing_indicator_enabled'] = ret['show_typing_status']
        ret['read_receipts'] = instance.read_receipts_enabled
        return ret

    def to_internal_value(self, data):
        data_copy = data.copy() if hasattr(data, 'copy') else dict(data)

        if 'last_seen_visibility' in data_copy:
            val = str(data_copy['last_seen_visibility']).lower()
            data_copy['show_last_seen'] = val in ('everyone', 'true', '1')
        elif 'show_last_seen' in data_copy and isinstance(data_copy['show_last_seen'], str):
            val = data_copy['show_last_seen'].lower()
            data_copy['show_last_seen'] = val in ('everyone', 'true', '1')

        if 'online_status_visibility' in data_copy:
            val = str(data_copy['online_status_visibility']).lower()
            data_copy['show_online_status'] = val in ('everyone', 'true', '1')
        elif 'show_online_status' in data_copy and isinstance(data_copy['show_online_status'], str):
            val = data_copy['show_online_status'].lower()
            data_copy['show_online_status'] = val in ('everyone', 'true', '1')

        if 'profile_photo_visibility' in data_copy:
            val = str(data_copy['profile_photo_visibility']).lower()
            data_copy['show_profile_photo'] = val in ('everyone', 'true', '1')
        elif 'show_profile_photo' in data_copy and isinstance(data_copy['show_profile_photo'], str):
            val = data_copy['show_profile_photo'].lower()
            data_copy['show_profile_photo'] = val in ('everyone', 'true', '1')

        if 'read_receipts' in data_copy and 'read_receipts_enabled' not in data_copy:
            data_copy['read_receipts_enabled'] = data_copy['read_receipts']

        if 'typing_indicator_enabled' in data_copy and 'show_typing_status' not in data_copy:
            data_copy['show_typing_status'] = data_copy['typing_indicator_enabled']

        return super().to_internal_value(data_copy)

    def update(self, instance, validated_data):
        from .utils import set_typing_privacy
        if 'show_typing_status' in validated_data:
            set_typing_privacy(instance.user, validated_data.pop('show_typing_status'))
        validated_data.pop('last_seen_visibility', None)
        validated_data.pop('online_status_visibility', None)
        validated_data.pop('profile_photo_visibility', None)
        validated_data.pop('typing_indicator_enabled', None)
        validated_data.pop('read_receipts', None)
        return super().update(instance, validated_data)


# ---------- End-to-end encryption key bundles ----------

class OneTimePreKeySerializer(serializers.Serializer):
    key_id = serializers.IntegerField(min_value=0)
    public_key = serializers.CharField(max_length=1024)


class DeviceKeyUploadSerializer(serializers.Serializer):
    device_id = serializers.CharField(max_length=64)
    registration_id = serializers.IntegerField(min_value=0)
    identity_key = serializers.CharField(max_length=1024)
    signed_prekey_id = serializers.IntegerField(min_value=0)
    signed_prekey = serializers.CharField(max_length=1024)
    signed_prekey_signature = serializers.CharField(max_length=1024)
    one_time_prekeys = OneTimePreKeySerializer(many=True, required=False)

    def validate_one_time_prekeys(self, value):
        if len(value) > 100:
            raise serializers.ValidationError('Upload at most 100 one-time prekeys.')
        key_ids = [item['key_id'] for item in value]
        if len(key_ids) != len(set(key_ids)):
            raise serializers.ValidationError('Duplicate key_id values.')
        return value

    def validate_device_id(self, value):
        request = self.context['request']
        try:
            device = UserDevice.objects.get(user=request.user, device_id=value)
        except UserDevice.DoesNotExist:
            raise serializers.ValidationError('Register this device before uploading keys.')
        self.context['device'] = device
        return value


class BlockUserSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(required=False)
    exi_id = serializers.CharField(required=False)
    username = serializers.CharField(required=False)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate(self, data):
        request = self.context.get('request')
        user_id = data.get('user_id')
        exi_id = data.get('exi_id')
        username = data.get('username')

        blocked = None
        if user_id:
            blocked = User.objects.filter(id=user_id).first()
        elif exi_id:
            blocked = User.objects.filter(exi_id=exi_id).first()
        elif username:
            blocked = User.objects.filter(username__iexact=username).first()

        if not blocked:
            raise serializers.ValidationError('User not found.')
        if request and blocked.id == request.user.id:
            raise serializers.ValidationError('You cannot block yourself.')
        self.context['blocked_user'] = blocked
        data['blocked_user'] = blocked
        return data


class BlockedUserSerializer(serializers.ModelSerializer):
    blocked = serializers.SerializerMethodField()

    class Meta:
        model = BlockedUser
        fields = ['id', 'blocked', 'reason', 'created_at']

    def get_blocked(self, obj):
        from .serializers import PublicProfileSerializer
        return PublicProfileSerializer(obj.blocked).data


class DeleteAccountSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    confirmation = serializers.CharField(required=True)

    def validate(self, data):
        if data.get('confirmation', '').strip().upper() != 'DELETE':
            raise serializers.ValidationError({'confirmation': 'Type DELETE to confirm.'})
        user = self.context['request'].user
        if user.has_usable_password():
            pwd = data.get('password')
            if not pwd:
                raise serializers.ValidationError({'password': 'Password is required to confirm account deletion.'})
            if not user.check_password(pwd):
                raise serializers.ValidationError({'password': 'Password is incorrect.'})
        return data


# --- Appended: Module 10 Admin panel serializers ---


class AdminUserListSerializer(serializers.ModelSerializer):
    reports_received_count = serializers.IntegerField(read_only=True, required=False)
    reports_filed_count = serializers.IntegerField(read_only=True, required=False)
    admin_role = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id',
            'exi_id',
            'email',
            'phone',
            'username',
            'full_name',
            'display_name',
            'is_active',
            'is_staff',
            'is_superuser',
            'admin_role',
            'is_online',
            'is_business',
            'profile_setup_complete',
            'last_seen',
            'last_login',
            'date_joined',
            'reports_received_count',
            'reports_filed_count',
        ]
        read_only_fields = fields

    def get_admin_role(self, obj):
        from .admin_roles import role_of

        return role_of(obj)


class AdminUserDetailSerializer(AdminUserListSerializer):
    active_devices = serializers.SerializerMethodField()
    message_count = serializers.SerializerMethodField()
    call_count = serializers.SerializerMethodField()

    class Meta(AdminUserListSerializer.Meta):
        fields = AdminUserListSerializer.Meta.fields + [
            'bio',
            'status_message',
            'business_name',
            'business_address',
            'business_website',
            'active_devices',
            'message_count',
            'call_count',
            'token_version',
        ]

    def get_active_devices(self, obj):
        return obj.devices.filter(is_active=True).count()

    def get_message_count(self, obj):
        return obj.messages_sent.count()

    def get_call_count(self, obj):
        from django.db.models import Q
        from chats.models import Call

        return Call.objects.filter(Q(caller=obj) | Q(callee=obj)).count()


class AdminUserUpdateSerializer(serializers.Serializer):
    display_name = serializers.CharField(required=False, allow_blank=True, max_length=50)
    full_name = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def validate(self, data):
        if 'is_staff' in self.initial_data:
            raise serializers.ValidationError(
                {'is_staff': 'Staff access is given with PUT /api/admin/staff/<id>/role/.'}
            )
        if 'is_active' in self.initial_data:
            raise serializers.ValidationError(
                {'is_active': 'Use /api/admin/users/<id>/ban/ or /unban/.'}
            )
        return data


class AdminActivityLogSerializer(serializers.ModelSerializer):
    actor_exi_id = serializers.CharField(source='actor.exi_id', read_only=True, allow_null=True)
    actor_display_name = serializers.CharField(
        source='actor.display_name', read_only=True, allow_null=True
    )
    target_user_exi_id = serializers.CharField(
        source='target_user.exi_id', read_only=True, allow_null=True
    )

    class Meta:
        model = AdminActivityLog
        fields = [
            'id',
            'actor',
            'actor_exi_id',
            'actor_display_name',
            'action',
            'target_user',
            'target_user_exi_id',
            'target_type',
            'target_id',
            'summary',
            'metadata',
            'ip_address',
            'created_at',
        ]
        read_only_fields = fields


class AdminReportSerializer(serializers.Serializer):
    """Read-only report payload for staff review."""

    id = serializers.UUIDField()
    reason = serializers.CharField()
    notes = serializers.CharField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()
    conversation = serializers.UUIDField(source='conversation_id', allow_null=True)
    reporter = serializers.SerializerMethodField()
    reported_user = serializers.SerializerMethodField()

    def get_reporter(self, obj):
        return {
            'id': obj.reporter_id,
            'exi_id': obj.reporter.exi_id,
            'display_name': obj.reporter.display_name,
            'email': obj.reporter.email,
        }

    def get_reported_user(self, obj):
        return {
            'id': obj.reported_user_id,
            'exi_id': obj.reported_user.exi_id,
            'display_name': obj.reported_user.display_name,
            'email': obj.reported_user.email,
            'is_active': obj.reported_user.is_active,
        }
