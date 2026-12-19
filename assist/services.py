"""
Every change to an assist item goes through here: saving and merging
detections, the buttons on a card, consent.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import scoring, timing
from .catalog import CALL_PROMISE, CATEGORIES, CONTACT_GAP, MISSED_CALLS, actions_for
from .models import (
    AssistChatOff, AssistItem, AssistPush, AssistSettings, SelectedContact, SignalPreference,
)

KEEP_CLOSED = timedelta(days=30)
# "No" to an event holds this long before the same one may be asked about.
DECLINE_HOLDS = timedelta(days=7)
# This many dismissals of one event count as "Never suggest this".
DISMISSALS_TO_MUTE = 3


class NotAllowed(Exception):
    """The person has not given (or has withdrawn) permission for this."""


class Conflict(Exception):
    """The item changed on another phone, or is closed."""

    def __init__(self, item, detail):
        super().__init__(detail)
        self.item = item
        self.detail = detail


def settings_for(user):
    return AssistSettings.objects.get_or_create(user=user)[0]


def lock_user(user):
    """Serializes one person's writes, so two phones sending the same event
    at once can't make two items. Call inside a transaction."""
    get_user_model().objects.select_for_update().filter(pk=user.pk).first()


def schedule(item, settings, now):
    """Works out [item.push_at]. Call before every save that moves times."""
    item.push_at = None
    if item.state != 'active' or not item.confirmed or item.remind_via != 'server':
        return
    at = item.snoozed_until or (None if item.reminded_at else item.remind_at)
    if at is None or at < now - timedelta(minutes=5):
        return
    item.push_at = timing.push_time(
        at, now, timing.zone(settings.timezone), settings.quiet_from, settings.quiet_to
    )


def reschedule_all(user):
    """Quiet hours or timezone changed."""
    settings, now = settings_for(user), timezone.now()
    for item in AssistItem.objects.filter(
        user=user, state='active', confirmed=True, remind_via='server'
    ).exclude(engine='relationship', snoozed_until=None):
        before = item.push_at
        schedule(item, settings, now)
        if item.push_at != before:
            # update(): not a change other phones need to fetch.
            AssistItem.objects.filter(pk=item.pk, version=item.version).update(
                push_at=item.push_at
            )


# ── Learning ────────────────────────────────────────────────────────────

def preferences(user):
    """{(scope, value): SignalPreference}"""
    return {(p.scope, p.value): p for p in SignalPreference.objects.filter(user=user)}


def _learn(item, *, acted=0, dismissed=0, mute=None):
    """[mute]: None, 'event' or 'similar'."""
    for scope, value in (('event', item.dedupe_key), ('similar', item.similar_key)):
        if not value:
            continue
        pref, _ = SignalPreference.objects.get_or_create(
            user_id=item.user_id, scope=scope, value=value
        )
        pref.acted += acted
        pref.dismissed += dismissed
        if mute == scope or (
            scope == 'event' and dismissed and pref.dismissed - pref.acted >= DISMISSALS_TO_MUTE
        ):
            pref.muted = True
        pref.save()


# ── Saving what a phone found ───────────────────────────────────────────

_FIELDS = (
    'engine', 'category', 'reason', 'direction', 'confidence', 'payload', 'conversation',
    'message_id', 'contact', 'due_at', 'due_exact', 'remind_at', 'remind_via', 'repeat',
)


def _find_open(user, data):
    """The open item for the same event, whichever engine or message found it."""
    open_items = AssistItem.objects.filter(user=user, state__in=AssistItem.OPEN)
    if data.get('dedupe_key'):
        hit = open_items.filter(dedupe_key=data['dedupe_key']).first()
        if hit:
            return hit
    if data.get('message_id') and data.get('conversation'):
        # One message, one moment: two engines read the same words.
        return open_items.filter(
            conversation=data['conversation'], message_id=data['message_id'],
            due_at=data.get('due_at'),
        ).first()
    return None


def _quiet_for(user, settings, data, prefs, now):
    """Whether an unasked-for detection was already answered or switched off."""
    switch = {'promise': settings.promise_keeper, 'silent': settings.silent_helper}
    if not switch.get(data['engine'], True) or data['category'] in settings.categories_off:
        return True
    key = data.get('dedupe_key') or ''
    similar = prefs.get(('similar', f"{data['category']}:{data['reason']}"))
    event = prefs.get(('event', key)) if key else None
    if (similar and similar.muted) or (event and event.muted):
        return True
    return bool(key) and AssistItem.objects.filter(
        user=user, dedupe_key=key, state='dismissed', closed_at__gt=now - DECLINE_HOLDS
    ).exists()


@transaction.atomic
def save_detection(user, data, now=None):
    """Keeps one encrypted record. Returns (item or None, decision).

    Decisions: 'active', 'suggested', 'updated' (merged into the item already
    there), 'unchanged' (sent before, or not sure enough to change it) and
    'quiet' (nothing kept).
    """
    now = now or timezone.now()
    lock_user(user)
    settings = settings_for(user)
    if not settings.sync_enabled:
        raise NotAllowed('Turn on sync in EXI Controls first.')
    chat = data.get('conversation')
    if chat and AssistChatOff.objects.filter(user=user, conversation=chat).exists():
        raise NotAllowed('EXI is off for this chat.')

    confirmed = data.get('confirmed', False)
    if data.get('client_id'):
        same = AssistItem.objects.filter(user=user, client_id=data['client_id']).first()
        # A phone catching up after being offline must not bring back what
        # was closed elsewhere, nor undo an edit: edits go through PATCH.
        if same is not None:
            return same, 'unchanged'

    prefs = preferences(user)
    existing = _find_open(user, data)
    if existing is not None:
        sure = confirmed or (data['confidence'] >= scoring.CLEAR and not existing.confirmed)
        moved = bool(data.get('due_at')) and data['due_at'] != existing.due_at
        # A clear new date moves even a confirmed reminder; a guess never does.
        if not sure and not (moved and data['confidence'] >= scoring.CLEAR):
            return existing, 'unchanged'
        _merge(existing, data, confirmed, moved)
        schedule(existing, settings, now)
        _save(existing)
        return existing, 'updated'

    similar = prefs.get(('similar', f"{data['category']}:{data['reason']}"))
    decision = scoring.decide(data['confidence'], confirmed, similar)
    if decision == 'quiet' or (
        not confirmed and _quiet_for(user, settings, data, prefs, now)
    ):
        return None, 'quiet'

    item = AssistItem(
        user=user, state=decision, confirmed=confirmed,
        client_id=data.get('client_id', ''), dedupe_key=data.get('dedupe_key', ''),
        **{f: data[f] for f in _FIELDS if f in data},
    )
    item.sensitive = data.get('sensitive', False) or CATEGORIES[item.category].sensitive
    item.remind_at = item.remind_at or item.due_at
    item.series_start = item.due_at if item.repeat != 'none' else None
    schedule(item, settings, now)
    item.save()
    return item, decision


def _merge(item, data, confirmed, moved):
    if moved:
        item.due_at = data['due_at']
        item.due_exact = data.get('due_exact', False)
        item.remind_at = data.get('remind_at') or data['due_at']
        item.reminded_at = item.snoozed_until = None
        if item.repeat != 'none':
            item.series_start = item.due_at
    if confirmed or not item.confirmed:
        # A detection can't overwrite words and notes the person kept.
        item.payload = data['payload']
    item.confidence = max(item.confidence, data['confidence'])
    item.sensitive = item.sensitive or data.get('sensitive', False)
    for field in ('conversation', 'message_id', 'contact'):
        if getattr(item, field) is None and data.get(field):
            setattr(item, field, data[field])
    if confirmed or data['confidence'] >= scoring.CLEAR:
        item.state = 'active'
    if confirmed:
        item.confirmed = True
        item.remind_via = data.get('remind_via', item.remind_via)


def _save(item):
    item.version += 1
    item.save()


# ── The buttons on a card ───────────────────────────────────────────────

def _locked(user, item_id, version):
    item = (
        AssistItem.objects.select_for_update(of=('self',))
        .filter(user=user, id=item_id).exclude(state='deleted').first()
    )
    if item is not None and version is not None and version != item.version:
        raise Conflict(item, 'This was changed on another device.')
    return item


@transaction.atomic
def edit(user, item_id, changes, version=None, now=None):
    """New words, notes, times or repeat. None when there is no such item."""
    now = now or timezone.now()
    item = _locked(user, item_id, version)
    if item is None:
        return None
    if not item.is_open:
        raise Conflict(item, 'This is already closed.')
    if item.engine == 'relationship':
        raise Conflict(item, 'This card cannot be edited.')
    before = (item.due_at, item.remind_at)
    for field, value in changes.items():
        setattr(item, field, value)
    item.sensitive = item.sensitive or CATEGORIES[item.category].sensitive
    if 'due_at' in changes and 'remind_at' not in changes:
        item.remind_at = item.due_at
    if (item.due_at, item.remind_at) != before:
        item.reminded_at = item.snoozed_until = None
    if 'due_at' in changes or 'repeat' in changes:
        item.series_start = item.due_at if item.repeat != 'none' else None
    schedule(item, settings_for(user), now)
    _save(item)
    return item


def close(item, state, now, by='user'):
    """Done with it. A repeating item moves on to its next date instead."""
    if item.repeat != 'none' and item.series_start and state in ('done', 'dismissed'):
        settings = settings_for(item.user)
        lead = item.due_at - item.remind_at if item.remind_at else None
        item.due_at = timing.next_occurrence(
            item.series_start, item.repeat, max(now, item.due_at), timing.zone(settings.timezone)
        )
        item.remind_at = item.due_at - lead if lead is not None else None
        item.reminded_at = item.snoozed_until = None
        item.postponed = 0
        schedule(item, settings, now)
    else:
        item.state = state
        item.closed_at = now
        item.closed_by = by
        item.snoozed_until = item.push_at = None
    _save(item)


@transaction.atomic
def act(user, item_id, action, params=None, version=None, now=None):
    """Runs one button. Nothing here calls, sends, books or buys: "call" only
    records that the person tapped it, the app places the call."""
    now, params = now or timezone.now(), params or {}
    lock_user(user)
    item = _locked(user, item_id, version)
    if item is None:
        return None
    if not item.is_open:
        # The same tap again (a retry) is fine, a different one is not.
        if (action, item.state) in (
            ('complete', 'done'), ('called_another_way', 'done'),
            ('dismiss', 'dismissed'), ('decline', 'dismissed'),
            ('never_suggest', 'dismissed'), ('disable_similar', 'dismissed'),
        ):
            return item
        raise Conflict(item, 'This is already closed.')
    if action not in actions_for(item) or action == 'edit':
        raise Conflict(item, 'This card has no such action.')

    if action == 'confirm':
        item.state, item.confirmed = 'active', True
        item.remind_via = params.get('remind_via', item.remind_via)
        _learn(item, acted=1)
    elif action == 'complete':
        _learn(item, acted=1)
        close(item, 'done', now)
        return item
    elif action == 'call':
        _learn(item, acted=1)
        return item  # The call itself closes the card (relationships.on_call).
    elif action == 'called_another_way':
        SelectedContact.objects.filter(user=user, contact=item.contact_id).update(
            last_contact_at=now
        )
        _learn(item, acted=1)
        close(item, 'done', now)
        return item
    elif action == 'snooze':
        item.snoozed_until = params['until']
        item.postponed += 1
        if item.engine == 'relationship':
            # "Remind later" brings the card back; it pushes only if they
            # asked for pushes about this person.
            item.remind_via = 'server' if SelectedContact.objects.filter(
                user=user, contact=item.contact_id, push=True
            ).exists() and item.reason == MISSED_CALLS else 'device'
    elif action == 'reschedule':
        # This occurrence only: series_start stays.
        item.due_at = params['due_at']
        item.remind_at = params.get('remind_at') or params['due_at']
        item.due_exact = params.get('due_exact', True)
        item.reminded_at = item.snoozed_until = None
        item.postponed += 1
    else:  # dismiss, decline, never_suggest, disable_similar
        mute = {'never_suggest': 'event', 'disable_similar': 'similar'}.get(action)
        _learn(item, dismissed=1, mute=mute)
        quiet = {MISSED_CALLS: 'missed_quiet_from', CONTACT_GAP: 'gap_quiet_from'}
        if item.reason in quiet and item.contact_id:
            SelectedContact.objects.filter(user=user, contact=item.contact_id).update(
                **{quiet[item.reason]: now}
            )
        if mute:
            item.repeat = 'none'  # Never again, not "until next time".
        close(item, 'dismissed', now)
        return item

    schedule(item, settings_for(user), now)
    _save(item)
    return item


@transaction.atomic
def delete(user, item_id, now=None):
    """Forgets an item. Only an empty tombstone stays, for other phones."""
    item = _locked(user, item_id, None)
    if item is None:
        return False
    item.state = 'deleted'
    item.payload = item.dedupe_key = ''
    item.facts = {}
    item.conversation = item.contact = item.message_id = None
    item.due_at = item.remind_at = item.series_start = None
    item.snoozed_until = item.push_at = None
    item.closed_at = now or timezone.now()
    _save(item)
    return True


def complete_call_promises(user_id, contact_id, at):
    """They spoke on EXI at [at]: promises to call that person are kept."""
    if not AssistSettings.objects.filter(user_id=user_id, auto_close=True).exists():
        return
    with transaction.atomic():
        for item in AssistItem.objects.select_for_update(of=('self',)).filter(
            # A call today doesn't keep a promise to call next Sunday.
            Q(due_at=None) | Q(due_at__lte=at + timedelta(hours=12)),
            user_id=user_id, contact_id=contact_id, reason=CALL_PROMISE,
            direction='mine', state='active', confirmed=True, created_at__lt=at,
        ):
            close(item, 'done', at, by='call')


# ── Consent ─────────────────────────────────────────────────────────────

@transaction.atomic
def set_sync(user, on):
    """Turning sync off withdraws the consent the records are kept under, so
    they are deleted here at once; the phone keeps its own. Returns how many."""
    lock_user(user)
    settings_for(user)
    AssistSettings.objects.filter(user=user).update(sync_enabled=on)
    if on:
        return 0
    return AssistItem.objects.filter(user=user).exclude(engine='relationship').delete()[0]


@transaction.atomic
def set_chat(user, conversation, on):
    """EXI on or off for one chat. Off also deletes what came from it."""
    lock_user(user)
    if on:
        AssistChatOff.objects.filter(user=user, conversation=conversation).delete()
        return 0
    AssistChatOff.objects.get_or_create(user=user, conversation=conversation)
    ids = list(
        AssistItem.objects.filter(user=user, conversation=conversation)
        .exclude(state='deleted').values_list('id', flat=True)
    )
    for item_id in ids:
        delete(user, item_id)
    return len(ids)


@transaction.atomic
def forget_everything(user):
    """Deletes all EXI knows about this person, choices included."""
    from accounts.user_preferences import replace_section_preferences

    lock_user(user)
    for model in (
        AssistItem, SelectedContact, SignalPreference, AssistChatOff, AssistPush, AssistSettings,
    ):
        model.objects.filter(user=user).delete()
    # Where the first version (accounts/exi_ai.py) kept commitments.
    replace_section_preferences(user.id, 'exi_ai', {})


def purge(now=None):
    """Closed items are history for a while, then gone."""
    now = now or timezone.now()
    AssistPush.objects.filter(sent_at__lt=now - KEEP_CLOSED).delete()
    return AssistItem.objects.filter(closed_at__lt=now - KEEP_CLOSED).delete()[0]
