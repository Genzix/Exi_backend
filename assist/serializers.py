import base64
import binascii
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import serializers

from chats.models import ConversationParticipant

from .catalog import CATEGORIES, CLIENT_REASONS
from .models import AssistItem, AssistSettings, SelectedContact

MAX_PAYLOAD = 4096
# AES-GCM's nonce and tag alone: nothing shorter can be an encrypted record.
MIN_PAYLOAD_BYTES = 28
FURTHEST = timedelta(days=366 * 20)


def my_chat(user, chat_id):
    part = ConversationParticipant.objects.select_related('conversation').filter(
        user=user, conversation_id=chat_id, deleted_at__isnull=True
    ).first()
    return part.conversation if part else None


def known_contact(user, contact_id):
    """The person, if they share a direct chat with [user]. Anyone else is
    'not found', so ids can't be probed for names."""
    if contact_id == user.id:
        return None
    return get_user_model().objects.filter(
        pk=contact_id,
        conversationparticipant__conversation__type='direct',
        conversationparticipant__conversation__conversationparticipant__user=user,
    ).distinct().first()


class FutureLimited(serializers.DateTimeField):
    def to_internal_value(self, value):
        at = super().to_internal_value(value)
        now = timezone.now()
        if not now - timedelta(days=366) < at < now + FURTHEST:
            raise serializers.ValidationError('This date is out of range.')
        return at


class PayloadField(serializers.CharField):
    """Base64 of what the phone encrypted. Refusing anything else keeps a
    client bug from leaving someone's words here in the clear."""

    def __init__(self, **kwargs):
        super().__init__(max_length=MAX_PAYLOAD, **kwargs)

    def to_internal_value(self, value):
        value = super().to_internal_value(value)
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raw = b''
        if len(raw) < MIN_PAYLOAD_BYTES:
            raise serializers.ValidationError('Send the encrypted record, base64 encoded.')
        return value


class _ItemFields(serializers.Serializer):
    payload = PayloadField()
    category = serializers.ChoiceField(choices=list(CATEGORIES))
    sensitive = serializers.BooleanField(required=False)
    due_at = FutureLimited(required=False, allow_null=True)
    due_exact = serializers.BooleanField(required=False)
    remind_at = FutureLimited(required=False, allow_null=True)
    remind_via = serializers.ChoiceField(choices=AssistItem.REMIND_VIA, required=False)
    repeat = serializers.ChoiceField(choices=AssistItem.REPEATS, required=False)

    def validate(self, data):
        current = self.instance
        due = data['due_at'] if 'due_at' in data else getattr(current, 'due_at', None)
        repeat = data.get('repeat') or getattr(current, 'repeat', 'none')
        if repeat != 'none' and due is None:
            raise serializers.ValidationError({'due_at': 'A repeating reminder needs a date.'})
        return data


class ItemEditSerializer(_ItemFields):
    """PATCH: use with partial=True."""


class ItemCreateSerializer(_ItemFields):
    client_id = serializers.RegexField(r'^[\w.:-]{1,64}$', required=False)
    dedupe_key = serializers.RegexField(
        r'^[0-9a-f]{32,64}$', required=False,
        error_messages={'invalid': 'Send a keyed hash (hex), not the words.'},
    )
    engine = serializers.ChoiceField(choices=['promise', 'silent'])
    reason = serializers.ChoiceField(choices=CLIENT_REASONS)
    direction = serializers.ChoiceField(choices=AssistItem.DIRECTIONS, default='mine')
    confidence = serializers.IntegerField(min_value=0, max_value=100, default=100)
    confirmed = serializers.BooleanField(default=False)
    conversation_id = serializers.UUIDField(required=False, allow_null=True)
    message_id = serializers.UUIDField(required=False, allow_null=True)
    contact_id = serializers.IntegerField(required=False, allow_null=True)

    def validate(self, data):
        data = super().validate(data)
        user = self.context['request'].user
        chat_id, contact_id = data.pop('conversation_id', None), data.pop('contact_id', None)
        if chat_id:
            data['conversation'] = my_chat(user, chat_id)
            if data['conversation'] is None:
                raise serializers.ValidationError({'conversation_id': 'Chat not found.'})
        elif data.get('message_id'):
            raise serializers.ValidationError({'message_id': 'Say which chat it is in.'})
        if contact_id:
            data['contact'] = known_contact(user, contact_id)
            if data['contact'] is None:
                raise serializers.ValidationError({'contact_id': 'Contact not found.'})
        return data


class ActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=[
        'confirm', 'decline', 'complete', 'call', 'called_another_way', 'snooze', 'reschedule',
        'dismiss', 'never_suggest', 'disable_similar',
    ])
    version = serializers.IntegerField(required=False, min_value=1)
    minutes = serializers.IntegerField(required=False, min_value=5, max_value=60 * 24 * 30)
    until = FutureLimited(required=False)
    due_at = FutureLimited(required=False)
    due_exact = serializers.BooleanField(required=False)
    remind_at = FutureLimited(required=False)
    remind_via = serializers.ChoiceField(choices=AssistItem.REMIND_VIA, required=False)

    def validate(self, data):
        now = timezone.now()
        if data['action'] == 'snooze':
            data.setdefault('until', now + timedelta(minutes=data.get('minutes', 60)))
            if data['until'] <= now:
                raise serializers.ValidationError({'until': 'Pick a time still ahead.'})
        if data['action'] == 'reschedule':
            if 'due_at' not in data:
                raise serializers.ValidationError({'due_at': 'Pick a new time.'})
            if data['due_at'] <= now:
                raise serializers.ValidationError({'due_at': 'Pick a time still ahead.'})
        return data


class ControlsSerializer(serializers.ModelSerializer):
    categories_off = serializers.ListField(
        child=serializers.ChoiceField(choices=list(CATEGORIES)), required=False
    )
    max_push_per_day = serializers.IntegerField(min_value=0, max_value=20, required=False)

    class Meta:
        model = AssistSettings
        fields = [
            'sync_enabled', 'promise_keeper', 'relationship', 'silent_helper', 'auto_close',
            'categories_off', 'timezone', 'push_enabled', 'max_push_per_day', 'quiet_from',
            'quiet_to', 'paused_until', 'digest_push', 'digest_at',
        ]

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except Exception:
            raise serializers.ValidationError('Unknown timezone.')
        return value

    def validate_categories_off(self, value):
        return sorted(set(value))


class ContactSerializer(serializers.ModelSerializer):
    contact_id = serializers.IntegerField(read_only=True)
    name = serializers.SerializerMethodField()
    missed_call_threshold = serializers.IntegerField(min_value=1, max_value=5, required=False)
    interval_days = serializers.IntegerField(
        min_value=1, max_value=365, required=False, allow_null=True
    )

    class Meta:
        model = SelectedContact
        fields = [
            'id', 'contact_id', 'name', 'label', 'missed_calls', 'missed_call_threshold',
            'push', 'interval_days', 'last_contact_at', 'created_at',
        ]
        read_only_fields = ['last_contact_at']

    def get_name(self, sc):
        from .hub import contact_name

        return contact_name(sc.contact)
