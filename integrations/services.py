"""
What the integration endpoints do, on top of Exi's group calls.

A call made for a client is an ordinary Exi group call (LiveKit media,
recording, transcripts) in a private two-person group of shadow users:

* the host (e.g. the doctor) starts it and is in it at once;
* the guest (e.g. the patient) rings for RING_TIMEOUT (60s), then the call
  is `missed` (the client can simply start another);
* the call ends when either of them leaves, or when the server ends it.

The client's own users never see Exi: their app gets a participant token
from the client's backend and talks to /api/integrations/participant/.
"""
import logging
import uuid

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from rest_framework import status as http

from chats import call_captions, call_recordings, group_calls
from chats.models import Call, CallParticipant, Conversation, ConversationParticipant

from .auth import participant_token
from .models import ExternalCall, ExternalUser, IntegrationClient

logger = logging.getLogger('integrations')


class IntegrationError(Exception):
    def __init__(self, detail, code, status=http.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = status


# --- Users -----------------------------------------------------------------------

def upsert_user(client, external_id, name=''):
    """The shadow Exi user for [client]'s user [external_id] (made on first
    use; its name follows the client's)."""
    external_id = str(external_id or '').strip()
    if not external_id or len(external_id) > 100:
        raise IntegrationError('external_id is required (at most 100 characters).', 'bad_external_id')
    name = ' '.join(str(name or '').split())[:50]
    with transaction.atomic():
        found = (
            ExternalUser.objects.select_for_update()
            .select_related('user').filter(client=client, external_id=external_id).first()
        )
        if found is not None:
            user = found.user
            if name and user.display_name != name:
                user.display_name = user.full_name = name
                user.save(update_fields=['display_name', 'full_name'])
            return found
    try:
        with transaction.atomic():
            user = get_user_model()(
                username=f'int-{client.id}-{uuid.uuid4().hex[:20]}',
                display_name=name,
                full_name=name,
                profile_setup_complete=True,
            )
            # No email, phone or password: nobody can log in to Exi as this user.
            user.set_unusable_password()
            user.save()
            return ExternalUser.objects.create(client=client, external_id=external_id, user=user)
    except IntegrityError:
        # Made a moment ago by a parallel request.
        return ExternalUser.objects.select_related('user').get(client=client, external_id=external_id)


def _external_ids(client, user_ids):
    return dict(
        ExternalUser.objects.filter(client=client, user_id__in=list(user_ids))
        .values_list('user_id', 'external_id')
    )


# --- Calls ---------------------------------------------------------------------

def _raise_from(exc):
    raise IntegrationError(exc.detail, exc.code, exc.status) from exc


def start_call(client, *, external_ref, host, guest, call_type='video',
               auto_record=False, auto_transcribe=False, metadata=None):
    """Start a call from [host] to [guest] (each {'external_id', 'name'}).

    A call for [external_ref] that is still going comes back as it is.
    Returns (ExternalCall, created).
    """
    external_ref = str(external_ref or '').strip()
    if not external_ref or len(external_ref) > 100:
        raise IntegrationError('external_ref is required (at most 100 characters).', 'bad_external_ref')
    if call_type not in ('voice', 'video'):
        raise IntegrationError('call_type must be voice or video.', 'bad_call_type')
    host_eu = upsert_user(client, (host or {}).get('external_id'), (host or {}).get('name'))
    guest_eu = upsert_user(client, (guest or {}).get('external_id'), (guest or {}).get('name'))
    if host_eu.id == guest_eu.id:
        raise IntegrationError('host and guest must be different people.', 'same_person')

    with transaction.atomic():
        # One start at a time per client: two requests for the same
        # external_ref can't both make a call.
        IntegrationClient.objects.select_for_update().filter(id=client.id).first()
        live = (
            ExternalCall.objects.select_related('call')
            .filter(client=client, external_ref=external_ref,
                    call__status__in=group_calls.LIVE_STATUSES)
            .first()
        )
        if live is not None:
            return live, False

        chat = Conversation.objects.create(type='group')
        ConversationParticipant.objects.bulk_create([
            ConversationParticipant(conversation=chat, user=host_eu.user),
            ConversationParticipant(conversation=chat, user=guest_eu.user),
        ])
        try:
            call, _ = group_calls.start_group_call(host_eu.user, chat, call_type)
        except group_calls.GroupCallError as exc:
            _raise_from(exc)
        ext = ExternalCall.objects.create(
            client=client, external_ref=external_ref, call=call,
            host=host_eu, guest=guest_eu,
            auto_record=bool(auto_record), auto_transcribe=bool(auto_transcribe),
            metadata=metadata if isinstance(metadata, dict) else {},
        )
    logger.info('integration %s: call %s for %s', client, call.id, external_ref)
    return ext, True


def get_call(client, call_id):
    ext = (
        ExternalCall.objects.select_related('call', 'host__user', 'guest__user', 'client')
        .filter(client=client, call_id=call_id).first()
    )
    if ext is None:
        raise IntegrationError('No such call.', 'not_found', http.HTTP_404_NOT_FOUND)
    return ext


def _person(ext, external_id):
    """[ext]'s host or guest with [external_id] (host when None)."""
    if external_id in (None, ''):
        return ext.host
    for eu in (ext.host, ext.guest):
        if eu.external_id == str(external_id):
            return eu
    raise IntegrationError('That person is not in this call.', 'not_participant')


def tokens_for(ext):
    return {
        'host': {'external_id': ext.host.external_id, 'token': participant_token(ext, ext.host)},
        'guest': {'external_id': ext.guest.external_id, 'token': participant_token(ext, ext.guest)},
    }


def token_for_person(ext, external_id):
    eu = _person(ext, external_id)
    return {'external_id': eu.external_id, 'token': participant_token(ext, eu)}


def end_call(ext):
    group_calls.end_group_call(ext.call)
    ext.call.refresh_from_db()
    return ext


def start_recording(ext, by=None):
    try:
        rec, _ = call_recordings.start(ext.call, _person(ext, by).user)
    except call_recordings.RecordingError as exc:
        _raise_from(exc)
    return rec


def stop_recording(ext, by=None):
    try:
        return call_recordings.stop(ext.call, _person(ext, by).user)
    except call_recordings.RecordingError as exc:
        _raise_from(exc)


def start_transcript(ext, by=None):
    try:
        transcript, _ = call_captions.start_transcript(ext.call, _person(ext, by).user)
    except call_captions.CaptionError as exc:
        _raise_from(exc)
    return transcript


def stop_transcript(ext, by=None):
    try:
        return call_captions.stop_transcript(ext.call, _person(ext, by).user)
    except call_captions.CaptionError as exc:
        _raise_from(exc)


# --- What a client sees ---------------------------------------------------------

def _iso(value):
    return value.isoformat() if value else None


def file_url(name):
    try:
        return default_storage.url(name) if name else None
    except Exception:
        logger.exception('no URL for %s', name)
        return None


def recording_payload(rec):
    return {
        'id': str(rec.id),
        'state': rec.state,
        'audio_only': rec.audio_only,
        'started_at': _iso(rec.started_at),
        'finished_at': _iso(rec.finished_at),
        'duration_seconds': rec.duration_seconds,
        'file_size': rec.file_size,
        'url': file_url(rec.file_name) if rec.state == 'ready' else None,
        'error': rec.error or None,
    }


def transcript_payload(transcript):
    msg = transcript.message
    return {
        'id': str(transcript.id),
        'state': transcript.state,
        'started_at': _iso(transcript.started_at),
        'stopped_at': _iso(transcript.stopped_at),
        'url': file_url(msg.attachment.name) if msg and msg.attachment else None,
    }


def participants_payload(ext):
    ids = {ext.host.user_id: ('host', ext.host.external_id),
           ext.guest.user_id: ('guest', ext.guest.external_id)}
    rows = {p.user_id: p for p in CallParticipant.objects.filter(call_id=ext.call_id)}
    out = []
    for user_id, (role, external_id) in ids.items():
        p = rows.get(user_id)
        out.append({
            'external_id': external_id,
            'role': role,
            'state': p.state if p else None,
            'seconds_in_call': p.seconds_in_call if p else 0,
        })
    return out


def live_state(call):
    """What a screen in the call must show: is it being recorded or
    transcribed (that notice is how people consent, or don't)."""
    return {
        'status': call.status,
        'recording': call_recordings.payload(call_recordings.live_recording(call)),
        'transcript': call_captions.transcript_payload(call_captions.live_transcript(call)),
    }


def call_payload(ext, *, with_tokens=False):
    call = Call.objects.get(id=ext.call_id)
    data = {
        'call_id': str(call.id),
        'external_ref': ext.external_ref,
        'call_type': call.call_type,
        'started_at': _iso(call.started_at),
        'answered_at': _iso(call.answered_at),
        'ended_at': _iso(call.ended_at),
        'duration_seconds': call.duration_seconds,
        'auto_record': ext.auto_record,
        'auto_transcribe': ext.auto_transcribe,
        'metadata': ext.metadata,
        'participants': participants_payload(ext),
        'recordings': [recording_payload(r) for r in call.recordings.all()],
        'transcripts': [
            transcript_payload(t) for t in call.transcripts.select_related('message')
        ],
        **live_state(call),
    }
    if with_tokens:
        data['participant_tokens'] = tokens_for(ext)
    return data


# --- Participants (their own app, with a participant token) ---------------------

def call_for_grant(grant):
    ext = (
        ExternalCall.objects.select_related('call', 'host', 'guest')
        .filter(call_id=grant.call_id, client_id=grant.client_id).first()
    )
    if ext is None or grant.user_id not in (ext.host.user_id, ext.guest.user_id):
        raise IntegrationError('No such call.', 'not_found', http.HTTP_404_NOT_FOUND)
    return ext


def join(ext, user):
    try:
        call = group_calls.join_group_call(ext.call, user)
        return {**group_calls.token_for(call, user), **live_state(call)}
    except group_calls.GroupCallError as exc:
        _raise_from(exc)


def livekit_token(ext, user):
    try:
        return group_calls.token_for(ext.call, user)
    except group_calls.GroupCallError as exc:
        _raise_from(exc)


def heartbeat(ext, user):
    group_calls.touch_participant(ext.call_id, user.id)
    ext.call.refresh_from_db()
    p = CallParticipant.objects.filter(call_id=ext.call_id, user_id=user.id).first()
    return {**live_state(ext.call), 'me': p.state if p else None}


def leave(ext, user, *, decline=False):
    fn = group_calls.decline_group_call if decline else group_calls.leave_group_call
    call = fn(ext.call, user)
    return live_state(call)


def caption(ext, user, text, *, final=False, segment=''):
    try:
        call_captions.relay(ext.call_id, user, text, final=final, segment=segment)
    except call_captions.CaptionError as exc:
        _raise_from(exc)
