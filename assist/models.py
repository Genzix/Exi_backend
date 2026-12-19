"""
Storage for the AI Assist Hub.

EXI chats are read on the phone only. What reaches this server is a short
record the phone encrypted (`AssistItem.payload`, which nothing here can
open) beside the few plain fields needed to schedule, merge and rank it.
"""
import datetime
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from .catalog import CATEGORIES, ENGINES


class AssistSettings(models.Model):
    """EXI Controls. One row per person, made on first use."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='assist_settings'
    )
    # Consent to keep encrypted records here. Off until asked for; turning it
    # off deletes them (services.set_sync).
    sync_enabled = models.BooleanField(default=False)
    promise_keeper = models.BooleanField(default=True)
    relationship = models.BooleanField(default=True)
    silent_helper = models.BooleanField(default=True)
    auto_close = models.BooleanField(default=True)
    categories_off = models.JSONField(default=list, blank=True)

    timezone = models.CharField(max_length=64, default='Asia/Kolkata')
    push_enabled = models.BooleanField(default=True)
    max_push_per_day = models.PositiveSmallIntegerField(default=3)  # 0: no limit
    # Equal times: no quiet hours.
    quiet_from = models.TimeField(default=datetime.time(22, 0))
    quiet_to = models.TimeField(default=datetime.time(8, 0))
    # Focus / Driving: the phone says until when.
    paused_until = models.DateTimeField(null=True, blank=True)
    digest_push = models.BooleanField(default=False)
    digest_at = models.TimeField(default=datetime.time(8, 0))
    last_digest_on = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class AssistChatOff(models.Model):
    """A chat the person switched EXI's AI off for."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    conversation = models.ForeignKey(
        'chats.Conversation', on_delete=models.CASCADE, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'conversation'], name='uniq_assist_chat_off'),
        ]


class SelectedContact(models.Model):
    """Someone the person chose for Stay Connected. Nobody else's calls are
    ever looked at."""

    LABELS = [(v, v.title()) for v in (
        'parent', 'partner', 'child', 'sibling', 'family', 'friend', 'colleague', 'other',
    )]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='assist_contacts'
    )
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+'
    )
    label = models.CharField(max_length=12, choices=LABELS, default='family')
    missed_calls = models.BooleanField(default=True)
    missed_call_threshold = models.PositiveSmallIntegerField(default=2)
    push = models.BooleanField(default=False)
    # How often they want to talk; null: never suggest it.
    interval_days = models.PositiveSmallIntegerField(null=True, blank=True)

    # "Called another way".
    last_contact_at = models.DateTimeField(null=True, blank=True)
    # Dismissed: only what happens after this counts again.
    missed_quiet_from = models.DateTimeField(null=True, blank=True)
    gap_quiet_from = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(fields=['user', 'contact'], name='uniq_assist_contact'),
        ]


class AssistItem(models.Model):
    """One event worth a card: a promise, a deadline, missed calls.

    suggested ──confirm──> active ──complete──> done
        └──decline──> dismissed <──dismiss──┘
    deleted is a tombstone, so the person's other phones drop it too.
    """

    STATES = [(s, s.title()) for s in ('suggested', 'active', 'done', 'dismissed', 'deleted')]
    OPEN = ('suggested', 'active')
    DIRECTIONS = (('mine', 'Mine'), ('waiting', 'Waiting on'))
    REPEATS = [(r, r.title()) for r in ('none', 'daily', 'weekly', 'monthly', 'yearly')]
    # Who rings for it. The app already sets an alarm on the phone, so the
    # server only pushes when told to: one event, one reminder.
    REMIND_VIA = (('device', 'Phone alarm'), ('server', 'Push'))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='assist_items'
    )
    # The phone's own id: sending the same record twice saves it once.
    client_id = models.CharField(max_length=64, blank=True)
    # Same event, same key. A keyed hash made on the phone (hex), so it
    # says nothing here; server-made cards use a readable one.
    dedupe_key = models.CharField(max_length=64, blank=True)

    engine = models.CharField(max_length=12, choices=ENGINES)
    category = models.CharField(
        max_length=12, choices=[(k, c.label) for k, c in CATEGORIES.items()]
    )
    reason = models.CharField(max_length=20)
    state = models.CharField(max_length=10, choices=STATES, default='active')
    direction = models.CharField(max_length=8, choices=DIRECTIONS, default='mine')
    confidence = models.PositiveSmallIntegerField(default=100)
    # The person said yes to it. Nothing else is ever pushed.
    confirmed = models.BooleanField(default=False)
    sensitive = models.BooleanField(default=False)

    payload = models.TextField(blank=True)  # base64, encrypted by the phone
    facts = models.JSONField(default=dict, blank=True)  # server-made cards only

    conversation = models.ForeignKey(
        'chats.Conversation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    message_id = models.UUIDField(null=True, blank=True)
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    due_at = models.DateTimeField(null=True, blank=True)
    due_exact = models.BooleanField(default=False)
    remind_at = models.DateTimeField(null=True, blank=True)
    remind_via = models.CharField(max_length=6, choices=REMIND_VIA, default='device')
    repeat = models.CharField(max_length=8, choices=REPEATS, default='none')
    # First due date of a repeating item: the 31st stays the 31st after Feb.
    series_start = models.DateTimeField(null=True, blank=True)
    snoozed_until = models.DateTimeField(null=True, blank=True)
    postponed = models.PositiveSmallIntegerField(default=0)

    # When the server should push, quiet hours applied; null: it shouldn't.
    push_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)

    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.CharField(max_length=12, blank=True)  # user / call / auto

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'dedupe_key'],
                condition=Q(state__in=('suggested', 'active')) & ~Q(dedupe_key=''),
                name='one_open_assist_item_per_event',
            ),
            models.UniqueConstraint(
                fields=['user', 'client_id'],
                condition=~Q(client_id=''),
                name='uniq_assist_client_id',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'state', 'due_at'], name='assist_user_state_due_idx'),
            models.Index(fields=['user', 'updated_at', 'id'], name='assist_user_sync_idx'),
            models.Index(
                fields=['push_at'], name='assist_push_idx', condition=Q(push_at__isnull=False)
            ),
        ]

    @property
    def is_open(self):
        return self.state in self.OPEN

    @property
    def similar_key(self):
        return f'{self.category}:{self.reason}'


class SignalPreference(models.Model):
    """What the person does with a kind of card: the learning loop.

    scope 'event' is one dedupe_key ("Never suggest this"), 'similar' is a
    category:reason ("Disable similar alerts").
    """

    SCOPES = (('event', 'This event'), ('similar', 'Similar alerts'))

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='assist_preferences'
    )
    scope = models.CharField(max_length=8, choices=SCOPES)
    value = models.CharField(max_length=64)
    acted = models.PositiveIntegerField(default=0)
    dismissed = models.PositiveIntegerField(default=0)
    muted = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'scope', 'value'], name='uniq_assist_signal_pref'
            ),
        ]


class AssistPush(models.Model):
    """A push that went out. The unique key is what makes it go out once."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    key = models.CharField(max_length=100)
    sent_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'key'], name='uniq_assist_push'),
        ]
        indexes = [models.Index(fields=['user', 'sent_at'], name='assist_push_user_sent_idx')]
