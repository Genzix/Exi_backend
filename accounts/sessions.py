"""Login sessions, one per device.

An account can be logged in on many devices at once. Each login starts a
session on its `UserDevice` (`session_id`), and the JWTs carry it as `sid`, so
one device can be logged out without touching the others. `token_version` is
still the account-wide switch that ends everything (ban, deactivate,
"log out everywhere").

Tokens issued before this have no `sid`. They keep working, and are tied to
their device the next time the app refreshes them with its `device_id`.
"""
import logging
import secrets
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from .models import UserDevice
from .presence import mark_offline, mark_online

logger = logging.getLogger(__name__)

# A device in the foreground refreshes `online_at` over its socket; one that
# went quiet (killed, no signal) stops counting as online after this.
ONLINE_WINDOW = timedelta(seconds=150)
ONLINE_REFRESH = timedelta(seconds=60)
# How long a dropped socket has to reconnect before the device is offline, so
# a network switch doesn't flicker.
DROP_GRACE_SECONDS = 8
# Outlives the app's pings (every 25 s), which renew it.
SOCKET_OWNER_TTL = 90


def start_session(device):
    """A new login on [device]; tokens from its earlier login stop working."""
    device.session_id = secrets.token_hex(16)
    device.save(update_fields=["session_id"])
    return device


def session_is_live(user, claims):
    """Whether a token with [claims] still belongs to a logged-in session."""
    if claims.get("token_version", 0) != user.token_version:
        return False
    sid = claims.get("sid")
    if not sid:
        return True  # Issued before per-device sessions, or no device_id.
    return UserDevice.objects.filter(user=user, session_id=sid, is_active=True).exists()


def device_for_claims(user, claims):
    sid = claims.get("sid") if claims else None
    if not sid:
        return None
    return UserDevice.objects.filter(user=user, session_id=sid).first()


def current_device(request, device_id=None):
    """The device making [request]: from its token, else the [device_id] it
    names (tokens without a session)."""
    claims = getattr(request, "auth", None)
    device = device_for_claims(request.user, claims if hasattr(claims, "get") else None)
    if device is None and device_id:
        device = UserDevice.objects.filter(user=request.user, device_id=str(device_id)).first()
    return device


def was_logged_out(user, device_id):
    """[device_id] was logged out or removed. (An inactive row with no session
    is only a leftover from before sessions existed.)"""
    return (
        UserDevice.objects.filter(user=user, device_id=device_id, is_active=False)
        .exclude(session_id="")
        .exists()
    )


def end_sessions(devices):
    """Log out [devices] (a queryset) and stop their pushes. Returns how many."""
    count = 0
    for device in devices:
        device.is_active = False
        device.push_token = ""
        device.voip_token = ""
        device.online_at = None
        # Marks a device that never had a session as logged out, too.
        device.session_id = device.session_id or secrets.token_hex(16)
        device.save(
            update_fields=["is_active", "push_token", "voip_token", "online_at", "session_id"]
        )
        count += 1
    return count


def close_ended_sockets(user_id, keep_sid=None):
    """Have every open socket of the user check its session, and close (4001)
    if it has ended. [keep_sid] stays open: it is being handed new tokens."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is not None:
            async_to_sync(channel_layer.group_send)(
                f"user_session_{user_id}",
                {"type": "session_revoked", "keep_sid": keep_sid or ""},
            )
    except Exception:
        logger.exception("could not close ended sockets of user %s", user_id)


# ---------- Online status across devices ----------

def _devices_in_use(user_id):
    return UserDevice.objects.filter(
        user_id=user_id, is_active=True, online_at__gte=timezone.now() - ONLINE_WINDOW
    )


def set_device_online(user, device, online):
    """[device] came to the foreground or left it. The person is offline only
    once none of their devices is in use."""
    if device is not None:
        UserDevice.objects.filter(pk=device.pk).update(
            online_at=timezone.now() if online else None,
            last_active=timezone.now(),
        )
    # Through presence.py, so the people who chat with them see the change
    # at once (a `presence_update` push), not on their next inbox load.
    if online:
        mark_online(user.id)
    else:
        others = _devices_in_use(user.id)
        if device is not None:
            others = others.exclude(pk=device.pk)
        if not others.exists():
            mark_offline(user.id)
    user.refresh_from_db(fields=["is_online", "last_seen"])


def _socket_owner_key(sid):
    return f"presence_socket:{sid}"


def keep_device_online(user_id, sid, channel_name=None):
    """The device's socket is alive: if it is in the foreground, it still is.
    Also brings back a device [device_dropped] gave up on."""
    if not sid:
        return
    if channel_name:
        cache.set(_socket_owner_key(sid), channel_name, SOCKET_OWNER_TTL)
    now = timezone.now()
    kept = UserDevice.objects.filter(
        user_id=user_id, session_id=sid, is_active=True, online_at__lt=now - ONLINE_REFRESH
    ).update(online_at=now, last_active=now)
    if kept:
        mark_online(user_id)


def device_dropped(user_id, sid, channel_name, at):
    """The device's socket closed at [at] and [DROP_GRACE_SECONDS] passed.
    Unless it reconnected, it is gone (app killed, no signal) without having
    said so: offline now, not when its status goes stale."""
    if not sid or cache.get(_socket_owner_key(sid)) not in (None, channel_name):
        return
    # Stale rather than null: null means it left the foreground itself, while
    # this one counts as online again as soon as its socket is back.
    gone = UserDevice.objects.filter(
        user_id=user_id, session_id=sid, online_at__isnull=False
    ).update(online_at=at - ONLINE_WINDOW)
    if gone and not _devices_in_use(user_id).exists():
        mark_offline(user_id, at=at)
