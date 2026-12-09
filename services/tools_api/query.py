# Query Engine (catalog look-up, range router, query planner, provenance) - PRD chapters 6 and 9
#
# Problem : answer "measure X for machines M from start to end at grain G" from the fastest
#           table that is still exact, in ONE SQL statement, and say exactly what was read.
#
# Algorithm query(measures, machines, start, end, grain, group_by, agg, filters):
#   Step 1: resolve names (synonyms, aliases) and the time range (clipped to the data).
#   Step 2: choose the source:
#             raw readings   - grain raw, p95, or a state/quality filter (bounded: 1 machine-week)
#             day table      - grain day / week / month / weekday (range snapped to whole days)
#             10-min table   - grain 10min / hour, or hour_of_day / shift grouping
#             router         - grain total: whole days from agg_day + the two ragged ends from agg_10m
#   Step 3: build one SQL statement: an inner projection with the SAME columns from either table,
#           and an outer SELECT with the catalog's aggregation expressions.
#   Step 4: add coverage (observed / expected seconds) and the provenance block.
#
# Complexity: the router reads at most ~3,250 summary rows for a year of 5 machines;
#             the raw path is capped at ~15,000 rows.

import datetime
import difflib
import time

from services.shared import maths
from services.shared.db import AGG_COLUMNS
from services.shared.timeutil import (
    ceil_bucket,
    day_start,
    floor_bucket,
    fmt_local,
    local_day,
    open_from,
    parse_user_time,
    resolve_period,
)

GRAINS = ['raw', '10min', 'hour', 'day', 'week', 'month', 'total']
GROUP_BYS = ['machine', 'hour_of_day', 'weekday', 'shift', 'state']
AGGS = ['avg', 'min', 'max', 'sum', 'count', 'p95']
COMMON_COLUMNS = [*AGG_COLUMNS, 'cost_aed', 'idle_cost_aed', 'co2_kg']


class QueryError(ValueError):
    """A request the tools refuse, with a message the LLM can act on (and suggestions)."""

    def __init__(self, message, suggestions=None):
        super().__init__(message)
        self.message = message
        self.suggestions = suggestions or []


# Step 1: names and ranges

def data_context(cur, cfg):
    """Purpose: what 'now' and 'the start of the data' mean for every tool call.
    Returns: dict clock (newest reading + 40 s), first_ts, newest_ts (aware UTC, or None)."""
    cur.execute('SELECT max(last_ts) AS newest FROM machine_status')
    newest = cur.fetchone()['newest']
    cur.execute('SELECT min(period_start) AS first FROM agg_day')
    first = cur.fetchone()['first']
    clock = None
    if newest is not None:
        clock = newest + datetime.timedelta(seconds=cfg.interval_s)
    return {'clock': clock, 'first_ts': first, 'newest_ts': newest}


def resolve_machines(cfg, machines):
    """Purpose: turn 'all', ids, display names or aliases into machine ids.
    Returns: sorted list of ids. Raises QueryError with the closest valid names."""
    if machines is None or machines == 'all' or machines == ['all'] or machines == []:
        return cfg.machine_ids()
    if isinstance(machines, str):
        machines = [machines]
    lookup = {}
    for machine_id, machine in cfg.machines.items():
        lookup[machine_id] = machine_id
        lookup[machine['display_name'].lower()] = machine_id
        for alias in machine.get('aliases', []):
            lookup[alias.lower()] = machine_id
    found = set()
    for name in machines:
        key = str(name).strip().lower().replace('-', ' ')
        if key in lookup:
            found.add(lookup[key])
        elif key.replace(' ', '_') in lookup:
            found.add(lookup[key.replace(' ', '_')])
        else:
            close = difflib.get_close_matches(key, list(lookup.keys()), n=3, cutoff=0.6)
            raise QueryError('unknown machine "' + str(name) + '"',
                             [lookup[c] for c in close] or cfg.machine_ids())
    return sorted(found)


def resolve_measures(cfg, measures):
    """Purpose: turn names, synonyms or families ('v' = v_l1, v_l2, v_l3) into catalog names.
    Returns: list of names (order kept, no repeats)."""
    if isinstance(measures, str):
        measures = [measures]
    if not measures:
        raise QueryError('no measure given', list(cfg.catalog['measures'].keys())[:10])
    lookup = {}
    for name, measure in cfg.catalog['measures'].items():
        lookup[name] = [name]
        for synonym in measure.get('synonyms', []):
            lookup[synonym.lower()] = [name]
    for family, members in cfg.catalog['families'].items():
        lookup[family] = members
    result = []
    for name in measures:
        key = str(name).strip().lower()
        if key not in lookup:
            close = difflib.get_close_matches(key, list(lookup.keys()), n=4, cutoff=0.5)
            raise QueryError('unknown measure "' + str(name) + '"', close)
        for member in lookup[key]:
            if member not in result:
                result.append(member)
    return result


def resolve_range(cfg, ctx, start=None, end=None, period=None):
    """Purpose: exact [start, end) for a request, clipped to the stored data.
    Arguments: start/end - ISO text (local time if no zone; a date as end includes that day);
               period - a named period ('last_month', ...) used when start is not given.
    Returns: dict start, end (aware UTC), so_far (bool), open_from (local text or None), notes (list of text).
             open_from: the newest 10-minute piece is still filling in from that time (not final yet).
    Raises: QueryError for start >= end, a range in the future, or before the data."""
    if ctx['clock'] is None:
        raise QueryError('no data has been received yet')
    notes = []
    so_far = False
    if start is None and period is None:
        period = 'all'
    try:
        if start is None:
            start_ts, end_ts, so_far = resolve_period(period, ctx['clock'], cfg.tz, ctx['first_ts'])
        else:
            start_ts = parse_user_time(start, cfg.tz)
            end_ts = parse_user_time(end, cfg.tz, is_end=True) if end else ctx['clock']
    except ValueError as error:
        raise QueryError(str(error)) from error
    if start_ts >= end_ts:
        raise QueryError('start must be before end')
    if (end_ts - start_ts).days > cfg.settings['router']['max_range_days']:
        raise QueryError('range too long (max ' + str(cfg.settings['router']['max_range_days']) + ' days)')
    if start_ts >= ctx['clock']:
        raise QueryError('no data yet for that period: the newest reading is ' + fmt_local(ctx['newest_ts'], cfg.tz))
    if end_ts <= ctx['first_ts']:
        raise QueryError('no data before ' + fmt_local(ctx['first_ts'], cfg.tz))
    if end_ts > ctx['clock']:
        end_ts = ctx['clock']
        so_far = True
        notes.append('period not finished: values are so far, up to ' + fmt_local(end_ts, cfg.tz))
    if start_ts < ctx['first_ts']:
        start_ts = ctx['first_ts']
        notes.append('data starts ' + fmt_local(start_ts, cfg.tz))
    open_ts = open_from(ctx['clock'], cfg.bucket_s, cfg.final_grace_s)
    open_text = None
    if end_ts > open_ts:
        so_far = True
        open_text = fmt_local(open_ts, cfg.tz)
        notes.append('values from ' + open_text + ' are still filling in (newest 10-minute piece not final yet)')
    return {'start': start_ts, 'end': end_ts, 'so_far': so_far, 'open_from': open_text, 'notes': notes}


# Step 3 helpers: SQL pieces

def projection_day():
    """Purpose: day rows in the common column shape."""
    return ('SELECT machine_id, period_start, day, ' + ', '.join(COMMON_COLUMNS) +
            ' FROM agg_day WHERE machine_id = ANY(%(machines)s) AND day >= %(day_from)s AND day < %(day_to)s')


def projection_10m(where):
    """Purpose: 10-minute rows in the common column shape; cost and CO2 use the day's rates.
    Arguments: where - extra SQL condition on bucket_start (parameters are named)."""
    columns = []
    for column in AGG_COLUMNS:
        columns.append('a.' + column)
    return ('SELECT a.machine_id, a.bucket_start AS period_start, d.day, ' + ', '.join(columns) +
            ', a.energy_kwh * d.rate_avg AS cost_aed, a.idle_kwh * d.marginal_rate AS idle_cost_aed, '
            'a.energy_kwh * d.ef_kg_per_kwh AS co2_kg FROM agg_10m a JOIN agg_day d '
            'ON d.machine_id = a.machine_id AND d.day = (a.bucket_start AT TIME ZONE %(tz)s)::date '
            'WHERE a.machine_id = ANY(%(machines)s) AND (' + where + ')')


def measure_sql(cfg, name, agg):
    """Purpose: the outer aggregation expression of one catalog measure.
    Returns: SQL text, or None when the measure is computed in Python (coverage).
    Raises: QueryError when the aggregation is not allowed for that measure."""
    measure = cfg.catalog['measures'][name]
    kind = measure['kind']
    if kind == 'raw_only':
        raise QueryError(name + ' exists only for single readings: use grain "raw"')
    if kind == 'coverage':
        return None
    if agg not in measure['aggs']:
        raise QueryError('aggregation ' + agg + ' is not allowed for ' + name, measure['aggs'])
    if kind == 'sum':
        return 'SUM(t.' + measure['column'] + ') * ' + str(measure.get('scale', 1))
    if kind == 'ratio':
        return 'SUM(t.' + measure['numerator'] + ') / NULLIF(SUM(t.' + measure['denominator'] + '), 0)'
    if kind == 'rate':
        if agg == 'avg':
            return 'SUM(t.' + measure['numerator'] + ') * 3600 / NULLIF(SUM(t.observed_s), 0)'
        if agg == 'min':
            return 'MIN(t.' + measure['min_column'] + ')'
        return 'MAX(t.' + measure['max_column'] + ')'
    # kind == 'mean': time-weighted average of the stored averages
    column = measure['column']
    weight = measure.get('weight', 'observed_s')
    if agg == 'avg':
        return ('SUM(t.' + column + '_avg * t.' + weight + ') / NULLIF(SUM(CASE WHEN t.' + column +
                '_avg IS NOT NULL THEN t.' + weight + ' END), 0)')
    if agg == 'min':
        return 'MIN(t.' + column + '_min)'
    return 'MAX(t.' + column + '_max)'


def group_sql(grain, group_by, cfg):
    """Purpose: the GROUP BY expressions for a grain and extra groupings.
    Returns: list of (output name, SQL expression)."""
    groups = [('machine_id', 't.machine_id')]
    if grain == '10min':
        groups.append(('period', 't.period_start'))
    elif grain == 'hour':
        groups.append(('period', "date_trunc('hour', t.period_start)"))
    elif grain == 'day':
        groups.append(('period', 't.day'))
    elif grain == 'week':
        groups.append(('period', "date_trunc('week', t.day)::date"))
    elif grain == 'month':
        groups.append(('period', "date_trunc('month', t.day)::date"))
    for extra in group_by:
        if extra == 'hour_of_day':
            groups.append(('hour_of_day', 'extract(hour from t.period_start AT TIME ZONE %(tz)s)::int'))
        elif extra == 'weekday':
            groups.append(('weekday', 'extract(isodow from t.day)::int'))
        elif extra == 'shift':
            cases = []
            for shift_name, hours in cfg.settings['shifts'].items():
                first_hour, last_hour = hours
                local_hour = 'extract(hour from t.period_start AT TIME ZONE %(tz)s)'
                if first_hour < last_hour:
                    cases.append('WHEN ' + local_hour + ' >= ' + str(first_hour) + ' AND ' + local_hour +
                                 ' < ' + str(last_hour) + " THEN '" + shift_name + "'")
                else:
                    cases.append('WHEN ' + local_hour + ' >= ' + str(first_hour) + ' OR ' + local_hour +
                                 ' < ' + str(last_hour) + " THEN '" + shift_name + "'")
            groups.append(('shift', 'CASE ' + ' '.join(cases) + ' END'))
    return groups


# Step 2 and 3: the router for ranges (whole days + ragged ends)

def plan_router(cfg, start, end):
    """Purpose: split [start, end) into whole local days and two 10-minute ends.
    Returns: dict day_from, day_to (dates, half-open), ends (list of (start, end) on the 10-min grid),
             start, end (the range really used, snapped to the 10-minute grid).
    Example: 3 Mar 10:17 -> 20 Nov 14:05 = 10-min [3 Mar 10:20, 4 Mar 00:00) + days 4 Mar..19 Nov
             + 10-min [20 Nov 00:00, 20 Nov 14:00)."""
    start = ceil_bucket(start, cfg.bucket_s)
    end = floor_bucket(end, cfg.bucket_s)
    if start >= end:
        raise QueryError('range shorter than one 10-minute piece',
                         ['for a rolling window use query_measures with energy_kwh or p_total (read from raw readings)'])
    first_day = local_day(start, cfg.tz)
    if day_start(first_day, cfg.tz) < start:
        first_day = first_day + datetime.timedelta(days=1)
    last_day = local_day(end, cfg.tz)          # day_start(last_day) <= end
    if day_start(first_day, cfg.tz) >= day_start(last_day, cfg.tz):
        return {'day_from': None, 'day_to': None, 'ends': [(start, end)], 'start': start, 'end': end}
    ends = []
    if start < day_start(first_day, cfg.tz):
        ends.append((start, day_start(first_day, cfg.tz)))
    if day_start(last_day, cfg.tz) < end:
        ends.append((day_start(last_day, cfg.tz), end))
    return {'day_from': first_day, 'day_to': last_day, 'ends': ends, 'start': start, 'end': end}


def source_sql(cfg, source, params, rng):
    """Purpose: the inner FROM part for a source, filling params; returns (sql, tables, range used)."""
    if source == 'router':
        plan = plan_router(cfg, rng['start'], rng['end'])
        parts = []
        tables = []
        if plan['day_from'] is not None:
            params['day_from'] = plan['day_from']
            params['day_to'] = plan['day_to']
            parts.append(projection_day())
            tables.append('agg_day')
        if len(plan['ends']) > 0:
            conditions = []
            for k, (end_start, end_end) in enumerate(plan['ends']):
                params['s' + str(k)] = end_start
                params['e' + str(k)] = end_end
                conditions.append('(a.bucket_start >= %(s' + str(k) + ')s AND a.bucket_start < %(e' + str(k) + ')s)')
            parts.append(projection_10m(' OR '.join(conditions)))
            tables.append('agg_10m')
        return ' UNION ALL '.join(parts), tables, (plan['start'], plan['end'])
    if source == 'day':
        day_from = local_day(rng['start'], cfg.tz)
        day_to = local_day(rng['end'] - datetime.timedelta(microseconds=1), cfg.tz) + datetime.timedelta(days=1)
        params['day_from'] = day_from
        params['day_to'] = day_to
        return projection_day(), ['agg_day'], (day_start(day_from, cfg.tz), day_start(day_to, cfg.tz))
    # source == '10min'
    start = floor_bucket(rng['start'], cfg.bucket_s)
    end = ceil_bucket(rng['end'], cfg.bucket_s)
    params['s0'] = start
    params['e0'] = end
    return projection_10m('a.bucket_start >= %(s0)s AND a.bucket_start < %(e0)s'), ['agg_10m'], (start, end)


def period_bounds(cfg, grain, key, used_start, used_end):
    """Purpose: start and end of one output period (for coverage), clipped to the range used."""
    if grain == 'total' or key is None:
        return used_start, used_end
    if grain == '10min':
        start = key
        end = key + datetime.timedelta(seconds=cfg.bucket_s)
    elif grain == 'hour':
        start = key
        end = key + datetime.timedelta(hours=1)
    else:
        day = key if isinstance(key, datetime.date) and not isinstance(key, datetime.datetime) else key.date()
        start = day_start(day, cfg.tz)
        if grain == 'day':
            end = day_start(day + datetime.timedelta(days=1), cfg.tz)
        elif grain == 'week':
            end = day_start(day + datetime.timedelta(days=7), cfg.tz)
        else:
            end = day_start((day + datetime.timedelta(days=32)).replace(day=1), cfg.tz)
    return max(start, used_start), min(end, used_end)


def expected_seconds(cfg, machine_id, start, end):
    """Purpose: seconds a machine should have been measured in [start, end).
    Assumption: time before the machine was installed is not missing (PRD 10.3)."""
    installed = day_start(cfg.machine(machine_id)['installed_date'], cfg.tz)
    start = max(start, installed)
    return max(0.0, (end - start).total_seconds())


def format_period(cfg, grain, key):
    """Purpose: show a period key in plant local time."""
    if key is None:
        return None
    if isinstance(key, datetime.datetime):
        if grain == '10min' or grain == 'hour':
            return fmt_local(key, cfg.tz)
        return key.date().isoformat()
    return key.isoformat()


def query(conn, cfg, ctx, measures, machines=None, start=None, end=None, period=None, grain='total',
          group_by=None, agg='avg', filters=None, sample=True):
    """Purpose: Steps 1-4 (see the file header).
    Arguments: sample - True limits rows for the LLM (limit_rows); False returns every row (internal use).
    Returns: dict rows (list of dicts), units, provenance.
    Raises: QueryError for anything the tools refuse."""
    started = time.perf_counter()
    if grain not in GRAINS:
        raise QueryError('unknown grain ' + str(grain), GRAINS)
    if agg not in AGGS:
        raise QueryError('unknown aggregation ' + str(agg), AGGS)
    group_by = [g for g in (group_by or []) if g != 'machine']
    for extra in group_by:
        if extra not in GROUP_BYS:
            raise QueryError('unknown group_by ' + str(extra), GROUP_BYS)
    filters = filters or {}

    # Step 1: names and range
    machine_ids = resolve_machines(cfg, machines)
    names = resolve_measures(cfg, measures)
    rng = resolve_range(cfg, ctx, start, end, period)

    # Step 2: choose the source
    needs_raw = grain == 'raw' or agg == 'p95' or 'state' in group_by or filters.get('state') \
        or filters.get('exclude_flagged')
    # A short rolling window ("the last 10 minutes" at 11:03 = 10:53-11:03) is not a clock-aligned piece: read raw
    # readings. Longer ranges ("today", ending at 11:04) stay on the summaries, so every tool gives the same total.
    off_grid = floor_bucket(rng['start'], cfg.bucket_s) != rng['start'] or floor_bucket(rng['end'], cfg.bucket_s) != rng['end']
    short = rng['end'] - rng['start'] <= datetime.timedelta(minutes=cfg.settings['router']['rolling_max_min'])
    rolling = grain == 'total' and off_grid and short \
        and all(n in RAW_SUMMABLE or 'raw' in cfg.catalog['measures'][n] for n in names)
    if rolling:
        rng['notes'].append('rolling window from raw readings: ' + fmt_local(rng['start'], cfg.tz) + ' to ' +
                            fmt_local(rng['end'], cfg.tz) + ' (not 10-minute pieces); expected ' +
                            str(round((rng['end'] - rng['start']).total_seconds() / cfg.interval_s)) +
                            ' readings per machine')
    if needs_raw or rolling:
        return raw_query(conn, cfg, ctx, names, machine_ids, rng, grain, group_by, agg, filters, started, sample)
    if grain in ('10min', 'hour') or 'hour_of_day' in group_by or 'shift' in group_by:
        source = '10min'
    elif grain in ('day', 'week', 'month') or 'weekday' in group_by:
        source = 'day'
    else:
        source = 'router'

    # Step 3: one SQL statement
    params = {'machines': machine_ids, 'tz': cfg.settings['timezone']}
    inner, tables, used = source_sql(cfg, source, params, rng)
    if source == 'day' and (used[0] != rng['start'] or used[1] != rng['end']):
        rng['notes'].append('range widened to whole local days: ' + fmt_local(used[0], cfg.tz) + ' to '
                            + fmt_local(used[1], cfg.tz))
    elif source == 'router' and (used[0] != rng['start'] or used[1] != rng['end']):
        rng['notes'].append('range cut to whole 10-minute pieces: ' + fmt_local(used[0], cfg.tz) + ' to '
                            + fmt_local(used[1], cfg.tz))
    groups = group_sql(grain, group_by, cfg)
    select_parts = []
    for out_name, expression in groups:
        select_parts.append(expression + ' AS ' + out_name)
    for name in names:
        expression = measure_sql(cfg, name, agg if cfg.catalog['measures'][name]['kind'] != 'sum' else 'sum')
        if expression is not None:
            select_parts.append(expression + ' AS ' + name)
    select_parts.append('SUM(t.observed_s) AS observed_s_total')
    select_parts.append('SUM(t.n_flagged) AS flagged_total')
    select_parts.append('SUM(t.n_stuck) AS stuck_total')
    select_parts.append('COUNT(*) AS rows_read')
    group_list = ', '.join(str(k + 1) for k in range(len(groups)))
    statement = ('SELECT ' + ', '.join(select_parts) + ' FROM (' + inner + ') t GROUP BY ' + group_list +
                 ' ORDER BY ' + group_list)
    with conn.cursor() as cur:
        cur.execute(statement, params)
        found = cur.fetchall()

    # Step 4: coverage, units, provenance
    rows = []
    rows_read = 0
    period_grouped = len(group_by) == 0
    for item in found:
        rows_read = rows_read + item['rows_read']
        row = {'machine': item['machine_id']}
        key = item.get('period')
        if grain != 'total':
            row['period'] = format_period(cfg, grain, key)
        for extra in group_by:
            row[extra] = item[extra]
        observed = item['observed_s_total'] or 0.0
        expected = None
        if period_grouped:
            p_start, p_end = period_bounds(cfg, grain, key, used[0], used[1])
            expected = expected_seconds(cfg, item['machine_id'], p_start, p_end)
        for name in names:
            kind = cfg.catalog['measures'][name]['kind']
            if kind == 'coverage':
                if expected is None or expected <= 0:
                    row[name] = None
                elif name == 'coverage_pct':
                    row[name] = round(100.0 * observed / expected, 2)
                else:
                    row[name] = round(max(0.0, expected - observed) / 3600.0, 3)
            else:
                row[name] = round_value(item[name])
        rows.append(row)

    # Machines with no row at all in the range: say so, never show zero
    seen = {row['machine'] for row in rows}
    for machine_id in machine_ids:
        if machine_id not in seen and grain == 'total':
            row = {'machine': machine_id}
            for name in names:
                row[name] = None
            row['note'] = 'no data in this range (0 % coverage)'
            rows.append(row)

    units = {}
    for name in names:
        units[name] = cfg.catalog['measures'][name]['unit']
    provenance = build_provenance(conn, cfg, ctx, tables, rows_read, used, machine_ids, rng, started,
                                  source, found)
    return {'rows': limit_rows(cfg, rows) if sample else rows, 'units': units, 'provenance': provenance}


def round_value(value):
    """Purpose: round to 4 decimals for the LLM (exact enough, short to read)."""
    if isinstance(value, float):
        return round(value, 4)
    return value


def limit_rows(cfg, rows):
    """Purpose: never send thousands of rows to the LLM: above max_series_points keep an even sample.
    Returns: rows, or a dict with statistics and a 500-point sample."""
    max_points = cfg.settings['router']['max_series_points']
    if len(rows) <= max_points:
        return rows
    step = len(rows) / float(max_points)
    sample = []
    k = 0.0
    while int(k) < len(rows) and len(sample) < max_points:
        sample.append(rows[int(k)])
        k = k + step
    return {'note': str(len(rows)) + ' rows: showing an even sample of ' + str(len(sample)) +
                    '; ask for a coarser grain for exact totals', 'total_rows': len(rows), 'sample': sample}


def build_provenance(conn, cfg, ctx, tables, rows_read, used, machine_ids, rng, started, source, found):
    """Purpose: the block every answer carries: tables, range, tariff and factor ids, data age, flags."""
    with conn.cursor() as cur:
        cur.execute('SELECT DISTINCT tariff_id, ef_id, rules_version FROM agg_day WHERE machine_id = ANY(%s) '
                    'AND day >= %s AND day <= %s',
                    (machine_ids, local_day(used[0], cfg.tz), local_day(used[1], cfg.tz)))
        versions = cur.fetchall()
    flagged = 0
    stuck = 0
    for item in found:
        flagged = flagged + (item.get('flagged_total') or 0)
        stuck = stuck + (item.get('stuck_total') or 0)
    return {'source': source, 'tables': tables, 'rows_read': rows_read,
            'range_used': [fmt_local(used[0], cfg.tz), fmt_local(used[1], cfg.tz)],
            'timezone': cfg.settings['timezone'], 'so_far': rng['so_far'], 'open_from': rng['open_from'],
            'notes': rng['notes'], 'tariff_ids': sorted({v['tariff_id'] for v in versions if v['tariff_id']}),
            'emission_factor_ids': sorted({v['ef_id'] for v in versions if v['ef_id']}),
            'rules_versions': sorted({v['rules_version'] for v in versions if v['rules_version']}),
            'data_as_of': fmt_local(ctx['newest_ts'], cfg.tz), 'flagged_readings': flagged,
            'frozen_readings_excluded': stuck,
            'query_ms': round((time.perf_counter() - started) * 1000.0, 1)}


# Raw path: single readings (bounded), states computed with services/shared/maths.py

def load_raw(conn, cfg, machine_id, start, end, pad):
    """Purpose: readings of one machine in [start - pad, end + pad), sorted, as floats."""
    with conn.cursor() as cur:
        cur.execute('SELECT ts, ' + ', '.join(maths.VALUE_KEYS) + ', qflags FROM readings '
                    'WHERE machine_id = %s AND ts >= %s AND ts < %s ORDER BY ts',
                    (machine_id, start - pad, end + pad))
        return cur.fetchall()


def raw_rows_with_state(conn, cfg, machine_id, start, end):
    """Purpose: readings in [start, end) with their state and frozen mark (same maths as ingest)."""
    pad = datetime.timedelta(seconds=cfg.settings['summaries']['context_s'])
    rows = load_raw(conn, cfg, machine_id, start, end, pad)
    machine = cfg.machine(machine_id)
    leader_rows = None
    leader_machine = None
    if machine.get('depends_on'):
        leader_rows = load_raw(conn, cfg, machine['depends_on'], start, end, 2 * pad)
        leader_machine = cfg.machine(machine['depends_on'])
    states, excluded, dts = maths.classify(rows, machine, cfg.settings['summaries'], cfg.interval_s,
                                           leader_rows, leader_machine)
    result = []
    for k in range(len(rows)):
        if start <= rows[k]['ts'] < end:
            row = dict(rows[k])
            row['state'] = states[k]
            row['frozen'] = excluded[k]
            row['dt'] = dts[k]                  # seconds this reading stands for (as in the summaries)
            result.append(row)
    return result


def percentile(values, share):
    """Purpose: percentile with linear interpolation (same as numpy's default).
    Example: percentile([1, 2, 3, 4], 0.95) = 3.85."""
    ordered = sorted(values)
    if len(ordered) == 0:
        return None
    position = (len(ordered) - 1) * share
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def aggregate(values, agg):
    """Purpose: one aggregation over a list of numbers (None values skipped)."""
    numbers = [v for v in values if v is not None]
    if len(numbers) == 0:
        return None
    if agg == 'avg':
        return sum(numbers) / len(numbers)
    if agg == 'min':
        return min(numbers)
    if agg == 'max':
        return max(numbers)
    if agg == 'sum':
        return sum(numbers)
    if agg == 'count':
        return len(numbers)
    return percentile(numbers, 0.95)


def raw_period_key(cfg, grain, ts):
    """Purpose: the output period of one reading for the raw path."""
    if grain == 'raw':
        return fmt_local(ts, cfg.tz) + ':' + ts.astimezone(cfg.tz).strftime('%S')
    if grain == 'total':
        return None
    if grain == '10min':
        return fmt_local(floor_bucket(ts, cfg.bucket_s), cfg.tz)
    if grain == 'hour':
        return ts.astimezone(cfg.tz).strftime('%Y-%m-%d %H:00')
    day = local_day(ts, cfg.tz)
    if grain == 'day':
        return day.isoformat()
    if grain == 'week':
        return (day - datetime.timedelta(days=day.weekday())).isoformat()
    return day.replace(day=1).isoformat()


# Summary measures the raw path can still compute: energy = each reading's kW x its seconds (always summed)
RAW_SUMMABLE = {'energy_kwh'}


def raw_query(conn, cfg, ctx, names, machine_ids, rng, grain, group_by, agg, filters, started, sample=True):
    """Purpose: the raw path - single readings, or statistics computed from them.
    Assumption: raw averages are plain means of 40-second readings (each stands for 40 s);
                frozen readings are always left out."""
    for name in names:
        if 'raw' not in cfg.catalog['measures'][name] and name not in RAW_SUMMABLE:
            raise QueryError(name + ' is a summary measure (no single-reading value); use grain day, hour or total',
                             ['energy over time: grain "hour" or "day"'])
    span_days = (rng['end'] - rng['start']).total_seconds() / 86400.0
    limit_days = cfg.settings['router']['raw_max_machine_days']
    if span_days * len(machine_ids) > limit_days + 1e-9:
        raise QueryError('raw readings are limited to ' + str(limit_days) + ' machine-days per call '
                         '(asked: ' + format(span_days * len(machine_ids), '.1f') + ')',
                         ['use a coarser grain (10min, hour, day)', 'ask for fewer machines or a shorter range'])

    wanted_states = filters.get('state')
    if isinstance(wanted_states, str):
        wanted_states = [wanted_states]
    groups = {}
    rows_read = 0
    for machine_id in machine_ids:
        readings = raw_rows_with_state(conn, cfg, machine_id, rng['start'], rng['end'])
        rows_read = rows_read + len(readings)
        for reading in readings:
            if reading['frozen']:
                continue
            if wanted_states and reading['state'] not in wanted_states:
                continue
            if filters.get('exclude_flagged') and reading['qflags'] != 0:
                continue
            key = [machine_id, raw_period_key(cfg, grain, reading['ts'])]
            if 'state' in group_by:
                key.append(reading['state'])
            for extra in group_by:
                if extra == 'hour_of_day':
                    key.append(reading['ts'].astimezone(cfg.tz).hour)
                elif extra == 'weekday':
                    key.append(reading['ts'].astimezone(cfg.tz).isoweekday())
            values = {}
            for name in names:
                if name in RAW_SUMMABLE:
                    values[name] = maths.derive(reading, 'p_total') * reading['dt'] / 3600.0
                else:
                    values[name] = maths.derive(reading, cfg.catalog['measures'][name]['raw'])
            if grain == 'raw':
                values['qflags'] = reading['qflags']
            groups.setdefault(tuple(key), []).append(values)

    rows = []
    for key in sorted(groups, key=lambda k: tuple(str(part) for part in k)):
        row = {'machine': key[0]}
        if grain != 'total':
            row['period' if grain != 'raw' else 'time'] = key[1]
        position = 2
        if 'state' in group_by:
            row['state'] = key[position]
            position = position + 1
        for extra in group_by:
            if extra in ('hour_of_day', 'weekday'):
                row[extra] = key[position]
                position = position + 1
        items = groups[key]
        for name in names:
            values = [item[name] for item in items]
            if grain == 'raw':
                row[name] = round_value(values[0])
            elif name == 'state':
                row[name] = None
            else:
                row[name] = round_value(aggregate(values, 'sum' if name in RAW_SUMMABLE else agg))
        if grain == 'raw':
            row['flags'] = [label for bit, label in maths.FLAG_NAMES.items() if items[0]['qflags'] & bit]
        else:
            row['readings'] = len(items)
        rows.append(row)

    units = {}
    for name in names:
        units[name] = cfg.catalog['measures'][name]['unit']
    notes = list(rng['notes'])
    if rows_read == 0:
        notes.append('no readings in this range: the meter sent nothing (missing data, not zero)')
    provenance = {'source': 'raw', 'tables': ['readings'], 'rows_read': rows_read,
                  'range_used': [fmt_local(rng['start'], cfg.tz), fmt_local(rng['end'], cfg.tz)],
                  'timezone': cfg.settings['timezone'], 'so_far': rng['so_far'], 'open_from': rng['open_from'],
                  'notes': notes, 'aggregation': agg if grain != 'raw' else None,
                  'data_as_of': fmt_local(ctx['newest_ts'], cfg.tz),
                  'query_ms': round((time.perf_counter() - started) * 1000.0, 1)}
    return {'rows': limit_rows(cfg, rows) if sample else rows, 'units': units, 'provenance': provenance}
