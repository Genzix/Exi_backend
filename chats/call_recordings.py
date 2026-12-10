"""
Call recording, on the server, for 1:1 and group calls.

Where the media is
------------------
* Group calls already run through LiveKit (chats/livekit.py): the group's
  own room (`call-<id>`) is recorded.
* 1:1 calls are peer to peer, so no server hears them. While a 1:1 call is
  being recorded, both phones also publish their microphone (and camera, for
  a video call) into a second LiveKit room, `rec-<id>`, that exists only to
  be recorded. Nobody subscribes in it; the call itself stays peer to peer.

Either way a RoomComposite egress mixes the room into one MP4 (AAC audio,
plus an H.264 grid for video calls) and uploads it straight to the media
bucket under `call_recordings/<chat>/<call>/<recording>.{m4a,mp4}`. Django
never touches the media.

Flow
----
1. `POST calls/<id>/recording/start/` (anyone in the connected call):
   a `CallRecording` row, then the egress. Everyone in the call gets
   `call_recording_started` (the call, with `recording`), so every screen
   shows that it is being recorded. That notice is the consent model: anyone
   who doesn't want to be recorded can stop it, or leave.
2. `POST calls/<id>/recording/stop/` (anyone in the call), or the call
   ending, stops the egress. Everyone gets `call_recording_stopped`.
3. LiveKit's `egress_ended` webhook (or, if that never comes, the
   `expire_stale_calls` cron through `sync_recordings`) says the file is in
   the bucket. It is posted into the call's chat as an audio or video
   message from whoever started the recording, like any attachment (push,
   unread counts, retention).

Recording needs LiveKit (with Egress) and S3-compatible media storage; with
either missing, start answers 503 and the app says recording isn't set up.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status as http

from . import livekit

logger = logging.getLogger('chats.calls')

# LiveKit EgressStatus, by name and by number (the API may send either).
_EGRESS_STATUS = {
    0: 'EGRESS_STARTING', 1: 'EGRESS_ACTIVE', 2: 'EGRESS_ENDING', 3: 'EGRESS_COMPLETE',
    4: 'EGRESS_FAILED', 5: 'EGRESS_ABORTED', 6: 'EGRESS_LIMIT_REACHED',
}
# The file was written (LIMIT_REACHED: cut at the egress time limit, still kept).
_SAVED = ('EGRESS_COMPLETE', 'EGRESS_LIMIT_REACHED')
_LOST = ('EGRESS_FAILED', 'EGRESS_ABORTED')

# How long a stopped recording may wait for its webhook before the sweep
# asks LiveKit itself.
WEBHOOK_GRACE = timedelta(minutes=2)
# A recording that never got an egress id (the server died mid-start).
START_GRACE = timedelta(minutes=5)


class RecordingError(Exception):
    def __init__(self, detail, code, status=http.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = status


# --- Configuration -----------------------------------------------------------

def _s3_target():
    """Where egress uploads: the same bucket Django serves media from."""
    if not getattr(settings, 'USE_S3_MEDIA', False):
        return None
    key = getattr(settings, 'DO_SPACES_KEY', '')
    secret = getattr(settings, 'DO_SPACES_SECRET', '')
    if not (key and secret):
        return None
    return {
        'access_key': key,
        'secret': secret,
        'region': settings.DO_SPACES_REGION,
        'endpoint': settings.DO_SPACES_ENDPOINT,
        'bucket': settings.DO_SPACES_BUCKET,
        'force_path_style': False,
    }


def availability():
    """(True, '') when calls can be recorded here, else (False, why)."""
    if not getattr(settings, 'CALL_RECORDING_ENABLED', True):
        return False, "Call recording is turned off on this server."
    if not livekit.is_configured():
        return False, "Call recording isn't set up on this server."
    if _s3_target() is None:
        return False, "Call recording needs cloud media storage, which isn't set up."
    return True, ''


def is_available():
    return availability()[0]


def _object_key(file_name):
    """Bucket key for storage name [file_name] (the storage's `location`
    prefix, e.g. `media/`, comes first)."""
    location = (getattr(settings, 'DO_SPACES_LOCATION', '') or '').strip('/')
    return f'{location}/{file_name}' if location else file_name


# --- Lookups -----------------------------------------------------------------

def room_for(call):
    return call.room_name if call.is_group else f'rec-{call.id}'


def live_recording(call, *, lock=False):
    from .models import CallRecording

    qs = CallRecording.objects.filter(call_id=call.id, state__in=CallRecording.LIVE_STATES)
    if lock:
        qs = qs.select_for_update(of=('self',))
    return qs.select_related('started_by').first()


def payload(rec):
    """What clients see as a call's `recording` (null when none is running)."""
    if rec is None:
        return None
    user = rec.started_by
    name = ''
    if user is not None:
        name = (
            getattr(user, 'display_name', '') or getattr(user, 'full_name', '')
            or getattr(user, 'username', '') or ''
        )
    return {
        'id': str(rec.id),
        'state': rec.state,
        'audio_only': rec.audio_only,
        'started_at': rec.started_at.isoformat() if rec.started_at else None,
        'started_by_id': rec.started_by_id,
        'started_by_name': name,
    }


def in_call(call, user):
    """[user] is taking part in [call] right now."""
    if call.is_group:
        from .models import CallParticipant

        return CallParticipant.objects.filter(call_id=call.id, user_id=user.id, state='joined').exists()
    return user.id in (call.caller_id, call.callee_id)


def _audience(call):
    if call.is_group:
        from .models import CallParticipant

        return list(
            CallParticipant.objects.filter(call_id=call.id, state__in=('ringing', 'joined'))
            .values_list('user_id', flat=True)
        )
    return [uid for uid in (call.caller_id, call.callee_id) if uid]


def _broadcast(call_id, event, actor_id=None):
    """Socket event (the call, with its `recording`) to everyone in the call."""
    from .models import Call
    from .serializers import CallSerializer
    from .utils import broadcast_to_user

    call = (
        Call.objects.select_related('conversation', 'caller', 'callee')
        .prefetch_related('participants__user')
        .filter(id=call_id)
        .first()
    )
    if call is None:
        return
    data = {**CallSerializer(call).data, 'actor_id': actor_id}
    for uid in _audience(call):
        try:
            broadcast_to_user(uid, event, data)
        except Exception:
            logger.exception('recording %s: %s to user %s failed', call_id, event, uid)


def _after_commit(fn, *args, **kwargs):
    def run():
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception('recording side effect %s failed', getattr(fn, '__name__', fn))

    transaction.on_commit(run)


# --- Start / stop ------------------------------------------------------------

def start(call, user):
    """Start recording [call] for [user]. Returns (recording, started): an
    already running recording comes back as is (started False)."""
    from .models import Call, CallRecording

    ok, why = availability()
    if not ok:
        raise RecordingError(why, 'recording_unavailable', http.HTTP_503_SERVICE_UNAVAILABLE)
    if not in_call(call, user):
        raise RecordingError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)

    with transaction.atomic():
        call = Call.objects.select_for_update(of=('self',)).get(id=call.id)
        if call.status != 'active':
            raise RecordingError(
                'You can record once the call is connected.', 'call_not_active',
                http.HTTP_409_CONFLICT,
            )
        existing = live_recording(call, lock=True)
        if existing is not None:
            return existing, False
        rec = CallRecording(
            call=call,
            started_by=user,
            room_name=room_for(call),
            audio_only=call.call_type != 'video',
        )
        ext = 'm4a' if rec.audio_only else 'mp4'
        rec.file_name = f'call_recordings/{call.conversation_id}/{call.id}/{rec.id}.{ext}'
        try:
            with transaction.atomic():
                rec.save()
        except IntegrityError:
            # Someone else started one a moment ago.
            return live_recording(call), False

    # The egress call is slow-ish network I/O: outside the transaction.
    if not call.is_group:
        livekit.create_room(rec.room_name, max_participants=4, empty_timeout=120)
    info = livekit.start_room_recording(
        rec.room_name,
        filepath=_object_key(rec.file_name),
        s3=_s3_target(),
        audio_only=rec.audio_only,
    )
    if info is None:
        CallRecording.objects.filter(id=rec.id).update(
            state='failed', error='egress refused', finished_at=timezone.now(),
        )
        raise RecordingError(
            "Couldn't start recording. Try again.", 'recording_failed', http.HTTP_502_BAD_GATEWAY,
        )

    egress_id = str(livekit.egress_field(info, 'egress_id'))
    went_live = CallRecording.objects.filter(id=rec.id, state='starting').update(
        state='recording', egress_id=egress_id,
    )
    if not went_live:
        # Stopped (or the call ended) while the egress was starting.
        CallRecording.objects.filter(id=rec.id).update(egress_id=egress_id)
        livekit.stop_recording(egress_id)
        _cleanup_room(rec)
        raise RecordingError('The call is over.', 'call_ended', http.HTTP_409_CONFLICT)

    rec.refresh_from_db()
    _broadcast(call.id, 'call_recording_started', actor_id=user.id)
    logger.info('call %s: recording %s started by %s', call.id, rec.id, user.id)
    return rec, True


def stop(call, user=None):
    """Stop [call]'s running recording. Returns it, or None when nothing
    was being recorded. [user] None: the call ended."""
    from .models import CallRecording

    if user is not None and not in_call(call, user):
        raise RecordingError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    with transaction.atomic():
        rec = live_recording(call, lock=True)
        if rec is None:
            return None
        rec.state = 'stopping'
        rec.stopped_at = timezone.now()
        rec.stopped_by = user
        rec.save(update_fields=['state', 'stopped_at', 'stopped_by'])

    if rec.egress_id:
        result = livekit.stop_recording(rec.egress_id)
        if result is livekit.NOT_FOUND:
            sync(rec)  # it was already over: settle it now
    # (No egress id yet: start() sees the row isn't `starting` and stops it.)
    _cleanup_room(rec)
    if user is not None:
        _broadcast(call.id, 'call_recording_stopped', actor_id=user.id)
    logger.info('call %s: recording %s stopped', call.id, rec.id)
    return CallRecording.objects.get(id=rec.id)


def stop_for_call(call_id):
    """The call is over: stop its recording, if one is running. Never raises."""
    from .models import Call

    try:
        call = Call.objects.filter(id=call_id).first()
        if call is not None:
            stop(call)
    except Exception:
        logger.exception('stopping the recording of call %s failed', call_id)


def _cleanup_room(rec):
    """A 1:1 call's recording room has no other use: close it (the egress
    already has what it recorded)."""
    if rec.room_name.startswith('rec-'):
        livekit.delete_room(rec.room_name)


def token_for(call, user):
    """LiveKit details for [user] to send their media into a 1:1 call's
    recording room. Publish only: nobody needs to hear it from there."""
    if call.is_group:
        raise RecordingError('Group calls are recorded from the call itself.', 'group_call')
    if not in_call(call, user):
        raise RecordingError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    rec = live_recording(call)
    if rec is None:
        raise RecordingError('This call isn’t being recorded.', 'not_recording', http.HTTP_409_CONFLICT)
    name = getattr(user, 'display_name', '') or getattr(user, 'full_name', '') or user.username
    token, ttl = livekit.room_token(
        room=rec.room_name,
        identity=user.id,
        name=name,
        metadata={'user_id': user.id, 'call_id': str(call.id), 'recording_id': str(rec.id)},
        can_publish_video=not rec.audio_only,
        can_subscribe=False,
    )
    return {
        'url': settings.LIVEKIT_URL,
        'room': rec.room_name,
        'identity': str(user.id),
        'token': token,
        'expires_in': ttl,
        'recording_id': str(rec.id),
    }


# --- Egress results ----------------------------------------------------------

def _status(info):
    raw = livekit.egress_field(info, 'status')
    if isinstance(raw, int):
        return _EGRESS_STATUS.get(raw, '')
    return str(raw or '')


def _file_result(info):
    results = livekit.egress_field(info, 'file_results') or []
    if not results:
        single = livekit.egress_field(info, 'file')
        results = [single] if isinstance(single, dict) else []
    return results[0] if results and isinstance(results[0], dict) else {}


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def handle_egress_event(event):
    """An egress_* webhook. Only `egress_ended` (or an update that is
    already final) settles a recording."""
    info = event.get('egressInfo') or event.get('egress_info') or {}
    egress_id = livekit.egress_field(info, 'egress_id')
    if not egress_id:
        return 'ignored'
    from .models import CallRecording

    rec = CallRecording.objects.filter(egress_id=str(egress_id)).first()
    if rec is None:
        return 'ignored'
    status = _status(info)
    if event.get('event') == 'egress_ended' or status in _SAVED + _LOST:
        return _settle(rec, info)
    return 'ok'


def _settle(rec, info):
    """Make [rec] ready (posting its file into the chat) or failed, from
    LiveKit's final EgressInfo. Idempotent."""
    from .models import CallRecording

    status = _status(info)
    result = _file_result(info)
    size = _int(livekit.egress_field(result, 'size'))
    duration = round(_int(livekit.egress_field(result, 'duration')) / 1e9)
    saved = status in _SAVED and size > 0

    with transaction.atomic():
        rec = CallRecording.objects.select_for_update(of=('self',)).select_related(
            'call', 'call__conversation', 'started_by',
        ).get(id=rec.id)
        if rec.state in ('ready', 'failed'):
            return 'duplicate'
        if status not in _SAVED + _LOST:
            return 'pending'
        call_live = rec.state in CallRecording.LIVE_STATES
        rec.finished_at = timezone.now()
        if saved:
            rec.state = 'ready'
            rec.file_size = size
            rec.duration_seconds = duration
            rec.message = _post_in_chat(rec)
        else:
            rec.state = 'failed'
            rec.error = (
                str(livekit.egress_field(info, 'error') or '')
                or ('Nothing was recorded.' if status in _SAVED else status)
            )[:255]
        rec.save()
        if call_live:
            # It ended on LiveKit's side mid-call (a failure, the time limit):
            # the screens must stop showing "Recording".
            _after_commit(_broadcast, rec.call_id, 'call_recording_stopped')
    logger.info('recording %s: %s', rec.id, rec.state)
    return rec.state


def _post_in_chat(rec):
    """The finished recording, as an audio / video message in the call's
    chat. Called with [rec] locked, inside the transaction."""
    from .models import Conversation, ConversationParticipant, Message
    from .utils import broadcast_chat_message

    call = rec.call
    sender = rec.started_by or call.caller
    when = timezone.localtime(rec.started_at or timezone.now())
    ext = 'm4a' if rec.audio_only else 'mp4'
    mins, secs = divmod(rec.duration_seconds or 0, 60)
    msg = Message.objects.create(
        conversation=call.conversation,
        sender=sender,
        content=f'Call recording · {mins}:{secs:02d}',
        message_type='audio' if rec.audio_only else 'video',
        attachment=rec.file_name,
        attachment_name=f'Call recording {when:%Y-%m-%d %H.%M}.{ext}',
        attachment_mime_type='audio/mp4' if rec.audio_only else 'video/mp4',
        attachment_size=rec.file_size,
        attachment_duration_seconds=rec.duration_seconds or None,
        status='sent',
    )
    Conversation.objects.filter(id=call.conversation_id).update(updated_at=timezone.now())
    others = ConversationParticipant.objects.filter(
        conversation_id=call.conversation_id,
    ).exclude(user_id=sender.id)
    if call.is_group:
        # In a group, deleted_at means "no longer a member": leave it alone.
        others.filter(deleted_at__isnull=True).update(unread_count=F('unread_count') + 1)
    else:
        others.update(unread_count=F('unread_count') + 1, deleted_at=None)
    conversation_id = call.conversation_id
    _after_commit(broadcast_chat_message, conversation_id, msg)
    return msg


def sync(rec):
    """Ask LiveKit how [rec]'s egress ended and settle it, for when its
    webhook never came. Returns the new state, or None if not settled."""
    if not rec.egress_id:
        return None
    info = livekit.get_recording(rec.egress_id)
    if info is None:
        return None
    result = _settle(rec, info)
    return result if result in ('ready', 'failed') else None


def sync_recordings(now=None):
    """Cron sweep (run by expire_stale_calls): settle recordings whose
    webhook is late, stop those whose call is over, fail those that never
    started. Returns how many changed."""
    from .models import CallRecording

    now = now or timezone.now()
    changed = 0
    # Never got an egress: the start died half way.
    changed += CallRecording.objects.filter(
        state='starting', egress_id='', started_at__lt=now - START_GRACE,
    ).update(state='failed', error='never started', finished_at=now)
    # Still "recording" in a call that is over (the stop was lost).
    for rec in CallRecording.objects.filter(
        state='recording', call__status__in=('ended', 'missed', 'rejected', 'cancelled'),
    ).select_related('call')[:100]:
        stop(rec.call)
        changed += 1
    # Stopped, file not reported yet.
    for rec in CallRecording.objects.filter(
        state='stopping', stopped_at__lt=now - WEBHOOK_GRACE,
    ).exclude(egress_id='')[:100]:
        if sync(rec):
            changed += 1
        elif rec.stopped_at < now - timedelta(hours=6):
            CallRecording.objects.filter(id=rec.id, state='stopping').update(
                state='failed', error='no result from LiveKit', finished_at=now,
            )
            changed += 1
    return changed
