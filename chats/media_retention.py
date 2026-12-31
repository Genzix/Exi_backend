"""Server-side media retention: the server relays attachments, it doesn't keep them.

How a chat attachment's file leaves the server:

1. **Delivered.** Each recipient's app downloads the file, writes it to
   durable storage on the phone, then confirms (``POST /api/media/acks/``).
   When the last expected recipient has confirmed, the message gets an
   ``attachment_purge_after`` a grace period ahead (other devices, retries,
   a reinstall the same day), and the sweep deletes the file after that.
2. **Expired.** Whatever happens, the file is deleted once
   ``attachment_expires_at`` passes (``MEDIA_SERVER_RETENTION_DAYS`` after it
   was sent), so a recipient who never opens the chat can't pin it forever.
3. **Abandoned uploads.** A reserved upload that was never completed is
   removed once its upload window has closed.

The message row stays: name, type and size remain so the bubble can still
show what it was, and the download endpoints answer ``410 Gone`` with
``code: "media_expired"``. The sender, who still has the file on their
phone, can put it back with ``POST /api/messages/<id>/attachment/reupload/``.

Deletion is storage-aware: a message made by the upload flow points at the
same stored object as its ``Media`` row, so an object is only removed when
no other live row still refers to it.

The sweep runs from cron: ``python manage.py purge_delivered_media``.
"""

import logging
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

# Message types whose attachment is a file the recipient downloads.
MEDIA_MESSAGE_TYPES = ('image', 'video', 'document', 'audio', 'voice')

# Most ids one acknowledgement request may carry.
MAX_ACK_IDS = 500


def retention_days():
    return int(getattr(settings, 'MEDIA_SERVER_RETENTION_DAYS', 30))


def delivered_grace():
    return timedelta(seconds=int(getattr(settings, 'MEDIA_DELIVERED_GRACE_SECONDS', 24 * 3600)))


def abandoned_upload_grace():
    return timedelta(seconds=int(getattr(settings, 'MEDIA_ABANDONED_UPLOAD_GRACE_SECONDS', 3600)))


def initial_expiry(scheduled_for=None, now=None):
    """When a new attachment's file goes at the latest.

    A scheduled message is only delivered at ``scheduled_for``, so its clock
    starts then rather than when it was written.
    """
    start = now or timezone.now()
    if scheduled_for and scheduled_for > start:
        start = scheduled_for
    return start + timedelta(days=retention_days())


def server_expires_at(message):
    """The earliest moment the server copy is due to go, or None."""
    if message.attachment_purged_at is not None:
        return None
    dates = [d for d in (message.attachment_purge_after, message.attachment_expires_at) if d]
    return min(dates) if dates else None


def _supports_skip_locked():
    return connection.features.has_select_for_update_skip_locked


# ---------------------------------------------------------------------------
# Who has to have it
# ---------------------------------------------------------------------------

def expected_recipient_ids(message, participants=None):
    """Users who should receive [message]'s attachment.

    Everyone in the chat when it was sent, except the sender (the file came
    from their phone) and anyone who has since left or deleted the chat.
    [participants], a list of ``(user_id, joined_at, deleted_at)``, saves a
    query when the caller already has the chat's members.
    """
    if participants is None:
        from .models import ConversationParticipant
        participants = ConversationParticipant.objects.filter(
            conversation_id=message.conversation_id
        ).values_list('user_id', 'joined_at', 'deleted_at')
    return {
        user_id
        for user_id, joined_at, deleted_at in participants
        if user_id != message.sender_id
        and deleted_at is None
        and (joined_at is None or joined_at <= message.created_at)
    }


def pending_recipient_ids(message, participants=None):
    """Expected recipients who haven't confirmed the download yet."""
    from .models import AttachmentDownload
    expected = expected_recipient_ids(message, participants)
    if not expected:
        return set()
    done = set(
        AttachmentDownload.objects.filter(message_id=message.id, user_id__in=expected)
        .values_list('user_id', flat=True)
    )
    return expected - done


# ---------------------------------------------------------------------------
# Acknowledgements
# ---------------------------------------------------------------------------

@dataclass
class AckResult:
    acked: list = field(default_factory=list)
    ignored: list = field(default_factory=list)
    scheduled_for_purge: list = field(default_factory=list)

    def as_dict(self):
        return {
            'acked': self.acked,
            'ignored': self.ignored,
            'scheduled_for_purge': self.scheduled_for_purge,
        }


def record_downloads(user, message_ids=(), media_ids=()):
    """Records that [user] has saved these attachments on their device.

    Accepts message ids and/or media ids (the app may know either). Ids the
    user can't see, their own messages and messages without a file are
    reported back as ignored rather than failing the whole batch, so one
    stale id never blocks the rest. Idempotent.

    Each affected message row is locked while its receipts are counted:
    two group members confirming at the same moment are serialised, so one
    of them always sees the other's receipt and the message can't be left
    without a purge date.
    """
    from .models import AttachmentDownload, ConversationParticipant, Message

    result = AckResult()
    message_ids = {str(i) for i in message_ids or ()}
    media_ids = {str(i) for i in media_ids or ()}
    if not message_ids and not media_ids:
        return result

    my_chats = ConversationParticipant.objects.filter(
        user=user, deleted_at__isnull=True
    ).values('conversation_id')
    now = timezone.now()
    grace = delivered_grace()

    with transaction.atomic():
        candidates = (
            Message.objects.select_for_update()
            .filter(Q(id__in=message_ids) | Q(media_id__in=media_ids))
            .filter(conversation_id__in=my_chats)
            .order_by('id')  # stable lock order: no deadlocks between batches
        )
        acked_media = set()
        to_receipt = []
        for msg in candidates:
            if msg.sender_id == user.id or msg.message_type not in MEDIA_MESSAGE_TYPES:
                continue
            to_receipt.append(msg)
            if msg.media_id:
                acked_media.add(str(msg.media_id))

        AttachmentDownload.objects.bulk_create(
            [AttachmentDownload(message=m, user=user) for m in to_receipt],
            ignore_conflicts=True,
        )

        # Messages that may now be with everyone: one query for their chats'
        # members and one for their receipts, however big the batch.
        waiting = [
            m for m in to_receipt
            if m.attachment_purged_at is None and m.attachment_purge_after is None
        ]
        members_by_chat = {}
        for conv_id, user_id, joined_at, deleted_at in ConversationParticipant.objects.filter(
            conversation_id__in={m.conversation_id for m in waiting}
        ).values_list('conversation_id', 'user_id', 'joined_at', 'deleted_at'):
            members_by_chat.setdefault(conv_id, []).append((user_id, joined_at, deleted_at))
        receipts = {}
        for message_id, user_id in AttachmentDownload.objects.filter(
            message_id__in=[m.id for m in waiting]
        ).values_list('message_id', 'user_id'):
            receipts.setdefault(message_id, set()).add(user_id)

        ready_ids = [
            m.id for m in waiting
            if not expected_recipient_ids(m, members_by_chat.get(m.conversation_id, []))
            - receipts.get(m.id, set())
        ]
        if ready_ids:
            Message.objects.filter(id__in=ready_ids).update(attachment_purge_after=now + grace)
        result.scheduled_for_purge = [str(i) for i in ready_ids]
        result.acked = [str(m.id) for m in to_receipt]

    result.ignored = sorted((message_ids - set(result.acked)) | (media_ids - acked_media))
    return result


def refresh_purge_schedule(conversation_id):
    """Re-checks a chat's waiting attachments after its membership changed.

    When someone leaves, the files may now be with everyone who's left; this
    gives those messages their purge date instead of waiting for expiry.
    """
    from .models import ConversationParticipant, Message

    members = list(
        ConversationParticipant.objects.filter(conversation_id=conversation_id)
        .values_list('user_id', 'joined_at', 'deleted_at')
    )
    now = timezone.now()
    waiting = Message.objects.filter(
        conversation_id=conversation_id,
        message_type__in=MEDIA_MESSAGE_TYPES,
        attachment_purged_at__isnull=True,
        attachment_purge_after__isnull=True,
    ).filter((Q(attachment__isnull=False) & ~Q(attachment='')) | Q(media__isnull=False))
    count = 0
    for msg in waiting.iterator():
        if not pending_recipient_ids(msg, members):
            Message.objects.filter(id=msg.id, attachment_purge_after__isnull=True).update(
                attachment_purge_after=now + delivered_grace()
            )
            count += 1
    return count


# ---------------------------------------------------------------------------
# Deleting files
# ---------------------------------------------------------------------------

def _name_still_used(name, exclude_message_id=None, exclude_media_id=None):
    """True when another live row still points at stored object [name]."""
    from .models import Media, Message

    others = Message.objects.filter(attachment=name, attachment_purged_at__isnull=True)
    if exclude_message_id:
        others = others.exclude(id=exclude_message_id)
    if others.exists():
        return True
    media = Media.objects.filter(file=name, purged_at__isnull=True)
    if exclude_media_id:
        media = media.exclude(id=exclude_media_id)
    for m in media:
        # Media not sent yet holds its file; so does media that some other
        # live message uses. Media whose messages are all purged doesn't.
        if not m.messages.exists():
            return True
        live = m.messages.filter(attachment_purged_at__isnull=True)
        if exclude_message_id:
            live = live.exclude(id=exclude_message_id)
        if live.exists():
            return True
    return False


def _delete_stored(name):
    """Deletes stored object [name]; a missing object counts as deleted."""
    if not name:
        return
    try:
        default_storage.delete(name)
    except FileNotFoundError:
        pass


def purge_message_attachment(message, now=None, dry_run=False):
    """Deletes [message]'s stored file and marks it purged. Returns bytes freed.

    The object is deleted first and the row updated after: if the delete
    fails nothing is marked and the next sweep tries again; if the update
    fails, the next sweep's delete finds nothing and succeeds.
    """
    from .models import Message

    now = now or timezone.now()
    media = message.media if message.media_id else None
    names = []
    if message.attachment:
        names.append(message.attachment.name)
    if media and media.file and media.file.name not in names:
        names.append(media.file.name)

    size = message.attachment_size or (media.file_size if media else 0) or 0
    if dry_run:
        return size

    for name in names:
        if _name_still_used(
            name,
            exclude_message_id=message.id,
            exclude_media_id=media.id if media else None,
        ):
            continue
        _delete_stored(name)

    Message.objects.filter(id=message.id).update(
        attachment=None,
        attachment_purged_at=now,
        attachment_purge_after=None,
    )
    message.attachment = None
    message.attachment_purged_at = now
    message.attachment_purge_after = None

    if media and media.purged_at is None:
        if not media.messages.exclude(id=message.id).filter(
            attachment_purged_at__isnull=True
        ).exists():
            media.file = None
            media.purged_at = now
            media.save(update_fields=['file', 'purged_at'])
    return size


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

@dataclass
class SweepStats:
    delivered: int = 0
    expired: int = 0
    abandoned_uploads: int = 0
    bytes_freed: int = 0
    errors: int = 0
    dry_run: bool = False

    def as_dict(self):
        return {
            'delivered_purged': self.delivered,
            'expired_purged': self.expired,
            'abandoned_uploads_removed': self.abandoned_uploads,
            'bytes_freed': self.bytes_freed,
            'errors': self.errors,
            'dry_run': self.dry_run,
        }


def due_for_purge(now=None):
    """Messages whose server copy should go now."""
    from .models import Message

    now = now or timezone.now()
    has_file = (Q(attachment__isnull=False) & ~Q(attachment='')) | Q(media__file__isnull=False)
    return (
        Message.objects.filter(attachment_purged_at__isnull=True)
        .filter(has_file)
        .filter(Q(attachment_purge_after__lte=now) | Q(attachment_expires_at__lte=now))
        .exclude(is_scheduled=True)
    )


def _locked_batch(queryset, batch_size):
    qs = queryset.select_related('media').order_by('id')
    if _supports_skip_locked():
        # Two sweeps (overlapping cron runs, several servers) split the work
        # instead of deleting the same files twice.
        qs = qs.select_for_update(skip_locked=True, of=('self',))
    return list(qs[:batch_size])


def sweep(now=None, batch_size=200, max_batches=None, dry_run=False):
    """Deletes every server copy that is due. Safe to run concurrently."""
    from .models import Media

    now = now or timezone.now()
    stats = SweepStats(dry_run=dry_run)

    # Keyset pagination: rows that failed (or a dry run, which changes
    # nothing) are not picked up again in this run.
    last_id = None
    batches = 0
    while max_batches is None or batches < max_batches:
        batches += 1
        with transaction.atomic():
            due = due_for_purge(now)
            if last_id is not None:
                due = due.filter(id__gt=last_id)
            batch = _locked_batch(due, batch_size)
            if not batch:
                break
            last_id = batch[-1].id
            for msg in batch:
                delivered = bool(msg.attachment_purge_after and msg.attachment_purge_after <= now)
                try:
                    stats.bytes_freed += purge_message_attachment(msg, now=now, dry_run=dry_run)
                except Exception:
                    stats.errors += 1
                    logger.exception('media retention: could not purge message %s', msg.id)
                    continue
                if delivered:
                    stats.delivered += 1
                else:
                    stats.expired += 1
        if len(batch) < batch_size:
            break

    # Uploads reserved but never completed. Completed-but-unsent media is left
    # alone: time capsules and other features may still refer to it.
    cutoff = now - abandoned_upload_grace()
    abandoned = Media.objects.filter(
        status__in=('pending', 'failed'),
        expires_at__lt=cutoff,
        messages__isnull=True,
    )
    for media in abandoned.iterator():
        if dry_run:
            stats.abandoned_uploads += 1
            stats.bytes_freed += media.file_size or 0
            continue
        try:
            if media.file and not _name_still_used(media.file.name, exclude_media_id=media.id):
                _delete_stored(media.file.name)
            stats.bytes_freed += media.file_size if media.file else 0
            media.delete()
            stats.abandoned_uploads += 1
        except Exception:
            stats.errors += 1
            logger.exception('media retention: could not remove abandoned upload %s', media.id)

    return stats


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------

# Largest preview accepted, decoded. A 320px JPEG at modest quality is
# 10–25 KB; this leaves room without letting message payloads balloon.
MAX_THUMBNAIL_BYTES = 48 * 1024


class ThumbnailError(ValueError):
    pass


def clean_thumbnail(value):
    """A sender's preview, checked: base64 JPEG/PNG/WebP, small. '' for none.

    Accepts a bare base64 string or a ``data:image/...;base64,`` URI and
    returns the bare base64. Raises ThumbnailError when it isn't an image or
    is too big, so a bad preview fails loudly instead of breaking bubbles.
    """
    import base64
    import binascii

    if value is None:
        return ''
    if not isinstance(value, str):
        raise ThumbnailError('Thumbnail must be base64 text.')
    text = value.strip()
    if not text:
        return ''
    if text.startswith('data:'):
        head, _, text = text.partition(',')
        if ';base64' not in head or not head[5:].startswith('image/'):
            raise ThumbnailError('Thumbnail must be a base64 image.')
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ThumbnailError('Thumbnail is not valid base64.')
    if len(raw) > MAX_THUMBNAIL_BYTES:
        raise ThumbnailError(
            f'Thumbnail must be {MAX_THUMBNAIL_BYTES // 1024} KB or smaller.'
        )
    is_jpeg = raw[:3] == b'\xff\xd8\xff'
    is_png = raw[:8] == b'\x89PNG\r\n\x1a\n'
    is_webp = raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'
    if not (is_jpeg or is_png or is_webp):
        raise ThumbnailError('Thumbnail must be a JPEG, PNG or WebP image.')
    return base64.b64encode(raw).decode('ascii')


# Largest photo worth reading back from storage to make a preview of.
MAX_THUMBNAIL_SOURCE_BYTES = 30 * 1024 * 1024


def ensure_thumbnail(message):
    """[message]'s preview (base64), made from its photo if the sender's app
    sent none. "" when there is none to give.

    Kept on the row like a sender-made one, so it outlives the file and
    leaves nothing extra in storage for the sweep to miss. Only photos: a
    video's frame can't be read here.
    """
    if message.attachment_thumbnail or message.message_type != 'image':
        return message.attachment_thumbnail
    import base64

    from accounts.image_thumbs import _render
    from .models import Message

    media = message.media
    file = media.file if media and media.file else message.attachment
    failed_key = f'message_thumb_failed:{message.id}'
    if not file or message.attachment_purged_at or cache.get(failed_key):
        return ''
    try:
        if file.size > MAX_THUMBNAIL_SOURCE_BYTES:
            raise ThumbnailError('Photo is too large to preview.')
        for size in (320, 240, 160):
            with default_storage.open(file.name, 'rb') as fh:
                raw = _render(fh, size)
            if len(raw) <= MAX_THUMBNAIL_BYTES:
                break
        thumbnail = clean_thumbnail(base64.b64encode(raw).decode('ascii'))
    except Exception:  # not a picture we can read: the app draws its own icon
        logger.info('no preview could be made for message %s', message.id)
        cache.set(failed_key, True, 3600)
        return ''
    Message.objects.filter(id=message.id, attachment_thumbnail='').update(
        attachment_thumbnail=thumbnail
    )
    message.attachment_thumbnail = thumbnail
    return thumbnail


# ---------------------------------------------------------------------------
# One person's "clear media" / "delete for me"
# ---------------------------------------------------------------------------

def clear_for_user(user, messages, hide_messages=False):
    """Removes these messages' files from [user]'s view only. Returns how many.

    Nobody else loses anything: the stored file stays while anyone else still
    needs it. For a recipient the clearance also counts as "has no further
    need of the server copy", so once every recipient has saved or cleared
    it, the retention sweep deletes the file for real.
    [hide_messages] hides the messages themselves from [user] too.
    """
    from .models import MessageClearance

    messages = [m for m in messages if m is not None]
    if not messages:
        return 0
    ids = [m.id for m in messages]
    with transaction.atomic():
        MessageClearance.objects.bulk_create(
            [MessageClearance(message_id=i, user=user, message_hidden=hide_messages) for i in ids],
            ignore_conflicts=True,
        )
        if hide_messages:
            MessageClearance.objects.filter(user=user, message_id__in=ids).update(message_hidden=True)
    received = [m.id for m in messages if m.sender_id != user.id]
    if received:
        record_downloads(user, received)
    return len(ids)


def cleared_message_ids(user, message_ids):
    """Of [message_ids], those [user] has cleared."""
    from .models import MessageClearance

    if not user or not getattr(user, 'is_authenticated', False):
        return set()
    return set(
        MessageClearance.objects.filter(user=user, message_id__in=list(message_ids))
        .values_list('message_id', flat=True)
    )
