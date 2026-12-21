import uuid
from django.db import models
from django.conf import settings

class Conversation(models.Model):
    CONVERSATION_TYPES = (
        ('direct', 'Direct Message'),
        ('group', 'Group Chat'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    type = models.CharField(max_length=10, choices=CONVERSATION_TYPES, default='direct')
    participants = models.ManyToManyField(settings.AUTH_USER_MODEL, through='ConversationParticipant', related_name='conversations')
    disappearing_duration = models.PositiveIntegerField(null=True, blank=True, help_text="Duration in seconds")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Conversation {self.id} ({self.type})"


class ConversationParticipant(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    is_pinned = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)
    is_muted = models.BooleanField(default=False)
    unread_count = models.IntegerField(default=0)
    cleared_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('conversation', 'user')

    def __str__(self):
        return f"{self.user.username} in {self.conversation.id}"


class Message(models.Model):
    STATUS_CHOICES = (
        ('sent', 'Sent'),
        ('delivered', 'Delivered'),
        ('read', 'Read'),
        ('failed', 'Failed'),
    )
    MESSAGE_TYPES = (
        ('text', 'Text'),
        ('image', 'Image'),
        ('video', 'Video'),
        ('document', 'Document'),
        ('audio', 'Audio'),
        ('voice', 'Voice Note'),
        ('contact', 'Contact Card'),
        ('location', 'Location'),
        ('capsule', 'Time Capsule'),
        ('exi_pop', 'EXI Pop'),
        ('poll', 'Poll'),
        ('business', 'Business Card'),
        ('call', 'Call Log'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='messages_sent')
    content = models.TextField(blank=True)
    message_type = models.CharField(max_length=10, choices=MESSAGE_TYPES, default='text')
    attachment = models.FileField(upload_to='chat_attachments/%Y/%m/%d/', blank=True, null=True)
    attachment_name = models.CharField(max_length=255, blank=True)
    attachment_mime_type = models.CharField(max_length=100, blank=True)
    attachment_size = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='sent')
    created_at = models.DateTimeField(auto_now_add=True)

    forwarded_from = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='forwarded_messages')
    # The message this one answers. SET_NULL: deleting the original for good
    # leaves the reply standing, just without its quote.
    reply_to = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='replies')
    scheduled_for = models.DateTimeField(null=True, blank=True)
    is_scheduled = models.BooleanField(default=False)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # For message_type='call': the call this entry logs in the thread
    # (see chats/call_messages.py). One-to-one, so a call is logged once no
    # matter how many paths race to close it.
    call = models.OneToOneField(
        'Call',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='chat_message',
    )

    # End-to-end encryption. When is_encrypted is set, `content` stays empty and
    # only the client-encrypted payload is stored.
    is_encrypted = models.BooleanField(default=False)
    ciphertext = models.TextField(blank=True)
    encryption_version = models.PositiveSmallIntegerField(default=0)
    sender_device_id = models.CharField(max_length=64, blank=True)

    # Server-side media retention (see chats/media_retention.py). The server
    # is a relay for attachments, not their home: once every recipient has
    # saved the file on their phone it is deleted after a short grace period,
    # and in any case once it is older than the retention window.
    # When the last recipient confirmed the download; the file goes after this.
    attachment_purge_after = models.DateTimeField(null=True, blank=True, db_index=True)
    # Hard cutoff: the file goes now even if somebody never fetched it.
    attachment_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Set once the stored file is gone. Name, type and size stay on the row
    # so the bubble can still say what it was.
    attachment_purged_at = models.DateTimeField(null=True, blank=True)
    # A small JPEG preview (base64, no data: prefix) the sender's phone made,
    # e.g. a video's first frame. Kept after the file itself is purged, so the
    # bubble still shows what it was. Capped by media_retention.clean_thumbnail.
    attachment_thumbnail = models.TextField(blank=True, default='')
    # Voice notes and audio: the length and the waveform (bar heights, 0..1)
    # the sender's phone measured while recording. They let the other side
    # draw the bubble, with its real length and shape, before downloading the
    # file, and keep drawing it after the file is purged. Null when unknown.
    attachment_duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    attachment_waveform = models.JSONField(null=True, blank=True)

    # Albums. Several photos/videos picked together are still one message
    # each (own file, own retention clock, own delete), but they share an
    # album_id the sender's phone made, plus where each sits in it and how
    # many there are, so every client can draw them as one album again.
    # Null for anything sent on its own. See chats/albums.py.
    album_id = models.UUIDField(null=True, blank=True, db_index=True)
    album_index = models.PositiveSmallIntegerField(null=True, blank=True)
    album_size = models.PositiveSmallIntegerField(null=True, blank=True)

    # A reply to someone's status: a snapshot of that status taken when the
    # reply was sent (id, owner, kind, words, tiny thumbnail, storage path of
    # its preview, expiry), so the quote still reads right after the status
    # itself has expired or been deleted. See chats/status_replies.py.
    status_reply = models.JSONField(null=True, blank=True)

    # A message about an Exi Help post (an offer to help, a request for an
    # item): a snapshot of the post. See chats/community_posts.py.
    community_post = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # A chat's shared photos, videos, files: `GET chats/<id>/media/`
            # pages each kind newest first.
            models.Index(
                fields=['conversation', 'message_type', '-created_at'],
                name='msg_conv_type_created_idx',
            ),
        ]

    media = models.ForeignKey(
        'Media',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='messages',
    )

    def __str__(self):
        return f"Msg {self.id} by {self.sender.username}"

    @property
    def has_stored_attachment(self):
        """True while the server still holds a file for this message."""
        if self.attachment_purged_at is not None:
            return False
        if self.attachment:
            return True
        media = self.media if self.media_id else None
        return bool(media and media.file and media.purged_at is None)

    def save(self, *args, **kwargs):
        # Every way a message is made (REST, socket, admin) gets its
        # retention clock here, so no create site can forget it.
        if self._state.adding:
            if (
                self.attachment_expires_at is None
                and (self.attachment or self.media_id)
            ):
                from .media_retention import initial_expiry
                self.attachment_expires_at = initial_expiry(self.scheduled_for)

            if self.expires_at is None and self.conversation_id:
                dur = (
                    Conversation.objects.filter(id=self.conversation_id)
                    .values_list('disappearing_duration', flat=True)
                    .first()
                )
                if dur and dur > 0:
                    from datetime import timedelta
                    from django.utils import timezone

                    self.expires_at = timezone.now() + timedelta(seconds=dur)
        super().save(*args, **kwargs)


class MessageClearance(models.Model):
    """One person removing a message's file (and maybe the message) for themselves.

    "Clear media" and "Manage storage" act on one person's view only: the file
    stays for everyone else in the chat. A recipient's clearance also counts
    as "doesn't need the server copy", so the file is purged once nobody
    does. [message_hidden] hides the whole message from that person (delete
    for me).
    """

    id = models.BigAutoField(primary_key=True)
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name='clearances'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='message_clearances',
    )
    message_hidden = models.BooleanField(default=False)
    cleared_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user'], name='uniq_message_clearance'
            ),
        ]
        indexes = [models.Index(fields=['user', 'message_hidden'])]

    def __str__(self):
        return f"{self.user_id} cleared Msg {self.message_id}"


class AttachmentDownload(models.Model):
    """A recipient's confirmation that an attachment is saved on their device.

    The app sends it after the file is written to durable storage (not when
    the download merely starts), so a receipt means the server copy is no
    longer that person's only copy.
    """

    id = models.BigAutoField(primary_key=True)
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name='attachment_downloads'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='attachment_downloads',
    )
    downloaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user'], name='uniq_attachment_download'
            ),
        ]

    def __str__(self):
        return f"{self.user_id} saved attachment of Msg {self.message_id}"


class Media(models.Model):
    MEDIA_TYPES = (
        ('image', 'Image'),
        ('video', 'Video'),
        ('document', 'Document'),
        ('audio', 'Audio'),
        ('voice', 'Voice Note'),
    )
    STATUS_CHOICES = (
        ('pending', 'Pending Upload'),
        ('ready', 'Ready'),
        ('failed', 'Failed'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='media_uploads',
    )
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPES)
    file_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=100)
    file_size = models.PositiveBigIntegerField()
    file = models.FileField(upload_to='chat_media/%Y/%m/%d/', blank=True, null=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    upload_token = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Set when the stored file was removed by media retention.
    purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Media {self.id} ({self.media_type})"


class Call(models.Model):
    CALL_TYPES = (
        ('voice', 'Voice'),
        ('video', 'Video'),
    )
    STATUS_CHOICES = (
        ('ringing', 'Ringing'),
        ('active', 'Active'),
        ('ended', 'Ended'),
        ('missed', 'Missed'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='calls',
    )
    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='calls_made',
    )
    # 1:1 calls only. A group call has no callee: its people are in
    # `participants` (CallParticipant), and `caller` is whoever started it.
    callee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='calls_received',
        null=True,
        blank=True,
    )
    # Group calls run their media through LiveKit (an SFU); 1:1 calls stay
    # peer-to-peer over ws/calls/<id>/. See chats/group_calls.py.
    is_group = models.BooleanField(default=False)
    call_type = models.CharField(max_length=10, choices=CALL_TYPES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='ringing')
    started_at = models.DateTimeField(auto_now_add=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)
    # Last sign of life from either side (see chats/call_lifecycle.py).
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    # A 1:1 call someone added people to: it became a group call (LiveKit)
    # in place, keeping its id. Its people are whoever it rang, not the
    # members of `conversation` (the direct chat it started in).
    upgraded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['status', 'started_at'], name='call_status_started_idx'),
        ]
        constraints = [
            # A group has at most one call going on: a second "start call"
            # joins it (enforced under a lock in group_calls; this is the
            # backstop for any path that skips the lock).
            models.UniqueConstraint(
                fields=['conversation'],
                condition=models.Q(is_group=True, status__in=('ringing', 'active')),
                name='one_live_group_call_per_chat',
            ),
        ]

    def __str__(self):
        return f"Call {self.id} ({self.call_type}) — {self.status}"

    @property
    def room_name(self):
        """The LiveKit room a group call's media runs in."""
        return f'call-{self.id}'

    @property
    def is_upgraded(self):
        """Started 1:1, then people were added (see group_calls)."""
        return self.upgraded_at is not None

    @property
    def is_terminal(self):
        return self.status in ('ended', 'missed', 'rejected', 'cancelled')

    def other_user(self, user):
        return self.callee if self.caller_id == user.id else self.caller

    def finalize(self, status, user=None):
        from django.utils import timezone

        now = timezone.now()
        self.status = status
        self.ended_at = now
        if self.answered_at:
            self.duration_seconds = int((now - self.answered_at).total_seconds())
        self.save(update_fields=['status', 'ended_at', 'duration_seconds'])

        # Every way a call ends (hang-up, decline, ring timeout, reaper)
        # passes through here, so this is the one place the call is written
        # into the chat. After commit: the log never names a call whose
        # ending was rolled back.
        from django.db import transaction
        from .call_messages import log_call_in_chat

        call_id = self.pk
        transaction.on_commit(lambda: log_call_in_chat(call_id))
        # A recording of the call stops with it (its file is then posted
        # into the chat when LiveKit has uploaded it).
        from .call_recordings import stop_for_call

        transaction.on_commit(lambda: stop_for_call(call_id))
        # Likewise its transcript (written into the chat now) and captions.
        from .call_captions import end_for_call

        transaction.on_commit(lambda: end_for_call(call_id))


class CallParticipant(models.Model):
    """One person's part in a group call.

    ringing ──join──> joined ──leave / drop──> left ──join──> joined …
       │                 └──removed from group──> removed
       ├──decline──> declined ──(invited again)──> ringing
       └──ring timeout / call over──> missed
    """

    STATES = (
        ('ringing', 'Ringing'),
        ('joined', 'Joined'),
        ('left', 'Left'),
        ('declined', 'Declined'),
        ('missed', 'Missed'),
        ('removed', 'Removed'),
    )

    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name='participants')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='call_participations',
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    state = models.CharField(max_length=10, choices=STATES, default='ringing')
    invited_at = models.DateTimeField(auto_now_add=True)
    # When the current ring started (an invite again restarts it).
    ringing_since = models.DateTimeField(null=True, blank=True)
    # First join ever: "did this person take part at all".
    joined_at = models.DateTimeField(null=True, blank=True)
    # Latest join: a LiveKit "left" older than this is from an earlier
    # session (device switch, reconnect) and must not drop them.
    last_joined_at = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    # Heartbeat from this person's app (or LiveKit) while joined.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    # Time actually spent in the call, summed over rejoins.
    seconds_in_call = models.PositiveIntegerField(default=0)
    # LiveKit's id for this person's current media session. A "left"
    # webhook for any other session (an old device, a replaced connection)
    # is ignored.
    livekit_sid = models.CharField(max_length=64, blank=True)
    # "Raise hand": set while their hand is up, so the queue is ordered by
    # who raised first. Cleared when they lower it or leave the call.
    hand_raised_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('call', 'user')
        indexes = [
            models.Index(fields=['user', 'state'], name='callpart_user_state_idx'),
            models.Index(fields=['state', 'last_seen_at'], name='callpart_state_seen_idx'),
        ]

    def __str__(self):
        return f"{self.user_id} in call {self.call_id} — {self.state}"


class CallRecording(models.Model):
    """One recording of a call, made on the server by LiveKit Egress.

    starting ──egress up──> recording ──stop / call over──> stopping
        │                       │                              │
        └──egress refused──> failed <──────egress failed───────┤
                                                               └──file uploaded──> ready

    The file goes straight from LiveKit to the media bucket (see
    chats/call_recordings.py); once it is there it is posted into the call's
    chat as an audio (voice call) or video (video call) message, from
    whoever started the recording.
    """

    STATES = (
        ('starting', 'Starting'),
        ('recording', 'Recording'),
        ('stopping', 'Stopping'),
        ('ready', 'Ready'),
        ('failed', 'Failed'),
    )
    LIVE_STATES = ('starting', 'recording')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name='recordings')
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+',
    )
    stopped_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    state = models.CharField(max_length=10, choices=STATES, default='starting')
    # The LiveKit room recorded: the group call's own room, or for a 1:1
    # call (peer to peer otherwise) a room both phones join only to be
    # recorded.
    room_name = models.CharField(max_length=80)
    egress_id = models.CharField(max_length=64, blank=True, db_index=True)
    audio_only = models.BooleanField(default=True)
    # Storage name (relative to the media root) the file is uploaded to.
    file_name = models.CharField(max_length=255)
    file_size = models.PositiveBigIntegerField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    message = models.OneToOneField(
        Message, on_delete=models.SET_NULL, null=True, blank=True, related_name='call_recording',
    )

    class Meta:
        ordering = ['-started_at']
        constraints = [
            # One recording running per call at a time.
            models.UniqueConstraint(
                fields=['call'],
                condition=models.Q(state__in=('starting', 'recording')),
                name='one_live_recording_per_call',
            ),
        ]

    def __str__(self):
        return f"Recording {self.id} of call {self.call_id} — {self.state}"

    @property
    def is_live(self):
        return self.state in self.LIVE_STATES


class CallTranscript(models.Model):
    """A written transcript of a call, built from its live captions.

    live ──stop / call over──> ready  (posted into the chat as a .txt file)
                          └──> empty  (nothing was said while it ran)

    Speech is turned into text on each phone (its own speaker only); the
    server relays those lines as captions and, while a transcript is live,
    keeps the final ones here (see chats/call_captions.py). Nothing said is
    kept while no transcript is running.
    """

    STATES = (
        ('live', 'Live'),
        ('ready', 'Ready'),
        ('empty', 'Empty'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name='transcripts')
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+',
    )
    stopped_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    state = models.CharField(max_length=10, choices=STATES, default='live')
    started_at = models.DateTimeField(auto_now_add=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    message = models.OneToOneField(
        Message, on_delete=models.SET_NULL, null=True, blank=True, related_name='call_transcript',
    )

    class Meta:
        ordering = ['-started_at']
        constraints = [
            # One transcript running per call at a time.
            models.UniqueConstraint(
                fields=['call'],
                condition=models.Q(state='live'),
                name='one_live_transcript_per_call',
            ),
        ]

    def __str__(self):
        return f"Transcript {self.id} of call {self.call_id} — {self.state}"


class TranscriptLine(models.Model):
    """One finished caption (a sentence or so) said while a transcript ran."""

    transcript = models.ForeignKey(CallTranscript, on_delete=models.CASCADE, related_name='lines')
    speaker = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+',
    )
    # The name shown when it was said (kept: the account may change later).
    speaker_name = models.CharField(max_length=150, blank=True)
    text = models.TextField()
    spoken_at = models.DateTimeField()

    class Meta:
        ordering = ['spoken_at', 'id']

    def __str__(self):
        return f"{self.speaker_name}: {self.text[:40]}"


class Report(models.Model):
    REPORT_REASONS = (
        ('spam', 'Spam'),
        ('abuse', 'Abuse/Harassment'),
        ('inappropriate', 'Inappropriate Content'),
        ('other', 'Other'),
    )
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('reviewed', 'Reviewed'),
        ('resolved', 'Resolved'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='reports_filed')
    reported_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='reports_received')
    conversation = models.ForeignKey(Conversation, on_delete=models.SET_NULL, null=True, blank=True)
    reason = models.CharField(max_length=20, choices=REPORT_REASONS)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Report {self.id} by {self.reporter.username}"


class Notification(models.Model):
    NOTIFICATION_TYPES = (
        ('new_message', 'New Message'),
        ('missed_call', 'Missed Call'),
        ('system', 'System'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notifications_triggered',
    )
    notification_type = models.CharField(
        max_length=20,
        choices=NOTIFICATION_TYPES,
        default='new_message',
    )
    title = models.CharField(max_length=120)
    body = models.CharField(max_length=255)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    data = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['recipient', 'is_read', '-created_at']),
        ]

    def __str__(self):
        return f"{self.notification_type} → {self.recipient_id}"


class MessageReaction(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='message_reactions')
    reaction = models.CharField(max_length=50)  # The emoji or string representation
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('message', 'user', 'reaction')
        ordering = ['created_at']

    def __str__(self):
        return f"{self.user.username} reacted {self.reaction} to Msg {self.message_id}"


class StarredMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='starred_by')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='starred_messages')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('message', 'user')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} starred Msg {self.message_id}"


class MessageDraft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='drafts')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='drafts')
    content = models.TextField(blank=True)
    is_encrypted = models.BooleanField(default=False)
    ciphertext = models.TextField(blank=True)
    encryption_version = models.PositiveSmallIntegerField(default=0)
    sender_device_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('conversation', 'user')
        ordering = ['-updated_at']

    def __str__(self):
        return f"Draft by {self.user.username} in Conv {self.conversation_id}"


class PrivateNote(models.Model):
    """A note only its author sees, pinned to one message of a chat (or, with
    no message, to the chat itself).

    Never serialized into a message, a socket frame or a push: it is read
    only through the notes endpoints, by its author. Deleting the message
    for everyone deletes its notes with it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='private_notes'
    )
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name='private_notes'
    )
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, null=True, blank=True, related_name='private_notes'
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        constraints = [
            # One note per message per person: writing again edits it.
            models.UniqueConstraint(
                fields=['user', 'message'],
                condition=models.Q(message__isnull=False),
                name='uniq_private_note_per_message',
            ),
        ]
        indexes = [models.Index(fields=['user', 'conversation'])]

    def __str__(self):
        return f"Private note by {self.user_id} in {self.conversation_id}"
