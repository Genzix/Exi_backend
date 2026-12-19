"""
The vocabulary of the AI Assist Hub: categories, reasons and card actions.

Reasons are codes, never free text: the phone must not be able to put words
from a chat into a readable field by accident. `why()` turns them into the
line shown on a card.
"""
from collections import namedtuple
from datetime import timedelta

ENGINES = (
    ('promise', 'Promise Keeper'),
    ('relationship', 'Relationship Intelligence'),
    ('silent', 'Silent Helper'),
)

# weight: how much it matters when missed (0..1).
# horizon: how long before it is due "I Noticed" starts to show it.
# sensitive: health and money never show details on a lock screen.
Category = namedtuple('Category', 'label area weight horizon sensitive')

CATEGORIES = {
    'promise': Category('Promises', 'tasks', 0.8, timedelta(days=1), False),
    'appointment': Category('Appointments', 'tasks', 0.9, timedelta(days=2), False),
    'travel': Category('Travel', 'tasks', 1.0, timedelta(days=3), False),
    'health': Category('Health', 'health', 1.0, timedelta(days=3), True),
    'money': Category('Bills and renewals', 'money_documents', 0.9, timedelta(days=7), True),
    'document': Category('Documents', 'money_documents', 0.8, timedelta(days=30), False),
    'home': Category('Home and orders', 'home_orders', 0.5, timedelta(days=3), False),
    'work': Category('Work', 'work', 0.7, timedelta(days=2), False),
    'relationship': Category('Stay connected', 'family', 0.7, timedelta(days=1), False),
    'occasion': Category('Birthdays and anniversaries', 'family', 0.6, timedelta(days=7), False),
}

# Reasons only the server sets, from EXI calls.
MISSED_CALLS = 'missed_calls'
CONTACT_GAP = 'contact_gap'

#: A promise to call someone: an answered EXI call with them completes it.
CALL_PROMISE = 'call_promise'

REASONS = {
    'promise_made': 'You said you would do this.',
    CALL_PROMISE: 'You said you would call.',
    'request_received': 'You were asked to do this.',
    'appointment': 'You have an appointment.',
    'departure': 'You have a trip coming up.',
    'payment_due': 'A payment is due.',
    'renewal_due': 'A renewal is coming up.',
    'expiry': 'Something is about to expire.',
    'follow_up': 'A follow-up is due.',
    'refill': 'A refill is due.',
    'occasion': 'You saved this date.',
    'waiting_on': 'Someone said they would do this for you.',
    'manual': 'You added this.',
}
CLIENT_REASONS = tuple(REASONS)


def why(item, name=''):
    """Why this card is here. States what EXI saw, never what it might mean
    about the two people."""
    who = name or 'This contact'
    if item.reason == MISSED_CALLS:
        n = item.facts.get('missed_count', 1)
        times = 'once' if n == 1 else 'twice' if n == 2 else f'{n} times'
        return f'{who} called {times} on EXI and you have not spoken since.'
    if item.reason == CONTACT_GAP:
        days = item.facts.get('interval_days', 0)
        every = 'every day' if days == 1 else f'every {days} days'
        return f'You asked to stay in touch {every}. EXI has not seen a call with {who}.'
    return REASONS.get(item.reason, '')


def actions_for(item):
    if not item.is_open:
        return []
    if item.state == 'suggested':
        return ['confirm', 'decline', 'never_suggest', 'disable_similar']
    if item.engine == 'relationship':
        acts = ['call', 'snooze', 'dismiss', 'never_suggest']
        if item.reason == CONTACT_GAP:
            acts.insert(1, 'called_another_way')
        return acts
    acts = ['complete', 'edit', 'reschedule', 'snooze', 'dismiss']
    if not item.confirmed:
        acts = ['confirm', *acts, 'never_suggest', 'disable_similar']
    elif item.engine == 'silent':
        acts.append('disable_similar')
    return acts
