"""
I Noticed's judgement: what to do with a detection, and which cards come
first. Pure functions over an item and what the person did with similar ones.
"""
from datetime import timedelta

from .catalog import CATEGORIES

CLEAR = 85      # sure enough to show as a card
UNCERTAIN = 50  # below this: say nothing
MIN_SCORE = 35
MAX_NOTICED = 3


def annoyance(pref):
    """Net dismissals of similar cards."""
    return max(0, pref.dismissed - pref.acted) if pref else 0


def decide(confidence, confirmed, similar=None):
    """'active', 'suggested' ("Should I remind you?") or 'quiet'.

    Each dismissal of similar cards raises the bar a detection must clear.
    """
    if confirmed:
        return 'active'
    bar = min(CLEAR, UNCERTAIN + 5 * annoyance(similar))
    if confidence < bar:
        return 'quiet'
    return 'active' if confidence >= CLEAR else 'suggested'


def urgency(item, now):
    """0..1, or None when it is too early to bring up."""
    if item.due_at is None:
        return 0.8 if item.engine == 'relationship' else 0.35
    left = item.due_at - now
    if left < timedelta(0):
        # Overdue matters most at first, then fades instead of nagging.
        return max(0.3, 1 - 0.1 * (-left).days)
    horizon = CATEGORIES[item.category].horizon
    if left > horizon:
        return None
    return 1 - 0.7 * (left / horizon)


def score(item, now, similar=None):
    """0..100, or None when the card should stay quiet."""
    u = urgency(item, now)
    if u is None:
        return None
    if item.direction == 'waiting' and (item.due_at is None or item.due_at > now):
        return None  # Nothing for this person to do yet.
    total = 100 * (
        0.45 * u
        + 0.30 * CATEGORIES[item.category].weight
        + 0.15 * item.confidence / 100
        + 0.10 * (1 if item.contact_id else 0)
    )
    if not item.confirmed:
        # What they asked for is never buried because of what they dismissed.
        total -= min(40, 8 * annoyance(similar))
    return round(total) if total >= MIN_SCORE else None
