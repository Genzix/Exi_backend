"""
Relationship Intelligence: callback and keep-in-touch cards, for chosen
contacts, from EXI calls alone.

It counts unanswered calls and days. It never scores a relationship, and a
quiet stretch is stated as what EXI has not seen, not as what didn't happen.
"""
import logging
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import BlockedUser

from . import services, timing
from .catalog import CONTACT_GAP, MISSED_CALLS
from .models import AssistItem, AssistSettings, SelectedContact

logger = logging.getLogger(__name__)

UNANSWERED = ('missed', 'cancelled')  # cancelled: the caller gave up ringing
LOOK_BACK = timedelta(days=7)


def _key(reason, contact_id):
    return f'{reason}:{contact_id}'


def _last(qs, field):
    return qs.order_by(f'-{field}').values_list(field, flat=True).first()


def _latest(*times):
    return max(t for t in times if t is not None)


def _calls_between(sc):
    from chats.models import Call

    return Call.objects.filter(is_group=False).filter(
        Q(caller=sc.user_id, callee=sc.contact_id) | Q(caller=sc.contact_id, callee=sc.user_id)
    )


def _last_answered(sc):
    return _last(_calls_between(sc).filter(answered_at__isnull=False), 'answered_at')


def _missed(sc, now):
    """(how many, when the last was) of their calls still unanswered."""
    since = _latest(
        now - LOOK_BACK, sc.created_at, sc.last_contact_at, sc.missed_quiet_from,
        _last_answered(sc),
        # Having tried to call back counts as having seen it.
        _last(_calls_between(sc).filter(caller=sc.user_id), 'started_at'),
    )
    times = list(
        _calls_between(sc)
        .filter(caller=sc.contact_id, status__in=UNANSWERED, started_at__gt=since)
        .order_by('-started_at').values_list('started_at', flat=True)[:20]
    )
    return len(times), (times[0] if times else None)


def _wanted(sc, now):
    """{reason: facts} of the cards this contact should have right now."""
    if BlockedUser.objects.filter(
        Q(blocker=sc.user_id, blocked=sc.contact_id) | Q(blocker=sc.contact_id, blocked=sc.user_id)
    ).exists():
        return {}
    wanted = {}
    if sc.missed_calls:
        count, last = _missed(sc, now)
        if count >= sc.missed_call_threshold:
            wanted[MISSED_CALLS] = {'missed_count': count, 'last_missed_at': last.isoformat()}
    if sc.interval_days and MISSED_CALLS not in wanted:
        anchor = _latest(
            sc.created_at, sc.last_contact_at, sc.gap_quiet_from, _last_answered(sc)
        )
        if now - anchor >= timedelta(days=sc.interval_days):
            wanted[CONTACT_GAP] = {'interval_days': sc.interval_days}
    return wanted


@transaction.atomic
def refresh(sc, now=None):
    """Brings the cards about one contact in line with the calls."""
    now = now or timezone.now()
    services.lock_user(sc.user)
    settings = services.settings_for(sc.user)
    on = settings.relationship and 'relationship' not in settings.categories_off
    wanted = _wanted(sc, now) if on else {}
    prefs = services.preferences(sc.user)
    open_items = {
        i.reason: i for i in AssistItem.objects.select_for_update(of=('self',)).filter(
            user=sc.user, engine='relationship', contact=sc.contact_id, state='active'
        )
    }
    for reason in (MISSED_CALLS, CONTACT_GAP):
        item, facts = open_items.get(reason), wanted.get(reason)
        if facts is None:
            if item is not None:
                services.close(item, 'done', now, by='auto')
            continue
        key = _key(reason, sc.contact_id)
        if item is None:
            event = prefs.get(('event', key))
            similar = prefs.get(('similar', f'relationship:{reason}'))
            if (event and event.muted) or (similar and similar.muted):
                continue
            item = AssistItem(
                user=sc.user, engine='relationship', category='relationship', reason=reason,
                dedupe_key=key, contact=sc.contact, confirmed=True, facts=facts,
            )
            # Keep-in-touch cards stay inside EXI, always.
            if reason == MISSED_CALLS and sc.push:
                item.remind_via = 'server'
                item.push_at = timing.push_time(
                    now, now, timing.zone(settings.timezone),
                    settings.quiet_from, settings.quiet_to,
                )
            item.save()
        elif item.facts != facts:
            # More missed calls: the same card, and no second push.
            item.facts = facts
            services._save(item)


def forget(sc):
    """No longer a chosen contact: their cards go too."""
    with transaction.atomic():
        for item_id in AssistItem.objects.filter(
            user=sc.user, engine='relationship', contact=sc.contact_id
        ).values_list('id', flat=True):
            services.delete(sc.user, item_id)
        sc.delete()


def refresh_user(user, now=None):
    """Catches what no call announces (days passing). Cheap to ask for."""
    if not cache.add(f'assist:refresh:{user.id}', 1, 300):
        return
    for sc in SelectedContact.objects.filter(user=user).select_related('user', 'contact'):
        refresh(sc, now)


def refresh_everyone(now=None):
    due = SelectedContact.objects.filter(
        user__in=AssistSettings.objects.filter(relationship=True).values('user')
    ).select_related('user', 'contact')
    for sc in due.iterator():
        try:
            refresh(sc, now)
        except Exception:
            logger.exception('assist: refreshing contact %s failed', sc.pk)


def on_call(call_id):
    """A 1:1 call rang, was answered or ended."""
    from chats.models import Call

    call = Call.objects.filter(pk=call_id, is_group=False, callee__isnull=False).first()
    if call is None:
        return
    for sc in SelectedContact.objects.filter(
        Q(user=call.caller_id, contact=call.callee_id)
        | Q(user=call.callee_id, contact=call.caller_id)
    ).select_related('user', 'contact'):
        refresh(sc)
    if call.answered_at:
        services.complete_call_promises(call.caller_id, call.callee_id, call.answered_at)
        services.complete_call_promises(call.callee_id, call.caller_id, call.answered_at)
