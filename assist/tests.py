import base64
import json
from datetime import datetime, time, timedelta, timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import BlockedUser
from chats.models import Call
from chats.tests import _chat, _token, _user

from . import dispatch, relationships, services, timing
from .models import AssistItem, AssistPush, AssistSettings, SelectedContact

IST = ZoneInfo('Asia/Kolkata')
CIPHER = base64.b64encode(b'x' * 60).decode()
CIPHER_2 = base64.b64encode(b'y' * 60).decode()
KEY = 'ab' * 32


def ist(*args):
    return datetime(*args, tzinfo=IST)


class TimingTests(SimpleTestCase):
    quiet = (time(22), time(8))

    def test_quiet_hours_move_a_push_to_just_before_them(self):
        now = ist(2026, 12, 20, 12)
        early = ist(2026, 12, 20, 21, 30)
        self.assertEqual(timing.push_time(ist(2026, 12, 20, 23), now, IST, *self.quiet), early)
        self.assertEqual(timing.push_time(ist(2026, 12, 21, 5), now, IST, *self.quiet), early)
        day = ist(2026, 12, 21, 9)
        self.assertEqual(timing.push_time(day, now, IST, *self.quiet), day)

    def test_once_they_have_started_it_waits_for_the_end(self):
        for now in (ist(2026, 12, 20, 23), ist(2026, 12, 21, 2)):
            self.assertEqual(
                timing.push_time(ist(2026, 12, 21, 5), now, IST, *self.quiet),
                ist(2026, 12, 21, 8),
            )

    def test_same_day_window_and_no_window(self):
        now = ist(2026, 12, 20, 12)
        self.assertEqual(
            timing.push_time(ist(2026, 12, 20, 14), now, IST, time(13), time(15)),
            ist(2026, 12, 20, 12, 30),
        )
        at = ist(2026, 12, 20, 3)
        self.assertEqual(timing.push_time(at, now, IST, time(8), time(8)), at)

    def test_repeats_do_not_drift(self):
        start = ist(2026, 1, 31, 9)
        seen, at = [], start
        for _ in range(3):
            at = timing.next_occurrence(start, 'monthly', at, IST)
            seen.append(at.astimezone(IST).date().isoformat())
        self.assertEqual(seen, ['2026-02-28', '2026-03-31', '2026-04-30'])
        self.assertEqual(
            timing.next_occurrence(ist(2024, 2, 29, 9), 'yearly', ist(2026, 12, 1), IST),
            ist(2027, 2, 28, 9),
        )
        # 9 am stays 9 am through a clock change.
        ny = ZoneInfo('America/New_York')
        nxt = timing.next_occurrence(
            datetime(2026, 3, 1, 9, tzinfo=ny), 'weekly', datetime(2026, 3, 2, tzinfo=ny), ny
        )
        self.assertEqual(nxt.astimezone(ny).hour, 9)

    def test_next_occurrence_is_the_first_one_after(self):
        start = ist(2026, 1, 5, 9)
        for repeat in ('daily', 'weekly', 'monthly', 'yearly'):
            after = start
            for _ in range(40):
                nxt = timing.next_occurrence(start, repeat, after, IST)
                self.assertGreater(nxt, after)
                # Asked from just before it, the answer is the same one.
                self.assertEqual(
                    timing.next_occurrence(start, repeat, nxt - timedelta(seconds=1), IST), nxt
                )
                after = nxt


@override_settings(SECURE_SSL_REDIRECT=False)
class AssistCase(APITestCase):
    def setUp(self):
        cache.clear()
        self.me, self.mom, self.stranger = _user('me'), _user('mom'), _user('stranger')
        self.mom.display_name = 'Amma'
        self.mom.save()
        self.chat = _chat(self.me, self.mom)
        self.login(self.me)
        self.settings_row = services.settings_for(self.me)
        self.set(sync_enabled=True, quiet_from=time(0), quiet_to=time(0))
        # Noon in India, so "today" never depends on when the tests run.
        self.noon = timezone.now().astimezone(IST).replace(
            hour=12, minute=0, second=0, microsecond=0
        ).astimezone(dt_timezone.utc)

    def login(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {_token(user)}')

    def set(self, **fields):
        AssistSettings.objects.filter(user=self.me).update(**fields)

    def post(self, path, body=None):
        return self.client.post(f'/api/assist/{path}', body or {}, format='json')

    def body(self, **over):
        return {
            'engine': 'promise', 'category': 'promise', 'reason': 'promise_made',
            'payload': CIPHER, 'confidence': 90, 'confirmed': True,
            'due_at': (timezone.now() + timedelta(hours=3)).isoformat(), **over,
        }

    def add(self, **over):
        res = self.post('items/', self.body(**over))
        self.assertIn(res.status_code, (200, 201), res.content)
        return res.json()

    def act(self, item_id, action, **params):
        return self.post(f'items/{item_id}/action/', {'action': action, **params})

    def hub(self):
        return self.client.get('/api/assist/hub/').json()


class SavingTests(AssistCase):
    def test_nothing_is_kept_without_consent(self):
        self.set(sync_enabled=False)
        self.assertEqual(self.post('items/', self.body()).status_code, 403)
        self.assertEqual(AssistItem.objects.count(), 0)

    def test_readable_words_are_refused(self):
        for bad in ('Call Mom tonight', base64.b64encode(b'Call Mom').decode()):
            self.assertEqual(self.post('items/', self.body(payload=bad)).status_code, 400, bad)
        for field, bad in (('dedupe_key', 'call mom'), ('reason', 'She asked me to')):
            self.assertEqual(self.post('items/', self.body(**{field: bad})).status_code, 400)

    def test_confidence_decides(self):
        got = [
            self.add(confirmed=False, confidence=c)['decision'] for c in (95, 70, 30)
        ]
        self.assertEqual(got, ['active', 'suggested', 'quiet'])
        page = self.hub()
        self.assertEqual(len(page['should_i_remind']), 1)
        self.assertEqual(AssistItem.objects.count(), 2)

    def test_one_event_is_one_item(self):
        first = self.add(dedupe_key=KEY)['item']
        later = (timezone.now() + timedelta(days=2)).isoformat()
        again = self.add(dedupe_key=KEY, engine='silent', due_at=later, payload=CIPHER_2)
        self.assertEqual(again['decision'], 'updated')
        self.assertEqual(again['item']['id'], first['id'])
        self.assertEqual(AssistItem.objects.count(), 1)
        self.assertEqual(AssistItem.objects.get().due_at.isoformat(), later)

    def test_two_engines_reading_one_message_make_one_item(self):
        msg = '7a7c0503-f837-4472-b66d-2b820541577c'
        due = (timezone.now() + timedelta(hours=5)).isoformat()
        where = {'conversation_id': str(self.chat.id), 'message_id': msg, 'due_at': due}
        self.add(**where, dedupe_key=KEY)
        self.add(**where, dedupe_key='cd' * 32, engine='silent', category='travel',
                 reason='departure')
        self.assertEqual(AssistItem.objects.count(), 1)

    def test_a_guess_never_touches_a_confirmed_reminder(self):
        self.add(dedupe_key=KEY)
        before = AssistItem.objects.get()
        later = (timezone.now() + timedelta(days=2)).isoformat()
        res = self.add(
            dedupe_key=KEY, confirmed=False, confidence=60, due_at=later, payload=CIPHER_2
        )
        self.assertEqual(res['decision'], 'unchanged')
        # A clear one moves the date, and leaves their own words alone.
        self.add(dedupe_key=KEY, confirmed=False, confidence=95, due_at=later, payload=CIPHER_2)
        after = AssistItem.objects.get()
        self.assertEqual((after.payload, after.confirmed), (before.payload, True))
        self.assertGreater(after.due_at, before.due_at)

    def test_offline_queue_is_idempotent_and_survives_a_bad_record(self):
        batch = {'items': [self.body(client_id='a'), self.body(payload='no'), self.body(client_id='b')]}
        res = self.post('items/', batch).json()['results']
        self.assertEqual([r['decision'] for r in res], ['active', 'invalid', 'active'])
        self.act(res[0]['item']['id'], 'complete')
        self.post('items/', batch)
        self.assertEqual(AssistItem.objects.count(), 2)
        self.assertEqual(AssistItem.objects.get(client_id='a').state, 'done')

    def test_other_peoples_chats_and_contacts_are_not_found(self):
        theirs = _chat(self.mom, self.stranger)
        for extra in ({'conversation_id': str(theirs.id)}, {'contact_id': self.stranger.id}):
            self.assertEqual(self.post('items/', self.body(**extra)).status_code, 400)

    def test_health_and_money_are_always_private(self):
        self.assertTrue(self.add(category='health', sensitive=False)['item']['sensitive'])


class ActionTests(AssistCase):
    def test_asked_once(self):
        item = self.add(confirmed=False, confidence=60, dedupe_key=KEY)['item']
        self.act(item['id'], 'decline')
        self.assertEqual(
            self.add(confirmed=False, confidence=95, dedupe_key=KEY)['decision'], 'quiet'
        )
        # Asking for it themselves still works.
        self.assertEqual(self.add(dedupe_key=KEY)['decision'], 'active')

    def test_confirm(self):
        item = self.add(confirmed=False, confidence=60)['item']
        got = self.act(item['id'], 'confirm').json()
        self.assertEqual((got['state'], got['confirmed']), ('active', True))

    def test_disable_similar_and_undo(self):
        item = self.add(confirmed=False, confidence=95)['item']
        self.act(item['id'], 'disable_similar')
        self.assertEqual(self.add(confirmed=False, confidence=95)['decision'], 'quiet')
        muted = self.client.get('/api/assist/controls/muted/').json()['muted']
        self.client.delete(f"/api/assist/controls/muted/{muted[0]['id']}/")
        self.assertEqual(self.add(confirmed=False, confidence=95)['decision'], 'active')

    def test_dismissals_raise_the_bar(self):
        for _ in range(3):
            self.act(self.add(confirmed=False, confidence=95)['item']['id'], 'dismiss')
        self.assertEqual(self.add(confirmed=False, confidence=60)['decision'], 'quiet')

    def test_retry_is_fine_but_a_closed_card_stays_closed(self):
        item = self.add()['item']
        self.assertEqual(self.act(item['id'], 'complete').status_code, 200)
        self.assertEqual(self.act(item['id'], 'complete').status_code, 200)
        self.assertEqual(self.act(item['id'], 'snooze').status_code, 409)

    def test_stale_version_is_refused_with_the_current_item(self):
        item = self.add()['item']
        url = f"/api/assist/items/{item['id']}/"
        ok = self.client.patch(url, {'payload': CIPHER_2, 'version': 1}, format='json')
        self.assertEqual(ok.status_code, 200)
        late = self.client.patch(url, {'payload': CIPHER, 'version': 1}, format='json')
        self.assertEqual(late.status_code, 409)
        self.assertEqual(late.json()['item']['payload'], CIPHER_2)

    def test_snooze_hides_until_then(self):
        item = self.add()['item']
        self.assertEqual(len(self.hub()['noticed']), 1)
        self.act(item['id'], 'snooze', minutes=30)
        self.assertEqual(self.hub()['noticed'], [])

    def test_completing_a_repeat_moves_it_on(self):
        due = timezone.now() + timedelta(hours=1)
        item = self.add(repeat='weekly', due_at=due.isoformat(), category='money')['item']
        got = self.act(item['id'], 'complete').json()
        self.assertEqual(got['state'], 'active')
        self.assertEqual(AssistItem.objects.get().due_at, due + timedelta(days=7))

    def test_delete_leaves_an_empty_tombstone_for_other_phones(self):
        cursor = self.client.get('/api/assist/items/').json()['cursor']
        item = self.add(contact_id=self.mom.id, conversation_id=str(self.chat.id))['item']
        self.assertEqual(
            self.client.delete(f"/api/assist/items/{item['id']}/").status_code, 204
        )
        got = self.client.get(f'/api/assist/items/?cursor={cursor}').json()['items']
        self.assertEqual([(i['state'], i['payload'], i['source']) for i in got],
                         [('deleted', '', None)])

    def test_someone_else_cannot_touch_it(self):
        item = self.add()['item']
        self.login(self.mom)
        url = f"/api/assist/items/{item['id']}/"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertEqual(self.act(item['id'], 'complete').status_code, 404)


class SyncTests(AssistCase):
    def test_pages_reach_everything_once(self):
        with mock.patch('assist.views.PAGE', 2):
            for _ in range(5):
                self.add()
            AssistItem.objects.update(updated_at=self.noon)  # ties must not loop
            seen, cursor, more = [], '', True
            while more:
                got = self.client.get(f'/api/assist/items/?cursor={cursor}').json()
                seen += [i['id'] for i in got['items']]
                cursor, more = got['cursor'], got['has_more']
        self.assertEqual((len(seen), len(set(seen))), (5, 5))

    def test_too_old_or_broken_cursor_starts_over(self):
        self.add()
        for raw in ('junk', '1_00000000-0000-0000-0000-000000000000'):
            got = self.client.get(f'/api/assist/items/?cursor={raw}').json()
            self.assertTrue(got['reset'])
            self.assertEqual(len(got['items']), 1)


class HubTests(AssistCase):
    def build(self, now=None):
        from .hub import build

        return build(self.me, now or self.noon)

    def make(self, **f):
        return AssistItem.objects.create(**{
            'user': self.me, 'engine': 'promise', 'category': 'promise',
            'reason': 'promise_made', 'confirmed': True, 'payload': CIPHER, **f,
        })

    def test_at_most_three_most_pressing_first(self):
        far = self.make(category='home', due_at=self.noon + timedelta(days=2))
        flight = self.make(category='travel', due_at=self.noon + timedelta(hours=2))
        for h in (3, 4, 5):
            self.make(due_at=self.noon + timedelta(hours=h))
        page = self.build()
        ids = [c['id'] for c in page['noticed']]
        self.assertEqual((len(ids), ids[0]), (3, str(flight.id)))
        self.assertNotIn(str(far.id), ids)
        self.assertEqual(page['more_noticed'], 2)

    def test_today_coming_up_and_waiting_on(self):
        self.make(due_at=self.noon + timedelta(hours=3))
        self.make(category='document', due_at=self.noon + timedelta(days=20))
        self.make(category='document', due_at=self.noon + timedelta(days=60))
        self.make(direction='waiting', due_at=self.noon + timedelta(days=1))
        page = self.build()
        self.assertEqual(
            [len(page[k]) for k in ('today', 'coming_up', 'waiting_on', 'noticed')], [1, 1, 1, 2]
        )

    def test_clashing_appointments_are_flagged(self):
        a = self.make(category='appointment', due_exact=True, due_at=self.noon + timedelta(hours=2))
        self.make(category='travel', due_exact=True,
                  due_at=self.noon + timedelta(hours=2, minutes=10))
        today = {c['id']: c for c in self.build()['today']}
        self.assertEqual(len(today[str(a.id)]['clashes_with']), 1)

    def test_switched_off_category_hides_guesses_only(self):
        self.make(due_at=self.noon + timedelta(hours=1))
        self.make(due_at=self.noon + timedelta(hours=1), confirmed=False)
        self.set(categories_off=['promise'])
        self.assertEqual(len(self.build()['today']), 1)

    def test_digest_endpoint(self):
        self.add()
        self.assertEqual(self.client.get('/api/assist/digest/').json()['count'], 1)


class ConsentTests(AssistCase):
    def controls(self, **body):
        return self.client.patch('/api/assist/controls/', body, format='json')

    def test_turning_sync_off_deletes_records(self):
        self.add()
        res = self.controls(sync_enabled=False)
        self.assertEqual(res.json()['records_removed'], 1)
        self.assertFalse(self.client.get('/api/assist/controls/').json()['sync_enabled'])
        self.assertEqual(AssistItem.objects.count(), 0)

    def test_chat_switched_off(self):
        self.add(conversation_id=str(self.chat.id))
        url = f'/api/assist/controls/chats/{self.chat.id}/'
        self.assertEqual(
            self.client.put(url, {'enabled': False}, format='json').json()['records_removed'], 1
        )
        self.assertEqual(
            self.post('items/', self.body(conversation_id=str(self.chat.id))).status_code, 403
        )
        self.assertEqual(self.client.get('/api/assist/data/').json()['items'], [])
        self.client.put(url, {'enabled': True}, format='json')
        self.add(conversation_id=str(self.chat.id))

    def test_bad_settings(self):
        for bad in ({'timezone': 'Mars/One'}, {'max_push_per_day': 99}, {'categories_off': ['x']}):
            self.assertEqual(self.controls(**bad).status_code, 400, bad)

    def test_new_quiet_hours_move_waiting_pushes(self):
        self.add(remind_via='server', due_at=(self.noon + timedelta(days=1)).isoformat())
        self.controls(quiet_from='11:00', quiet_to='13:00')
        self.assertEqual(
            AssistItem.objects.get().push_at, self.noon + timedelta(days=1) - timedelta(minutes=90)
        )

    def test_forget_everything(self):
        self.add()
        SelectedContact.objects.create(user=self.me, contact=self.mom)
        self.assertEqual(self.client.delete('/api/assist/data/').status_code, 204)
        for model in (AssistItem, SelectedContact, AssistSettings):
            self.assertFalse(model.objects.filter(user=self.me).exists())

    def test_needs_login(self):
        self.client.credentials()
        for path in ('hub/', 'items/', 'controls/', 'data/', 'contacts/'):
            self.assertEqual(self.client.get(f'/api/assist/{path}').status_code, 401, path)


class RelationshipTests(AssistCase):
    def setUp(self):
        super().setUp()
        self.sc = SelectedContact.objects.create(user=self.me, contact=self.mom, label='parent')
        SelectedContact.objects.update(created_at=timezone.now() - timedelta(days=60))
        self.sc.refresh_from_db()

    def call(self, caller, callee, status, ago=timedelta(0), answered=False):
        with self.captureOnCommitCallbacks(execute=True):
            call = Call.objects.create(
                conversation=self.chat, caller=caller, callee=callee, call_type='voice'
            )
            at = timezone.now() - ago
            Call.objects.filter(pk=call.pk).update(started_at=at)
            call.status, call.ended_at = status, at
            call.answered_at = at if answered else None
            call.save(update_fields=['status', 'ended_at', 'answered_at'])
        return call

    def open(self):
        return AssistItem.objects.filter(user=self.me, engine='relationship', state='active')

    def miss(self, n=1):
        for _ in range(n):
            self.call(self.mom, self.me, 'missed')

    def test_two_missed_calls_make_one_card(self):
        self.miss()
        self.assertFalse(self.open().exists())
        self.call(self.mom, self.me, 'cancelled')
        self.miss()
        item = self.open().get()
        self.assertEqual(item.facts['missed_count'], 3)
        card = self.hub()['noticed'][0]
        self.assertEqual(card['why'], 'Amma called 3 times on EXI and you have not spoken since.')
        self.assertEqual(card['contact']['label'], 'parent')
        # Mom did not choose me: nothing for her.
        self.assertFalse(AssistItem.objects.filter(user=self.mom).exists())

    def test_calling_back_closes_it(self):
        self.miss(2)
        self.call(self.me, self.mom, 'cancelled')
        self.assertFalse(self.open().exists())
        self.miss()
        self.assertFalse(self.open().exists())

    def test_people_not_chosen_are_never_looked_at(self):
        _chat(self.me, self.stranger)
        for _ in range(3):
            self.call(self.stranger, self.me, 'missed')
        self.assertFalse(self.open().exists())

    def test_dismissed_only_new_calls_count(self):
        self.miss(2)
        self.act(self.open().get().id, 'dismiss')
        self.miss()
        self.assertFalse(self.open().exists())
        self.miss()
        self.assertTrue(self.open().exists())

    def test_never_suggest(self):
        self.miss(2)
        self.act(self.open().get().id, 'never_suggest')
        self.miss(3)
        self.assertFalse(self.open().exists())

    def test_blocked(self):
        BlockedUser.objects.create(blocker=self.me, blocked=self.mom)
        self.miss(2)
        self.assertFalse(self.open().exists())

    def test_gap_only_when_asked_and_called_another_way(self):
        relationships.refresh(self.sc)
        self.assertFalse(self.open().exists())
        self.client.patch(
            f'/api/assist/contacts/{self.sc.pk}/', {'interval_days': 7}, format='json'
        )
        item = self.open().get()
        self.assertEqual((item.reason, item.push_at), ('contact_gap', None))
        self.assertIn('EXI has not seen a call with Amma', self.hub()['noticed'][0]['why'])
        self.act(item.id, 'called_another_way')
        self.sc.refresh_from_db()
        relationships.refresh(self.sc)
        self.assertFalse(self.open().exists())
        relationships.refresh(self.sc, timezone.now() + timedelta(days=8))
        self.assertTrue(self.open().exists())

    def test_an_answered_call_keeps_the_promise_to_call(self):
        common = {'reason': 'call_promise', 'contact_id': self.mom.id}
        kept = self.add(**common)['item']['id']
        sunday = self.add(
            **common, due_at=(timezone.now() + timedelta(days=4)).isoformat()
        )['item']['id']
        self.call(self.me, self.mom, 'missed')
        self.assertEqual(AssistItem.objects.get(id=kept).state, 'active')
        self.call(self.me, self.mom, 'ended', answered=True)
        self.assertEqual(AssistItem.objects.get(id=kept).state, 'done')
        self.assertEqual(AssistItem.objects.get(id=sunday).state, 'active')

    def test_a_failure_here_never_breaks_a_call(self):
        with mock.patch('assist.relationships.on_call', side_effect=RuntimeError), \
                self.assertLogs('assist.signals', 'ERROR'):
            self.assertEqual(self.call(self.mom, self.me, 'missed').status, 'missed')

    def test_contacts_api(self):
        bad = self.post('contacts/', {'contact_id': self.stranger.id})
        self.assertEqual(bad.status_code, 400)
        again = self.post('contacts/', {'contact_id': self.mom.id, 'push': True})
        self.assertEqual((again.status_code, again.json()['label']), (200, 'parent'))
        self.miss(2)
        self.client.delete(f'/api/assist/contacts/{self.sc.pk}/')
        self.assertFalse(self.open().exists())
        self.assertFalse(SelectedContact.objects.exists())

    def test_missed_call_push_is_opt_in_and_single(self):
        with mock.patch('chats.utils.send_push_to_user') as push:
            self.miss(2)
            dispatch.send_due()
            push.assert_not_called()
            SelectedContact.objects.update(push=True)
            self.act(self.open().get().id, 'dismiss')
            self.miss(2)
            dispatch.send_due()
            self.miss(2)
            dispatch.send_due()
            self.assertEqual(push.call_count, 1)
            self.assertEqual(push.call_args.args[1], 'Call Amma back?')
            self.assertEqual(
                push.call_args.kwargs['data']['conversation_id'], str(self.chat.id)
            )

    def test_switching_off_stops_a_waiting_push(self):
        SelectedContact.objects.update(push=True)
        self.miss(2)
        self.set(relationship=False)
        with mock.patch('chats.utils.send_push_to_user') as push:
            dispatch.send_due()
        push.assert_not_called()


class PushTests(AssistCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch('chats.utils.send_push_to_user')
        self.push = patch.start()
        self.addCleanup(patch.stop)

    def due(self, at=None, **f):
        at = at or self.noon
        return AssistItem.objects.create(**{
            'user': self.me, 'engine': 'promise', 'category': 'promise',
            'reason': 'promise_made', 'confirmed': True, 'payload': CIPHER,
            'remind_via': 'server', 'due_at': at, 'remind_at': at, 'push_at': at, **f,
        })

    def test_sent_once_without_details(self):
        self.due(sensitive=True, category='health')
        dispatch.send_due(self.noon)
        dispatch.send_due(self.noon + timedelta(minutes=1))
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.push.call_args.args[1:3], ('EXI', 'You have a private reminder'))
        self.assertNotIn(CIPHER, json.dumps(self.push.call_args.kwargs))

    def test_phone_alarms_and_unconfirmed_are_never_pushed(self):
        soon = (timezone.now() + timedelta(minutes=1)).isoformat()
        self.add(due_at=soon)
        self.add(due_at=soon, confirmed=False, remind_via='server')
        dispatch.send_due(timezone.now() + timedelta(minutes=2))
        self.push.assert_not_called()

    def test_daily_limit_counts_phone_alarms_and_keeps_the_weightiest(self):
        self.set(max_push_per_day=2)
        self.due(remind_via='device', push_at=None)
        self.due()
        flight = self.due(category='travel')
        dispatch.send_due(self.noon)
        self.assertEqual(self.push.call_count, 1)
        self.assertTrue(AssistPush.objects.get().key.startswith(str(flight.id)))
        self.due(at=self.noon + timedelta(days=1))
        dispatch.send_due(self.noon + timedelta(days=1))
        self.assertEqual(self.push.call_count, 2)

    def test_zero_is_no_limit(self):
        self.set(max_push_per_day=0)
        for _ in range(5):
            self.due()
        self.assertEqual(dispatch.send_due(self.noon), 5)

    def test_quiet_hours_hold_it(self):
        self.set(quiet_from=time(11), quiet_to=time(13))
        item = self.due()
        dispatch.send_due(self.noon)
        self.push.assert_not_called()
        item.refresh_from_db()
        self.assertEqual(item.push_at, self.noon + timedelta(hours=1))
        dispatch.send_due(item.push_at)
        self.assertEqual(self.push.call_count, 1)

    def test_focus_waits_and_a_late_one_is_dropped(self):
        self.set(paused_until=self.noon + timedelta(hours=1))
        self.due()
        dispatch.send_due(self.noon)
        self.push.assert_not_called()
        dispatch.send_due(self.noon + timedelta(hours=1))
        self.assertEqual(self.push.call_count, 1)
        self.due()
        dispatch.send_due(self.noon + timedelta(hours=3))
        self.assertEqual(self.push.call_count, 1)

    def test_rescheduling_rings_again(self):
        item = self.due()
        dispatch.send_due(self.noon)
        tomorrow = self.noon + timedelta(days=1)
        services.act(self.me, item.id, 'reschedule', {'due_at': tomorrow}, now=self.noon)
        dispatch.send_due(tomorrow)
        self.assertEqual(self.push.call_count, 2)

    def test_digest_is_opt_in_and_once_a_day(self):
        self.due(remind_via='device', push_at=None, at=self.noon + timedelta(hours=4))
        morning = self.noon - timedelta(hours=4)
        self.assertEqual(dispatch.send_digests(morning), 0)
        self.set(digest_push=True)
        self.assertEqual(dispatch.send_digests(morning), 1)
        self.assertEqual(dispatch.send_digests(morning + timedelta(minutes=5)), 0)
        self.assertEqual(dispatch.send_digests(morning + timedelta(days=1)), 1)

    def test_command_and_purge(self):
        old = self.due(state='done', push_at=None, closed_at=self.noon - timedelta(days=31))
        call_command('run_assist', stdout=mock.MagicMock())
        self.assertFalse(AssistItem.objects.filter(id=old.id).exists())
