"""
Emoji reactions during a call (1:1 or group, voice or video).

A reaction is a moment, not a record: it is relayed to everyone else in the
call and never stored. It travels over the user socket (`ws/calls/`), like
live captions:

    -> {"action": "call_reaction", "call_id": "...", "emoji": "🔥"}
    <- {"type": "call_reaction", "reaction": {
           "id": "...", "call_id": "...", "user_id": 7, "user_name": "Ann",
           "emoji": "🔥", "at": "2026-12-10T10:00:00+00:00"}}

Refusals come back to the sender only, as
`{"type": "call_reaction_error", "call_id", "code", "detail"}` with code
`invalid_emoji`, `not_in_call` or `call_ended`. Taps past the rate limit are
dropped quietly (someone mashing the button shouldn't flood the call).
"""
import logging
import uuid

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .call_recordings import in_call

logger = logging.getLogger('chats.calls')

# What may be sent. The app shows a few of these; the rest leave room to
# grow the picker without a server release. Override with
# settings.CALL_REACTION_EMOJIS.
DEFAULT_EMOJIS = ('👏', '😂', '😍', '❤️', '🔥', '🎉', '👍', '😮', '😢', '🙏')

# Reactions one person may send per RATE_WINDOW seconds in one call.
RATE_LIMIT = 12
RATE_WINDOW = 3

_VS16 = '️'  # emoji presentation selector: '❤' and '❤️' are one heart


class ReactionError(Exception):
    def __init__(self, detail, code):
        super().__init__(detail)
        self.detail = detail
        self.code = code


def _allowed():
    """{normalized form: form sent on} for every emoji that may be sent."""
    emojis = getattr(settings, 'CALL_REACTION_EMOJIS', None) or DEFAULT_EMOJIS
    return {e.replace(_VS16, ''): e for e in emojis}


def normalize(emoji):
    """The allowed spelling of [emoji], or None when it isn't one."""
    if not isinstance(emoji, str) or not emoji or len(emoji) > 16:
        return None
    return _allowed().get(emoji.strip().replace(_VS16, ''))


def _rate_ok(call_id, user_id):
    bucket = int(timezone.now().timestamp()) // RATE_WINDOW
    key = f'call_reaction_rate:{call_id}:{user_id}:{bucket}'
    if cache.add(key, 1, RATE_WINDOW * 2):
        return True
    try:
        return cache.incr(key) <= RATE_LIMIT
    except ValueError:  # the key lapsed between add and incr
        return True


def _recipients(call, sender_id):
    """Everyone taking part in [call] but the sender."""
    if call.is_group:
        from .models import CallParticipant

        ids = CallParticipant.objects.filter(call_id=call.id, state='joined').values_list(
            'user_id', flat=True
        )
    else:
        ids = (call.caller_id, call.callee_id)
    return [uid for uid in ids if uid and uid != sender_id]


def _name(user):
    return (
        getattr(user, 'display_name', '') or getattr(user, 'full_name', '')
        or getattr(user, 'username', '') or ''
    )


def relay(call_id, user, emoji):
    """[user] reacted with [emoji] in call [call_id]: pass it to everyone
    else there. Returns the reaction sent, or None when it was dropped for
    the rate limit. Raises ReactionError when it can't be taken."""
    from .models import Call
    from .utils import send_reaction_to_user

    canonical = normalize(emoji)
    if canonical is None:
        raise ReactionError("That reaction isn't available.", 'invalid_emoji')
    try:
        call = Call.objects.filter(id=uuid.UUID(str(call_id))).first()
    except ValueError:
        call = None
    if call is None or call.status != 'active':
        raise ReactionError('The call is over.', 'call_ended')
    if not in_call(call, user):
        raise ReactionError('Join the call first.', 'not_in_call')
    if not _rate_ok(call.id, user.id):
        return None

    reaction = {
        'id': uuid.uuid4().hex,
        'call_id': str(call.id),
        'user_id': user.id,
        'user_name': _name(user),
        'emoji': canonical,
        'at': timezone.now().isoformat(),
    }
    for uid in _recipients(call, user.id):
        try:
            send_reaction_to_user(uid, reaction)
        except Exception:
            logger.exception('reaction for call %s to user %s failed', call.id, uid)
    return reaction
