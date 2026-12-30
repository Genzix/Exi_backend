import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import connections, models, transaction
from django.db.models import Sum

from accounts.models import BlockedUser, UserDevice, UserPrivacySettings

from .serializers import MessageSerializer, CallSerializer

logger = logging.getLogger(__name__)

# Alerts for a new message (in-app rows, badge counts, FCM pushes) run here,
# off the request: FCM is reached over HTTP with a 10 s timeout per call, so
# done inline it could hold the sender's request past the app's 15 s limit and
# a message that was saved and delivered showed as "couldn't send".
_notify_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-notify")


def broadcast_chat_message(conversation_id, message, client_id=""):
    """Fans a saved message out: chat socket, typing reset, inbox and push.

    Called only after the message is in the database, so the send has already
    succeeded. Every step is best effort and isolated: Redis down, a bad push
    token or a broken preference row is logged, never raised. Raising here
    used to turn a delivered message into a 500, so the sender saw "couldn't
    send" for a message the other person had already received.

    [client_id], the sender's idempotency key, rides on the event (not in the
    message) and the consumer hands it back only to the sender's own sockets,
    so the sending device can match the echo to its pending bubble.
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer is not None:
            event = {"type": "chat_message", "message": MessageSerializer(message).data}
            if client_id:
                event["client_id"] = client_id
                event["sender_user_id"] = getattr(message, "sender_id", None)
            async_to_sync(channel_layer.group_send)(f"chat_{conversation_id}", event)
    except Exception:
        logger.exception("chat socket broadcast failed for message %s", message.pk)
    # The message is what they were typing: the indicator goes with it.
    # (Clients drop it when the message lands; this is for everyone else.)
    try:
        clear_typing_status(conversation_id, getattr(message, "sender_id", None))
    except Exception:
        logger.exception("clearing typing after a send failed")
    _notify_new_message_soon(message)


def _notify_new_message_soon(message):
    """Runs [notify_new_message] once the message is committed, on a worker
    thread so the sender's request doesn't wait on push delivery.

    `CHAT_NOTIFY_INLINE = True` (the test runner sets it) runs it in place,
    so tests can assert on the alerts right after a send."""
    def run():
        try:
            notify_new_message(message)
        except Exception:
            logger.exception("new-message notifications failed for message %s", message.pk)

    if getattr(settings, "CHAT_NOTIFY_INLINE", False):
        run()
        return

    def run_in_worker():
        try:
            run()
        finally:
            # This thread's own DB connection: never left open in the pool.
            connections.close_all()

    def submit():
        try:
            _notify_pool.submit(run_in_worker)
        except RuntimeError:  # pool shut down (process exiting)
            run()

    transaction.on_commit(submit)


def advance_message_status(message, new_status):
    """Moves a message up sent -> delivered -> read. True when it changed.

    Never moves one back: "delivered" and "read" reports race each other, and
    a late "delivered" must not undo "read". The check is in the UPDATE itself
    so two requests at once can't slip past it. `message.status` ends up as
    what the database holds.
    """
    earlier = {"delivered": ["sent"], "read": ["sent", "delivered"]}[new_status]
    changed = type(message).objects.filter(
        pk=message.pk, status__in=earlier
    ).update(status=new_status)
    message.refresh_from_db(fields=["status"])
    return bool(changed)


def broadcast_message_status(conversation_id, message_id, status_value, sender_id=None):
    """A message reached `delivered` / `read`: told to the open chat (room
    socket) and to the sender's own `ws/calls/` socket, so their inbox row
    and any thread they have loaded get the ticks even when the chat isn't
    open on their screen."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"chat_{conversation_id}",
        {
            "type": "message_status",
            "message_id": str(message_id),
            "status": status_value,
        },
    )
    notify_sender_of_status(conversation_id, message_id, status_value, sender_id)


def notify_sender_of_status(conversation_id, message_id, status_value, sender_id=None):
    """The receipt on the sender's own `ws/calls/` socket, as a
    `message_status` frame with `chat_id`. Best effort, never raises: the
    next inbox load carries the same status."""
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        if sender_id is None:
            from .models import Message

            sender_id = (
                Message.objects.filter(pk=message_id)
                .values_list("sender_id", flat=True)
                .first()
            )
        if sender_id is None:
            return
        async_to_sync(channel_layer.group_send)(
            f"user_calls_{sender_id}",
            {
                "type": "message_status_event",
                "chat_id": str(conversation_id),
                "message_id": str(message_id),
                "status": status_value,
            },
        )
    except Exception:
        logger.exception("receipt push to sender failed for message %s", message_id)


def broadcast_attachment_update(conversation_id, message_id, available):
    """Tells open chats a message's file came back (sender re-upload) or went.

    Best effort: a client that misses it learns the same from the message's
    `attachment_available` next time it loads, or from a 410 on download.
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        async_to_sync(channel_layer.group_send)(
            f"chat_{conversation_id}",
            {
                "type": "attachment_update",
                "message_id": str(message_id),
                "attachment_available": bool(available),
            },
        )
    except Exception:
        logger.exception("attachment update broadcast failed for message %s", message_id)


def broadcast_disappearing_timer(conversation_id, duration, user):
    """Broadcast disappearing messages timer change to all conversation participants."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"chat_{conversation_id}",
        {
            "type": "disappearing_timer_updated",
            "chat_id": str(conversation_id),
            "duration": duration,
            "updated_by": {
                "id": user.id,
                "username": user.username,
                "display_name": getattr(user, "display_name", "") or getattr(user, "first_name", "") or user.username,
            },
        },
    )


# --- Typing indicators --------------------------------------------------------
#
# Modelled on WhatsApp:
# * The client sends `typing` true on the first keystroke, then again every
#   ~3 s while the person keeps typing (a heartbeat), and false once they
#   pause, empty the field, send, leave the chat or background the app.
# * Each heartbeat refreshes a per-user cache key with a short TTL, so an app
#   that crashes or loses signal mid-sentence stops "typing" on its own within
#   TYPING_TTL_SECONDS. Nobody waits on a "stopped" that never comes.
# * Heartbeats are re-broadcast at most every TYPING_REBROADCAST_SECONDS, so a
#   chatty or buggy client can't flood a room. Changes (start, stop, typing ->
#   recording) always go out at once.
# * Sending a message, or the typer's socket closing, clears it straight away.
# * Who sees it follows the typer's privacy choice (everyone / contacts /
#   contacts except / nobody) and blocks, decided per viewer: the event names
#   its audience and each socket drops what isn't for it.
# * The activity is "typing" or "recording" (a voice note).
# * Besides the open chat (`ws/chat/<id>/`), each viewer's own socket
#   (`ws/calls/`) gets a `chat_typing` frame, so the inbox can say "typing…"
#   under the chat the way WhatsApp's chat list does.

TYPING_TTL_SECONDS = 6
TYPING_REBROADCAST_SECONDS = 2.5
TYPING_ACTIVITIES = ("typing", "recording")
# Past this many viewers the inbox frames stop: in a huge group the chat list
# doesn't need to know, and the fan-out would cost more than it's worth.
TYPING_INBOX_FANOUT_LIMIT = 256
# How long a typer's audience (who may see them) is reused before it is
# worked out again. Privacy or block changes take effect within this window.
TYPING_AUDIENCE_TTL_SECONDS = 30


def _typing_key(conversation_id, user_id):
    return f"typing:{conversation_id}:{user_id}"


def normalize_typing_activity(value):
    value = str(value or "typing").strip().lower()
    return value if value in TYPING_ACTIVITIES else "typing"


def typing_audience(conversation_id, user_id):
    """Ids of the other participants allowed to see `user_id` typing in this
    chat: not blocked either way, and allowed by the typer's privacy choice.
    Cached for TYPING_AUDIENCE_TTL_SECONDS."""
    key = f"typing_audience:{conversation_id}:{user_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    from django.contrib.auth import get_user_model

    from accounts.utils import can_see_typing

    from .models import ConversationParticipant

    owner = get_user_model().objects.filter(id=user_id).first()
    if owner is None:
        return []
    participants = (
        ConversationParticipant.objects.filter(
            conversation_id=conversation_id, deleted_at__isnull=True
        )
        .exclude(user_id=user_id)
        .select_related("user")
    )
    audience = []
    for participant in participants:
        viewer = participant.user
        try:
            if is_blocked(owner, viewer) or not can_see_typing(owner, viewer):
                continue
        except Exception:  # A bad privacy record mustn't break typing.
            logger.exception("typing audience check failed")
            continue
        audience.append(viewer.id)
    cache.set(key, audience, timeout=TYPING_AUDIENCE_TTL_SECONDS)
    return audience


def _typing_display_name(user_id):
    key = f"typing_name:{user_id}"
    name = cache.get(key)
    if name is None:
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.filter(id=user_id).first()
        name = ""
        if user is not None:
            name = (
                getattr(user, "display_name", "")
                or getattr(user, "first_name", "")
                or user.username
                or ""
            )
        cache.set(key, name, timeout=300)
    return name


def _broadcast_typing(conversation_id, user_id, is_typing, activity):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    audience = typing_audience(conversation_id, user_id)
    if not audience:
        return
    frame = {
        "user_id": user_id,
        "is_typing": is_typing,
        "activity": activity,
        "ttl": TYPING_TTL_SECONDS,
        "display_name": _typing_display_name(user_id),
    }
    async_to_sync(channel_layer.group_send)(
        f"chat_{conversation_id}",
        {"type": "typing_status", "audience": audience, **frame},
    )
    if len(audience) > TYPING_INBOX_FANOUT_LIMIT:
        return
    for viewer_id in audience:
        async_to_sync(channel_layer.group_send)(
            f"user_calls_{viewer_id}",
            {"type": "typing_event", "chat_id": str(conversation_id), **frame},
        )


def set_typing_status(conversation_id, user_id, is_typing, activity="typing"):
    """A typing heartbeat (`is_typing` true) or a stop from `user_id`."""
    if not is_typing:
        # Always tell the room: the stop is sent once per burst, and the
        # state may live in another worker's cache.
        clear_typing_status(conversation_id, user_id, force=True)
        return

    from accounts.utils import get_typing_privacy

    if not get_typing_privacy(user_id):
        # Switched off: nothing may linger from before it was.
        clear_typing_status(conversation_id, user_id)
        return

    activity = normalize_typing_activity(activity)
    key = _typing_key(conversation_id, user_id)
    previous = cache.get(key)
    now = time.time()
    changed = not isinstance(previous, dict) or previous.get("activity") != activity
    due = changed or now - previous.get("broadcast_at", 0) >= TYPING_REBROADCAST_SECONDS
    cache.set(
        key,
        {
            "activity": activity,
            "at": now,
            "broadcast_at": now if due else previous.get("broadcast_at", now),
        },
        timeout=TYPING_TTL_SECONDS,
    )
    if due:
        _broadcast_typing(conversation_id, user_id, True, activity)


def clear_typing_status(conversation_id, user_id, force=False):
    """Ends `user_id`'s typing here: after a send, on disconnect, on stop.
    Broadcasts only if they were typing, unless `force`."""
    if not user_id:
        return False
    key = _typing_key(conversation_id, user_id)
    previous = cache.get(key)
    if previous is None and not force:
        return False
    cache.delete(key)
    activity = previous.get("activity", "typing") if isinstance(previous, dict) else "typing"
    _broadcast_typing(conversation_id, user_id, False, activity)
    return True


def get_active_typing(conversation_id):
    """{user_id: activity} for everyone typing here right now."""
    from .models import ConversationParticipant

    user_ids = ConversationParticipant.objects.filter(
        conversation_id=conversation_id, deleted_at__isnull=True
    ).values_list("user_id", flat=True)
    keys = {_typing_key(conversation_id, uid): uid for uid in user_ids}
    if not keys:
        return {}
    found = cache.get_many(list(keys))
    return {
        keys[key]: normalize_typing_activity(state.get("activity"))
        for key, state in found.items()
        if isinstance(state, dict)
    }


def get_active_typers(conversation_id):
    return list(get_active_typing(conversation_id))


def is_blocked(user_a, user_b):
    """True if either user has blocked the other."""
    if not user_a or not user_b:
        return False
    return BlockedUser.objects.filter(
        models.Q(blocker=user_a, blocked=user_b)
        | models.Q(blocker=user_b, blocked=user_a)
    ).exists()


def blocked_user_ids(user):
    """User IDs that should be hidden from search/interaction."""
    blocked_by_me = BlockedUser.objects.filter(blocker=user).values_list('blocked_id', flat=True)
    blocked_me = BlockedUser.objects.filter(blocked=user).values_list('blocker_id', flat=True)
    return set(blocked_by_me) | set(blocked_me)


# ---------- Abuse protection ----------

MESSAGE_RATE_LIMIT = 30
MESSAGE_RATE_WINDOW = 60


def other_direct_participant(conversation, user):
    if conversation.type != 'direct':
        return None
    return conversation.participants.exclude(id=user.id).first()


GROUP_DISABLED = 'This group was disabled by EXI for breaking the rules.'


def group_is_disabled(conversation_id):
    """Taken down by staff (admin panel): nobody can send, call or join."""
    from adminpanel.models import DisabledGroup

    return DisabledGroup.objects.filter(
        conversation_id=conversation_id, ended_at__isnull=True
    ).exists()


def check_send_permission(user, conversation):
    """Enforce blocks, chat permissions, and the recipient's message privacy. Returns (ok, detail)."""
    from accounts.utils import can_message
    from .chat_permissions import check_chat_message_permission

    # Sockets already open don't pass the maintenance middleware.
    from adminpanel.services import app_settings

    config = app_settings()
    if config['maintenance_mode']:
        return False, config['maintenance_message']
    if conversation.type == 'group' and group_is_disabled(conversation.id):
        return False, GROUP_DISABLED

    allowed, detail = check_chat_message_permission(conversation.id, user.id)
    if not allowed:
        return False, detail

    other = other_direct_participant(conversation, user)
    if other is None:
        return True, None

    if is_blocked(user, other):
        return False, 'You can no longer send messages to this user.'
    if not can_message(user, other):
        return False, 'This user does not accept messages from you.'
    return True, None


def check_message_flood(user):
    """Throttle outbound messages per user. Returns (allowed, retry_after)."""
    from accounts.utils import rate_limit

    return rate_limit(f'msgflood:{user.id}', MESSAGE_RATE_LIMIT, MESSAGE_RATE_WINDOW)


def read_receipts_enabled(user):
    from accounts.utils import privacy_settings_or_default

    return privacy_settings_or_default(user).read_receipts_enabled


def _serialize_call(call, request=None):
    context = {'request': request} if request else {}
    return CallSerializer(call, context=context).data


def broadcast_to_user(user_id, event_type, payload):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {
            'type': 'call_event',
            'event_type': event_type,
            'payload': payload,
        },
    )


def send_caption_to_user(user_id, caption):
    """A live caption line (chats/call_captions.py) to [user_id]'s
    `ws/calls/` socket, as a `call_caption` frame."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {'type': 'caption_event', 'caption': caption},
    )


def send_reaction_to_user(user_id, reaction):
    """An emoji reaction in a call (chats/call_reactions.py) to [user_id]'s
    `ws/calls/` socket, as a `call_reaction` frame."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {'type': 'call_reaction_event', 'reaction': reaction},
    )


# --- Callee reachability -----------------------------------------------------
# `User.is_online` is set by chat-room sockets and never cleared on
# disconnect, so it can't answer "will this call reach them right now?".
# Instead, every open `ws/calls/` socket keeps a short-lived cache key alive
# (refreshed on connect and on each ping).
CALL_SOCKET_TTL = 90
CALL_RINGING_TTL = 120


def _call_socket_key(user_id):
    return f'call_sockets:{user_id}'


def _live_call_sockets(user_id):
    """{channel name: when it goes stale}, one per device connected now."""
    now = time.time()
    sockets = cache.get(_call_socket_key(user_id)) or {}
    return {name: until for name, until in sockets.items() if until > now}


def mark_call_socket(user_id, channel_name):
    sockets = _live_call_sockets(user_id)
    sockets[channel_name] = time.time() + CALL_SOCKET_TTL
    cache.set(_call_socket_key(user_id), sockets, CALL_SOCKET_TTL)


def clear_call_socket(user_id, channel_name):
    # Only this socket: the person's other devices can still be rung.
    sockets = _live_call_sockets(user_id)
    if sockets.pop(channel_name, None) is None:
        return
    if sockets:
        cache.set(_call_socket_key(user_id), sockets, CALL_SOCKET_TTL)
    else:
        cache.delete(_call_socket_key(user_id))


def has_call_socket(user_id):
    return bool(_live_call_sockets(user_id))


def users_with_call_socket(user_ids):
    """Those of [user_ids] with a live `ws/calls/` socket, in one lookup."""
    now = time.time()
    held = cache.get_many([_call_socket_key(uid) for uid in user_ids])
    return [
        uid for uid in user_ids
        if any(until > now for until in (held.get(_call_socket_key(uid)) or {}).values())
    ]


def mark_call_ringing(call, request=None):
    """The callee's device has this call: tell the caller once, so their UI
    can go from "Calling…" (not delivered yet) to "Ringing…"."""
    if call.status != 'ringing':
        return False
    if not cache.add(f'call_ringing:{call.id}', 1, CALL_RINGING_TTL):
        return False
    broadcast_to_user(call.caller_id, 'call_ringing', _serialize_call(call, request))
    return True


def broadcast_call_event(call, event_type, request=None):
    data = _serialize_call(call, request)
    broadcast_to_user(call.caller_id, event_type, data)
    if call.callee_id:
        broadcast_to_user(call.callee_id, event_type, data)


CALL_SIGNAL_BACKLOG_TTL = 120
CALL_SIGNAL_BACKLOG_MAX = 60


def _call_signal_key(call_id):
    return f'call_signals:{call_id}'


def remember_call_signal(call_id, sender_id, signal_type, data):
    """Keep a call's recent signals so a side whose socket was down (still
    opening, reconnecting, woken from a notification) can catch up. Without
    this a lost offer or answer leaves both phones on "Connecting" for good.
    A new offer starts a new negotiation, so it replaces that sender's
    earlier offer and candidates."""
    key = _call_signal_key(call_id)
    try:
        backlog = cache.get(key) or []
        if signal_type == 'offer':
            backlog = [s for s in backlog if s['sender_id'] != sender_id]
        backlog.append(
            {'sender_id': sender_id, 'signal_type': signal_type, 'data': data}
        )
        cache.set(key, backlog[-CALL_SIGNAL_BACKLOG_MAX:], CALL_SIGNAL_BACKLOG_TTL)
    except Exception:  # The cache is a nicety: the live relay still works.
        logger.exception('Could not keep call signal backlog')


def call_signal_backlog(call_id, exclude_sender_id):
    """The signals the other participant sent recently, oldest first."""
    try:
        backlog = cache.get(_call_signal_key(call_id)) or []
    except Exception:
        return []
    return [s for s in backlog if s['sender_id'] != exclude_sender_id]


def broadcast_call_signal(call_id, sender_id, signal_type, data):
    remember_call_signal(call_id, sender_id, signal_type, data)
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'call_{call_id}',
        {
            'type': 'webrtc_signal',
            'sender_id': sender_id,
            'signal_type': signal_type,
            'data': data,
        },
    )


def get_badge_count(user):
    """App-icon badge: sum of unread messages across non-deleted, non-archived chats."""
    from .models import ConversationParticipant

    return (
        ConversationParticipant.objects.filter(
            user=user,
            deleted_at__isnull=True,
            is_archived=False,
        ).aggregate(total=Sum('unread_count'))['total']
        or 0
    )


def get_notification_unread_count(user):
    from .models import Notification

    return Notification.objects.filter(recipient=user, is_read=False).count()


def _user_notification_prefs(user):
    prefs, _ = UserPrivacySettings.objects.get_or_create(user=user)
    return prefs


def _message_preview(message):
    if message.message_type == 'text':
        text = (message.content or '').strip()
        return text[:120] if text else 'New message'
    labels = {
        'image': 'Sent a photo',
        'video': 'Sent a video',
        'document': 'Sent a document',
        'audio': 'Sent an audio file',
        'voice': 'Sent a voice note',
        'call': (message.content or 'Call').replace('📞 ', ''),
    }
    return labels.get(message.message_type, 'New message')


def _sender_display_name(user):
    # A business owner speaking as their business is named as it in every
    # push and call notification, the same as in the app.
    from accounts.business_card import presented_name

    return presented_name(user) or user.display_name or user.full_name or user.username or 'Someone'


def broadcast_badge_update(user_id, badge_count):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {
            'type': 'notification_event',
            'event_type': 'badge_update',
            'payload': {'badge_count': badge_count},
            'badge_count': badge_count,
        },
    )


def broadcast_notification(user_id, notification_payload, badge_count):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {
            'type': 'notification_event',
            'event_type': 'new_notification',
            'payload': notification_payload,
            'badge_count': badge_count,
        },
    )
    broadcast_badge_update(user_id, badge_count)


def _load_firebase_service_account():
    raw_json = (getattr(settings, 'FIREBASE_SERVICE_ACCOUNT_JSON', '') or '').strip()
    if raw_json:
        try:
            info = json.loads(raw_json)
            if isinstance(info, dict) and info.get('project_id') and info.get('private_key'):
                return info
        except ValueError:
            logger.warning('Invalid FIREBASE_SERVICE_ACCOUNT_JSON value.')
            return None

    file_path = (getattr(settings, 'FIREBASE_SERVICE_ACCOUNT_FILE', '') or '').strip()
    if file_path:
        import os as _os
        if not _os.path.isabs(file_path):
            base = str(getattr(settings, 'BASE_DIR', ''))
            file_path = _os.path.join(base, file_path)
        try:
            with open(file_path, 'r', encoding='utf-8') as fh:
                info = json.load(fh)
            if isinstance(info, dict) and info.get('project_id') and info.get('private_key'):
                return info
            logger.warning(
                'FIREBASE_SERVICE_ACCOUNT_FILE %s is missing project_id or private_key. '
                'This looks like google-services.json (the Android client config). '
                'You need the Admin SDK service account: Firebase Console -> '
                'Project Settings -> Service Accounts -> Generate new private key.',
                file_path,
            )
        except (OSError, ValueError) as exc:
            logger.warning('Could not load FIREBASE_SERVICE_ACCOUNT_FILE %s: %s', file_path, exc)
    return None


def _get_fcm_v1_access_token(service_account):
    project_id = service_account['project_id']
    client_email = service_account['client_email']
    cache_key = f'fcm_v1_token:{project_id}:{client_email}'
    cached = cache.get(cache_key)
    if cached:
        return cached

    import jwt

    now = int(time.time())
    token_uri = service_account.get('token_uri') or 'https://oauth2.googleapis.com/token'
    assertion = jwt.encode(
        {
            'iss': client_email,
            'sub': client_email,
            'aud': token_uri,
            'scope': 'https://www.googleapis.com/auth/firebase.messaging',
            'iat': now,
            'exp': now + 3600,
        },
        service_account['private_key'],
        algorithm='RS256',
    )
    if isinstance(assertion, bytes):
        assertion = assertion.decode('utf-8')

    body = urllib.parse.urlencode(
        {
            'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
            'assertion': assertion,
        }
    ).encode('utf-8')
    req = urllib.request.Request(
        token_uri,
        data=body,
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        token_data = json.loads(resp.read().decode('utf-8'))

    access_token = token_data.get('access_token')
    if access_token:
        ttl = max(int(token_data.get('expires_in', 3600)) - 120, 60)
        cache.set(cache_key, access_token, ttl)
    return access_token


# FCM rejects a whole message (400 INVALID_ARGUMENT) whose data uses one of
# these keys. Chat code says `message_type`, so it goes out as `msg_type`.
_FCM_RENAMED_DATA_KEYS = {'message_type': 'msg_type'}
_FCM_RESERVED_DATA_KEYS = {'from', 'notification', 'message_type', 'collapse_key'}


def _fcm_safe_data(data):
    """[data] with keys FCM refuses renamed or dropped, values as strings."""
    out = {}
    for key, value in (data or {}).items():
        key = _FCM_RENAMED_DATA_KEYS.get(str(key), str(key))
        low = key.lower()
        if low in _FCM_RESERVED_DATA_KEYS or low.startswith(('google', 'gcm')):
            continue
        out[key] = str(value)
    return out


def push_avatar_url(owner, viewer):
    """[owner]'s list-sized profile photo for a push to [viewer], or ''.

    Only when [viewer] may see the photo (privacy, blocks). May be relative
    (`/media/...`); the app resolves it against the API it talks to. Never
    raises: a push without a photo still has to go out.
    """
    try:
        if owner is None or not getattr(owner, 'profile_photo', None):
            return ''
        from accounts.avatar_thumbs import thumb_url
        from accounts.utils import visible_profile_fields

        if not visible_profile_fields(owner, viewer).get('profile_photo'):
            return ''
        return thumb_url(owner.profile_photo) or ''
    except Exception:
        logger.exception('push avatar for user %s failed', getattr(owner, 'pk', None))
        return ''


def _fcm_token_is_dead(status, err_body):
    """True only when FCM says the token itself is gone. INVALID_ARGUMENT is
    also what a bad payload gets, and wiping a good token for that silently
    cuts the device off from every push, calls included."""
    body = err_body or ''
    if 'UNREGISTERED' in body or 'registration-token-not-registered' in body:
        return True
    return status == 400 and 'registration token' in body.lower()


def _send_fcm_v1(
    service_account,
    tokens,
    *,
    title,
    body,
    data,
    badge_count=0,
    high_priority_call=False,
    collapse_key=None,
    send_notification=True,
    incoming_call=False,
    ttl_seconds=None,
    android_data_only=False,
):
    try:
        access_token = _get_fcm_v1_access_token(service_account)
    except Exception as exc:
        logger.warning('Failed to obtain FCM v1 access token: %s', exc)
        return 0
    if not access_token:
        return 0

    project_id = service_account['project_id']
    endpoint = f'https://fcm.googleapis.com/v1/projects/{project_id}/messages:send'
    sent_count = 0
    ttl = int(ttl_seconds) if ttl_seconds else (30 if high_priority_call else None)

    for token in tokens:
        # Data-only messages must be HIGH or Doze holds them back, and the
        # app draws a visible notification for every one, as FCM requires.
        android_cfg = {'priority': 'HIGH' if (high_priority_call or android_data_only) else 'NORMAL'}
        if collapse_key:
            android_cfg['collapse_key'] = collapse_key
        if ttl:
            android_cfg['ttl'] = f'{max(ttl, 1)}s'

        apns_headers = {'apns-priority': '10' if high_priority_call else '5'}
        if ttl:
            apns_headers['apns-expiration'] = str(int(time.time()) + max(ttl, 1))
        if collapse_key:
            apns_headers['apns-collapse-id'] = collapse_key[:64]
        aps = {'badge': badge_count}
        if send_notification:
            apns_headers['apns-push-type'] = 'alert'
            aps['sound'] = 'default'
        else:
            apns_headers['apns-push-type'] = 'background'
            aps['content-available'] = 1

        message = {
            'token': token,
            'data': data,
            'android': android_cfg,
            'apns': {'headers': apns_headers, 'payload': {'aps': aps}},
        }
        if incoming_call:
            # Android: DATA-ONLY. A `notification` block makes Android show a
            # plain tray entry itself while the app is closed and never wake
            # the app, so nothing rings and the caller is stuck on
            # "Calling…". Data-only + HIGH priority runs the app's
            # FirebaseMessagingService, which rings and raises the
            # full-screen call UI. iOS still needs a visible alert here.
            aps['alert'] = {'title': title, 'body': body}
            aps['interruption-level'] = 'time-sensitive'
            aps['category'] = 'INCOMING_CALL'
        elif android_data_only:
            # The app's messaging service draws the notification itself
            # (inline Reply, Mark as read, per-chat stacking). A
            # `notification` block would make Android draw a plain one
            # instead and never call the app while it is closed.
            pass
        elif send_notification and (title or body):
            message['notification'] = {'title': title, 'body': body}

        req = urllib.request.Request(
            endpoint,
            data=json.dumps({'message': message}).encode('utf-8'),
            headers={
                'Authorization': f'Bearer {access_token}',
                'Content-Type': 'application/json',
            },
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                sent_count += 1
        except urllib.error.HTTPError as exc:
            err_body = ''
            try:
                err_body = exc.read().decode('utf-8', errors='ignore')
            except Exception:
                pass
            if _fcm_token_is_dead(exc.code, err_body):
                UserDevice.objects.filter(push_token=token).update(push_token='')
            else:
                logger.warning('FCM v1 send error (%s): %s', exc.code, err_body or exc)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            logger.warning('FCM v1 request failed: %s', exc)

    return sent_count


def _send_fcm_legacy(
    server_key,
    tokens,
    *,
    title,
    body,
    data,
    badge_count=0,
    high_priority_call=False,
    collapse_key=None,
    send_notification=True,
    incoming_call=False,
    ttl_seconds=None,
):
    payload = {
        'registration_ids': tokens,
        'data': data,
        'priority': 'high',
        'content_available': True,
    }
    # Incoming calls are data-only so the app's messaging service rings
    # (see _send_fcm_v1). Google has shut the legacy API down: use v1.
    if send_notification and (title or body) and not incoming_call:
        payload['notification'] = {
            'title': title,
            'body': body,
            'sound': 'default',
            'badge': badge_count,
        }
    if collapse_key:
        payload['collapse_key'] = collapse_key
    if ttl_seconds or high_priority_call:
        payload['time_to_live'] = max(int(ttl_seconds or 30), 1)

    request = urllib.request.Request(
        'https://fcm.googleapis.com/fcm/send',
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'key={server_key}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode('utf-8'))
            results = result.get('results') or []
            for token, item in zip(tokens, results):
                if item.get('error') in ('NotRegistered', 'InvalidRegistration'):
                    UserDevice.objects.filter(push_token=token).update(push_token='')
            return int(result.get('success') or 0)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as exc:
        logger.warning('FCM legacy push failed: %s', exc)
        return 0


def send_push_to_user(
    user,
    title,
    body,
    data=None,
    badge_count=0,
    high_priority_call=False,
    collapse_key=None,
    send_notification=True,
    incoming_call=False,
    ttl_seconds=None,
    rich_data=None,
):
    """Send FCM push (HTTP v1 if service account set, else legacy FCM_SERVER_KEY).

    [rich_data]: extra fields for Android builds that draw message
    notifications themselves (`UserDevice.rich_push`). Those devices get the
    push data-only, with these fields, so the notification can offer Reply
    and Mark as read with the app closed. Everyone else gets it as before.
    """
    service_account = _load_firebase_service_account()
    server_key = (getattr(settings, 'FCM_SERVER_KEY', '') or '').strip()
    if not service_account and not server_key:
        # Loud (once per 10 min): without this no closed app can ever ring.
        if cache.add('push_disabled_warned', 1, 600):
            logger.warning(
                'Push disabled: set FIREBASE_SERVICE_ACCOUNT_FILE (or _JSON). '
                'Closed apps cannot ring or receive messages.'
            )
        return 0

    devices = UserDevice.objects.filter(user=user, is_active=True).exclude(push_token='')
    if incoming_call:
        # iPhones with a VoIP token ring through CallKit (chats/apns.py); an
        # FCM alert as well would show the call twice.
        devices = devices.filter(voip_token='')
    rich_tokens = []
    if rich_data is not None and service_account and not incoming_call:
        rich_tokens = list(
            devices.filter(rich_push=True, platform='android').values_list('push_token', flat=True)
        )
    tokens = [
        t for t in devices.values_list('push_token', flat=True) if t not in set(rich_tokens)
    ]
    if not tokens and not rich_tokens:
        return 0

    clean_data = _fcm_safe_data(data)
    clean_data.setdefault('badge_count', str(badge_count))

    sent = 0
    if rich_tokens:
        rich_clean = {**clean_data, **_fcm_safe_data(rich_data)}
        rich_clean.setdefault('title', str(title or ''))
        rich_clean.setdefault('body', str(body or ''))
        sent += _send_fcm_v1(
            service_account,
            rich_tokens,
            title=title,
            body=body,
            data=rich_clean,
            badge_count=badge_count,
            collapse_key=collapse_key,
            send_notification=send_notification,
            ttl_seconds=ttl_seconds,
            android_data_only=True,
        )
    if not tokens:
        return sent

    if service_account:
        return sent + _send_fcm_v1(
            service_account,
            tokens,
            title=title,
            body=body,
            data=clean_data,
            badge_count=badge_count,
            high_priority_call=high_priority_call,
            collapse_key=collapse_key,
            send_notification=send_notification,
            incoming_call=incoming_call,
            ttl_seconds=ttl_seconds,
        )

    return _send_fcm_legacy(
        server_key,
        tokens,
        title=title,
        body=body,
        data=clean_data,
        badge_count=badge_count,
        high_priority_call=high_priority_call,
        collapse_key=collapse_key,
        send_notification=send_notification,
        incoming_call=incoming_call,
        ttl_seconds=ttl_seconds,
    )


# What a push is, for the app's native notification code: which Android
# channel it lands in (users can silence each separately) and how it looks.
PUSH_CATEGORY_MESSAGE = 'message'
PUSH_CATEGORY_MISSED_CALL = 'missed_call'
PUSH_CATEGORY_SECURITY = 'security'
PUSH_CATEGORY_GENERAL = 'general'


def push_category(notification_type, data=None):
    """The category of a notification of [notification_type] with [data]."""
    kind = str(notification_type or '').lower()
    sub = str((data or {}).get('type') or '').lower()
    if kind == 'new_message':
        return PUSH_CATEGORY_MESSAGE
    if kind == 'missed_call':
        return PUSH_CATEGORY_MISSED_CALL
    # Security alerts (accounts.utils.send_security_alert) are `system`
    # notifications whose data type is the alert's preference key.
    if sub.endswith('_alert') or 'login' in sub or 'security' in sub or 'password' in sub:
        return PUSH_CATEGORY_SECURITY
    return PUSH_CATEGORY_GENERAL


def create_notification(
    *,
    recipient,
    sender=None,
    notification_type='new_message',
    title,
    body,
    conversation=None,
    message=None,
    data=None,
    send_push=True,
    send_in_app=True,
    rich_data=None,
):
    from .serializers import NotificationSerializer
    from .models import Notification

    prefs = _user_notification_prefs(recipient)
    notification = None

    if send_in_app and prefs.in_app_notifications_enabled:
        notification = Notification.objects.create(
            recipient=recipient,
            sender=sender,
            notification_type=notification_type,
            title=title,
            body=body,
            conversation=conversation,
            message=message,
            data=data or {},
        )
        payload = NotificationSerializer(notification).data
        badge = get_badge_count(recipient)
        broadcast_notification(recipient.id, payload, badge)

    if send_push and prefs.push_notifications_enabled:
        badge = get_badge_count(recipient)
        push_data = {
            'type': notification_type,
            'notification_id': str(notification.id) if notification else '',
            'conversation_id': str(conversation.id) if conversation else '',
            'message_id': str(message.id) if message else '',
            **{k: v for k, v in (data or {}).items()},
        }
        # Every kind goes data-only to builds that draw their own
        # notifications (right channel, actions, tap goes to the right
        # screen); [rich_data] adds what a kind needs beyond that.
        rich = {
            'category': push_category(notification_type, data),
            'sender_name': _sender_display_name(sender) if sender else '',
            'sent_at': str(int(time.time() * 1000)),
            **(rich_data or {}),
        }
        send_push_to_user(
            recipient, title, body, data=push_data, badge_count=badge, rich_data=rich
        )

    return notification


def broadcast_inbox_event(user_id, event_type, conversation_id, sender_id=None):
    """A chat-level change that isn't a message (e.g. `group_added`,
    `group_members_changed`), on the user's own `ws/calls/` socket so the
    inbox and rosters refresh without polling."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {
            'type': 'inbox_event',
            'event_type': event_type,
            'chat_id': str(conversation_id),
            'sender_id': sender_id,
        },
    )


def broadcast_profile_updated(user):
    """`profile_updated` on the `ws/calls/` socket of everyone who shares a
    direct chat with `user`: they changed their profile or who may see it
    (Settings -> Profile & EXI Card), so the apps drop the card they hold
    for them and fetch it again, instead of showing the old one until a
    restart. Sent after the change commits; never raises."""
    from django.db import transaction

    user_id = getattr(user, 'id', None)
    if user_id is None:
        return

    def send():
        try:
            from .models import ConversationParticipant

            channel_layer = get_channel_layer()
            if channel_layer is None:
                return
            mine = ConversationParticipant.objects.filter(
                user_id=user_id,
                deleted_at__isnull=True,
                conversation__type='direct',
            ).values('conversation_id')
            partner_ids = (
                ConversationParticipant.objects.filter(
                    conversation_id__in=mine, deleted_at__isnull=True
                )
                .exclude(user_id=user_id)
                .values_list('user_id', flat=True)
                .distinct()
            )
            for partner_id in partner_ids:
                async_to_sync(channel_layer.group_send)(
                    f'user_calls_{partner_id}',
                    {'type': 'profile_updated', 'user_id': str(user_id)},
                )
        except Exception:  # A missed push only means a later refresh.
            logger.exception('profile_updated broadcast failed for %s', user_id)

    transaction.on_commit(send)


def broadcast_chat_activity(user_id, conversation_id, message):
    """Tell a user's app (on `ws/calls/`) that a chat got a new message, so
    the inbox can move it up without polling. Rides the user's own group."""
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f'user_calls_{user_id}',
        {
            'type': 'inbox_event',
            'event_type': 'chat_activity',
            'chat_id': str(conversation_id),
            'message_id': str(message.id),
            'sender_id': message.sender_id,
            'message_type': message.message_type,
        },
    )


def notify_new_message(message):
    """In-app + push alerts for recipients of a new chat message."""
    from .models import ConversationParticipant

    sender = message.sender
    conversation = message.conversation
    title = _sender_display_name(sender)
    body = _message_preview(message)

    participants = (
        ConversationParticipant.objects.filter(conversation=conversation)
        .exclude(user_id=sender.id)
        .select_related('user')
    )

    # The sender's other devices show what was sent from this one.
    try:
        broadcast_chat_activity(sender.id, conversation.id, message)
    except Exception:
        logger.exception("sender inbox update for message %s failed", message.pk)

    for participant in participants:
        # One recipient's failure (stale push token, bad prefs row) must not
        # cost everyone after them in a group their alert.
        try:
            _notify_participant(participant, sender, conversation, message, title, body)
        except Exception:
            logger.exception(
                "notifying user %s of message %s failed", participant.user_id, message.pk
            )


def _notify_participant(participant, sender, conversation, message, title, body):
    """Inbox update and, unless muted or switched off, an alert for one
    recipient of [message]."""
    from accounts.user_preferences import (
        is_notifications_muted,
        get_section_preferences,
        should_show_preview,
    )

    # The inbox moves for every recipient, muted or not: mute silences
    # alerts, not the list.
    broadcast_chat_activity(participant.user_id, conversation.id, message)
    if participant.is_muted:
        return

    user_id = participant.user_id
    if is_notifications_muted(user_id):
        return

    notif_prefs = get_section_preferences(user_id, 'notifications')
    if conversation.type == 'group' and not notif_prefs.get('group_alerts', True):
        return
    if conversation.type == 'direct' and not notif_prefs.get('message_alerts', True):
        return

    msg_body = body if should_show_preview(user_id) else 'New message'

    is_group = conversation.type == 'group'
    rich_data = None
    try:
        from .group_calls import group_name

        rich_data = {
            # Lets the closed app reply / mark read without a session.
            'reply_token': make_chat_push_token(conversation.id, participant.user),
            'sender_id': str(sender.id),
            'sender_name': title,
            'sender_avatar': push_avatar_url(sender, participant.user),
            'is_group': 'true' if is_group else 'false',
            'chat_title': group_name(conversation.id) if is_group else title,
            'sent_at': str(int(message.created_at.timestamp() * 1000))
            if getattr(message, 'created_at', None) else '',
        }
    except Exception:
        logger.exception('building the rich push for message %s failed', message.pk)

    create_notification(
        recipient=participant.user,
        sender=sender,
        notification_type='new_message',
        title=title,
        body=msg_body,
        conversation=conversation,
        message=message,
        data={
            'conversation_id': str(conversation.id),
            'message_id': str(message.id),
            'message_type': message.message_type,
        },
        rich_data=rich_data,
    )


CHAT_PUSH_TOKEN_SALT = 'exi.chat.push-action'
# A message notification can sit in the tray for days before "Reply".
CHAT_PUSH_TOKEN_MAX_AGE = 7 * 24 * 3600


def make_chat_push_token(conversation_id, user):
    """A signed token that lets [user]'s phone reply to, or mark read, chat
    [conversation_id] straight from a message notification while the app is
    closed (the native side has no JWT). Bound to this chat and this user,
    and to the user's session generation: signing out everywhere
    (`revoke_all_sessions`) kills every token already in a tray."""
    from django.core import signing

    return signing.dumps(
        {'c': str(conversation_id), 'u': int(user.id), 'v': int(getattr(user, 'token_version', 0) or 0)},
        salt=CHAT_PUSH_TOKEN_SALT,
        compress=True,
    )


def read_chat_push_token(token, conversation_id, max_age=CHAT_PUSH_TOKEN_MAX_AGE):
    """The active user [token] was issued to for [conversation_id], or None."""
    from django.contrib.auth import get_user_model
    from django.core import signing

    try:
        data = signing.loads(token or '', salt=CHAT_PUSH_TOKEN_SALT, max_age=max_age)
    except signing.BadSignature:  # includes SignatureExpired
        return None
    if not isinstance(data, dict) or str(data.get('c')) != str(conversation_id):
        return None
    user = get_user_model().objects.filter(id=data.get('u'), is_active=True).first()
    if user is None or int(getattr(user, 'token_version', 0) or 0) != int(data.get('v') or 0):
        return None
    return user


def get_ice_servers_for_user(user):
    """Return configured STUN/TURN servers, minting ephemeral coturn HMAC credentials if configured."""
    base_servers = getattr(
        settings,
        'CALL_ICE_SERVERS',
        [
            {'urls': 'stun:stun.l.google.com:19302'},
            {'urls': 'stun:stun1.l.google.com:19302'},
        ],
    )
    servers = [dict(item) for item in base_servers]
    ttl = int(getattr(settings, 'TURN_CREDENTIAL_TTL', 86400) or 86400)

    turn_urls = getattr(settings, 'TURN_URLS', None) or []
    turn_secret = (getattr(settings, 'TURN_STATIC_AUTH_SECRET', '') or '').strip()
    if turn_urls and turn_secret:
        expiry = int(time.time()) + ttl
        user_key = getattr(user, 'id', None) or 'anon'
        username = f'{expiry}:{user_key}'
        digest = hmac.new(
            turn_secret.encode('utf-8'),
            username.encode('utf-8'),
            hashlib.sha1,
        ).digest()
        credential = base64.b64encode(digest).decode('ascii')
        servers.append(
            {
                'urls': list(turn_urls) if len(turn_urls) > 1 else turn_urls[0],
                'username': username,
                'credential': credential,
            }
        )

    return servers, ttl


def get_call_audio_config():
    """How apps should process and encode call voice (see settings.CALL_AUDIO)."""
    defaults = {
        'android_processing': 'software',
        'android_overrides': [],
        'fec': True,
        'dtx': True,
        'highpass_filter': True,
        'max_average_bitrate': 32000,
    }
    configured = getattr(settings, 'CALL_AUDIO', None) or {}
    return {**defaults, **{k: v for k, v in configured.items() if k in defaults}}


def _group_call_name(call):
    if not getattr(call, 'is_group', False):
        return ''
    from .group_calls import call_display_name

    return call_display_name(call)


CALL_PUSH_TOKEN_SALT = 'exi.call.push-action'


def make_call_push_token(call, user_id):
    """A short-lived signed token that lets the callee's phone act on [call]
    straight from the wake-up push ("ringing", "decline") before the app is
    signed in or even running: the native messaging service has no JWT.
    Bound to this call and this user; useless for anything else."""
    from django.core import signing

    return signing.dumps({'c': str(call.id), 'u': int(user_id)}, salt=CALL_PUSH_TOKEN_SALT)


def read_call_push_token(token, call_id, max_age):
    """The user id [token] was issued to for [call_id], or None."""
    from django.core import signing

    try:
        data = signing.loads(token or '', salt=CALL_PUSH_TOKEN_SALT, max_age=max_age)
    except signing.BadSignature:  # includes SignatureExpired
        return None
    if str(data.get('c')) != str(call_id):
        return None
    return data.get('u')


def _ring_seconds_left(call, recipient=None):
    """How long [call] can still ring [recipient]: the push is useless after
    that, so FCM/APNs drop it instead of delivering a dead call to a phone
    that comes back online late.

    A 1:1 call rings from when it was placed. In a group call each person
    rings on their own clock, from when *they* were rung (`ringing_since`):
    someone added to a call that has been going for minutes must still get
    a full ring, not a push that expired before it was sent."""
    from django.utils import timezone

    from .call_lifecycle import RING_TIMEOUT

    started = None
    if getattr(call, 'is_group', False) and recipient is not None:
        from .models import CallParticipant

        started = (
            CallParticipant.objects.filter(call_id=call.id, user_id=recipient.id)
            .values_list('ringing_since', flat=True)
            .first()
        )
    started = started or getattr(call, 'started_at', None) or timezone.now()
    expires = started + RING_TIMEOUT
    return expires, max(int((expires - timezone.now()).total_seconds()), 1)


def notify_incoming_call(call, recipient=None):
    """Send a high-priority push wakeup to whoever is being rung: the
    callee of a 1:1 call, or [recipient] in a group call."""
    from accounts.user_preferences import is_notifications_muted, get_section_preferences

    recipient = recipient or call.callee
    if recipient is None:
        return 0
    if is_notifications_muted(recipient.id):
        return 0

    notif_prefs = get_section_preferences(recipient.id, 'notifications')
    if not notif_prefs.get('call_alerts', True):
        return 0

    prefs = _user_notification_prefs(recipient)
    if not prefs.push_notifications_enabled:
        return 0

    caller_name = _sender_display_name(call.caller)
    call_label = 'video' if call.call_type == 'video' else 'voice'
    group = _group_call_name(call)
    if group:
        title, body = group, f'{caller_name} · Incoming group {call_label} call'
    else:
        title, body = caller_name, f'Incoming {call_label} call'
    badge = get_badge_count(recipient)
    expires_at, ttl = _ring_seconds_left(call, recipient)
    data = {
        'type': 'incoming_call',
        # Lets the phone report "ringing" / "decline" with no session.
        'push_token': make_call_push_token(call, recipient.id),
        # Epoch ms: a push that arrives after this is a dead call.
        'expires_at': str(int(expires_at.timestamp() * 1000)),
        'call_id': str(call.id),
        'call_type': call.call_type,
        'conversation_id': str(call.conversation_id),
        'caller_id': str(call.caller_id),
        'caller_name': caller_name,
        'caller_avatar': push_avatar_url(call.caller, recipient),
        'status': call.status,
        'is_group': 'true' if group else 'false',
        'group_name': group,
    }
    voip_sent = _send_call_voip(recipient, data, expires_at=expires_at, call=call)
    return voip_sent + send_push_to_user(
        recipient,
        title,
        body,
        data=data,
        badge_count=badge,
        high_priority_call=True,
        collapse_key=f'call_{call.id}',
        send_notification=True,
        incoming_call=True,
        ttl_seconds=ttl,
    )


def _send_call_voip(recipient, data, *, expires_at=None, call=None):
    """The iOS side of a call push (see chats/apns.py). Best effort."""
    from . import apns

    try:
        tokens = apns.voip_tokens_for(recipient)
        if not tokens:
            return 0
        return apns.send_voip(
            tokens,
            {k: str(v) for k, v in data.items()},
            expires_at=expires_at,
            collapse_id=f'call_{call.id}' if call is not None else None,
        )
    except Exception:
        logger.exception('VoIP push to %s failed', getattr(recipient, 'id', None))
        return 0


def notify_call_status_push(call, event_type, recipient=None):
    """Send a silent high-priority data push to dismiss/update background call UI."""
    from .apns import VOIP_END_EVENTS

    recipient = recipient or call.callee
    if recipient is None:
        return 0
    prefs = _user_notification_prefs(recipient)
    if not prefs.push_notifications_enabled:
        return 0

    if event_type in VOIP_END_EVENTS:
        # Stops CallKit ringing on an iPhone whose app isn't running. Only
        # while the call could still be ringing there: every VoIP push
        # makes iOS show a call, so a late one would flash a dead call.
        expires_at, _ = _ring_seconds_left(call, recipient)
        _send_call_voip(
            recipient,
            {'type': event_type, 'call_id': str(call.id), 'call_type': call.call_type},
            expires_at=expires_at,
        )

    return send_push_to_user(
        recipient,
        '',
        '',
        data={
            'type': event_type,
            'call_id': str(call.id),
            'call_type': call.call_type,
            'conversation_id': str(call.conversation_id),
            'status': call.status,
            'is_group': 'true' if getattr(call, 'is_group', False) else 'false',
        },
        badge_count=get_badge_count(recipient),
        high_priority_call=True,
        collapse_key=f'call_{call.id}',
        send_notification=False,
    )


def notify_missed_call(call, recipient=None):
    from accounts.user_preferences import is_notifications_muted, get_section_preferences

    recipient = recipient or call.callee
    if recipient is None:
        return
    if is_notifications_muted(recipient.id):
        return

    notif_prefs = get_section_preferences(recipient.id, 'notifications')
    if not notif_prefs.get('call_alerts', True):
        return

    title = 'Missed call'
    label = 'video' if call.call_type == 'video' else 'voice'
    # An upgraded 1:1 call has no group, and its chat is the two people
    # who started it: someone added to it is not in that chat.
    adhoc = getattr(call, 'upgraded_at', None) is not None
    outsider = adhoc and recipient.id not in (call.caller_id, call.callee_id)
    if adhoc:
        body = f'Missed group {label} call with {_sender_display_name(call.caller)}'
    elif group := _group_call_name(call):
        body = f'Missed group {label} call in {group}'
    else:
        body = f'Missed {_sender_display_name(call.caller)} call'
    create_notification(
        recipient=recipient,
        sender=call.caller,
        notification_type='missed_call',
        title=title,
        body=body,
        conversation=None if outsider else call.conversation,
        data={
            'call_id': str(call.id),
            'call_type': call.call_type,
            'conversation_id': str(call.conversation_id),
        },
    )


def purge_expired_disappearing_messages(dry_run=False):
    """
    Finds and purges messages that have exceeded their conversation's disappearing duration.
    Also deletes any attached files to reclaim storage.
    Returns: dict with counts of scanned conversations, expired messages, and deleted messages.
    """
    from datetime import timedelta
    from django.utils import timezone
    from .models import Conversation, Message

    now = timezone.now()
    expired_qs = Message.objects.filter(expires_at__isnull=False, expires_at__lte=now)
    # Materialise once to avoid double-evaluation race between the attachment
    # loop and the bulk delete.
    expired_msgs = list(expired_qs.only('id', 'attachment', 'conversation_id'))
    count = len(expired_msgs)
    total_messages_purged = 0
    conversations_checked = len({m.conversation_id for m in expired_msgs})

    if count > 0:
        if not dry_run:
            for msg in expired_msgs:
                if msg.attachment:
                    try:
                        msg.attachment.delete(save=False)
                    except Exception:
                        pass
            expired_ids = [m.id for m in expired_msgs]
            deleted_count, _ = Message.objects.filter(id__in=expired_ids).delete()
            total_messages_purged = deleted_count
        else:
            total_messages_purged = count

    return {
        "conversations_checked": conversations_checked,
        "messages_purged": total_messages_purged,
        "dry_run": dry_run,
    }

