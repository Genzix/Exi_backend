"""
/api/integrations/ — Exi calls for other apps. See integrations/README.md.
"""
from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from chats.models import CallRecording

from . import services
from .auth import (
    IntegrationKeyAuthentication,
    IsCallParticipant,
    IsIntegrationClient,
    ParticipantTokenAuthentication,
)
from .services import IntegrationError


def _error(exc):
    return Response({'detail': exc.detail, 'code': exc.code}, status=exc.status)


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(value)


class ServerView(APIView):
    """Called by the client's backend with its API key."""

    authentication_classes = [IntegrationKeyAuthentication]
    permission_classes = [IsIntegrationClient]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'integration'

    def handle_exception(self, exc):
        if isinstance(exc, IntegrationError):
            return _error(exc)
        return super().handle_exception(exc)

    @property
    def client(self):
        return self.request.auth


class UsersView(ServerView):
    """POST users/ {external_id, name} — make (or rename) a person."""

    def post(self, request):
        eu = services.upsert_user(
            self.client, request.data.get('external_id'), request.data.get('name'),
        )
        return Response({'external_id': eu.external_id, 'exi_user_id': eu.user_id})


class CallsView(ServerView):
    """POST calls/ — start a call from host to guest."""

    def post(self, request):
        d = request.data
        ext, created = services.start_call(
            self.client,
            external_ref=d.get('external_ref'),
            host=d.get('host') if isinstance(d.get('host'), dict) else None,
            guest=d.get('guest') if isinstance(d.get('guest'), dict) else None,
            call_type=d.get('call_type') or 'video',
            auto_record=_flag(d.get('record', False)),
            auto_transcribe=_flag(d.get('transcribe', False)),
            metadata=d.get('metadata'),
        )
        return Response(
            {**services.call_payload(ext, with_tokens=True), 'created': created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class CallDetailView(ServerView):
    """GET calls/<id>/ — state, people, recordings, transcripts."""

    def get(self, request, call_id):
        return Response(services.call_payload(services.get_call(self.client, call_id)))


class CallEndView(ServerView):
    def post(self, request, call_id):
        ext = services.end_call(services.get_call(self.client, call_id))
        return Response(services.call_payload(ext))


class ParticipantTokenView(ServerView):
    """POST calls/<id>/participant-token/ {external_id} — a fresh token for
    one person (e.g. their app restarted)."""

    def post(self, request, call_id):
        ext = services.get_call(self.client, call_id)
        external_id = request.data.get('external_id')
        if not external_id:
            raise IntegrationError('external_id is required.', 'bad_external_id')
        return Response(services.token_for_person(ext, external_id))


class RecordingView(ServerView):
    """POST calls/<id>/recording/start|stop/ {by?: external_id (default host)}"""

    def post(self, request, call_id, action):
        ext = services.get_call(self.client, call_id)
        by = request.data.get('by')
        if action == 'start':
            rec = services.start_recording(ext, by)
        else:
            rec = services.stop_recording(ext, by)
        return Response({'recording': services.recording_payload(rec) if rec else None})


class TranscriptView(ServerView):
    """POST calls/<id>/transcript/start|stop/ {by?: external_id (default host)}"""

    def post(self, request, call_id, action):
        ext = services.get_call(self.client, call_id)
        by = request.data.get('by')
        if action == 'start':
            t = services.start_transcript(ext, by)
        else:
            t = services.stop_transcript(ext, by)
        return Response({'transcript': services.transcript_payload(t) if t else None})


class RecordingDetailView(ServerView):
    """GET calls/<id>/recordings/<rid>/ — with a fresh download URL."""

    def get(self, request, call_id, recording_id):
        ext = services.get_call(self.client, call_id)
        rec = CallRecording.objects.filter(call_id=ext.call_id, id=recording_id).first()
        if rec is None:
            raise IntegrationError('No such recording.', 'not_found', status.HTTP_404_NOT_FOUND)
        return Response(services.recording_payload(rec))


# --- Participant (one person's app) ------------------------------------------------

class ParticipantView(APIView):
    authentication_classes = [ParticipantTokenAuthentication]
    permission_classes = [IsCallParticipant]

    def handle_exception(self, exc):
        if isinstance(exc, IntegrationError):
            return _error(exc)
        return super().handle_exception(exc)

    @property
    def ext(self):
        return services.call_for_grant(self.request.auth)


class JoinView(ParticipantView):
    """POST participant/join/ — answer / enter the call; returns LiveKit
    url + token and whether it is being recorded or transcribed."""

    def post(self, request):
        return Response(services.join(self.ext, request.user))


class LiveKitTokenView(ParticipantView):
    def post(self, request):
        return Response(services.livekit_token(self.ext, request.user))


class StateView(ParticipantView):
    """GET participant/call/ — read only. POST participant/heartbeat/ — every
    ~15s while in the call (or they are dropped after 90s); same answer."""

    def get(self, request):
        ext = self.ext
        return Response({**services.live_state(ext.call), 'call_id': str(ext.call_id)})

    def post(self, request):
        return Response(services.heartbeat(self.ext, request.user))


class LeaveView(ParticipantView):
    """POST participant/leave/ (hang up) or participant/decline/."""

    decline = False

    def post(self, request):
        return Response(services.leave(self.ext, request.user, decline=self.decline))


class DeclineView(LeaveView):
    decline = True


class CaptionView(ParticipantView):
    """POST participant/captions/ {text, final, segment} — what this person
    said (speech-to-text on their phone). Final lines are kept while a
    transcript runs. Show live captions to the other side over LiveKit's
    data channel; only final lines need to come here."""

    def post(self, request):
        d = request.data
        services.caption(
            self.ext, request.user, d.get('text', ''),
            final=_flag(d.get('final', False)), segment=d.get('segment', ''),
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
