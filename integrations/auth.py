"""
Two ways in to /api/integrations/:

* Server key — `Authorization: Integration <api key>`. The client's backend
  only: creates users and calls, ends them, starts recording, reads results.
* Participant token — `Authorization: Participant <token>`. Handed by the
  client's backend to one person's app for one call: join, heartbeat,
  captions, leave. It can do nothing else, and dies with the call.
"""
from django.core import signing
from rest_framework import authentication, exceptions, permissions

from .models import IntegrationClient

PARTICIPANT_SALT = 'integrations.participant'
# A participant token outlives any sensible consultation; the call ending
# makes it useless sooner.
PARTICIPANT_TTL = 6 * 60 * 60


class IntegrationPrincipal:
    """request.user for a server-key request."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, client):
        self.client = client
        self.pk = self.id = f'integration:{client.id}'

    def __str__(self):
        return f'integration {self.client}'


def _credentials(request, scheme):
    header = request.headers.get('Authorization', '')
    kind, _, value = header.partition(' ')
    if kind.lower() != scheme.lower() or not value.strip():
        return None
    return value.strip()


class IntegrationKeyAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request):
        raw = _credentials(request, 'Integration')
        if raw is None:
            return None
        client = IntegrationClient.from_key(raw)
        if client is None:
            raise exceptions.AuthenticationFailed('Invalid integration key.')
        return IntegrationPrincipal(client), client

    def authenticate_header(self, request):
        return 'Integration'


class IsIntegrationClient(permissions.BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, IntegrationClient)


# --- Participant tokens --------------------------------------------------------

class ParticipantGrant:
    def __init__(self, call_id, user_id, client_id):
        self.call_id = call_id
        self.user_id = user_id
        self.client_id = client_id


def participant_token(external_call, external_user):
    return signing.dumps(
        {'c': str(external_call.call_id), 'u': external_user.user_id, 'k': external_call.client_id},
        salt=PARTICIPANT_SALT,
        compress=True,
    )


def read_participant_token(token):
    try:
        data = signing.loads(token, salt=PARTICIPANT_SALT, max_age=PARTICIPANT_TTL)
        return ParticipantGrant(data['c'], int(data['u']), int(data['k']))
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None


class ParticipantTokenAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request):
        from django.contrib.auth import get_user_model

        raw = _credentials(request, 'Participant')
        if raw is None:
            return None
        grant = read_participant_token(raw)
        if grant is None:
            raise exceptions.AuthenticationFailed('Invalid or expired participant token.')
        if not IntegrationClient.objects.filter(id=grant.client_id, is_active=True).exists():
            raise exceptions.AuthenticationFailed('Integration disabled.')
        user = get_user_model().objects.filter(id=grant.user_id, is_active=True).first()
        if user is None:
            raise exceptions.AuthenticationFailed('Unknown participant.')
        return user, grant

    def authenticate_header(self, request):
        return 'Participant'


class IsCallParticipant(permissions.BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, ParticipantGrant)
