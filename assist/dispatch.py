"""
Sends the few pushes the hub is allowed: reminders the person confirmed and
asked the server to ring for, repeated missed calls from contacts they opted
in, and (opt-in) the morning digest. Everything else waits in the app.

Run from cron through `manage.py run_assist`. Each push is claimed in the
database before it is sent, so overlapping runs never send it twice.
"""
import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from chats.models import Call

from . import hub, relationships, services, timing
from .catalog import CATEGORIES, MISSED_CALLS, why
from .models import AssistItem, AssistPush, AssistSettings, SelectedContact

logger = logging.getLogger(__name__)

# Cron was down, or Focus was on: a reminder this late no longer helps as a
# push. Its card is still in the app.
TOO_LATE = timedelta(hours=2)


def _budget_left(settings, now):
    """Pushes still allowed today. Alarms the phone rang count too."""
    if settings.max_push_per_day == 0:
        return True
    start, end = timing.day_bounds(now, timing.zone(settings.timezone))
    used = AssistPush.objects.filter(
        user=settings.user_id, sent_at__gte=start, sent_at__lt=end
    ).count() + AssistItem.objects.filter(
        user=settings.user_id, confirmed=True, remind_via='device',
        remind_at__gte=start, remind_at__lte=now,
    ).exclude(state='deleted').count()
    return used < settings.max_push_per_day


def _may_push(settings, now):
    """'yes', 'wait' (for now) or 'no'."""
    from accounts.user_preferences import is_notifications_muted
    from chats.utils import _user_notification_prefs

    if not settings.push_enabled or not _user_notification_prefs(
        settings.user
    ).push_notifications_enabled:
        return 'no'
    if settings.paused_until and settings.paused_until > now:
        return 'wait'
    if is_notifications_muted(settings.user_id):
        return 'wait'
    return 'yes' if _budget_left(settings, now) else 'no'


def _claim(item_id, now):
    """Decides, under lock, whether [item_id] is pushed now."""
    with transaction.atomic():
        user_id = AssistItem.objects.filter(pk=item_id).values_list('user_id', flat=True).first()
        if user_id is None:
            return None
        AssistSettings.objects.get_or_create(user_id=user_id)
        # One run at a time per person, or two could both use the last push.
        settings = (
            AssistSettings.objects.select_for_update(of=('self',))
            .select_related('user').get(user_id=user_id)
        )
        item = (
            AssistItem.objects.select_for_update(of=('self',))
            .filter(pk=item_id, state='active', push_at__lte=now)
            .select_related('contact', 'user').first()
        )
        if item is None:
            return None

        def _set(push_at, **more):
            AssistItem.objects.filter(pk=item.pk).update(push_at=push_at, **more)

        if now - item.push_at > TOO_LATE or (
            # Switched off since the card was made.
            item.engine == 'relationship' and not (
                settings.relationship
                and 'relationship' not in settings.categories_off
                and SelectedContact.objects.filter(
                    user=user_id, contact=item.contact_id, push=True, missed_calls=True
                ).exists()
            )
        ):
            _set(None)
            return None
        tz = timing.zone(settings.timezone)
        if timing.in_quiet(now, tz, settings.quiet_from, settings.quiet_to):
            _set(timing.push_time(now, now, tz, settings.quiet_from, settings.quiet_to))
            return None
        verdict = _may_push(settings, now)
        if verdict == 'wait':
            return None
        if verdict == 'no':
            _set(None)
            return None
        _, fresh = AssistPush.objects.get_or_create(
            user_id=user_id, key=f'{item.pk}:{item.push_at.isoformat()}',
            defaults={'sent_at': now},
        )
        _set(None, reminded_at=now)
        return item if fresh else None


def _send(user, title, body, kind, data=None):
    from chats.utils import create_notification

    try:
        create_notification(
            recipient=user, notification_type='system', title=title, body=body,
            data={'type': kind, **(data or {})}, send_in_app=False,
        )
    except Exception:
        logger.exception('assist: push to %s failed', user.pk)


def _push_item(item):
    data = {'item_id': str(item.pk), 'private': '1' if item.sensitive else '0'}
    if item.reason == MISSED_CALLS:
        name = hub.contact_name(item.contact)
        data['contact_id'] = str(item.contact_id)
        # Where a tap leads: the chat the calls came from.
        chat_id = Call.objects.filter(
            caller=item.contact_id, callee=item.user_id, is_group=False
        ).order_by('-started_at').values_list('conversation_id', flat=True).first()
        data['conversation_id'] = str(chat_id or '')
        _send(item.user, f'Call {name} back?', why(item, name), 'assist_reconnect', data)
        return
    # The server cannot read what it is about. For items that aren't private
    # the app may fill in the words, which it has on the phone.
    body = 'You have a private reminder' if item.sensitive else 'You have a reminder'
    _send(item.user, 'EXI', body, 'assist_reminder', data)


def send_due(now=None):
    now = now or timezone.now()
    due = list(
        AssistItem.objects.filter(push_at__lte=now, state='active')
        .values_list('id', 'category', 'push_at').order_by('push_at')[:1000]
    )
    # What matters most gets the day's last push.
    due.sort(key=lambda d: (-CATEGORIES[d[1]].weight, d[2]))
    sent = 0
    for item_id, _, _ in due:
        try:
            item = _claim(item_id, now)
        except Exception:
            logger.exception('assist: reminder %s not handled', item_id)
            continue
        if item is not None:
            _push_item(item)
            sent += 1
    return sent


def _claim_digest(settings_id, now):
    with transaction.atomic():
        s = (
            AssistSettings.objects.select_for_update(of=('self',))
            .select_related('user').get(pk=settings_id)
        )
        tz = timing.zone(s.timezone)
        today = now.astimezone(tz).date()
        at = datetime.combine(today, s.digest_at, tzinfo=tz)
        if s.last_digest_on == today or not at <= now < at + TOO_LATE:
            return None
        if timing.in_quiet(now, tz, s.quiet_from, s.quiet_to):
            return None
        verdict = _may_push(s, now)
        if verdict == 'wait':
            return None
        s.last_digest_on = today
        s.save(update_fields=['last_digest_on'])
        if verdict == 'no':
            return None
        count = hub.digest(s.user, now)['count']
        if not count:
            return None
        AssistPush.objects.get_or_create(
            user=s.user, key=f'digest:{today}', defaults={'sent_at': now}
        )
        return s.user, count


def send_digests(now=None):
    now = now or timezone.now()
    sent = 0
    for pk in AssistSettings.objects.filter(
        digest_push=True, push_enabled=True
    ).values_list('pk', flat=True):
        try:
            claimed = _claim_digest(pk, now)
        except Exception:
            logger.exception('assist: digest %s not handled', pk)
            continue
        if claimed:
            user, count = claimed
            things = '1 thing' if count == 1 else f'{count} things'
            _send(user, 'Your morning summary', f'{things} to look at in EXI.', 'assist_digest')
            sent += 1
    return sent


def housekeeping(now=None):
    relationships.refresh_everyone(now)
    return services.purge(now)
