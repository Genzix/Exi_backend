"""APNs VoIP pushes: what makes an iPhone ring (CallKit) with exi closed.

FCM can't send these, so they go straight to Apple over HTTP/2 with a
token-based (.p8) key. Configure in .env:

    APNS_KEY_ID=ABC123DEFG          # the key's id (Apple Developer > Keys)
    APNS_TEAM_ID=XYZ987TEAM         # your Team ID
    APNS_AUTH_KEY_FILE=/path/AuthKey_ABC123DEFG.p8   # or APNS_AUTH_KEY (PEM text)
    APNS_BUNDLE_ID=com.example.exi  # the app's bundle id
    APNS_USE_SANDBOX=True           # True for Xcode / debug builds, False for TestFlight + App Store

Rules Apple enforces on the phone, which shape what we send here:

* Every VoIP push must make the app report a call to CallKit, or iOS
  kills it and, after a few times, stops delivering VoIP pushes at all.
  So we only send them for a call that starts ringing, and for the two
  events that stop a ring the phone can't otherwise learn about
  (`call_cancelled`, `call_missed`). Everything else reaches an app that
  is running anyway (it answered or declined), over its socket.
* `apns-expiration` is the ring window: a phone that comes back online
  after the call stopped ringing never gets it.
"""

import json
import logging
import threading
import time

from django.conf import settings
from django.core.cache import cache

from accounts.models import UserDevice

logger = logging.getLogger(__name__)

# The events that stop a ring the phone shows from a VoIP push.
VOIP_END_EVENTS = frozenset({'call_cancelled', 'call_missed'})

_client = None
_client_sandbox = None
_client_lock = threading.Lock()


def _config():
    key_id = (getattr(settings, 'APNS_KEY_ID', '') or '').strip()
    team_id = (getattr(settings, 'APNS_TEAM_ID', '') or '').strip()
    bundle_id = (getattr(settings, 'APNS_BUNDLE_ID', '') or '').strip()
    key = (getattr(settings, 'APNS_AUTH_KEY', '') or '').strip()
    key_file = (getattr(settings, 'APNS_AUTH_KEY_FILE', '') or '').strip()
    if not key and key_file:
        try:
            with open(key_file, 'r', encoding='utf-8') as fh:
                key = fh.read().strip()
        except OSError as exc:
            logger.warning('Could not read APNS_AUTH_KEY_FILE %s: %s', key_file, exc)
            return None
    if not (key_id and team_id and bundle_id and key):
        return None
    # Env vars often carry the PEM with literal "\n".
    key = key.replace('\\n', '\n')
    return {
        'key_id': key_id,
        'team_id': team_id,
        'bundle_id': bundle_id,
        'key': key,
        'sandbox': bool(getattr(settings, 'APNS_USE_SANDBOX', False)),
    }


def is_configured():
    return _config() is not None


def _provider_token(cfg):
    """ES256 JWT for APNs. Apple wants it refreshed between 20 and 60
    minutes (and rejects refreshing more often than every 20)."""
    cache_key = f"apns_jwt:{cfg['team_id']}:{cfg['key_id']}"
    token = cache.get(cache_key)
    if token:
        return token
    import jwt

    token = jwt.encode(
        {'iss': cfg['team_id'], 'iat': int(time.time())},
        cfg['key'],
        algorithm='ES256',
        headers={'kid': cfg['key_id']},
    )
    if isinstance(token, bytes):
        token = token.decode('utf-8')
    cache.set(cache_key, token, 50 * 60)
    return token


def _http_client(sandbox):
    """One HTTP/2 connection, reused: Apple asks providers not to open a
    connection per push (it can be treated as a denial-of-service)."""
    global _client, _client_sandbox
    with _client_lock:
        if _client is None or _client_sandbox != sandbox:
            import httpx

            if _client is not None:
                try:
                    _client.close()
                except Exception:
                    pass
            host = 'api.sandbox.push.apple.com' if sandbox else 'api.push.apple.com'
            _client = httpx.Client(http2=True, base_url=f'https://{host}', timeout=10)
            _client_sandbox = sandbox
        return _client


def send_voip(tokens, payload, *, expires_at=None, collapse_id=None):
    """Sends [payload] as a VoIP push to each token. Returns how many APNs
    accepted. Never raises: a failed push must not fail the call."""
    cfg = _config()
    if cfg is None:
        if tokens and cache.add('apns_disabled_warned', 1, 600):
            logger.warning(
                'APNs not configured (APNS_KEY_ID, APNS_TEAM_ID, APNS_BUNDLE_ID, '
                'APNS_AUTH_KEY_FILE): iPhones with exi closed will not ring.'
            )
        return 0
    try:
        client = _http_client(cfg['sandbox'])
        auth = _provider_token(cfg)
    except ImportError:
        logger.warning('APNs needs httpx[http2]: pip install "httpx[http2]"')
        return 0
    except Exception as exc:
        logger.warning('APNs setup failed: %s', exc)
        return 0

    headers = {
        'authorization': f'bearer {auth}',
        'apns-topic': f"{cfg['bundle_id']}.voip",
        'apns-push-type': 'voip',
        'apns-priority': '10',
        # 0 = deliver now or never. A ring that arrives late is useless.
        'apns-expiration': str(int(expires_at.timestamp())) if expires_at else '0',
    }
    if collapse_id:
        headers['apns-collapse-id'] = collapse_id[:64]
    body = json.dumps(payload, separators=(',', ':')).encode('utf-8')

    sent = 0
    for token in tokens:
        try:
            resp = client.post(f'/3/device/{token}', content=body, headers=headers)
        except Exception as exc:
            logger.warning('APNs request failed: %s', exc)
            continue
        if resp.status_code == 200:
            sent += 1
            continue
        reason = ''
        try:
            reason = resp.json().get('reason', '')
        except ValueError:
            pass
        if resp.status_code == 410 or reason in ('BadDeviceToken', 'Unregistered', 'DeviceTokenNotForTopic'):
            # Uninstalled, or a sandbox token sent to production (or the
            # reverse): stop using it; the app re-registers on next start.
            UserDevice.objects.filter(voip_token=token).update(voip_token='')
            logger.info('APNs dropped VoIP token (%s %s)', resp.status_code, reason)
        elif resp.status_code == 403 and reason in ('ExpiredProviderToken', 'InvalidProviderToken'):
            cache.delete(f"apns_jwt:{cfg['team_id']}:{cfg['key_id']}")
            logger.warning('APNs rejected the provider token: %s', reason)
        else:
            logger.warning('APNs VoIP push error %s: %s', resp.status_code, reason or resp.text[:200])
    return sent


def voip_tokens_for(user):
    return list(
        UserDevice.objects.filter(user=user, is_active=True)
        .exclude(voip_token='')
        .values_list('voip_token', flat=True)
    )
