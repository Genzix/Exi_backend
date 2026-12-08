"""
Minimal LiveKit client: room tokens, webhook verification, server API.

LiveKit tokens and webhook signatures are plain HS256 JWTs signed with the
API secret, and the server API is JSON over HTTP (Twirp), so this needs only
PyJWT (already here through simplejwt) and the standard library, not the
livekit-api SDK and its async stack.

Docs: https://docs.livekit.io/home/get-started/authentication/
      https://docs.livekit.io/home/server/webhooks/
"""
import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request

import jwt
from django.conf import settings

logger = logging.getLogger('chats.calls')

API_TIMEOUT = 5  # seconds; the server API is never on a user's critical path


class LiveKitNotConfigured(Exception):
    pass


def is_configured():
    return bool(
        getattr(settings, 'LIVEKIT_URL', '')
        and getattr(settings, 'LIVEKIT_API_KEY', '')
        and getattr(settings, 'LIVEKIT_API_SECRET', '')
    )


def _require_config():
    if not is_configured():
        raise LiveKitNotConfigured('LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET not set')


def _sign(claims, ttl):
    now = int(time.time())
    payload = {
        'iss': settings.LIVEKIT_API_KEY,
        'nbf': now - 10,  # tolerate small clock skew on the SFU
        'exp': now + ttl,
        **claims,
    }
    return jwt.encode(payload, settings.LIVEKIT_API_SECRET, algorithm='HS256')


def room_token(*, room, identity, name='', metadata=None, can_publish_video=True, ttl=None):
    """A token that lets [identity] join [room] only. Voice calls can't
    publish a camera at all: the SFU enforces it, not just the app."""
    _require_config()
    ttl = int(ttl or getattr(settings, 'LIVEKIT_TOKEN_TTL', 600))
    sources = ['microphone']
    if can_publish_video:
        sources += ['camera', 'screen_share', 'screen_share_audio']
    grant = {
        'room': room,
        'roomJoin': True,
        'canPublish': True,
        'canSubscribe': True,
        'canPublishData': True,
        'canPublishSources': sources,
        'canUpdateOwnMetadata': False,
    }
    token = _sign(
        {
            'sub': str(identity),
            'name': name or '',
            'metadata': json.dumps(metadata or {}),
            'video': grant,
        },
        ttl,
    )
    return token, ttl


def _admin_token(room=None):
    grant = {'roomAdmin': True, 'roomCreate': True, 'roomList': True}
    if room:
        grant['room'] = room
    return _sign({'video': grant}, 60)


def api_url():
    url = (getattr(settings, 'LIVEKIT_API_URL', '') or settings.LIVEKIT_URL).rstrip('/')
    if url.startswith('wss://'):
        return 'https://' + url[len('wss://'):]
    if url.startswith('ws://'):
        return 'http://' + url[len('ws://'):]
    return url


NOT_FOUND = object()


def _room_service(method, body, room=None):
    """POST to LiveKit's RoomService. Returns the decoded reply, NOT_FOUND
    for a 404, or None on any other failure. Never raises: callers run it
    after commit, and a failed admin call must not undo what the database
    already says."""
    if not is_configured():
        return None
    req = urllib.request.Request(
        f'{api_url()}/twirp/livekit.RoomService/{method}',
        data=json.dumps(body).encode(),
        headers={
            'Authorization': f'Bearer {_admin_token(room)}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        # not_found: room already gone / participant already left — fine.
        if exc.code == 404:
            return NOT_FOUND
        logger.warning('LiveKit %s failed: HTTP %s %s', method, exc.code, exc.read()[:200])
    except Exception as exc:
        logger.warning('LiveKit %s failed: %s', method, exc)
    return None


def create_room(room, *, max_participants=0, empty_timeout=60):
    """Make the room up front so LiveKit itself caps its size. Optional:
    LiveKit also creates a room on first join."""
    return _room_service(
        'CreateRoom',
        {
            'name': room,
            'max_participants': int(max_participants or 0),
            'empty_timeout': int(empty_timeout),
            'departure_timeout': 20,
        },
        room,
    )


def remove_participant(room, identity):
    """Kick [identity] out of [room] now (their token may still be valid)."""
    return _room_service('RemoveParticipant', {'room': room, 'identity': str(identity)}, room)


def get_participant(room, identity):
    """[identity]'s live session in [room]: a dict (with `sid`), NOT_FOUND
    if they have none, or None if LiveKit couldn't be asked."""
    return _room_service('GetParticipant', {'room': room, 'identity': str(identity)}, room)


def delete_room(room):
    """End the room's media for everyone still in it."""
    return _room_service('DeleteRoom', {'room': room}, room)


def verify_webhook(body, auth_header):
    """Return the webhook event dict if LiveKit signed [body], else None.

    LiveKit sends a JWT in Authorization, signed with our API secret and
    issued by our API key, whose `sha256` claim is base64(sha256(body)).
    """
    if not is_configured() or not auth_header:
        return None
    token = auth_header.split(' ', 1)[1] if auth_header.lower().startswith('bearer ') else auth_header
    try:
        claims = jwt.decode(
            token,
            settings.LIVEKIT_API_SECRET,
            algorithms=['HS256'],
            options={'verify_aud': False},
            leeway=30,
        )
    except jwt.PyJWTError:
        return None
    if claims.get('iss') != settings.LIVEKIT_API_KEY:
        return None
    digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
    if not hmac.compare_digest(str(claims.get('sha256', '')), digest):
        return None
    try:
        event = json.loads(body)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None
