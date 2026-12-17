"""
Turns changes to calls made for an integration client into its webhooks,
and starts auto recording / transcripts once both people are in.

Hooked on post_save, so Exi's call code needs no knowledge of integrations.
"""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from chats.models import Call, CallRecording, CallTranscript

from . import events
from .models import ExternalCall, ExternalUser

logger = logging.getLogger('integrations')


def _ext(call_id):
    return (
        ExternalCall.objects.select_related('client', 'host', 'guest')
        .filter(call_id=call_id).first()
    )


def _base(ext):
    return {'call_id': str(ext.call_id), 'external_ref': ext.external_ref, 'metadata': ext.metadata}


@receiver(post_save, sender=Call)
def call_saved(sender, instance, created, update_fields=None, **kwargs):
    if created or not update_fields or 'status' not in update_fields:
        return
    if instance.status != 'active' and not instance.is_terminal:
        return
    ext = _ext(instance.id)
    if ext is None:
        return
    from .services import participants_payload

    if instance.status == 'active':
        events.emit(ext.client, 'call.active', {
            **_base(ext), 'answered_at': instance.answered_at,
        })
        if ext.auto_record or ext.auto_transcribe:
            ext_id = ext.id
            transaction.on_commit(lambda: _auto_start(ext_id))
        return
    events.emit(ext.client, 'call.ended', {
        **_base(ext),
        'status': instance.status,  # ended / missed / rejected / cancelled
        'started_at': instance.started_at,
        'answered_at': instance.answered_at,
        'ended_at': instance.ended_at,
        'duration_seconds': instance.duration_seconds,
        'participants': participants_payload(ext),
    })


def _auto_start(ext_id):
    from . import services

    ext = ExternalCall.objects.select_related('call', 'host', 'guest').get(id=ext_id)
    if ext.auto_record:
        try:
            services.start_recording(ext)
        except Exception:
            logger.exception('call %s: auto recording failed', ext.call_id)
    if ext.auto_transcribe:
        try:
            services.start_transcript(ext)
        except Exception:
            logger.exception('call %s: auto transcript failed', ext.call_id)


@receiver(post_save, sender=CallRecording)
def recording_saved(sender, instance, created, update_fields=None, **kwargs):
    # _settle() saves the row once, whole, when the egress is over.
    if update_fields or instance.state not in ('ready', 'failed'):
        return
    ext = _ext(instance.call_id)
    if ext is None:
        return
    from .services import recording_payload

    events.emit(ext.client, f'recording.{instance.state}', {
        **_base(ext), 'recording': recording_payload(instance),
    })


@receiver(post_save, sender=CallTranscript)
def transcript_saved(sender, instance, created, update_fields=None, **kwargs):
    # stop_transcript() closes it with these fields, while its lines are
    # still there (they are deleted once the file is in the chat).
    if not update_fields or 'state' not in update_fields:
        return
    if instance.state not in ('ready', 'empty'):
        return
    ext = _ext(instance.call_id)
    if ext is None:
        return
    lines = list(instance.lines.all())
    ids = dict(
        ExternalUser.objects.filter(
            client=ext.client, user_id__in={l.speaker_id for l in lines if l.speaker_id},
        ).values_list('user_id', 'external_id')
    )
    events.emit(ext.client, f'transcript.{instance.state}', {
        **_base(ext),
        'transcript_id': str(instance.id),
        'started_at': instance.started_at,
        'stopped_at': instance.stopped_at,
        'lines': [
            {
                'speaker_external_id': ids.get(l.speaker_id),
                'speaker_name': l.speaker_name,
                'text': l.text,
                'spoken_at': l.spoken_at,
            }
            for l in lines
        ],
    })
