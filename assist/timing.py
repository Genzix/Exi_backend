"""Local days, quiet hours and repeats. Pure functions, no database."""
import calendar
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

UTC = dt_timezone.utc
# A reminder that would fall in quiet hours comes this long before they start.
BEFORE_QUIET = timedelta(minutes=30)


def zone(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo('UTC')


def day_bounds(now, tz):
    """Start and end (exclusive) of [now]'s local day."""
    today = now.astimezone(tz).date()
    start = datetime.combine(today, time.min, tzinfo=tz)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


def in_quiet(at, tz, start, end):
    if start == end:
        return False
    t = at.astimezone(tz).time().replace(tzinfo=None)
    return start <= t < end if start < end else t >= start or t < end


def push_time(at, now, tz, start, end):
    """When to really push something meant for [at].

    Outside quiet hours: then. Inside: shortly before they start, so it is
    never late; if that moment has passed, when they end.
    """
    if not in_quiet(at, tz, start, end):
        return at
    local = at.astimezone(tz)
    t = local.time().replace(tzinfo=None)
    overnight = start > end
    began = local.date() - timedelta(days=1 if overnight and t < end else 0)
    early = (datetime.combine(began, start, tzinfo=tz) - BEFORE_QUIET).astimezone(UTC)
    if early > now and not in_quiet(early, tz, start, end):
        return early
    ends = local.date() + timedelta(days=1 if overnight and t >= start else 0)
    return datetime.combine(ends, end, tzinfo=tz).astimezone(UTC)


def _occurrence(first, repeat, n):
    if repeat == 'daily':
        return first + timedelta(days=n)
    if repeat == 'weekly':
        return first + timedelta(weeks=n)
    months = first.month - 1 + n * (12 if repeat == 'yearly' else 1)
    year, month = first.year + months // 12, months % 12 + 1
    day = min(first.day, calendar.monthrange(year, month)[1])
    return first.replace(year=year, month=month, day=day)


def next_occurrence(series_start, repeat, after, tz):
    """First occurrence strictly after [after]. Steps from the series start
    on the local calendar, so neither February nor a clock change drifts it."""
    first = series_start.astimezone(tz)
    days = max(0, (after - series_start).days)
    n = max(0, days // {'daily': 1, 'weekly': 7, 'monthly': 31, 'yearly': 366}[repeat] - 1)
    while True:
        at = _occurrence(first, repeat, n).astimezone(UTC)
        if at > after:
            return at
        n += 1
