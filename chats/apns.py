"""
Direct APNs VoIP pushes (PushKit) for iPhones: no Firebase and no third
party, just Apple's HTTP/2 API with a token-based (.p8) key.

Why not FCM for iOS calls: FCM can't send `voip` pushes, and only a VoIP
push can wake a killed iPhone app and raise the native CallKit call screen.

Apple's rule: every VoIP push MUST be reported to CallKit by the app, or
iOS kills it and eventually stops delivering VoIP pushes. So send them
only for things the phone shows as a call: a new incoming call, and the
end of one that may still be ringing there (cancelled / missed).

Settings (all required to enable):
    APNS_TEAM_ID, APNS_KEY_ID, APNS_AUTH_KEY_FILE (or APNS_AUTH_KEY: the
    .p8 contents), APNS_BUNDLE_ID (the app's bundle id).
"""
import logging
import threading
import time

from django.conf import settings

logger = logging.getLogger(__name__)

HOSTS = {
    'production': 'https://api.push.apple.com',
    'sandbox': 'https://api.sandbox.push.apple.com',
}
# Apple: refresh the provider token between 20 and 60 minutes.
_JWT_TTL = 50 * 60
# Errors meaning the token will never work again: forget it.
_DEAD_TOKEN_REASONS = {'BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic'}

_lock = threading.Lock()
_jwt_cache = {'token': None, 'issued': 0.0}
_client = None


def _setting(name, default=''):
    return (getattr(settings, name, '') or default).strip()


def _auth_key():
    inline = _setting('APNS_AUTH_KEY')
    if inline:
        return inline.replace('\\n', '\n')
    path = _setting('APNS_AUTH_KEY_FILE')
    if not path:
        return ''
    try:
        with open(path, encoding='utf-8') as fh:
            return fh.read()
    except OSError as exc:
        logger.warning('APNs key file unreadable: %s', exc)
        return ''


def is_configured():
    return bool(_setting('APNS_TEAM_ID') and _setting('APNS_KEY_ID') and _setting('APNS_BUNDLE_ID') and _auth_key())


def _provider_token():
    import jwt  # PyJWT (via djangorestframework-simplejwt) + cryptography for ES256

    with _lock:
        now = time.time()
        if _jwt_cache['token'] and now - _jwt_cache['issued'] < _JWT_TTL:
            return _jwt_cache['token']
        token = jwt.encode(
            {'iss': _setting('APNS_TEAM_ID'), 'iat': int(now)},
            _auth_key(),
            algorithm='ES256',
            headers={'kid': _setting('APNS_KEY_ID')},
        )
        _jwt_cache.update(token=token, issued=now)
        return token


def _http():
    """One HTTP/2 connection pool for the process (APNs wants it reused)."""
    global _client
    with _lock:
        if _client is None:
            import httpx

            _client = httpx.Client(http2=True, timeout=10.0)
        return _client


def send_voip(devices, payload, *, expires_at=None, collapse_id=None):
    """Sends a VoIP push to each of [devices] (UserDevice rows with a
    voip_token). Returns how many APNs accepted."""
    if not devices or not is_configured():
        if devices and not is_configured():
            logger.warning('APNs not configured (APNS_*): iPhones cannot ring while closed.')
        return 0
    from accounts.models import UserDevice

    topic = f"{_setting('APNS_BUNDLE_ID')}.voip"
    headers = {
        'apns-topic': topic,
        'apns-push-type': 'voip',
        'apns-priority': '10',
        # 0 = deliver now or never: a late call is a dead call.
        'apns-expiration': str(int(expires_at) if expires_at else 0),
    }
    if collapse_id:
        headers['apns-collapse-id'] = str(collapse_id)[:64]

    sent = 0
    for device in devices:
        env = device.apns_environment if device.apns_environment in HOSTS else 'production'
        url = f"{HOSTS[env]}/3/device/{device.voip_token}"
        try:
            resp = _http().post(
                url,
                json=payload,
                headers={**headers, 'authorization': f'bearer {_provider_token()}'},
            )
        except Exception as exc:  # network: the call still rings once the app opens
            logger.warning('APNs VoIP push failed: %s', exc)
            continue
        if resp.status_code == 200:
            sent += 1
            continue
        reason = ''
        try:
            reason = resp.json().get('reason', '')
        except Exception:
            pass
        if resp.status_code == 410 or reason in _DEAD_TOKEN_REASONS:
            UserDevice.objects.filter(pk=device.pk).update(voip_token='')
        elif reason == 'ExpiredProviderToken':
            with _lock:
                _jwt_cache['token'] = None
        logger.warning('APNs VoIP %s for device %s: %s', resp.status_code, device.pk, reason)
    return sent
