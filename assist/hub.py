"""Puts the EXI page together: I Noticed, Should I remind you?, Today,
Coming up, Waiting on, and the daily digest."""
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import scoring, services, timing
from .catalog import CATEGORIES, actions_for, why
from .models import AssistItem, SelectedContact

COMING_UP = timedelta(days=30)
CLASH = timedelta(minutes=30)


def contact_name(user):
    from chats.utils import _sender_display_name

    return _sender_display_name(user) if user else ''


def card(item, labels=None):
    """What a phone gets for one item."""
    name = contact_name(item.contact)
    return {
        'id': str(item.id),
        'client_id': item.client_id,
        'dedupe_key': item.dedupe_key,
        'version': item.version,
        'state': item.state,
        'engine': item.engine,
        'category': item.category,
        'life_area': CATEGORIES[item.category].area,
        'reason': item.reason,
        'why': why(item, name),
        'direction': item.direction,
        'confidence': item.confidence,
        'confirmed': item.confirmed,
        'sensitive': item.sensitive,
        'payload': item.payload,
        'facts': item.facts,
        'contact': {
            'id': item.contact_id, 'name': name, 'label': (labels or {}).get(item.contact_id, ''),
        } if item.contact_id else None,
        'source': {
            'conversation_id': str(item.conversation_id),
            'message_id': str(item.message_id) if item.message_id else None,
        } if item.conversation_id else None,
        'due_at': item.due_at,
        'due_exact': item.due_exact,
        'remind_at': item.remind_at,
        'remind_via': item.remind_via,
        'repeat': item.repeat,
        'snoozed_until': item.snoozed_until,
        'postponed': item.postponed,
        'actions': actions_for(item),
        'created_at': item.created_at,
        'updated_at': item.updated_at,
    }


def labels_for(user):
    return dict(SelectedContact.objects.filter(user=user).values_list('contact_id', 'label'))


def _visible(user, now):
    """Open items the person's current choices allow."""
    s = services.settings_for(user)
    items = (
        AssistItem.objects.filter(user=user, state__in=AssistItem.OPEN)
        .filter(Q(snoozed_until=None) | Q(snoozed_until__lte=now))
        # An account that is gone takes its callback card with it.
        .exclude(engine='relationship', contact=None)
        .select_related('contact')
    )
    if not s.relationship:
        items = items.exclude(engine='relationship')
    off = Q(category__in=s.categories_off)
    if not s.promise_keeper:
        off |= Q(engine='promise')
    if not s.silent_helper:
        off |= Q(engine='silent')
    # What they asked for themselves stays, whatever is switched off.
    return s, list(items.exclude(off & Q(confirmed=False)))


def _clashes(items):
    """{id: [ids]} of exact times too close together to keep both."""
    fixed = sorted(
        (i for i in items if i.due_at and i.due_exact and i.category in ('appointment', 'travel')),
        key=lambda i: i.due_at,
    )
    out = {}
    for n, a in enumerate(fixed):
        for b in fixed[n + 1:]:
            if b.due_at - a.due_at >= CLASH:
                break
            out.setdefault(a.id, []).append(str(b.id))
            out.setdefault(b.id, []).append(str(a.id))
    return out


def build(user, now=None):
    now = now or timezone.now()
    settings, items = _visible(user, now)
    prefs = services.preferences(user)
    labels = labels_for(user)
    clashes = _clashes(items)
    _, day_end = timing.day_bounds(now, timing.zone(settings.timezone))

    def view(chosen):
        return [{**card(i, labels), 'clashes_with': clashes.get(i.id, [])} for i in chosen]

    active = [i for i in items if i.state == 'active']
    mine = sorted(
        (i for i in active if i.direction == 'mine' and i.due_at), key=lambda i: i.due_at
    )
    ranked = []
    for item in active:
        points = scoring.score(item, now, prefs.get(('similar', item.similar_key)))
        if points is not None:
            ranked.append((-points, item.due_at or now, str(item.id), item))
    ranked.sort(key=lambda r: r[:3])
    noticed = [r[3] for r in ranked[:scoring.MAX_NOTICED]]
    suggested = sorted(
        (i for i in items if i.state == 'suggested' and (i.due_at is None or i.due_at > now)),
        key=lambda i: (-i.confidence, i.created_at),
    )
    return {
        'generated_at': now,
        'noticed': view(noticed),
        'more_noticed': len(ranked) - len(noticed),
        'should_i_remind': view(suggested),
        'today': view(i for i in mine if i.due_at < day_end),
        'coming_up': view(i for i in mine if day_end <= i.due_at <= now + COMING_UP),
        'any_time': view(
            i for i in active
            if i.direction == 'mine' and not i.due_at and i.engine != 'relationship'
        ),
        'waiting_on': view(i for i in active if i.direction == 'waiting'),
    }


def digest(user, now=None):
    """Everything worth a look today that isn't already a card on top."""
    page = build(user, now)
    on_top = {c['id'] for c in page['noticed']}
    today = [c for c in page['today'] if c['id'] not in on_top]
    soon = page['coming_up'][:5]
    waiting = [c for c in page['waiting_on'] if c['id'] not in on_top]
    listed = page['noticed'] + today + soon + waiting
    return {
        'generated_at': page['generated_at'],
        'count': len({c['id'] for c in listed}) + len(page['should_i_remind']),
        'noticed': page['noticed'],
        'today': today,
        'coming_up': soon,
        'waiting_on': waiting,
        'to_confirm': len(page['should_i_remind']),
    }
