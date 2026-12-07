import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.db.models import Sum

from accounts.models import BlockedUser, UserDevice, UserPrivacySettings

from .serializers import MessageSerializer, CallSerializer

logger = logging.getLogger(__name__)


def broadcast_chat_message(conversation_id, message):
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        async_to_sync(channel_layer.group_send)(
            f"chat_{conversation_id}",
            {
                "type": "chat_message",
                "message": MessageSerializer(message).data,
            },
        )
    notify_new_message(message)


def broadcast_message_status(conversation_id, message_id, status_value):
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


def broadcast_typing_status(conversation_id, user_id, is_typing):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"chat_{conversation_id}",
        {
            "type": "typing_status",
            "user_id": user_id,
            "is_typing": is_typing,
        },
    )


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


TYPING_TTL_SECONDS = 5


def update_typing_cache(conversation_id, user_id, is_typing):
    from django.core.cache import cache
    import time

    key = f"typing:{conversation_id}"
    typers = cache.get(key, {})
    user_key = str(user_id)

    if is_typing:
        typers[user_key] = time.time()
    else:
        typers.pop(user_key, None)

    cache.set(key, typers, timeout=60)


def get_active_typers(conversation_id):
    from django.core.cache import cache
    import time

    key = f"typing:{conversation_id}"
    typers = cache.get(key, {})
    now = time.time()
    return [
        int(user_id)
        for user_id, timestamp in typers.items()
        if now - timestamp < TYPING_TTL_SECONDS
    ]


def set_typing_status(conversation_id, user_id, is_typing):
    from accounts.utils import get_typing_privacy
    if is_typing and not get_typing_privacy(user_id):
        return
    update_typing_cache(conversation_id, user_id, is_typing)
    broadcast_typing_status(conversation_id, user_id, is_typing)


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


def check_send_permission(user, conversation):
    """Enforce blocks, chat permissions, and the recipient's message privacy. Returns (ok, detail)."""
    from accounts.utils import can_message
    from .chat_permissions import check_chat_message_permission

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


def broadcast_call_event(call, event_type, request=None):
    data = _serialize_call(call, request)
    broadcast_to_user(call.caller_id, event_type, data)
    broadcast_to_user(call.callee_id, event_type, data)


def broadcast_call_signal(call_id, sender_id, signal_type, data):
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
    }
    return labels.get(message.message_type, 'New message')


def _sender_display_name(user):
    return user.display_name or user.full_name or user.username or 'Someone'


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
        try:
            with open(file_path, 'r', encoding='utf-8') as fh:
                info = json.load(fh)
            if isinstance(info, dict) and info.get('project_id') and info.get('private_key'):
                return info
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

    for token in tokens:
        android_cfg = {'priority': 'HIGH' if high_priority_call else 'NORMAL'}
        if collapse_key:
            android_cfg['collapse_key'] = collapse_key
        if high_priority_call:
            android_cfg['ttl'] = '30s'

        apns_headers = {'apns-priority': '10' if high_priority_call else '5'}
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
        if send_notification and (title or body):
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
            if exc.code in (400, 404) and any(
                marker in err_body for marker in ('UNREGISTERED', 'INVALID_ARGUMENT', 'registration-token-not-registered')
            ):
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
):
    payload = {
        'registration_ids': tokens,
        'data': data,
        'priority': 'high',
        'content_available': True,
    }
    if send_notification and (title or body):
        payload['notification'] = {
            'title': title,
            'body': body,
            'sound': 'default',
            'badge': badge_count,
        }
    if collapse_key:
        payload['collapse_key'] = collapse_key
    if high_priority_call:
        payload['time_to_live'] = 30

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
):
    """Send FCM push (HTTP v1 if service account set, else legacy FCM_SERVER_KEY)."""
    service_account = _load_firebase_service_account()
    server_key = (getattr(settings, 'FCM_SERVER_KEY', '') or '').strip()
    if not service_account and not server_key:
        logger.debug('Neither Firebase service account nor FCM_SERVER_KEY is set; skipping push for user %s', user.id)
        return 0

    tokens = list(
        UserDevice.objects.filter(
            user=user,
            is_active=True,
        )
        .exclude(push_token='')
        .values_list('push_token', flat=True)
    )
    if not tokens:
        return 0

    clean_data = {str(k): str(v) for k, v in (data or {}).items()}
    clean_data.setdefault('badge_count', str(badge_count))

    if service_account:
        return _send_fcm_v1(
            service_account,
            tokens,
            title=title,
            body=body,
            data=clean_data,
            badge_count=badge_count,
            high_priority_call=high_priority_call,
            collapse_key=collapse_key,
            send_notification=send_notification,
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
    )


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
        send_push_to_user(recipient, title, body, data=push_data, badge_count=badge)

    return notification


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

    for participant in participants:
        # The inbox moves for every recipient, muted or not: mute silences
        # alerts, not the list.
        broadcast_chat_activity(participant.user_id, conversation.id, message)
        if participant.is_muted:
            continue

        from accounts.user_preferences import (
            is_notifications_muted,
            get_section_preferences,
            should_show_preview,
        )

        user_id = participant.user_id
        if is_notifications_muted(user_id):
            continue

        notif_prefs = get_section_preferences(user_id, 'notifications')
        if conversation.type == 'group' and not notif_prefs.get('group_alerts', True):
            continue
        if conversation.type == 'direct' and not notif_prefs.get('message_alerts', True):
            continue

        msg_body = body if should_show_preview(user_id) else 'New message'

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
        )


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


def notify_incoming_call(call):
    """Send a high-priority push wakeup to the callee when a call starts ringing."""
    from accounts.user_preferences import is_notifications_muted, get_section_preferences

    if is_notifications_muted(call.callee_id):
        return 0

    notif_prefs = get_section_preferences(call.callee_id, 'notifications')
    if not notif_prefs.get('call_alerts', True):
        return 0

    prefs = _user_notification_prefs(call.callee)
    if not prefs.push_notifications_enabled:
        return 0

    caller_name = _sender_display_name(call.caller)
    call_label = 'video' if call.call_type == 'video' else 'voice'
    badge = get_badge_count(call.callee)
    return send_push_to_user(
        call.callee,
        caller_name,
        f'Incoming {call_label} call',
        data={
            'type': 'incoming_call',
            'call_id': str(call.id),
            'call_type': call.call_type,
            'conversation_id': str(call.conversation_id),
            'caller_id': str(call.caller_id),
            'caller_name': caller_name,
            'status': call.status,
        },
        badge_count=badge,
        high_priority_call=True,
        collapse_key=f'call_{call.id}',
        send_notification=True,
    )


def notify_call_status_push(call, event_type):
    """Send a silent high-priority data push to dismiss/update background call UI."""
    prefs = _user_notification_prefs(call.callee)
    if not prefs.push_notifications_enabled:
        return 0

    return send_push_to_user(
        call.callee,
        '',
        '',
        data={
            'type': event_type,
            'call_id': str(call.id),
            'call_type': call.call_type,
            'conversation_id': str(call.conversation_id),
            'status': call.status,
        },
        badge_count=get_badge_count(call.callee),
        high_priority_call=True,
        collapse_key=f'call_{call.id}',
        send_notification=False,
    )


def notify_missed_call(call):
    from accounts.user_preferences import is_notifications_muted, get_section_preferences

    if is_notifications_muted(call.callee_id):
        return

    notif_prefs = get_section_preferences(call.callee_id, 'notifications')
    if not notif_prefs.get('call_alerts', True):
        return

    title = 'Missed call'
    body = f'Missed {_sender_display_name(call.caller)} call'
    create_notification(
        recipient=call.callee,
        sender=call.caller,
        notification_type='missed_call',
        title=title,
        body=body,
        conversation=call.conversation,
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
    total_messages_purged = 0
    conversations = Conversation.objects.filter(disappearing_duration__gt=0)

    for conv in conversations:
        cutoff = now - timedelta(seconds=conv.disappearing_duration)
        expired = Message.objects.filter(conversation=conv, created_at__lt=cutoff)
        count = expired.count()
        if count > 0:
            if not dry_run:
                for msg in expired:
                    if msg.attachment:
                        try:
                            msg.attachment.delete(save=False)
                        except Exception:
                            pass
                deleted_count, _ = expired.delete()
                total_messages_purged += deleted_count
            else:
                total_messages_purged += count

    return {
        "conversations_checked": conversations.count(),
        "messages_purged": total_messages_purged,
        "dry_run": dry_run,
    }

