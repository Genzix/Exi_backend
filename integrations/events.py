"""
Webhooks to integration clients.

Every event is written to IntegrationEvent in the same transaction as the
change it reports, then POSTed after commit. A failed POST is retried by
`manage.py deliver_integration_events` (cron, e.g. every minute) with
backoff, up to IntegrationEvent.MAX_ATTEMPTS times.

Request
-------
    POST <client.webhook_url>
    Content-Type: application/json
    X-Exi-Event: call.ended
    X-Exi-Delivery: <event id, the same on every retry: dedupe on it>
    X-Exi-Timestamp: <unix seconds>
    X-Exi-Signature: v1=<hex HMAC-SHA256(webhook_secret, "<timestamp>.<body>")>

    {"id": "...", "type": "call.ended", "created_at": "...", "data": {...}}

Any 2xx answer counts as delivered.

Events: call.active, call.ended, recording.ready, recording.failed,
transcript.ready, transcript.empty.
"""
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from datetime import timedelta

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import IntegrationEvent

logger = logging.getLogger('integrations')

TIMEOUT = 4  # seconds
# A delivery attempt holds the event this long, so two senders don't both send it.
LEASE = timedelta(seconds=60)


def sign(secret, timestamp, body):
    mac = hmac.new(secret.encode(), f'{timestamp}.'.encode() + body, hashlib.sha256)
    return f'v1={mac.hexdigest()}'


def emit(client, type_, data):
    """Owe [client] the webhook [type_]. Call inside the transaction making
    the change: it is sent only if that commits."""
    if not client.webhook_url:
        return None
    event = IntegrationEvent(client=client, type=type_, payload={})
    event.payload = json.loads(json.dumps({
        'id': str(event.id),
        'type': type_,
        'created_at': timezone.now().isoformat(),
        'data': data,
    }, cls=DjangoJSONEncoder))
    event.save()
    event_id = event.id
    transaction.on_commit(lambda: deliver(event_id))
    return event


def _backoff(attempts):
    return timedelta(seconds=min(30 * 2 ** max(0, attempts - 1), 6 * 60 * 60))


def deliver(event_id):
    """Try to send one event now. Returns True when it was delivered."""
    now = timezone.now()
    event = (
        IntegrationEvent.objects.select_related('client')
        .filter(id=event_id, delivered_at__isnull=True).first()
    )
    if event is None or event.attempts >= IntegrationEvent.MAX_ATTEMPTS:
        return False
    # Claim it: only one sender gets past this for a given attempt.
    claimed = IntegrationEvent.objects.filter(
        id=event.id, attempts=event.attempts, delivered_at__isnull=True,
    ).update(attempts=event.attempts + 1, next_attempt_at=now + LEASE)
    if not claimed:
        return False
    attempts = event.attempts + 1

    client = event.client
    body = json.dumps(event.payload, separators=(',', ':')).encode()
    ts = str(int(time.time()))
    req = urllib.request.Request(
        client.webhook_url,
        data=body,
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'Exi-Integrations/1',
            'X-Exi-Event': event.type,
            'X-Exi-Delivery': str(event.id),
            'X-Exi-Timestamp': ts,
            'X-Exi-Signature': sign(client.webhook_secret, ts, body),
        },
    )
    error = ''
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            if 200 <= resp.status < 300:
                IntegrationEvent.objects.filter(id=event.id).update(
                    delivered_at=timezone.now(), next_attempt_at=None, last_error='',
                )
                return True
            error = f'HTTP {resp.status}'
    except urllib.error.HTTPError as exc:
        error = f'HTTP {exc.code}'
    except Exception as exc:
        error = str(exc) or exc.__class__.__name__

    retry = attempts < IntegrationEvent.MAX_ATTEMPTS
    IntegrationEvent.objects.filter(id=event.id).update(
        last_error=error[:255],
        next_attempt_at=timezone.now() + _backoff(attempts) if retry else None,
    )
    logger.warning('webhook %s %s to %s failed (%s, attempt %s)',
                   event.type, event.id, client, error, attempts)
    return False


def deliver_pending(limit=200):
    """Retry what is due. Returns (sent, failed)."""
    now = timezone.now()
    due = (
        IntegrationEvent.objects.filter(
            delivered_at__isnull=True,
            attempts__lt=IntegrationEvent.MAX_ATTEMPTS,
            client__is_active=True,
        )
        .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        .values_list('id', flat=True)[:limit]
    )
    sent = failed = 0
    for event_id in list(due):
        if deliver(event_id):
            sent += 1
        else:
            failed += 1
    return sent, failed
