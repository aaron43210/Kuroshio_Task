# Time Helpers (UTC storage, local-day logic, 10-minute grid, named periods)
#
# Rule used everywhere: timestamps are stored in UTC; a "day" is a local Asia/Dubai day;
# a range is half-open [start, end): start included, end excluded.

import datetime

UTC = datetime.UTC
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=UTC)
PERIOD_NAMES = ['last_10_minutes', 'last_hour', 'today', 'yesterday', 'this_week', 'last_week', 'this_month',
                'last_month', 'this_year', 'last_year', 'last_7_days', 'last_30_days', 'all']


def parse_ts(text):
    """Purpose: read a meter timestamp, which must carry its time zone.
    Arguments: text - ISO 8601 string, e.g. '2026-11-20T08:00:00+04:00' or '...Z'.
    Returns: timezone-aware datetime in UTC.
    Assumption: a timestamp without a zone is refused (we cannot guess the meter's clock)."""
    if not isinstance(text, str):
        raise ValueError('timestamp must be a string')
    value = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('timestamp has no time zone')
    return value.astimezone(UTC)


def parse_user_time(text, tz, is_end=False):
    """Purpose: read a time typed by a person or an LLM.
    Arguments: text - 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM' (local time if no zone);
               tz - plant ZoneInfo; is_end - True when this is the end of a range.
    Returns: aware UTC datetime.
    Assumption: a plain date as an END means 'to the end of that day' (inclusive day),
                so end='2026-11-30' covers all of 30 November."""
    text = str(text).strip()
    if len(text) == 10:
        day = datetime.date.fromisoformat(text)
        if is_end:
            day = day + datetime.timedelta(days=1)
        return day_start(day, tz)
    value = datetime.datetime.fromisoformat(text.replace('Z', '+00:00').replace(' ', 'T'))
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)  # naive -> plant local time
    return value.astimezone(UTC)


def floor_bucket(ts, bucket_s):
    """Purpose: start of the 10-minute piece that contains ts (grid counted from 1970-01-01 UTC)."""
    seconds = int((ts - EPOCH).total_seconds())
    return EPOCH + datetime.timedelta(seconds=seconds - seconds % bucket_s)


def open_from(clock, bucket_s, grace_s):
    """Purpose: start of the first piece that is not final yet at clock.
    A piece is final once start + bucket_s + grace_s <= clock; later readings may still change the newer ones."""
    return floor_bucket(clock - datetime.timedelta(seconds=grace_s), bucket_s)


def ceil_bucket(ts, bucket_s):
    """Purpose: ts rounded UP to the 10-minute grid (unchanged if already on it)."""
    start = floor_bucket(ts, bucket_s)
    if start == ts:
        return ts
    return start + datetime.timedelta(seconds=bucket_s)


def local_day(ts, tz):
    """Purpose: the local calendar day of a UTC instant."""
    return ts.astimezone(tz).date()


def day_start(day, tz):
    """Purpose: local midnight of a day, as a UTC instant."""
    local_midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=tz)
    return local_midnight.astimezone(UTC)


def fmt_local(ts, tz):
    """Purpose: show an instant in plant local time, e.g. '2026-11-20 14:05'."""
    if ts is None:
        return None
    return ts.astimezone(tz).strftime('%Y-%m-%d %H:%M')


def resolve_period(name, clock, tz, first_ts=None):
    """Purpose: turn a named period into an exact [start, end) range.
    Arguments: name - one of PERIOD_NAMES; clock - 'now' (newest reading time);
               tz - plant zone; first_ts - oldest reading (for 'all').
    Returns: (start, end, so_far) with aware UTC datetimes; so_far is True when the
             period is not finished yet (the answer must say "so far").
    Assumption: relative periods count from the newest reading, not the wall clock (PRD 9.7).
                Weeks start on Monday."""
    today = local_day(clock, tz)
    # Rolling windows end at the newest reading: computed from raw readings, not from clock-aligned pieces
    if name == 'last_10_minutes':
        return clock - datetime.timedelta(minutes=10), clock, False
    if name == 'last_hour':
        return clock - datetime.timedelta(hours=1), clock, False
    if name == 'today':
        return day_start(today, tz), clock, True
    if name == 'yesterday':
        return day_start(today - datetime.timedelta(days=1), tz), day_start(today, tz), False
    if name == 'this_week':
        monday = today - datetime.timedelta(days=today.weekday())
        return day_start(monday, tz), clock, True
    if name == 'last_week':
        monday = today - datetime.timedelta(days=today.weekday())
        return day_start(monday - datetime.timedelta(days=7), tz), day_start(monday, tz), False
    if name == 'this_month':
        return day_start(today.replace(day=1), tz), clock, True
    if name == 'last_month':
        first_this = today.replace(day=1)
        first_last = (first_this - datetime.timedelta(days=1)).replace(day=1)
        return day_start(first_last, tz), day_start(first_this, tz), False
    if name == 'this_year':
        return day_start(today.replace(month=1, day=1), tz), clock, True
    if name == 'last_year':
        first_this = today.replace(month=1, day=1)
        return day_start(first_this.replace(year=first_this.year - 1), tz), day_start(first_this, tz), False
    if name == 'last_7_days':
        return day_start(today - datetime.timedelta(days=7), tz), day_start(today, tz), False
    if name == 'last_30_days':
        return day_start(today - datetime.timedelta(days=30), tz), day_start(today, tz), False
    if name == 'all':
        if first_ts is None:
            raise ValueError('no data yet')
        return first_ts, clock, False
    raise ValueError('unknown period ' + str(name) + '; use one of ' + ', '.join(PERIOD_NAMES))


if __name__ == "__main__":
    from zoneinfo import ZoneInfo
    plant_tz = ZoneInfo('Asia/Dubai')
    newest = parse_ts('2026-12-06T23:59:20+04:00')
    print('Bucket of 14:07:20 :', floor_bucket(parse_ts('2026-11-20T14:07:20+04:00'), 600))
    print('Yesterday          :', resolve_period('yesterday', newest, plant_tz))
    print('Last month         :', resolve_period('last_month', newest, plant_tz))
    print('End of 30 Nov      :', parse_user_time('2026-11-30', plant_tz, is_end=True))
