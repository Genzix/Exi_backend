"""
Live captions and call transcripts, for 1:1 and group calls (voice or video).

Where the words come from
-------------------------
No server hears a 1:1 call (it is peer to peer), and running speech
recognition on a group call's media would mean a paid service listening to
everyone. So each phone turns only its own speaker's voice into text, on the
phone, from the very audio it sends into the call, and sends the words here
over the user socket (`ws/calls/`):

    {"action": "call_caption", "call_id": "...", "text": "...",
     "final": false, "segment": "<id of this utterance>"}

`final: false` lines are the words so far (they keep changing); the `final`
one closes the utterance. A phone only does this while someone in the call
wants captions, or a transcript is running: the call's `caption_viewers` and
`transcript` say so, and every change is announced to everyone in the call.

Captions
--------
`POST calls/<id>/captions/ {"enabled": true|false}` turns captions on or off
for the person asking (each person chooses for themselves). Their phone
then gets `call_caption` frames for what everyone else says. Captions are
relayed, never stored.

Transcript
----------
`POST calls/<id>/transcript/start/` (anyone in the connected call) starts
one; everyone gets `call_transcript_started` and sees that the call is being
transcribed (as with recording, that notice is the consent model: anyone
can stop it). While it runs, final caption lines are kept. `.../stop/` or
the call ending closes it: the lines are written into a `.txt` file posted
in the call's chat, from whoever started it, and the lines are deleted.
"""
import logging
import uuid

from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status as http

from .call_recordings import in_call

logger = logging.getLogger('chats.calls')

# Longest caption line kept or relayed (a sentence or two).
MAX_TEXT = 500
# Someone's "captions on" lapses after this, should the call's end be missed.
VIEWER_TTL = 6 * 60 * 60
# Caption frames one person may send per RATE_WINDOW seconds (phones send
# partial results a few times a second while someone talks).
RATE_LIMIT = 40
RATE_WINDOW = 5


class CaptionError(Exception):
    def __init__(self, detail, code, status=http.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = status


def availability():
    if not getattr(settings, 'CALL_CAPTIONS_ENABLED', True):
        return False, 'Captions are turned off on this server.'
    return True, ''


# --- Who is in the call ------------------------------------------------------

def _audience(call):
    """Everyone who may hear the call's events: the two people of a 1:1
    call, or those ringing or joined in a group call."""
    if call.is_group:
        from .models import CallParticipant

        return list(
            CallParticipant.objects.filter(call_id=call.id, state__in=('ringing', 'joined'))
            .values_list('user_id', flat=True)
        )
    return [uid for uid in (call.caller_id, call.callee_id) if uid]


def _name(user):
    if user is None:
        return ''
    return (
        getattr(user, 'display_name', '') or getattr(user, 'full_name', '')
        or getattr(user, 'username', '') or ''
    )


# --- Captions on / off -------------------------------------------------------

def _viewer_key(call_id, user_id):
    return f'call_captions:{call_id}:{user_id}'


def viewers(call):
    """Ids of the people in [call] who have captions on."""
    if call.is_terminal:
        return []
    ids = _audience(call)
    if not ids:
        return []
    found = cache.get_many([_viewer_key(call.id, uid) for uid in ids])
    return [uid for uid in ids if _viewer_key(call.id, uid) in found]


def set_captions(call, user, enabled):
    """Turn captions on or off for [user] in [call]. Everyone in the call
    hears of it (their phones start or stop turning speech into text)."""
    ok, why = availability()
    if not ok:
        raise CaptionError(why, 'captions_unavailable', http.HTTP_503_SERVICE_UNAVAILABLE)
    if not in_call(call, user):
        raise CaptionError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    if call.is_terminal:
        raise CaptionError('The call is over.', 'call_ended', http.HTTP_409_CONFLICT)
    key = _viewer_key(call.id, user.id)
    was_on = cache.get(key) is not None
    if enabled:
        cache.set(key, 1, VIEWER_TTL)
    else:
        cache.delete(key)
    if was_on != bool(enabled):
        _broadcast(call.id, 'call_captions_changed', actor_id=user.id)


# --- Relaying what was said --------------------------------------------------

def _rate_ok(user_id):
    bucket = int(timezone.now().timestamp()) // RATE_WINDOW
    key = f'caption_rate:{user_id}:{bucket}'
    if cache.add(key, 1, RATE_WINDOW * 2):
        return True
    try:
        return cache.incr(key) <= RATE_LIMIT
    except ValueError:
        return True


def relay(call_id, user, text, *, final=False, segment=''):
    """[user] said [text] in call [call_id]: send it to everyone there with
    captions on and, when [final] and a transcript is running, keep it.
    Returns how many people it went to. Raises CaptionError when it can't
    be taken (not in the call, the call is over, too many frames)."""
    from .models import Call, CallTranscript, TranscriptLine
    from .utils import send_caption_to_user

    text = ' '.join(str(text or '').split())[:MAX_TEXT]
    segment = str(segment or '')[:64]
    if not text and not final:
        return 0
    try:
        call = Call.objects.filter(id=uuid.UUID(str(call_id))).first()
    except ValueError:
        call = None
    if call is None or call.status != 'active':
        raise CaptionError('The call is over.', 'call_ended', http.HTTP_409_CONFLICT)
    if not in_call(call, user):
        raise CaptionError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    if not _rate_ok(user.id):
        raise CaptionError('Too many captions.', 'rate_limited', http.HTTP_429_TOO_MANY_REQUESTS)

    now = timezone.now()
    caption = {
        'call_id': str(call.id),
        'speaker_id': user.id,
        'speaker_name': _name(user),
        'text': text,
        'final': bool(final),
        'segment': segment,
        'at': now.isoformat(),
    }
    sent = 0
    for uid in viewers(call):
        if uid == user.id:
            continue  # their own phone shows its own words already
        try:
            send_caption_to_user(uid, caption)
            sent += 1
        except Exception:
            logger.exception('caption for call %s to user %s failed', call.id, uid)

    if final and text:
        transcript = CallTranscript.objects.filter(call_id=call.id, state='live').first()
        if transcript is not None:
            TranscriptLine.objects.create(
                transcript=transcript, speaker=user, speaker_name=caption['speaker_name'],
                text=text, spoken_at=now,
            )
    return sent


# --- Transcript --------------------------------------------------------------

def live_transcript(call):
    from .models import CallTranscript

    return (
        CallTranscript.objects.filter(call_id=call.id, state='live')
        .select_related('started_by').first()
    )


def transcript_payload(transcript):
    """What clients see as a call's `transcript` (null when none runs)."""
    if transcript is None:
        return None
    return {
        'id': str(transcript.id),
        'state': transcript.state,
        'started_at': transcript.started_at.isoformat() if transcript.started_at else None,
        'started_by_id': transcript.started_by_id,
        'started_by_name': _name(transcript.started_by),
    }


def start_transcript(call, user):
    """Start transcribing [call]. Returns (transcript, started): one already
    running comes back as is (started False)."""
    from .models import Call, CallTranscript

    ok, why = availability()
    if not ok:
        raise CaptionError(why, 'captions_unavailable', http.HTTP_503_SERVICE_UNAVAILABLE)
    if not in_call(call, user):
        raise CaptionError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    with transaction.atomic():
        call = Call.objects.select_for_update(of=('self',)).get(id=call.id)
        if call.status != 'active':
            raise CaptionError(
                'You can start a transcript once the call is connected.', 'call_not_active',
                http.HTTP_409_CONFLICT,
            )
        existing = live_transcript(call)
        if existing is not None:
            return existing, False
        try:
            with transaction.atomic():
                transcript = CallTranscript.objects.create(call=call, started_by=user)
        except IntegrityError:
            return live_transcript(call), False
    _broadcast(call.id, 'call_transcript_started', actor_id=user.id)
    logger.info('call %s: transcript %s started by %s', call.id, transcript.id, user.id)
    return transcript, True


def stop_transcript(call, user=None):
    """Stop [call]'s transcript and post it into the chat. Returns it, or
    None when none was running. [user] None: the call ended."""
    from .models import CallTranscript

    if user is not None and not in_call(call, user):
        raise CaptionError('Join the call first.', 'not_in_call', http.HTTP_403_FORBIDDEN)
    with transaction.atomic():
        transcript = (
            CallTranscript.objects.select_for_update()
            .filter(call_id=call.id, state='live').first()
        )
        if transcript is None:
            return None
        lines = list(transcript.lines.all())
        transcript.state = 'ready' if lines else 'empty'
        transcript.stopped_at = timezone.now()
        transcript.stopped_by = user
        transcript.save(update_fields=['state', 'stopped_at', 'stopped_by'])

    if lines:
        try:
            _post_in_chat(transcript, lines)
        except Exception:
            logger.exception('posting transcript %s failed', transcript.id)
    if user is not None:
        _broadcast(call.id, 'call_transcript_stopped', actor_id=user.id)
    logger.info('call %s: transcript %s %s', call.id, transcript.id, transcript.state)
    return transcript


def end_for_call(call_id):
    """The call is over: close its transcript and forget who had captions
    on. Never raises."""
    from .models import Call

    try:
        call = Call.objects.filter(id=call_id).first()
        if call is None:
            return
        stop_transcript(call)
        ids = [uid for uid in (call.caller_id, call.callee_id) if uid]
        if call.is_group:
            ids += list(call.participants.values_list('user_id', flat=True))
        cache.delete_many([_viewer_key(call.id, uid) for uid in set(ids)])
    except Exception:
        logger.exception('closing captions of call %s failed', call_id)


def _transcript_text(transcript, lines):
    call = transcript.call
    started = timezone.localtime(transcript.started_at)
    ended = timezone.localtime(transcript.stopped_at or timezone.now())
    minutes = max(1, round((ended - started).total_seconds() / 60))
    kind = 'Video call' if call.call_type == 'video' else 'Voice call'
    if call.is_group:
        from .group_calls import group_name

        kind = f'Group {kind.lower()}'
        name = group_name(call.conversation_id)
        if name:
            kind += f' · {name}'
    speakers = []
    for line in lines:
        if line.speaker_name and line.speaker_name not in speakers:
            speakers.append(line.speaker_name)
    out = [
        'Call transcript',
        f'{kind} · {started:%d %b %Y, %H:%M} · {minutes} min',
    ]
    if speakers:
        out.append('Speakers: ' + ', '.join(speakers))
    out.append('')
    for line in lines:
        when = timezone.localtime(line.spoken_at)
        out.append(f'[{when:%H:%M:%S}] {line.speaker_name or "Someone"}: {line.text}')
    out.append('')
    out.append('Made from live captions on each phone; words may be misheard.')
    return '\n'.join(out) + '\n'


def _post_in_chat(transcript, lines):
    """The finished transcript, as a .txt document in the call's chat."""
    from .models import CallTranscript, Conversation, ConversationParticipant, Message
    from .utils import broadcast_chat_message

    transcript = CallTranscript.objects.select_related(
        'call', 'call__conversation', 'call__caller', 'started_by',
    ).get(id=transcript.id)
    call = transcript.call
    body = _transcript_text(transcript, lines).encode('utf-8')
    when = timezone.localtime(transcript.started_at)
    file_name = default_storage.save(
        f'call_transcripts/{call.conversation_id}/{call.id}/{transcript.id}.txt',
        ContentFile(body),
    )
    sender = transcript.started_by or call.caller
    with transaction.atomic():
        msg = Message.objects.create(
            conversation=call.conversation,
            sender=sender,
            content=f'Call transcript · {len(lines)} line{"s" if len(lines) != 1 else ""}',
            message_type='document',
            attachment=file_name,
            attachment_name=f'Call transcript {when:%Y-%m-%d %H.%M}.txt',
            attachment_mime_type='text/plain',
            attachment_size=len(body),
            status='sent',
        )
        CallTranscript.objects.filter(id=transcript.id).update(message=msg)
        # What was said now lives in the file; drop the working copy.
        transcript.lines.all().delete()
        Conversation.objects.filter(id=call.conversation_id).update(updated_at=timezone.now())
        others = ConversationParticipant.objects.filter(
            conversation_id=call.conversation_id,
        ).exclude(user_id=sender.id)
        if call.is_group:
            others.filter(deleted_at__isnull=True).update(unread_count=F('unread_count') + 1)
        else:
            others.update(unread_count=F('unread_count') + 1, deleted_at=None)
        conversation_id = call.conversation_id
        transaction.on_commit(lambda: broadcast_chat_message(conversation_id, msg))
    return msg


# --- Events ------------------------------------------------------------------

def _broadcast(call_id, event, actor_id=None):
    """Socket event (the call, with `caption_viewers` and `transcript`) to
    everyone in the call."""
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
            logger.exception('captions %s: %s to user %s failed', call_id, event, uid)
