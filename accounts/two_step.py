"""Two-step verification: a 6-digit PIN asked for after the SMS code at login,
so holding the number (a swapped SIM) isn't enough to take the account.

A forgotten PIN can be dropped at login after RESET_WAIT. Every logged-in
device is told when that is asked for and can stop it, and entering the right
PIN anywhere stops it too.
"""
import hashlib
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from .models import TwoStepPin

MAX_ATTEMPTS = 5
LOCK = timedelta(minutes=15)
RESET_WAIT = timedelta(days=7)
# How long after RESET_WAIT the reset can be used before it lapses.
RESET_OPEN = timedelta(days=7)

_LEGACY = "legacy-sha256$"


def is_valid_pin(pin):
    return len(pin) == 6 and pin.isascii() and pin.isdigit()


def get_two_step(user):
    """The user's TwoStepPin, or None when two-step verification is off."""
    row = TwoStepPin.objects.filter(user=user).first()
    return row or _import_from_preferences(user)


def _import_from_preferences(user):
    """PINs used to live in the preferences file: move one over."""
    from .user_preferences import get_section_preferences, update_section_preferences

    prefs = get_section_preferences(user.id, "security") or {}
    old = prefs.get("two_step_pin_hash")
    if not old or not prefs.get("two_step_enabled"):
        return None
    row, _ = TwoStepPin.objects.get_or_create(
        user=user, defaults={"pin_hash": _LEGACY + old, "changed_at": timezone.now()}
    )
    update_section_preferences(
        user.id,
        "security",
        {"two_step_pin_hash": "", "two_step_enabled": False, "two_step_verification": False},
    )
    return row


def _matches(row, pin):
    if row.pin_hash.startswith(_LEGACY):
        digest = hashlib.sha256(f"2sv:{row.user_id}:{pin}".encode()).hexdigest()
        return row.pin_hash == _LEGACY + digest
    return check_password(pin, row.pin_hash)


def set_pin(user, pin):
    TwoStepPin.objects.update_or_create(
        user=user,
        defaults={
            "pin_hash": make_password(pin),
            "changed_at": timezone.now(),
            "failed_attempts": 0,
            "locked_until": None,
            "reset_at": None,
        },
    )


def pending_reset(row):
    """When the PIN can be dropped, or None when no reset is under way."""
    if row is None or row.reset_at is None:
        return None
    return row.reset_at if timezone.now() < row.reset_at + RESET_OPEN else None


def _refuse(row, detail, code=status.HTTP_403_FORBIDDEN, **extra):
    reset_at = pending_reset(row)
    return Response(
        {
            "detail": detail,
            "two_step_required": True,
            "two_step_reset_at": reset_at.isoformat() if reset_at else None,
            **extra,
        },
        status=code,
    )


def check_pin(user, pin):
    """None when [pin] is right (or two-step verification is off), otherwise
    the response refusing it. Wrong PINs count, and lock it for a while."""
    if get_two_step(user) is None:
        return None
    pin = str(pin or "").strip()
    with transaction.atomic():
        row = TwoStepPin.objects.select_for_update().filter(user=user).first()
        if row is None:
            return None
        if not pin:
            return _refuse(row, "Two-step verification PIN required.")
        now = timezone.now()
        if row.locked_until and now < row.locked_until:
            wait = int((row.locked_until - now).total_seconds()) + 1
            return _refuse(
                row,
                f"Too many incorrect PINs. Try again in {-(-wait // 60)} min.",
                status.HTTP_429_TOO_MANY_REQUESTS,
                retry_after=wait,
            )
        if _matches(row, pin):
            row.failed_attempts = 0
            row.locked_until = None
            row.reset_at = None
            if row.pin_hash.startswith(_LEGACY):
                row.pin_hash = make_password(pin)
            row.save()
            return None
        row.failed_attempts += 1
        left = MAX_ATTEMPTS - row.failed_attempts
        if left <= 0:
            row.failed_attempts = 0
            row.locked_until = now + LOCK
        row.save()
        if left <= 0:
            return _refuse(
                row,
                f"Too many incorrect PINs. Try again in {int(LOCK.total_seconds() // 60)} min.",
                status.HTTP_429_TOO_MANY_REQUESTS,
                retry_after=int(LOCK.total_seconds()),
            )
        return _refuse(
            row, f"Incorrect PIN. {left} {'attempt' if left == 1 else 'attempts'} left."
        )


def check_login(user, data):
    """The second step of a login whose first step (the SMS code, Google) has
    passed: None to let it in, otherwise the response asking for the PIN.
    `two_step_reset` in [data] is "Forgot PIN?"."""
    from .utils import send_security_alert

    row = get_two_step(user)
    if row is None:
        return None
    reset_at = pending_reset(row)
    if reset_at and timezone.now() >= reset_at:
        row.delete()
        send_security_alert(
            user,
            "two_step_change_alert",
            "Two-step verification turned off",
            "The PIN was reset after the waiting period. Turn it on again in Settings.",
            always=True,
        )
        return None
    if str(data.get("two_step_reset") or "").lower() in ("true", "1"):
        if reset_at is None:
            row.reset_at = timezone.now() + RESET_WAIT
            row.save(update_fields=["reset_at"])
            send_security_alert(
                user,
                "two_step_change_alert",
                "PIN reset requested",
                "Someone logging in to your account asked to reset its PIN. If it wasn't "
                "you, open Settings > Security > Two-Step Verification and keep your PIN.",
                always=True,
            )
        return _refuse(row, "Your PIN can be reset after the waiting period.")
    return check_pin(user, data.get("two_step_pin") or data.get("pin"))
