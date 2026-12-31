from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.db import models
from django.urls import reverse
from django.utils import timezone
from accounts.serializers import PrivacyMaskedProfileMixin, PublicProfileSerializer
from .models import Conversation, ConversationParticipant, Media, Message, Call, Report, Notification
from .exi_pops import EXI_POP_INTENSITIES, POP_TYPE_CHOICES

User = get_user_model()

MEDIA_MAX_FILE_SIZES = {
    'image': 10 * 1024 * 1024,
    'video': 100 * 1024 * 1024,
    'document': 25 * 1024 * 1024,
    'audio': 25 * 1024 * 1024,
    'voice': 25 * 1024 * 1024,
}

# Containers phones actually record or keep in their galleries. Multipart
# clients often label these `application/octet-stream` (and Python's own
# table misses several), so the name is the reliable signal.
_EXTENSION_MIME_TYPES = {
    'mp4': 'video/mp4',
    'm4v': 'video/x-m4v',
    'mov': 'video/quicktime',
    'qt': 'video/quicktime',
    '3gp': 'video/3gpp',
    '3g2': 'video/3gpp2',
    'webm': 'video/webm',
    'mkv': 'video/x-matroska',
    'avi': 'video/x-msvideo',
    'hevc': 'video/mp4',
    'heic': 'image/heic',
    'heif': 'image/heif',
}

_GENERIC_MIME_TYPES = ('', 'application/octet-stream', 'binary/octet-stream')


def resolved_mime_type(uploaded_file):
    """The upload's MIME type, falling back to its file name when the
    client sent none or a generic one, so a video isn't filed as a
    document just because the multipart part said `octet-stream`."""
    import mimetypes

    declared = (getattr(uploaded_file, 'content_type', '') or '').lower()
    if declared not in _GENERIC_MIME_TYPES:
        return declared
    name = (getattr(uploaded_file, 'name', '') or '').lower()
    ext = name.rsplit('.', 1)[-1] if '.' in name else ''
    return (
        _EXTENSION_MIME_TYPES.get(ext)
        or mimetypes.guess_type(name)[0]
        or declared
    )

class ParticipantUserSerializer(PrivacyMaskedProfileMixin, serializers.ModelSerializer):
    live_note = serializers.SerializerMethodField()

    class Meta:
        model = User
        # `id` is the stable key clients need to act on a participant
        # (e.g. `POST groups/` member_ids); `exi_id` may be privacy-masked.
        fields = ['id', 'exi_id', 'chosen_exi_id', 'handle', 'full_name', 'display_name', 'profile_photo', 'profile_photo_thumb', 'is_online', 'last_seen', 'live_note', 'identity']

    def get_live_note(self, obj):
        from accounts.live_notes import get_live_note
        return get_live_note(obj.id)


def sender_display_name(user):
    if user is None:
        return ''
    from accounts.business_card import presented_name

    return (
        presented_name(user)
        or getattr(user, 'display_name', '')
        or getattr(user, 'full_name', '')
        or user.username
    )


class CapsuleContentMixin:
    """A capsule's ``content`` as its reader may see it.

    The stored JSON holds the passcode, the sealed note and the memories'
    media ids. Every serializer that sends ``content`` sends this instead:
    MessageSerializer's ``attachment_data`` view, redacted while sealed and
    with signed links to the memories once open. Nothing about a sealed
    capsule can be read off the raw record, from any endpoint.
    """

    def to_representation(self, obj):
        rep = super().to_representation(obj)
        if getattr(obj, 'message_type', None) == 'capsule' and 'content' in rep:
            import json
            view = MessageSerializer(obj, context=self.context).get_attachment_data(obj)
            rep['content'] = json.dumps(view) if isinstance(view, dict) else ''
        return rep


class MessagePreviewSerializer(CapsuleContentMixin, serializers.ModelSerializer):
    # A call as the chat list's last line: worded per side by the client.
    call_log = serializers.SerializerMethodField()
    # Who said it, so a group's row can read "Priya: see you there".
    sender_name = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id', 'content', 'message_type', 'attachment_name',
            'status', 'created_at', 'sender_id', 'sender_name', 'call_log'
        ]

    def get_sender_name(self, obj):
        return sender_display_name(obj.sender)

    def get_call_log(self, obj):
        if obj.message_type != 'call' or not obj.call_id:
            return None
        from .call_messages import call_log_payload
        return call_log_payload(obj.call)


class MessageSearchResultSerializer(CapsuleContentMixin, serializers.ModelSerializer):
    conversation_id = serializers.UUIDField(source='conversation.id', read_only=True)
    sender_name = serializers.CharField(source='sender.display_name', read_only=True)
    sender_exi_id = serializers.CharField(source='sender.exi_id', read_only=True)
    chat_participants = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id', 'conversation_id', 'content', 'message_type',
            'attachment_name', 'status', 'created_at', 'sender_id',
            'sender_name', 'sender_exi_id', 'chat_participants',
        ]

    def get_chat_participants(self, obj):
        request = self.context.get('request')
        if not request:
            return []
        users = obj.conversation.participants.exclude(id=request.user.id)
        return ParticipantUserSerializer(users, many=True).data


class RecentConversationSerializer(serializers.ModelSerializer):
    conversation_id = serializers.UUIDField(source='conversation.id', read_only=True)
    type = serializers.CharField(source='conversation.type', read_only=True)
    updated_at = serializers.DateTimeField(source='conversation.updated_at', read_only=True)
    disappearing_duration = serializers.IntegerField(source='conversation.disappearing_duration', read_only=True, allow_null=True)
    
    participants = serializers.SerializerMethodField()
    # Everyone in the conversation, you included (`participants` leaves you out).
    member_count = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()
    is_group = serializers.SerializerMethodField()
    is_locked = serializers.SerializerMethodField()

    class Meta:
        model = ConversationParticipant
        fields = [
            'conversation_id', 
            'type', 
            'name',
            'is_group',
            'is_pinned', 
            'is_archived', 
            'is_muted',
            'is_locked',
            'unread_count', 
            'updated_at', 
            'disappearing_duration',
            'participants', 
            'member_count',
            'last_message',
            'permissions',
        ]

    def get_is_group(self, obj):
        conv = getattr(obj, 'conversation', None)
        return bool(conv and conv.type == 'group')

    def get_is_locked(self, obj):
        from .chat_lock import is_chat_locked
        return is_chat_locked(obj.user_id, obj.conversation_id)

    def get_name(self, obj):
        conv = getattr(obj, 'conversation', None)
        if conv and conv.type == 'group':
            from .group_views import _get_group_meta
            meta = _get_group_meta(obj.conversation_id)
            if meta and meta.get("name"):
                return meta["name"]
            return "Group Chat"
        if conv:
            other = conv.participants.exclude(id=obj.user_id).first()
            if other:
                # Whoever they present as: their business while they speak
                # as it, so the inbox and header never name the owner.
                return sender_display_name(other)
        return "Chat"

    def get_permissions(self, obj):
        from .chat_permissions import get_chat_permissions_display
        cid = getattr(obj, 'conversation_id', getattr(obj, 'id', None))
        uid = getattr(obj, 'user_id', None)
        return get_chat_permissions_display(cid, uid)

    def _active_users(self, obj):
        # Members who left a group keep their participant row (deleted_at
        # set); they are no longer in it. One query per conversation.
        cache = self.context.setdefault('_active_users', {})
        if obj.conversation_id not in cache:
            rows = ConversationParticipant.objects.filter(
                conversation_id=obj.conversation_id, deleted_at__isnull=True,
            ).select_related('user').order_by('joined_at')
            cache[obj.conversation_id] = [r.user for r in rows]
        return cache[obj.conversation_id]

    def get_participants(self, obj):
        # Everyone but the viewer.
        users = [u for u in self._active_users(obj) if u.id != obj.user_id]
        return ParticipantUserSerializer(users, many=True, context=self.context).data

    def get_member_count(self, obj):
        return len(self._active_users(obj))

    def get_last_message(self, obj):
        from django.db.models import Q
        from django.utils import timezone
        qs = obj.conversation.messages.all()
        if obj.cleared_at:
            qs = qs.filter(created_at__gt=obj.cleared_at)
        # Same rule as history.visible_messages: each message's own expiry,
        # not its age, as ones sent before the timer was on never expire.
        qs = qs.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        # Not one this person deleted for themselves.
        from django.db.models import Exists, OuterRef
        from .models import MessageClearance
        qs = qs.exclude(Exists(MessageClearance.objects.filter(
            message_id=OuterRef('pk'), user_id=obj.user_id, message_hidden=True,
        )))
        msg = qs.select_related('sender').order_by('-created_at').first()
        if msg:
            return MessagePreviewSerializer(msg).data
        return None


from .models import Conversation, ConversationParticipant, Message, Media, Call, Report, Notification, MessageReaction, StarredMessage, MessageDraft

class MessageReactionSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = MessageReaction
        fields = ['user', 'username', 'reaction', 'created_at']


class MessageSenderSerializer(PrivacyMaskedProfileMixin, serializers.ModelSerializer):
    """Who wrote a message: enough for a group bubble's name and face."""

    class Meta:
        model = User
        fields = ['id', 'display_name', 'full_name', 'profile_photo', 'profile_photo_thumb']


class MessageSerializer(CapsuleContentMixin, serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()
    # `sender` stays the bare id; these say who that is, for group threads.
    sender_name = serializers.SerializerMethodField()
    sender_profile = serializers.SerializerMethodField()
    media_id = serializers.UUIDField(source='media.id', read_only=True, allow_null=True)
    reactions = MessageReactionSerializer(many=True, read_only=True)
    is_starred = serializers.SerializerMethodField()
    expires_at = serializers.SerializerMethodField()
    is_disappearing = serializers.SerializerMethodField()
    attachment_data = serializers.SerializerMethodField()
    # `sender` is the bare user id; sender_id says so explicitly for clients
    # that look for it, and both stay for compatibility.
    sender_id = serializers.IntegerField(read_only=True)
    reply_to = serializers.SerializerMethodField()
    # A reply to someone's status: the status it answers, as it was when the
    # reply was sent (see chats/status_replies.py). Null otherwise.
    status_reply = serializers.SerializerMethodField()
    # The Exi Help post this message is about (see chats/community_posts.py).
    community_post = serializers.SerializerMethodField()
    # Media retention: whether the server still holds the file, and when it
    # is due to go, so the app can fetch it in time and, after that, show it
    # as no longer available instead of failing a download.
    attachment_available = serializers.SerializerMethodField()
    attachment_expires_at = serializers.SerializerMethodField()
    attachment_purged_at = serializers.DateTimeField(read_only=True)
    # The viewer removed this file for themselves (Clear media / Manage storage).
    attachment_cleared = serializers.SerializerMethodField()
    # Small base64 JPEG preview from the sender (a video's first frame); stays
    # after the file is purged.
    attachment_thumbnail = serializers.CharField(read_only=True)
    # Voice notes and audio: length in whole seconds and the waveform (bar
    # heights 0..1) from the sender's phone. Null when not known.
    duration_seconds = serializers.IntegerField(
        source='attachment_duration_seconds', read_only=True, allow_null=True
    )
    waveform = serializers.JSONField(source='attachment_waveform', read_only=True)
    # For message_type='call': what happened, for the client to word from
    # its own side ("Missed voice call" vs "No answer"). Null otherwise.
    call_log = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id', 'sender', 'sender_id', 'sender_name', 'sender_profile',
            'content', 'message_type', 'media_id', 'reply_to', 'status_reply',
            'community_post',
            'attachment_name', 'attachment_mime_type', 'attachment_size',
            'attachment_available', 'attachment_expires_at', 'attachment_purged_at',
            'attachment_cleared', 'attachment_thumbnail',
            'duration_seconds', 'waveform',
            'download_url', 'attachment_data', 'status', 'created_at',
            'is_encrypted', 'ciphertext', 'encryption_version', 'sender_device_id',
            'reactions', 'is_starred', 'forwarded_from', 'scheduled_for', 'is_scheduled',
            'expires_at', 'is_disappearing', 'call_log',
            # Photos sent together: see chats/albums.py.
            'album_id', 'album_index', 'album_size',
        ]

    def get_call_log(self, obj):
        if obj.message_type != 'call' or not obj.call_id:
            return None
        from .call_messages import call_log_payload
        return call_log_payload(obj.call)

    def get_status_reply(self, obj):
        if not obj.status_reply:
            return None
        from .status_replies import status_reply_payload
        return status_reply_payload(obj.status_reply, self.context.get('request'))

    def get_community_post(self, obj):
        if not obj.community_post:
            return None
        from .community_posts import community_post_payload
        return community_post_payload(obj.community_post, self.context.get('request'))

    def get_reply_to(self, obj):
        """A small quote of the message this one answers, enough for the
        bubble to draw it without fetching the original. Null for a message
        that isn't a reply, or whose original is gone."""
        original = obj.reply_to
        if original is None:
            return None
        sender = original.sender
        if original.is_encrypted:
            # The server can't read it; the client decrypts its own copy.
            preview = ''
        elif original.message_type == 'text':
            preview = (original.content or '')[:200]
        else:
            preview = original.attachment_name or ''
        return {
            'id': str(original.id),
            'sender_id': original.sender_id,
            'sender_name': (
                getattr(sender, 'display_name', '')
                or getattr(sender, 'full_name', '')
                or sender.username
            ),
            'content': preview,
            'message_type': original.message_type,
            'is_encrypted': original.is_encrypted,
        }

    def get_attachment_data(self, obj):
        import json
        mtype = obj.message_type
        if mtype in ('contact', 'location', 'capsule', 'exi_pop', 'poll', 'business'):
            try:
                data = json.loads(obj.content)
                if isinstance(data, dict):
                    if mtype == 'location' and data.get('is_live') is True:
                        from .live_location import live_state
                        data['live'] = live_state(obj, data)
                    if mtype == 'capsule' and obj.scheduled_for:
                        from django.utils import timezone
                        now = timezone.now()
                        request = self.context.get('request')
                        is_sender = request and request.user.id == obj.sender_id
                        from .capsule_memories import (
                            capsule_is_due, capsule_opened_state, memory_kinds, reveal_memories,
                        )
                        is_unlocked = capsule_is_due(data, obj.scheduled_for, now)
                        countdown_seconds = max(0, int((obj.scheduled_for - now).total_seconds())) if obj.scheduled_for > now else 0

                        data['is_unlocked'] = is_unlocked
                        data['countdown_seconds'] = countdown_seconds
                        data['unlock_at'] = obj.scheduled_for.isoformat()
                        data['open_endpoint'] = f"/api/chats/{obj.conversation_id}/attachments/time-capsule/{obj.id}/open/"

                        raw_passcode = (data.get('passcode') or '').strip()
                        has_passcode = bool(raw_passcode)
                        is_opened, opened_at = capsule_opened_state(
                            data, obj.sender_id, request.user.id if request else None,
                        )
                        # The full list of who opened it stays here.
                        data.pop('openings', None)
                        data.pop('opened_by', None)
                        data['opened_at'] = opened_at
                        data['has_passcode'] = has_passcode
                        data['is_opened'] = is_opened
                        data['is_passcode_required'] = has_passcode and not is_opened and not is_sender
                        data.setdefault('capsule_type', 'time_capsule')
                        data.setdefault('reveal_style', 'animated')
                        data.setdefault('letter_theme', 'classic')
                        data.setdefault('occasion', 'secret')
                        data['memories_count'] = len(data.get('memories') or [])
                        # What is inside, not what it is: lets a sealed
                        # card say "photo · voice note" without the files.
                        data['memory_kinds'] = memory_kinds(data.get('memories'))
                        if data.get('capsule_type') == 'secret_letter':
                            data.setdefault('theme_details', LETTER_THEME_CONFIG.get(data.get('letter_theme', 'classic'), LETTER_THEME_CONFIG['classic']))

                        # Security redaction
                        if not is_sender:
                            data.pop('passcode', None)

                        # If locked or passcode required and not yet opened
                        if not is_unlocked and not is_sender:
                            data['secret_content'] = None
                            data['content'] = None
                            data['note'] = None
                            data['message'] = None
                            data['memories'] = []
                        elif is_unlocked and has_passcode and not is_opened and not is_sender:
                            data['secret_content'] = None
                            data['content'] = None
                            data['note'] = None
                            data['message'] = None
                            data['memories'] = []
                        else:
                            # Readable: each memory gets a signed link,
                            # never the storage key.
                            data['memories'] = reveal_memories(obj, data.get('memories'), request)
                    elif mtype == 'exi_pop':
                        if data.get('media_id'):
                            from adminpanel.services import pop_media_payload
                            data['media'] = pop_media_payload(
                                data['media_id'], self.context.get('request')
                            )
                    elif mtype == 'business':
                        data.setdefault('can_chat', True)
                        data.setdefault('can_view_catalog', True)
                        data.setdefault('can_enquire', True)
                        share_ident = data.get('business_exi_id') or data.get('business_id') or ''
                        if share_ident:
                            data.setdefault('share_url', f"https://exi.chat/biz/{share_ident}")
                            data.setdefault('profile_url', f"/api/business/{share_ident}/public/")
                            data.setdefault('enquiry_url', f"/api/business/{share_ident}/enquire/")
                            data.setdefault('chat_url', f"/api/chats/start/?exi_id={share_ident}")
                    elif mtype == 'poll':
                        from django.utils import timezone
                        now = timezone.now()
                        request = self.context.get('request')
                        user_id = request.user.id if request and request.user.is_authenticated else None

                        options = data.get('options', [])
                        total_votes = sum(len(opt.get('voter_ids', [])) for opt in options)
                        data['total_votes'] = total_votes

                        expires_at = data.get('expires_at')
                        is_expired = False
                        if expires_at:
                            try:
                                from django.utils.dateparse import parse_datetime
                                exp_dt = parse_datetime(expires_at)
                                if exp_dt and now >= exp_dt:
                                    is_expired = True
                            except Exception:
                                pass

                        is_closed = data.get('is_closed', False) or is_expired
                        data['is_closed'] = is_closed
                        data['is_expired'] = is_expired

                        is_anon = data.get('is_anonymous', False)
                        my_votes = []
                        formatted_options = []
                        for opt in options:
                            voter_ids = opt.get('voter_ids', [])
                            vote_count = len(voter_ids)
                            percentage = round((vote_count / total_votes * 100), 1) if total_votes > 0 else 0.0
                            opt_id = opt.get('id')
                            if user_id and user_id in voter_ids:
                                my_votes.append(opt_id)

                            f_opt = {
                                'id': opt_id,
                                'text': opt.get('text', ''),
                                'vote_count': vote_count,
                                'percentage': percentage,
                            }
                            if not is_anon:
                                f_opt['voter_ids'] = voter_ids
                            formatted_options.append(f_opt)

                        data['options'] = formatted_options
                        data['my_votes'] = my_votes
                        data['has_voted'] = len(my_votes) > 0
                        data['can_vote'] = not is_closed
                    return data
            except (ValueError, TypeError):
                pass
        return None

    def _cleared_for_me(self, obj):
        """Whether the requesting user cleared this file for themselves.

        History queries annotate it (`cleared_for_me`); elsewhere it is looked
        up once per serializer run for every message it renders.
        """
        annotated = getattr(obj, 'cleared_for_me', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or obj.message_type not in (
            'image', 'video', 'document', 'audio', 'voice'
        ):
            return False
        cache = self.context.setdefault('_cleared_ids', {})
        if obj.pk not in cache:
            from .models import MessageClearance
            cache[obj.pk] = MessageClearance.objects.filter(message_id=obj.pk, user=user).exists()
        return cache[obj.pk]

    def get_attachment_cleared(self, obj):
        return self._cleared_for_me(obj)

    def get_attachment_available(self, obj):
        return obj.has_stored_attachment and not self._cleared_for_me(obj)

    def get_attachment_expires_at(self, obj):
        from .media_retention import server_expires_at
        if not obj.has_stored_attachment or self._cleared_for_me(obj):
            return None
        when = server_expires_at(obj)
        # Same format as the model's own date fields.
        return serializers.DateTimeField().to_representation(when) if when else None

    def get_download_url(self, obj):
        request = self.context.get('request')
        if obj.attachment_purged_at is not None or self._cleared_for_me(obj):
            return None
        if obj.media_id and obj.media and obj.media.status == 'ready' and obj.media.file:
            path = reverse('media-download', kwargs={'media_id': obj.media_id})
            return request.build_absolute_uri(path) if request else path
        if not obj.attachment:
            return None
        path = reverse('message-attachment-download', kwargs={'message_id': obj.id})
        return request.build_absolute_uri(path) if request else path

    def get_sender_name(self, obj):
        return sender_display_name(obj.sender)

    def get_sender_profile(self, obj):
        if obj.sender_id is None:
            return None
        # One payload per sender for a whole page of messages.
        cache = self.context.setdefault('_sender_profiles', {})
        if obj.sender_id not in cache:
            cache[obj.sender_id] = MessageSenderSerializer(
                obj.sender, context=self.context
            ).data
        return cache[obj.sender_id]

    def get_is_starred(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return StarredMessage.objects.filter(message=obj, user=request.user).exists()
        return False

    def get_expires_at(self, obj):
        if obj.expires_at:
            # A string, not a datetime: message data is also sent over the
            # Redis channel layer (msgpack), which can't encode a datetime.
            return serializers.DateTimeField().to_representation(obj.expires_at)
        return None

    def get_is_disappearing(self, obj):
        return bool(obj.expires_at)


class CommunityPostRefSerializer(serializers.Serializer):
    """Which Exi Help post a message is about; the server looks up the rest."""

    kind = serializers.ChoiceField(choices=["help", "giveaway"])
    post_id = serializers.UUIDField()


class SendMessageSerializer(serializers.Serializer):
    """Accepts either a plaintext message or a client-encrypted payload."""

    content = serializers.CharField(required=False, allow_blank=True, max_length=10000)
    ciphertext = serializers.CharField(required=False, allow_blank=True, max_length=65535)
    encryption_version = serializers.IntegerField(required=False, min_value=1)
    sender_device_id = serializers.CharField(required=False, allow_blank=True, max_length=64)
    forwarded_from_id = serializers.UUIDField(required=False, allow_null=True)
    scheduled_for = serializers.DateTimeField(required=False, allow_null=True)
    # Older app builds send the time as `scheduled_at`; same meaning.
    scheduled_at = serializers.DateTimeField(required=False, allow_null=True, write_only=True)
    reply_to = serializers.UUIDField(required=False, allow_null=True)
    community_post = CommunityPostRefSerializer(required=False, allow_null=True)
    # Idempotency key minted by the sending device. A retry carrying the same
    # one gets the message already saved back instead of a second copy.
    client_id = serializers.CharField(
        required=False, allow_blank=True, max_length=64, trim_whitespace=True
    )

    def validate(self, data):
        # One name for the send time from here on.
        alias = data.pop('scheduled_at', None)
        if data.get('scheduled_for') is None and alias is not None:
            data['scheduled_for'] = alias
        when = data.get('scheduled_for')
        if when is not None:
            from datetime import timedelta
            from django.utils import timezone
            if when <= timezone.now():
                # A time already past (a slow clock, a draft opened late)
                # means "now": send it instead of holding it forever.
                data['scheduled_for'] = None
            elif when > timezone.now() + timedelta(days=365):
                raise serializers.ValidationError(
                    {'scheduled_for': 'Pick a time within the next year.'}
                )

        content = (data.get('content') or '').strip()
        ciphertext = (data.get('ciphertext') or '').strip()

        if not content and not ciphertext and not data.get('forwarded_from_id'):
            raise serializers.ValidationError(
                {'content': 'Provide content, ciphertext, or a forwarded message ID.'}
            )

        if ciphertext:
            if not (data.get('sender_device_id') or '').strip():
                raise serializers.ValidationError(
                    {'sender_device_id': 'Required for encrypted messages.'}
                )
            # The server must never retain plaintext for an encrypted message.
            data['content'] = ''
            data['ciphertext'] = ciphertext
            data['is_encrypted'] = True
            data['encryption_version'] = data.get('encryption_version') or 1
        else:
            data['content'] = content
            data['ciphertext'] = ''
            data['is_encrypted'] = False
            data['encryption_version'] = 0
            data['sender_device_id'] = ''

        return data


class MediaSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = Media
        fields = [
            'id', 'media_type', 'file_name', 'mime_type', 'file_size',
            'status', 'download_url', 'created_at', 'completed_at', 'purged_at',
        ]
        read_only_fields = fields

    def get_download_url(self, obj):
        if obj.status != 'ready' or not obj.file:
            return None
        path = reverse('media-download', kwargs={'media_id': obj.id})
        request = self.context.get('request')
        return request.build_absolute_uri(path) if request else path


class MediaUploadUrlSerializer(serializers.Serializer):
    media_type = serializers.ChoiceField(
        choices=['image', 'video', 'document', 'audio', 'voice']
    )
    file_name = serializers.CharField(max_length=255)
    mime_type = serializers.CharField(max_length=100)
    file_size = serializers.IntegerField(min_value=1)

    def validate(self, data):
        media_type = data['media_type']
        if data['file_size'] > MEDIA_MAX_FILE_SIZES[media_type]:
            limit_mb = MEDIA_MAX_FILE_SIZES[media_type] // (1024 * 1024)
            raise serializers.ValidationError(
                {'file_size': f'{media_type.title()} files must be {limit_mb} MB or smaller.'}
            )
        return data


def _validated_thumbnail(value):
    from .media_retention import ThumbnailError, clean_thumbnail
    try:
        return clean_thumbnail(value)
    except ThumbnailError as e:
        raise serializers.ValidationError(str(e))


# A voice note's waveform is a handful of bar heights for drawing a bubble,
# not a recording: more than this many bars is refused.
AUDIO_WAVEFORM_MAX_BARS = 128
# Longest audio a sender can describe, in seconds (a day).
AUDIO_MAX_DURATION_SECONDS = 24 * 60 * 60


class AudioWaveformField(serializers.Field):
    """Bar heights, 0..1, for a voice note's bubble.

    Takes a JSON list, or, from a multipart form, that list as a JSON string
    or comma-separated numbers. Each value is clamped to 0..1 and rounded to
    two places, which is all a bubble can draw.
    """

    default_error_messages = {
        'invalid': 'Waveform must be a list of numbers between 0 and 1.',
        'too_long': f'Waveform can have at most {AUDIO_WAVEFORM_MAX_BARS} bars.',
    }

    def to_internal_value(self, data):
        import json

        if isinstance(data, str):
            text = data.strip()
            if not text:
                return None
            if text.startswith('['):
                try:
                    data = json.loads(text)
                except ValueError:
                    self.fail('invalid')
            else:
                data = text.split(',')
        if not isinstance(data, (list, tuple)):
            self.fail('invalid')
        if len(data) > AUDIO_WAVEFORM_MAX_BARS:
            self.fail('too_long')
        bars = []
        for value in data:
            if isinstance(value, bool):
                self.fail('invalid')
            try:
                number = float(value)
            except (TypeError, ValueError):
                self.fail('invalid')
            if number != number:  # NaN
                self.fail('invalid')
            bars.append(round(min(max(number, 0.0), 1.0), 2))
        return bars or None

    def to_representation(self, value):
        return value


class AudioDetailsMixin(serializers.Serializer):
    """The optional length (audio, voice notes, videos) and waveform (audio
    and voice notes only) a file is sent with. Ignored for other media."""

    duration_seconds = serializers.FloatField(
        required=False, min_value=0, max_value=AUDIO_MAX_DURATION_SECONDS
    )
    waveform = AudioWaveformField(required=False, allow_null=True)

    @staticmethod
    def audio_fields(validated_data, media_type):
        """The Message fields to save for [media_type]: a length for audio,
        voice notes and videos (so the bubble shows `0:42` before the file
        is fetched), and a waveform for the first two."""
        if media_type not in ('audio', 'voice', 'video'):
            return {}
        fields = {}
        duration = validated_data.get('duration_seconds')
        if duration is not None:
            fields['attachment_duration_seconds'] = int(round(duration))
        waveform = validated_data.get('waveform')
        if waveform and media_type != 'video':
            fields['attachment_waveform'] = waveform
        return fields


class MediaCompleteSerializer(AudioDetailsMixin, serializers.Serializer):
    media_id = serializers.UUIDField()
    chat_id = serializers.UUIDField(required=False)
    caption = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    # Small base64 preview (a video's first frame), made on the sender's phone.
    thumbnail = serializers.CharField(required=False, allow_blank=True, trim_whitespace=True)

    def validate_thumbnail(self, value):
        return _validated_thumbnail(value)

    def validate(self, data):
        request = self.context['request']
        try:
            media = Media.objects.get(
                id=data['media_id'],
                owner=request.user,
                status='pending',
            )
        except Media.DoesNotExist:
            raise serializers.ValidationError({'media_id': 'Media not found or already completed.'})

        if media.expires_at < timezone.now():
            media.status = 'failed'
            media.save(update_fields=['status'])
            raise serializers.ValidationError({'media_id': 'Upload has expired.'})

        chat_id = data.get('chat_id')
        if chat_id:
            if not ConversationParticipant.objects.filter(
                user=request.user,
                conversation_id=chat_id,
                deleted_at__isnull=True,
            ).exists():
                raise serializers.ValidationError({'chat_id': 'Not a participant in this chat.'})

        data['media'] = media
        return data


class MediaMessageUploadSerializer(AudioDetailsMixin, serializers.Serializer):
    ALLOWED_MIME_PREFIXES = {
        'image': ('image/',),
        'video': ('video/',),
        'audio': ('audio/',),
        'voice': ('audio/',),
    }
    DOCUMENT_MIME_TYPES = {
        'application/pdf',
        'application/msword',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'application/vnd.ms-excel',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/vnd.ms-powerpoint',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation',
        'text/plain',
        'text/csv',
        'application/zip',
    }
    MAX_FILE_SIZES = MEDIA_MAX_FILE_SIZES

    media_type = serializers.ChoiceField(
        choices=['image', 'video', 'document', 'audio', 'voice']
    )
    file = serializers.FileField()
    caption = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    thumbnail = serializers.CharField(required=False, allow_blank=True, trim_whitespace=True)

    def validate_thumbnail(self, value):
        return _validated_thumbnail(value)

    def validate(self, data):
        uploaded_file = data['file']
        media_type = data['media_type']
        mime_type = resolved_mime_type(uploaded_file)
        data['mime_type'] = mime_type

        if uploaded_file.size > self.MAX_FILE_SIZES[media_type]:
            limit_mb = self.MAX_FILE_SIZES[media_type] // (1024 * 1024)
            raise serializers.ValidationError(
                {'file': f'{media_type.title()} files must be {limit_mb} MB or smaller.'}
            )

        if media_type == 'document':
            valid_type = mime_type in self.DOCUMENT_MIME_TYPES
        else:
            valid_type = mime_type.startswith(self.ALLOWED_MIME_PREFIXES[media_type])
        if not valid_type:
            raise serializers.ValidationError(
                {'file': f'The uploaded file is not a valid {media_type} file.'}
            )
        return data


class ContactAttachmentSerializer(serializers.Serializer):
    """Attachment: Share contact card data (matching Contact Card & Bottom Sheet)."""
    name = serializers.CharField(max_length=150, required=True)
    phone = serializers.CharField(max_length=30, required=False, allow_blank=True, default="")
    phone_type = serializers.CharField(max_length=50, required=False, allow_blank=True, default="Mobile")
    country = serializers.CharField(max_length=50, required=False, allow_blank=True, default="India")
    role = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    exi_id = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    organization = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    avatar_url = serializers.CharField(required=False, allow_blank=True, default="")
    is_verified = serializers.BooleanField(required=False, default=True)
    is_on_exi = serializers.BooleanField(required=False, default=True)
    notes = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    vcard_raw = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, data):
        if not data.get("name", "").strip():
            raise serializers.ValidationError({"name": "Contact name is required."})
        if not any([data.get("phone"), data.get("exi_id"), data.get("email")]):
            raise serializers.ValidationError("At least one contact method (phone, exi_id, or email) is required.")
        return data


class LocationAttachmentSerializer(serializers.Serializer):
    """Attachment: Share GPS location coordinates."""
    latitude = serializers.FloatField(required=True)
    longitude = serializers.FloatField(required=True)
    name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    address = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    is_live = serializers.BooleanField(required=False, default=False)
    live_duration_minutes = serializers.IntegerField(required=False, default=0, min_value=0, max_value=1440)

    def validate(self, data):
        lat = data["latitude"]
        lng = data["longitude"]
        if not (-90.0 <= lat <= 90.0):
            raise serializers.ValidationError({"latitude": "Latitude must be between -90 and 90."})
        if not (-180.0 <= lng <= 180.0):
            raise serializers.ValidationError({"longitude": "Longitude must be between -180 and 180."})
        return data


class LivePositionSerializer(LocationAttachmentSerializer):
    """A new position for a live location."""
    accuracy = serializers.FloatField(required=False, allow_null=True, default=None)
    heading = serializers.FloatField(required=False, allow_null=True, default=None)
    speed = serializers.FloatField(required=False, allow_null=True, default=None)

    def validate(self, data):
        import math
        data = super().validate(data)
        for name in ("accuracy", "heading", "speed"):
            # Phones send -1 for "don't know".
            if data[name] is not None and not (math.isfinite(data[name]) and data[name] >= 0):
                data[name] = None
        return data


LETTER_THEME_CONFIG = {
    "classic": {
        "id": "classic",
        "name": "Classic Parchment",
        "paper_texture": "parchment",
        "background_color": "#FBF5E6",
        "text_color": "#2C221E",
        "font_family": "serif",
        "seal_color": "#C59B27",  # Gold wax seal
        "seal_icon": "feather",
        "border_style": "double-gold",
    },
    "love": {
        "id": "love",
        "name": "Love Letter",
        "paper_texture": "rose_linen",
        "background_color": "#FFF0F3",
        "text_color": "#591C2B",
        "font_family": "cursive",
        "seal_color": "#D90429",  # Ruby red heart wax seal
        "seal_icon": "heart",
        "border_style": "romantic-rose",
    },
    "birthday": {
        "id": "birthday",
        "name": "Birthday Letter",
        "paper_texture": "confetti_ivory",
        "background_color": "#FAF0CA",
        "text_color": "#3D348B",
        "font_family": "decorative",
        "seal_color": "#7209B7",  # Festive purple wax seal
        "seal_icon": "party_popper",
        "border_style": "festive_confetti",
    },
    "modern": {
        "id": "modern",
        "name": "Modern Minimalist",
        "paper_texture": "matte_smooth",
        "background_color": "#F8F9FA",
        "text_color": "#212529",
        "font_family": "sans-serif",
        "seal_color": "#495057",  # Silver / graphite geometric seal
        "seal_icon": "shield",
        "border_style": "minimal_black",
    },
}


class TimeCapsuleAttachmentSerializer(serializers.Serializer):
    """
    Attachment: Time Capsule & Secret Letter scheduled message with lock/unlock rules.
    Supports 10-step lifecycle:
    - Types: time_capsule, secret_letter
    - Occasions: birthday, future_you, milestone, secret
    - Memories: photos, voice recordings, videos
    - Unlock presets: tomorrow, one_week, one_month, custom datetime
    - Settings: reveal_style (animated/classic), letter_theme (classic/love/birthday/modern), passcode & hint
    """
    CAPSULE_TYPES = (
        ("time_capsule", "Time Capsule"),
        ("secret_letter", "Secret Letter"),
        ("capsule", "Time Capsule"),
        ("letter", "Secret Letter"),
    )
    OCCASIONS = (
        ("birthday", "Birthday"),
        ("future_you", "Future You"),
        ("milestone", "Milestone"),
        ("secret", "Secret"),
        ("general", "General"),
    )
    UNLOCK_PRESETS = (
        ("tomorrow", "Tomorrow"),
        ("one_week", "One Week"),
        ("one_month", "One Month"),
        ("custom", "Custom Date & Time"),
    )
    REVEAL_STYLES = (
        ("animated", "Animated Reveal"),
        ("classic", "Classic Reveal"),
    )
    LETTER_THEMES = (
        ("classic", "Classic"),
        ("love", "Love"),
        ("birthday", "Birthday"),
        ("modern", "Modern"),
    )

    capsule_type = serializers.ChoiceField(choices=CAPSULE_TYPES, default="time_capsule", required=False)
    title = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    content = serializers.CharField(max_length=5000, required=False, allow_blank=True, default="")
    note = serializers.CharField(max_length=5000, required=False, allow_blank=True, default="")
    secret_content = serializers.CharField(max_length=5000, required=False, allow_blank=True, default="")
    occasion = serializers.ChoiceField(choices=OCCASIONS, required=False, default="secret")
    memories = serializers.ListField(child=serializers.DictField(), required=False, default=list)
    unlock_preset = serializers.ChoiceField(choices=UNLOCK_PRESETS, required=False, default="custom")
    unlock_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    reveal_style = serializers.ChoiceField(choices=REVEAL_STYLES, required=False, default="animated")
    letter_theme = serializers.ChoiceField(choices=LETTER_THEMES, required=False, default="classic")
    passcode = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    passcode_hint = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    lock_hint = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    theme = serializers.CharField(max_length=50, required=False, default="golden")

    def validate(self, data):
        from django.utils import timezone
        from datetime import timedelta

        # 1. Resolve note / secret_content / content
        note_text = (data.get("content") or data.get("note") or data.get("secret_content") or "").strip()
        memories = data.get("memories") or []
        if not note_text and not memories:
            raise serializers.ValidationError({
                "content": "Please provide a secret note or attach at least one memory."
            })
        data["content"] = note_text
        data["note"] = note_text
        data["secret_content"] = note_text

        # 2. Compute unlock_at based on preset if unlock_at is None
        preset = data.get("unlock_preset") or "custom"
        now = timezone.now()
        unlock_at = data.get("unlock_at")

        if preset == "tomorrow":
            unlock_at = now + timedelta(days=1)
        elif preset == "one_week":
            unlock_at = now + timedelta(days=7)
        elif preset == "one_month":
            unlock_at = now + timedelta(days=30)
        elif not unlock_at:
            raise serializers.ValidationError({
                "unlock_at": "An unlock date and time is required."
            })

        if unlock_at <= now:
            raise serializers.ValidationError({
                "unlock_at": "Time Capsule unlock date must be in the future."
            })

        data["unlock_at"] = unlock_at

        # 3. Normalize capsule_type
        raw_type = data.get("capsule_type", "time_capsule")
        if raw_type in ("secret_letter", "letter"):
            data["capsule_type"] = "secret_letter"
        else:
            data["capsule_type"] = "time_capsule"

        return data


class ExiPopAttachmentSerializer(serializers.Serializer):
    """Attachment: EXI Pop interactive ephemeral surprise."""
    POP_TYPES = POP_TYPE_CHOICES
    pop_type = serializers.ChoiceField(choices=POP_TYPES, default="confetti")
    content = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    effect = serializers.CharField(max_length=50, required=False, default="burst")
    sound = serializers.CharField(max_length=50, required=False, default="pop")
    auto_dismiss_seconds = serializers.IntegerField(required=False, default=5, min_value=0, max_value=60)
    # How hard it lands, its particle layout and its place in a back-to-back
    # run — kept so the receiver replays the exact burst the sender saw.
    intensity = serializers.ChoiceField(choices=EXI_POP_INTENSITIES, required=False, default="classic")
    seed = serializers.IntegerField(required=False, default=0)
    combo = serializers.IntegerField(required=False, default=1, min_value=1, max_value=999)
    interactive_data = serializers.DictField(required=False, default=dict)
    # One of GET /api/pops/media/.
    media_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)

    def validate_media_id(self, value):
        from adminpanel.services import can_send_pop_media

        if value is not None and not can_send_pop_media(value):
            raise serializers.ValidationError("This GIF or reaction is no longer available.")
        return value


class PollCreateSerializer(serializers.Serializer):
    """Serializer for creating a group chat poll."""
    question = serializers.CharField(max_length=500, required=True)
    options = serializers.ListField(
        child=serializers.CharField(max_length=200),
        min_length=2,
        max_length=12,
        required=True
    )
    allow_multiple_answers = serializers.BooleanField(required=False, default=False)
    is_anonymous = serializers.BooleanField(required=False, default=False)
    expires_at = serializers.DateTimeField(required=False, allow_null=True, default=None)

    def validate_options(self, value):
        cleaned = [opt.strip() for opt in value if opt and opt.strip()]
        if len(cleaned) < 2:
            raise serializers.ValidationError("A poll must have at least 2 non-empty options.")
        if len(cleaned) != len(set(cleaned)):
            raise serializers.ValidationError("Poll options must be unique.")
        return cleaned

    def validate_expires_at(self, value):
        if value:
            from django.utils import timezone
            if value <= timezone.now():
                raise serializers.ValidationError("Poll expiration date must be in the future.")
        return value


class PollVoteSerializer(serializers.Serializer):
    """Serializer for submitting a vote on a poll."""
    option_ids = serializers.ListField(
        child=serializers.CharField(max_length=50),
        min_length=1,
        required=True
    )


class BusinessAttachmentSerializer(serializers.Serializer):
    """Serializer for directly sharing/recommending a business card into a chat."""
    business_id = serializers.IntegerField(required=False)
    business_exi_id = serializers.CharField(max_length=32, required=False, allow_blank=True)
    business_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    category = serializers.CharField(max_length=100, required=False, allow_blank=True)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    website = serializers.CharField(max_length=255, required=False, allow_blank=True)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    personal_message = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    avatar_url = serializers.CharField(required=False, allow_blank=True)
    share_url = serializers.CharField(required=False, allow_blank=True)
    profile_url = serializers.CharField(required=False, allow_blank=True)


class BusinessRecommendationSerializer(serializers.Serializer):
    """Serializer for recommending/sharing a business profile to contacts and chats."""
    business_id = serializers.IntegerField(required=False)
    business_exi_id = serializers.CharField(max_length=32, required=False, allow_blank=True)
    conversation_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list
    )
    contact_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list
    )
    phone_numbers = serializers.ListField(
        child=serializers.CharField(max_length=50),
        required=False,
        default=list
    )
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    personal_message = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, data):
        if not data.get("business_id") and not data.get("business_exi_id"):
            raise serializers.ValidationError("Either business_id or business_exi_id must be provided.")
        if not data.get("conversation_ids") and not data.get("contact_ids") and not data.get("phone_numbers"):
            raise serializers.ValidationError("At least one conversation_id, contact_id, or phone_number must be provided.")
        return data


class UnifiedAttachmentSerializer(serializers.Serializer):
    """
    Unified attachment intake serializer for the Attachment Menu actions:
    Camera, Photos, Documents, Contacts, Location, Time Capsule, EXI Pop, Poll, Business.
    """
    ATTACHMENT_TYPES = (
        ("camera", "Camera"),
        ("photos", "Photos"),
        ("documents", "Documents"),
        ("contacts", "Contacts"),
        ("contact", "Contact Card"),
        ("location", "Location"),
        ("time_capsule", "Time Capsule"),
        ("capsule", "Time Capsule"),
        ("secret_letter", "Secret Letter"),
        ("letter", "Secret Letter"),
        ("exi_pop", "EXI Pop"),
        ("pop", "EXI Pop"),
        ("poll", "Poll"),
        ("polls", "Poll"),
        ("business", "Business Card"),
        ("business_card", "Business Card"),
    )
    attachment_type = serializers.ChoiceField(choices=ATTACHMENT_TYPES)
    # Media inputs (Camera, Photos, Documents)
    file = serializers.FileField(required=False, allow_null=True)
    caption = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")
    media_type = serializers.CharField(required=False, allow_blank=True, default="")
    # Structured inputs
    contact = ContactAttachmentSerializer(required=False)
    location = LocationAttachmentSerializer(required=False)
    time_capsule = TimeCapsuleAttachmentSerializer(required=False)
    secret_letter = TimeCapsuleAttachmentSerializer(required=False)
    exi_pop = ExiPopAttachmentSerializer(required=False)
    poll = PollCreateSerializer(required=False)
    business = BusinessAttachmentSerializer(required=False)


class StartConversationSerializer(serializers.Serializer):
    user_id = serializers.IntegerField(required=False)
    exi_id = serializers.CharField(required=False)

    def validate(self, data):
        user_id = data.get("user_id")
        exi_id = data.get("exi_id")
        if not user_id and not exi_id:
            raise serializers.ValidationError("Provide user_id or exi_id.")
        if user_id and exi_id:
            raise serializers.ValidationError("Provide only one of user_id or exi_id.")

        try:
            if user_id:
                other = User.objects.get(id=user_id, is_active=True)
            else:
                raw_exi = str(exi_id).strip()
                clean_exi = raw_exi.lstrip("@").strip()
                if clean_exi.endswith(".exi"):
                    clean_exi = clean_exi[:-4]
                other = User.objects.filter(
                    models.Q(exi_id__iexact=raw_exi)
                    | models.Q(exi_id__iexact=clean_exi)
                    | models.Q(username__iexact=clean_exi),
                    is_active=True,
                ).first()
                if not other:
                    raise User.DoesNotExist()
        except User.DoesNotExist:
            raise serializers.ValidationError("User not found.")

        data["other_user"] = other
        data["via_exi_id"] = bool(exi_id)
        return data

class ConversationDetailSerializer(RecentConversationSerializer):
    messages = serializers.SerializerMethodField()
    connection_source = serializers.SerializerMethodField()
    chips = serializers.SerializerMethodField()
    banner_text = serializers.SerializerMethodField()

    class Meta(RecentConversationSerializer.Meta):
        fields = RecentConversationSerializer.Meta.fields + [
            'connection_source',
            'banner_text',
            'chips',
            'messages',
        ]

    def get_connection_source(self, obj):
        from .chat_permissions import get_chat_permissions_record
        record = get_chat_permissions_record(obj.conversation_id)
        return record.get("connection_source")

    def get_chips(self, obj):
        if not obj.conversation or obj.conversation.type != "direct":
            return []
        from .chat_permissions import get_chat_connection_flow_data
        flow = get_chat_connection_flow_data(
            obj.conversation_id, obj.user, request=self.context.get("request")
        )
        return flow.get("chips", [])

    def get_banner_text(self, obj):
        if not obj.conversation or obj.conversation.type != "direct":
            return ""
        from .chat_permissions import get_chat_connection_flow_data
        flow = get_chat_connection_flow_data(
            obj.conversation_id, obj.user, request=self.context.get("request")
        )
        return flow.get("banner_text", "")
        
    def get_messages(self, obj):
        # Same rules as `GET chats/<id>/messages/`: nothing cleared, expired
        # or still scheduled by someone else. Newest 50, newest first.
        from .history import DEFAULT_PAGE_SIZE, visible_messages

        messages = (
            visible_messages(obj)
            .select_related('media', 'sender')
            .prefetch_related('reactions')
            .order_by('-created_at', '-id')[:DEFAULT_PAGE_SIZE]
        )
        return MessageSerializer(messages, many=True, context=self.context).data


class InitiateCallSerializer(serializers.Serializer):
    chat_id = serializers.UUIDField()
    call_type = serializers.ChoiceField(choices=['voice', 'video'])

    def validate(self, data):
        request = self.context['request']
        chat_id = data['chat_id']

        try:
            participant = ConversationParticipant.objects.select_related('conversation').get(
                user=request.user,
                conversation_id=chat_id,
                deleted_at__isnull=True,
            )
        except ConversationParticipant.DoesNotExist:
            raise serializers.ValidationError({'chat_id': 'Conversation not found.'})

        if participant.conversation.type == 'group':
            # Who gets rung is decided per member in group_calls; here only
            # the starter's own permission to call in this chat.
            from .chat_permissions import get_chat_permissions
            perms = get_chat_permissions(participant.conversation_id, request.user.id)
            if not perms.get('calls_enabled', True):
                raise serializers.ValidationError({'chat_id': 'Calls are disabled for this chat.'})
            data['conversation'] = participant.conversation
            data['callee'] = None
            data['is_group'] = True
            return data

        if participant.conversation.type != 'direct':
            raise serializers.ValidationError({'chat_id': 'Calls are not supported in this chat.'})

        callee = participant.conversation.participants.exclude(id=request.user.id).first()
        if not callee:
            raise serializers.ValidationError({'chat_id': 'No recipient found for this chat.'})

        # The caller's own leftover calls are handled in InitiateCallView
        # (under a lock, with a 409 for a call that's really still going).
        # Here only the callee's dead calls are cleared, so a call that
        # crashed on their side doesn't read as "busy".
        from .call_lifecycle import expire_stale_calls
        expire_stale_calls(user_ids=[callee.id])

        # Check Callee Call Waiting setting:
        from accounts.user_preferences import get_section_preferences
        callee_call_prefs = get_section_preferences(callee.id, "calls") or {}
        call_waiting_enabled = callee_call_prefs.get("call_waiting", True)

        from .group_calls import user_busy_in_group_call
        callee_in_call = Call.objects.filter(
            is_group=False, status__in=['ringing', 'active'],
        ).filter(
            models.Q(caller=callee) | models.Q(callee=callee)
        ).exists() or user_busy_in_group_call(callee.id)

        if callee_in_call and not call_waiting_enabled:
            raise serializers.ValidationError({'chat_id': 'User is currently on another call.'})

        from accounts.utils import can_call
        from .utils import is_blocked
        from .chat_permissions import check_chat_call_permission

        call_allowed, call_err = check_chat_call_permission(
            participant.conversation_id,
            request.user.id,
            callee.id,
            call_type=data['call_type'],
        )
        if not call_allowed:
            raise serializers.ValidationError({'chat_id': call_err})

        if is_blocked(request.user, callee):
            raise serializers.ValidationError({'chat_id': 'Cannot call this user.'})
        if not can_call(request.user, callee):
            raise serializers.ValidationError(
                {'chat_id': 'This user does not accept calls from you.'}
            )

        data['conversation'] = participant.conversation
        data['callee'] = callee
        data['is_group'] = False
        return data


class CallSignalSerializer(serializers.Serializer):
    signal_type = serializers.ChoiceField(choices=['offer', 'answer', 'ice_candidate'])
    sdp = serializers.JSONField(required=False)
    candidate = serializers.JSONField(required=False)

    def validate(self, data):
        signal_type = data['signal_type']
        if signal_type in ('offer', 'answer') and not data.get('sdp'):
            raise serializers.ValidationError({'sdp': 'SDP is required for offer/answer.'})
        if signal_type == 'ice_candidate' and not data.get('candidate'):
            raise serializers.ValidationError({'candidate': 'ICE candidate is required.'})
        return data


class CallSerializer(serializers.ModelSerializer):
    caller = PublicProfileSerializer(read_only=True)
    callee = PublicProfileSerializer(read_only=True)
    conversation_id = serializers.UUIDField(source='conversation.id', read_only=True)
    signaling_url = serializers.SerializerMethodField()
    is_silenced = serializers.SerializerMethodField()
    video_quality = serializers.SerializerMethodField()
    low_data_mode = serializers.SerializerMethodField()
    participants = serializers.SerializerMethodField()
    group_name = serializers.SerializerMethodField()
    upgraded = serializers.SerializerMethodField()
    max_participants = serializers.SerializerMethodField()
    recording = serializers.SerializerMethodField()
    can_record = serializers.SerializerMethodField()
    caption_viewers = serializers.SerializerMethodField()
    transcript = serializers.SerializerMethodField()
    can_caption = serializers.SerializerMethodField()

    class Meta:
        model = Call
        fields = [
            'id', 'conversation_id', 'call_type', 'status',
            'caller', 'callee', 'started_at', 'answered_at',
            'ended_at', 'duration_seconds', 'signaling_url',
            'is_silenced', 'video_quality', 'low_data_mode',
            'is_group', 'group_name', 'upgraded', 'participants', 'max_participants',
            'recording', 'can_record',
            'caption_viewers', 'transcript', 'can_caption',
        ]
        read_only_fields = fields

    def _prefs_user_id(self, obj):
        """Whose call settings apply: the callee's in a 1:1 call; in a group
        call, the person looking (if known)."""
        if obj.callee_id:
            return obj.callee_id
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        return getattr(user, 'id', None)

    def _call_prefs(self, obj):
        from accounts.user_preferences import get_section_preferences
        uid = self._prefs_user_id(obj)
        if uid is None:
            return {}
        return get_section_preferences(uid, "calls") or {}

    def get_participants(self, obj):
        if not obj.is_group:
            return None
        rows = obj.participants.all()  # prefetched by callers that list many
        return [
            {
                'user': PublicProfileSerializer(p.user, context=self.context).data,
                'state': p.state,
                'invited_by_id': p.invited_by_id,
                'joined_at': p.joined_at,
                'left_at': p.left_at,
                'seconds_in_call': p.seconds_in_call,
                'hand_raised_at': p.hand_raised_at,
            }
            for p in sorted(rows, key=lambda p: (p.state != 'joined', p.invited_at))
        ]

    def get_group_name(self, obj):
        if not obj.is_group:
            return None
        from .group_calls import call_display_name
        request = self.context.get('request')
        viewer = getattr(getattr(request, 'user', None), 'id', None)
        return call_display_name(obj, viewer)

    def get_upgraded(self, obj):
        """A 1:1 call people were added to: a group call with no group."""
        return obj.upgraded_at is not None

    def get_max_participants(self, obj):
        if not obj.is_group:
            return 2
        from .group_calls import max_participants
        return max_participants(obj.call_type)

    def get_recording(self, obj):
        """The recording running now ({id, state, started_by_id, …}), or
        null. Every screen in the call shows it: nobody is recorded unaware."""
        if obj.is_terminal:
            return None
        from .call_recordings import live_recording, payload
        return payload(live_recording(obj))

    def get_can_record(self, obj):
        """Whether this server can record calls at all (LiveKit Egress +
        cloud storage), so the app can grey out Record instead of failing."""
        from .call_recordings import is_available
        return is_available()

    def get_caption_viewers(self, obj):
        """Ids of the people in the call who have live captions on. While
        any are, every phone turns its own speaker's voice into text."""
        from .call_captions import viewers
        return viewers(obj)

    def get_transcript(self, obj):
        """The transcript being written now ({id, started_by_id, …}), or
        null. Shown on every screen in the call, like recording."""
        if obj.is_terminal:
            return None
        from .call_captions import live_transcript, transcript_payload
        return transcript_payload(live_transcript(obj))

    def get_can_caption(self, obj):
        from .call_captions import availability
        return availability()[0]

    def get_signaling_url(self, obj):
        # Group calls signal through LiveKit, not ws/calls/<id>/.
        if obj.is_terminal or obj.is_group:
            return None
        request = self.context.get('request')
        if not request:
            return f'/ws/calls/{obj.id}/'
        ws_scheme = 'wss' if request.is_secure() else 'ws'
        host = request.get_host()
        return f'{ws_scheme}://{host}/ws/calls/{obj.id}/'

    def get_is_silenced(self, obj):
        # A group call is from a group you're in: never "unknown caller".
        if obj.is_group:
            return False
        from accounts.utils import are_contacts
        if self._call_prefs(obj).get("silence_unknown_callers", False):
            return not are_contacts(obj.caller, obj.callee)
        return False

    def get_video_quality(self, obj):
        return self._call_prefs(obj).get("video_quality", "auto")

    def get_low_data_mode(self, obj):
        return bool(self._call_prefs(obj).get("low_data_mode", False))


class ReportSerializer(serializers.ModelSerializer):
    reporter_id = serializers.UUIDField(source='reporter.id', read_only=True)
    
    class Meta:
        model = Report
        fields = [
            'id', 'reporter_id', 'reported_user', 'conversation', 
            'reason', 'notes', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'status', 'created_at']


class NotificationSerializer(serializers.ModelSerializer):
    sender = ParticipantUserSerializer(read_only=True)
    sender_id = serializers.IntegerField(source='sender.id', read_only=True, allow_null=True)
    conversation_id = serializers.UUIDField(source='conversation.id', read_only=True, allow_null=True)
    message_id = serializers.UUIDField(source='message.id', read_only=True, allow_null=True)

    class Meta:
        model = Notification
        fields = [
            'id',
            'notification_type',
            'title',
            'body',
            'sender',
            'sender_id',
            'conversation_id',
            'message_id',
            'data',
            'is_read',
            'created_at',
        ]
        read_only_fields = fields


class StarredMessageSerializer(serializers.ModelSerializer):
    message = MessageSerializer()

    class Meta:
        model = StarredMessage
        fields = ['id', 'message', 'created_at']


class MessageDraftSerializer(serializers.ModelSerializer):
    class Meta:
        model = MessageDraft
        fields = [
            'id', 'conversation', 'content', 'is_encrypted', 'ciphertext', 
            'encryption_version', 'sender_device_id', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
