"""
Other apps (e.g. a telemedicine backend) using Exi's calls as a service.

* IntegrationClient: one app allowed to call /api/integrations/, with its
  API key (only a hash is kept) and where its webhooks go.
* ExternalUser: that app's user (its own id) mapped to a "shadow" Exi user,
  who can't log in to Exi and exists only so calls have people in them.
* ExternalCall: one Exi call made for that app, with the app's own
  reference (e.g. its consultation id).
* IntegrationEvent: the outbox of webhooks owed to the app.
"""
import hashlib
import hmac
import secrets
import uuid

from django.conf import settings
from django.db import models

KEY_PREFIX = 'exi_int_'


def hash_key(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


class IntegrationClient(models.Model):
    name = models.CharField(max_length=100, unique=True)
    # First characters of the key after KEY_PREFIX: finds the row, while
    # the key itself is checked against key_hash.
    key_lookup = models.CharField(max_length=12, unique=True, editable=False)
    key_hash = models.CharField(max_length=64, editable=False)
    webhook_url = models.URLField(blank=True)
    webhook_secret = models.CharField(max_length=64, editable=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def set_new_key(self):
        """Give the client a new API key and return it. Only its hash is
        kept: show the returned value once."""
        lookup = secrets.token_hex(6)
        raw = f'{KEY_PREFIX}{lookup}_{secrets.token_urlsafe(32)}'
        self.key_lookup = lookup
        self.key_hash = hash_key(raw)
        if not self.webhook_secret:
            self.webhook_secret = secrets.token_hex(32)
        return raw

    @classmethod
    def from_key(cls, raw):
        raw = (raw or '').strip()
        if not raw.startswith(KEY_PREFIX):
            return None
        lookup = raw[len(KEY_PREFIX):].split('_', 1)[0]
        client = cls.objects.filter(key_lookup=lookup, is_active=True).first()
        if client is None or not hmac.compare_digest(client.key_hash, hash_key(raw)):
            return None
        return client


class ExternalUser(models.Model):
    client = models.ForeignKey(IntegrationClient, on_delete=models.CASCADE, related_name='users')
    external_id = models.CharField(max_length=100)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='integration_identity',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('client', 'external_id')

    def __str__(self):
        return f'{self.client}:{self.external_id}'


class ExternalCall(models.Model):
    client = models.ForeignKey(IntegrationClient, on_delete=models.CASCADE, related_name='calls')
    external_ref = models.CharField(max_length=100)
    call = models.OneToOneField('chats.Call', on_delete=models.CASCADE, related_name='integration')
    host = models.ForeignKey(ExternalUser, on_delete=models.CASCADE, related_name='+')
    guest = models.ForeignKey(ExternalUser, on_delete=models.CASCADE, related_name='+')
    # Started on their own once both people are in the call.
    auto_record = models.BooleanField(default=False)
    auto_transcribe = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['client', 'external_ref'], name='extcall_client_ref_idx')]

    def __str__(self):
        return f'{self.client}:{self.external_ref} -> {self.call_id}'


class IntegrationEvent(models.Model):
    """A webhook owed to a client. Sent right after the change commits;
    `manage.py deliver_integration_events` (cron) retries failures."""

    MAX_ATTEMPTS = 8

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.ForeignKey(IntegrationClient, on_delete=models.CASCADE, related_name='events')
    type = models.CharField(max_length=40)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['delivered_at', 'next_attempt_at'], name='intevent_pending_idx'),
        ]

    def __str__(self):
        return f'{self.type} -> {self.client} ({"sent" if self.delivered_at else "pending"})'
