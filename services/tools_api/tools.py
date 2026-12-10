# Copilot Tools (13 read-only tools in 4 layers) - PRD 9.2 and 9.4
#
#   Layer 1 Know       : describe_data, get_reference
#   Layer 2 Verified   : get_plant_status, get_energy_cost, get_carbon_footprint, get_alerts,
#                        get_data_quality, rank_machine_risk, estimate_savings, compare_periods
#   Layer 3 Flexible   : query_measures, find_events
#   Layer 4 Last resort: sql_readonly (services/tools_api/sandbox.py)
#
# Rule: every number is computed here (Python/SQL), never by the LLM. Every result carries
#       a provenance block. Missing data is reported as missing, never as zero.

import datetime
import json

from services.shared.config import read_yaml
from services.shared.timeutil import PERIOD_NAMES, ceil_bucket, day_start, floor_bucket, fmt_local, local_day, parse_user_time
from services.tools_api import calc, sandbox
from services.tools_api.query import QueryError, data_context, expected_seconds, query, resolve_machines, resolve_range

PERIOD_HELP = ('Use either start/end (ISO local time, e.g. "2026-11-30" or "2026-11-30T14:05"; a date as end '
               'includes that day) or period, one of: ' + ', '.join(PERIOD_NAMES) +
               '. Relative periods count from the newest reading.')
RANGE_PROPS = {
    'start': {'type': 'string', 'description': 'start, local time ISO'},
    'end': {'type': 'string', 'description': 'end, local time ISO (a date includes that whole day)'},
    'period': {'type': 'string', 'enum': PERIOD_NAMES, 'description': 'named period instead of start/end'},
}
MACHINES_PROP = {'type': 'array', 'items': {'type': 'string'},
                 'description': 'machine ids, names or aliases; omit or ["all"] for all five'}


class ToolContext:
    """Everything one tool call needs: config, a read-only connection, and the data clock."""

    def __init__(self, cfg, conn, sandbox_conn_factory=None):
        self.cfg = cfg
        self.conn = conn
        self.sandbox_conn_factory = sandbox_conn_factory
        with conn.cursor() as cur:
            self.data = data_context(cur, cfg)


# Layer 1: know the data and the facts

def describe_data(ctx):
    """Purpose: tell the LLM what exists: machines, measures (with units and meaning), grains,
    groupings, periods, and the time span of the data."""
    cfg = ctx.cfg
    machines = []
    for machine_id in cfg.machine_ids():
        machine = cfg.machine(machine_id)
        machines.append({'id': machine_id, 'name': machine['display_name'], 'role': machine.get('role', ''),
                         'rated_kw': machine['rated_kw'],
                         'idle_rule': machine['idle_rule'], 'aliases': machine.get('aliases', []),
                         'depends_on': machine.get('depends_on')})
    measures = []
    for name, measure in cfg.catalog['measures'].items():
        measures.append({'name': name, 'unit': measure['unit'], 'meaning': measure['meaning'],
                         'aggs': measure['aggs'], 'synonyms': measure.get('synonyms', [])})
    return {'site': {'name': cfg.site['display_name'], 'currency': cfg.site['currency'], 'vat_pct': cfg.site['vat_pct']},
            'machines': machines, 'measures': measures, 'families': cfg.catalog['families'],
            'grains': ['raw', '10min', 'hour', 'day', 'week', 'month', 'total'],
            'group_by': ['machine (always)', 'hour_of_day', 'weekday', 'shift', 'state (raw path)'],
            'shifts_local_hours': cfg.settings['shifts'], 'periods': PERIOD_NAMES,
            'first_reading': fmt_local(ctx.data['first_ts'], cfg.tz),
            'newest_reading': fmt_local(ctx.data['newest_ts'], cfg.tz),
            'today_local': local_day(ctx.data['clock'], cfg.tz).isoformat() if ctx.data['clock'] else None,
            'timezone': cfg.settings['timezone'], 'reading_interval_s': cfg.interval_s,
            'raw_limit': str(cfg.settings['router']['raw_max_machine_days']) + ' machine-days per call'}


def get_reference(ctx, topic):
    """Purpose: the researched facts with their sources (tariff, emission factor, standards,
    idle rules, 40-second limits, machines, thresholds)."""
    cfg = ctx.cfg
    reference = read_yaml('reference.yaml')
    if topic == 'tariff':
        tariffs = []
        for tariff in cfg.site['tariffs']:
            tariffs.append({k: v for k, v in tariff.items() if k != 'valid_date'})
        return {'site': cfg.site['display_name'], 'utility': cfg.site['utility'], 'currency': cfg.site['currency'],
                'vat_pct': cfg.site['vat_pct'], 'tariffs': tariffs,
                'note': 'costs exclude VAT; idle cost uses the marginal rate (price of the next kWh)'}
    if topic == 'emission_factor':
        factors = []
        for factor in cfg.site['emission_factors']:
            factors.append({k: v for k, v in factor.items() if k != 'valid_date'})
        return {'used': factors, 'comparison_only': cfg.site.get('comparison_factors', []),
                'method': 'location-based Scope 2 (GHG Protocol): kWh x grid factor of that day'}
    if topic == 'standards':
        return {'standards': reference['standards'], 'alert_thresholds': cfg.thresholds['electrical']}
    if topic == 'idle_rules':
        rules = []
        for machine_id in cfg.machine_ids():
            machine = cfg.machine(machine_id)
            rules.append({'machine': machine_id, 'rated_kw': machine['rated_kw'], 'off_below_kw': machine['off_below_kw'],
                          'running_from_kw': machine['run_above_kw'], 'depends_on': machine.get('depends_on'),
                          'rule': machine['idle_rule']})
        return {'idle_rules': rules, 'short_idle_merge_min': cfg.settings['summaries']['min_idle_s'] / 60,
                'note': 'idle stretches under 10 minutes between running count as running'}
    if topic == 'limits_40s':
        return {'cannot_detect': reference['limits_40s'], 'not_found_in_research': reference['not_found']}
    if topic == 'machines':
        return describe_data(ctx)['machines']
    if topic == 'thresholds':
        return {'electrical': cfg.thresholds['electrical'], 'sensor': cfg.thresholds['sensor']}
    raise QueryError('unknown topic ' + str(topic),
                     ['tariff', 'emission_factor', 'standards', 'idle_rules', 'limits_40s', 'machines', 'thresholds'])


# Layer 2: verified business tools

def get_plant_status(ctx, machines=None):
    """Purpose: what each machine is doing now: state, last reading (all 9 values), open alerts."""
    cfg = ctx.cfg
    machine_ids = resolve_machines(cfg, machines)
    offline_s = cfg.thresholds['sensor']['meter_offline']['no_data_min'] * 60
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT * FROM machine_status WHERE machine_id = ANY(%s) ORDER BY machine_id', (machine_ids,))
        status_rows = cur.fetchall()
        cur.execute('SELECT machine_id, rule, kind, severity, cause, started_at FROM alerts '
                    'WHERE is_open AND machine_id = ANY(%s) ORDER BY machine_id, started_at', (machine_ids,))
        open_alerts = cur.fetchall()
    result = []
    for status in status_rows:
        age_s = (ctx.data['clock'] - status['last_ts']).total_seconds() - cfg.interval_s
        alerts_here = []
        for alert in open_alerts:
            if alert['machine_id'] == status['machine_id']:
                alerts_here.append({'rule': alert['rule'], 'kind': alert['kind'], 'severity': alert['severity'],
                                    'cause': alert['cause'], 'since': fmt_local(alert['started_at'], cfg.tz)})
        p_total = status['p_l1'] + status['p_l2'] + status['p_l3']
        result.append({'machine': status['machine_id'],
                       'state': status['state'] if age_s <= offline_s else 'offline (no data)',
                       'last_reading': fmt_local(status['last_ts'], cfg.tz),
                       'minutes_since_reading': round(max(0.0, age_s) / 60.0, 1),
                       'p_total_kw': round(p_total, 2),
                       'v': [status['v_l1'], status['v_l2'], status['v_l3']],
                       'i': [status['i_l1'], status['i_l2'], status['i_l3']],
                       'p_kw': [status['p_l1'], status['p_l2'], status['p_l3']],
                       'open_alerts': alerts_here,
                       'sensor_ok': not any(a['kind'] == 'sensor' for a in alerts_here)})
    return {'as_of': fmt_local(ctx.data['newest_ts'], cfg.tz), 'machines': result,
            'units': {'v': 'V', 'i': 'A', 'p_kw': 'kW'}}


def get_energy_cost(ctx, machines=None, start=None, end=None, period=None, group_by='machine'):
    """Purpose: energy, cost, run/idle/off hours, idle cost, carbon and coverage, with shares in %.
    Arguments: group_by - 'machine' (totals per machine + plant), 'day', 'week' or 'month'.
    Assumption: with group_by='day' each row is one machine-day: the task's daily metrics in one table."""
    measures = ['energy_kwh', 'cost_aed', 'idle_kwh', 'idle_cost_aed', 'run_h', 'idle_h', 'off_h', 'co2_kg',
                'coverage_pct', 'missing_h']
    grain = 'total' if group_by in (None, 'machine', 'total') else group_by
    if grain not in ('total', 'day', 'week', 'month'):
        raise QueryError('group_by must be machine, day, week or month')
    result = query(ctx.conn, ctx.cfg, ctx.data, measures, machines, start, end, period, grain)
    rows = result['rows'] if isinstance(result['rows'], list) else result['rows']['sample']

    # Plant totals and shares (computed here, never by the LLM)
    plant = {'energy_kwh': 0.0, 'cost_aed': 0.0, 'idle_kwh': 0.0, 'idle_cost_aed': 0.0, 'co2_kg': 0.0, 'missing_h': 0.0}
    for row in rows:
        for key in plant:
            plant[key] = plant[key] + (row.get(key) or 0.0)
    for row in rows:
        if row.get('energy_kwh'):
            row['idle_share_of_energy_pct'] = round(100.0 * (row['idle_kwh'] or 0.0) / row['energy_kwh'], 2)
        if grain == 'total' and plant['energy_kwh'] > 0 and row.get('energy_kwh') is not None:
            row['share_of_plant_energy_pct'] = round(100.0 * row['energy_kwh'] / plant['energy_kwh'], 2)
    for key in plant:
        plant[key] = round(plant[key], 3)
    if plant['energy_kwh'] > 0:
        plant['idle_share_of_energy_pct'] = round(100.0 * plant['idle_kwh'] / plant['energy_kwh'], 2)
    result['plant_total'] = plant
    result['notes'] = ['costs exclude ' + str(ctx.cfg.site['vat_pct']) + ' % VAT',
                       'missing hours are not counted as zero energy; see coverage_pct']
    return result


def get_carbon_footprint(ctx, start=None, end=None, period=None, group_by='month', machines=None):
    """Purpose: measured kg CO2 (location-based Scope 2), the factor and its source, missing hours,
    and a separately labelled estimate 'if nothing were missing'.
    Assumption: the estimate scales each machine-day by expected / observed time (same average
                load during the missing time); a day with no data at all uses that machine's
                average measured day in the range."""
    cfg = ctx.cfg
    machine_ids = resolve_machines(cfg, machines)
    rng = resolve_range(cfg, ctx.data, start, end, period)
    day_from = local_day(rng['start'], cfg.tz)
    day_to = local_day(rng['end'] - datetime.timedelta(microseconds=1), cfg.tz)
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT machine_id, day, co2_kg, energy_kwh, observed_s, ef_id, ef_kg_per_kwh FROM agg_day '
                    'WHERE machine_id = ANY(%s) AND day >= %s AND day <= %s ORDER BY day, machine_id',
                    (machine_ids, day_from, day_to))
        day_rows = cur.fetchall()

    # Average measured CO2 of a fully covered day, per machine (to fill days with no data)
    full_day_co2 = {}
    for row in day_rows:
        if row['observed_s'] >= cfg.settings['reporting']['complete_day_share'] * 86400:
            full_day_co2.setdefault(row['machine_id'], []).append(row['co2_kg'] or 0.0)

    groups = {}
    rows_by_key = {}
    for row in day_rows:
        rows_by_key[(row['machine_id'], row['day'])] = row
    day = day_from
    clock = ctx.data['clock']
    while day <= day_to:
        for machine_id in machine_ids:
            day_begin = day_start(day, cfg.tz)
            day_end = min(day_start(day + datetime.timedelta(days=1), cfg.tz), clock)
            expected = expected_seconds(cfg, machine_id, day_begin, day_end)
            if expected <= 0:
                continue
            row = rows_by_key.get((machine_id, day))
            if group_by == 'day':
                key = day.isoformat()
            elif group_by == 'machine':
                key = machine_id
            elif group_by == 'total':
                key = 'total'
            else:
                key = day.replace(day=1).isoformat()[:7]
            group = groups.setdefault(key, {'co2_kg_measured': 0.0, 'energy_kwh': 0.0, 'missing_h': 0.0,
                                            'co2_kg_estimated_if_complete': 0.0, 'ef_ids': set()})
            observed = row['observed_s'] if row else 0.0
            measured = (row['co2_kg'] or 0.0) if row else 0.0
            group['co2_kg_measured'] += measured
            group['energy_kwh'] += (row['energy_kwh'] if row else 0.0)
            group['missing_h'] += max(0.0, expected - observed) / 3600.0
            if row and row['ef_id']:
                group['ef_ids'].add(row['ef_id'])
            if observed > 0:
                group['co2_kg_estimated_if_complete'] += measured * expected / observed
            elif machine_id in full_day_co2:
                average = sum(full_day_co2[machine_id]) / len(full_day_co2[machine_id])
                group['co2_kg_estimated_if_complete'] += average * expected / 86400.0
        day = day + datetime.timedelta(days=1)

    rows = []
    for key in sorted(groups):
        group = groups[key]
        rows.append({'group': key, 'co2_kg_measured': round(group['co2_kg_measured'], 2),
                     'co2_t_measured': round(group['co2_kg_measured'] / 1000.0, 4),
                     'energy_kwh': round(group['energy_kwh'], 2), 'missing_h': round(group['missing_h'], 2),
                     'co2_kg_estimated_if_complete': round(group['co2_kg_estimated_if_complete'], 2),
                     'emission_factor_ids': sorted(group['ef_ids'])})
    factors = []
    for factor in cfg.site['emission_factors']:
        factors.append({'id': factor['id'], 'kg_per_kwh': factor['kg_per_kwh'], 'source': factor['source'],
                        'basis': factor.get('basis')})
    return {'rows': rows, 'group_by': group_by, 'emission_factors': factors,
            'range_used': [day_from.isoformat(), day_to.isoformat()], 'so_far': rng['so_far'],
            'notes': rng['notes'] + ['measured = kWh actually recorded x factor; the estimate is labelled '
                                     'and assumes the same load during missing hours'],
            'units': {'co2_kg_measured': 'kg CO2', 'co2_t_measured': 't CO2', 'energy_kwh': 'kWh', 'missing_h': 'h'}}


def get_alerts(ctx, machine=None, kind=None, rule=None, start=None, end=None, period=None, open_only=False,
               include_idle=False):
    """Purpose: alerts with standard, cause, explanation and the data-suspect mark (max 200)."""
    cfg = ctx.cfg
    conditions = ['true']
    params = []
    if machine:
        conditions.append('machine_id = ANY(%s)')
        params.append(resolve_machines(cfg, machine))
    if kind:
        conditions.append('kind = %s')
        params.append(kind)
    if rule:
        conditions.append('rule = %s')
        params.append(rule)
    elif not include_idle:
        conditions.append("rule <> 'long_idle'")
    if open_only:
        conditions.append('is_open')
    if start or period:
        rng = resolve_range(cfg, ctx.data, start, end, period)
        conditions.append('started_at < %s AND ended_at > %s')
        params.extend([rng['end'], rng['start']])
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT * FROM alerts WHERE ' + ' AND '.join(conditions) +
                    ' ORDER BY started_at DESC LIMIT 200', params)
        found = cur.fetchall()
    alerts = []
    for alert in found:
        facts = alert['facts'] or {}
        alerts.append({'id': alert['alert_id'], 'machine': alert['machine_id'], 'rule': alert['rule'],
                       'kind': alert['kind'], 'severity': alert['severity'], 'cause': alert['cause'],
                       'from': fmt_local(alert['started_at'], cfg.tz), 'to': fmt_local(alert['ended_at'], cfg.tz),
                       'open': alert['is_open'], 'peak_value': alert['peak_value'], 'threshold': alert['threshold'],
                       'unit': alert['unit'], 'standard': alert['standard'], 'clause': alert['clause'],
                       'source': alert['source_url'], 'explanation': alert['explanation'],
                       'data_suspect': facts.get('data_suspect') or [], 'facts': facts,
                       'acknowledged': alert['acked_at'] is not None, 'acked_at': fmt_local(alert['acked_at'], cfg.tz)
                       if alert['acked_at'] else None, 'acked_by': alert['acked_by'], 'ack_note': alert['ack_note']})
    return {'alerts': alerts, 'count': len(alerts),
            'note': 'long_idle alerts are excluded unless include_idle=true' if not include_idle and not rule else None}


def get_data_quality(ctx, machines=None, start=None, end=None, period=None):
    """Purpose: coverage, missing windows, duplicates, refusals by reason, flags and sensor alerts."""
    cfg = ctx.cfg
    measures = ['coverage_pct', 'missing_h', 'n_samples', 'n_duplicate', 'n_rejected', 'n_flagged', 'n_stuck']
    result = query(ctx.conn, cfg, ctx.data, measures, machines, start, end, period, 'total')
    machine_ids = resolve_machines(cfg, machines)
    rng = resolve_range(cfg, ctx.data, start, end, period)
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT machine_id, reason, count(*) AS n FROM readings_rejected WHERE ts >= %s AND ts < %s '
                    'GROUP BY 1, 2 ORDER BY 1, 3 DESC', (rng['start'], rng['end']))
        refusals = cur.fetchall()
        cur.execute('SELECT machine_id, bucket_start, observed_s FROM agg_10m WHERE machine_id = ANY(%s) '
                    'AND bucket_start >= %s AND bucket_start < %s ORDER BY machine_id, bucket_start',
                    (machine_ids, rng['start'], rng['end']))
        pieces = cur.fetchall()
    windows = missing_windows(cfg, machine_ids, pieces, rng['start'], rng['end'])
    by_reason = {}
    for item in refusals:
        by_reason.setdefault(item['machine_id'], {})[item['reason']] = item['n']
    sensor = get_alerts(ctx, machine=machine_ids, kind='sensor', start=start, end=end, period=period)
    result['missing_windows'] = windows
    result['refusals_by_reason'] = by_reason
    result['sensor_alerts'] = [{k: a[k] for k in ('machine', 'rule', 'severity', 'from', 'to', 'open', 'explanation')}
                               for a in sensor['alerts']]
    return result


def missing_windows(cfg, machine_ids, pieces, start, end):
    """Purpose: periods (on the 10-minute grid) with less than half the expected readings.
    Returns: dict machine -> list of {'from', 'to', 'hours'} (at most 20 per machine)."""
    half = cfg.bucket_s / 2.0
    observed = {}
    for piece in pieces:
        observed[(piece['machine_id'], piece['bucket_start'])] = piece['observed_s']
    first = ceil_bucket(start, cfg.bucket_s)
    last = floor_bucket(end, cfg.bucket_s)
    result = {}
    for machine_id in machine_ids:
        windows = []
        window_start = None
        bucket = first
        while bucket < last:
            is_missing = observed.get((machine_id, bucket), 0.0) < half
            if is_missing and window_start is None:
                window_start = bucket
            if not is_missing and window_start is not None:
                windows.append((window_start, bucket))
                window_start = None
            bucket = bucket + datetime.timedelta(seconds=cfg.bucket_s)
        if window_start is not None:
            windows.append((window_start, last))
        shown = []
        for window_from, window_to in windows[:20]:
            shown.append({'from': fmt_local(window_from, cfg.tz), 'to': fmt_local(window_to, cfg.tz),
                          'hours': round((window_to - window_from).total_seconds() / 3600.0, 2)})
        result[machine_id] = shown
    return result


def rank_machine_risk(ctx, as_of=None):
    """Purpose: which machine to worry about, with the reasons behind each score.
    Algorithm: points for electrical alerts (critical 40, warning 15) in the last 7 days,
               plus 10 points per %-point a week that current unbalance is rising;
               an open sensor problem lowers confidence and is named (data suspect).
    Assumption: long idle is a cost issue, not a health risk, so it is not scored here."""
    cfg = ctx.cfg
    weights = cfg.settings['risk']
    end = ctx.data['clock']
    if as_of:
        try:
            end = min(parse_user_time(as_of, cfg.tz), end)
        except ValueError:
            raise QueryError('as_of must be a local date or date-time (ISO)') from None
    start = end - datetime.timedelta(days=weights['lookback_days'])
    with ctx.conn.cursor() as cur:
        cur.execute("SELECT machine_id, rule, kind, severity, cause, started_at, peak_value, threshold, facts FROM alerts "
                    "WHERE started_at < %s AND ended_at > %s AND rule <> 'long_idle'", (end, start))
        alerts = cur.fetchall()
        cur.execute('SELECT machine_id, day, i_unbal_avg, v_unbal_max FROM agg_day WHERE day > %s AND day <= %s '
                    'ORDER BY machine_id, day',
                    (local_day(end, cfg.tz) - datetime.timedelta(days=weights['trend_window_days']),
                     local_day(end, cfg.tz)))
        days = cur.fetchall()
    ranking = []
    for machine_id in cfg.machine_ids():
        score = 0.0
        reasons = []
        suspect = []
        for alert in alerts:
            if alert['machine_id'] != machine_id:
                continue
            if alert['kind'] == 'sensor':
                suspect.append(alert['rule'])
                continue
            if alert['cause'] == 'supply':
                reasons.append(alert['rule'] + ' (' + alert['severity'] + ', cause supply: shared by all machines, '
                               'not this machine) from ' + fmt_local(alert['started_at'], cfg.tz))
                continue
            points = weights['critical_alert'] if alert['severity'] == 'critical' else weights['warning_alert']
            score = score + points
            # Say "risk points" and the alert limit, so the LLM cannot read the points as a % threshold
            reasons.append(alert['rule'] + ' ' + alert['severity'] + ' alert: peak ' + str(alert['peak_value']) +
                           ' % against a limit of ' + str(alert['threshold']) + ' %, from ' +
                           fmt_local(alert['started_at'], cfg.tz) + ' (adds ' + str(points) + ' risk points)')
        # Trend of daily current unbalance (least-squares slope, %-points per week)
        series = [(d['day'], d['i_unbal_avg']) for d in days if d['machine_id'] == machine_id and d['i_unbal_avg'] is not None]
        slope = trend_per_week(series)
        latest = series[-1][1] if series else None
        if slope is not None and slope > weights['rising_slope_pct_per_week']:
            points = round(slope * weights['trend_per_pct_per_week'], 1)
            score = score + points
            reasons.append('current unbalance rising ' + format(slope, '.2f') + ' %-points per week, now '
                           + format(latest, '.2f') + ' % (adds ' + str(points) + ' risk points)')
        if suspect:
            score = score + weights['data_suspect']
            reasons.append('data suspect: sensor problem ' + ', '.join(sorted(set(suspect))) + ' in the period')
        score = round(max(0.0, score), 1)
        # Plain verdict for the dashboard: one critical alert's points = act today, one warning's = check soon
        if score >= weights['critical_alert']:
            health = 'critical'
        elif score >= weights['warning_alert']:
            health = 'warning'
        else:
            health = 'good'
        ranking.append({'machine': machine_id, 'score': score, 'health': health,
                        'current_unbalance_now_pct': round(latest, 2) if latest is not None else None,
                        'current_unbalance_trend_pct_per_week': round(slope, 2) if slope is not None else None,
                        'reasons': reasons or ['no electrical alerts and no rising trend']})
    ranking.sort(key=lambda item: item['score'], reverse=True)
    for k in range(len(ranking)):
        ranking[k]['rank'] = k + 1
    return {'as_of': fmt_local(end, cfg.tz), 'lookback_days': weights['lookback_days'], 'ranking': ranking,
            'method': 'risk points: critical alert ' + str(weights['critical_alert']) + ' points, warning ' +
                      str(weights['warning_alert']) + ' points, rising current unbalance ' +
                      str(weights['trend_per_pct_per_week']) + ' points per %-point/week; supply-caused alerts are '
                      'reported but not scored against the machine; health: act today from ' +
                      str(weights['critical_alert']) + ' points, check soon from ' + str(weights['warning_alert']) +
                      ' points'}


def trend_per_week(series):
    """Purpose: least-squares slope of (day, value) points, in value units per 7 days.
    Returns: None with fewer than 3 points.
    Formula: slope = sum((x - x_mean)(y - y_mean)) / sum((x - x_mean)^2), x in days."""
    if len(series) < 3:
        return None
    first_day = series[0][0]
    xs = [(day - first_day).days for day, _ in series]
    ys = [value for _, value in series]
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    top = 0.0
    bottom = 0.0
    for k in range(len(xs)):
        top = top + (xs[k] - x_mean) * (ys[k] - y_mean)
        bottom = bottom + (xs[k] - x_mean) ** 2
    if bottom == 0:
        return None
    return top / bottom * 7.0


def estimate_savings(ctx, switch_off_after_min=None, machines=None, start=None, end=None, period=None):
    """Purpose: kWh, AED and kg CO2 saved if idle machines were switched off after N minutes,
    for the period and annualised.
    Algorithm: in each run of consecutive mostly-idle 10-minute pieces, the idle kWh after the first
               N minutes is saveable; priced at that day's marginal rate and emission factor.
    Assumption: restart energy and warm-up time are not counted (a stated simplification)."""
    cfg = ctx.cfg
    if switch_off_after_min is None:
        switch_off_after_min = cfg.settings['savings']['switch_off_after_min']
    shortest = cfg.bucket_s // 60                       # the rule works on 10-minute pieces
    if switch_off_after_min < shortest or switch_off_after_min > 24 * 60:
        raise QueryError('switch_off_after_min must be between ' + str(shortest) + ' and 1440')
    machine_ids = resolve_machines(cfg, machines)
    rng = resolve_range(cfg, ctx.data, start, end, period)
    idle_share = cfg.thresholds['electrical']['long_idle']['idle_share']
    keep_pieces = int(switch_off_after_min * 60 // cfg.bucket_s)
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT a.machine_id, a.bucket_start, a.idle_s, a.observed_s, a.idle_kwh, d.marginal_rate, '
                    'd.ef_kg_per_kwh FROM agg_10m a JOIN agg_day d ON d.machine_id = a.machine_id AND '
                    'd.day = (a.bucket_start AT TIME ZONE %s)::date WHERE a.machine_id = ANY(%s) '
                    'AND a.bucket_start >= %s AND a.bucket_start < %s ORDER BY a.machine_id, a.bucket_start',
                    (cfg.settings['timezone'], machine_ids, rng['start'], rng['end']))
        pieces = cur.fetchall()
    results = {}
    previous = None
    previous_idle = False
    run_length = 0
    for piece in pieces:
        machine_id = piece['machine_id']
        totals = results.setdefault(machine_id, {'kwh': 0.0, 'aed': 0.0, 'co2_kg': 0.0, 'idle_runs': 0})
        mostly_idle = piece['observed_s'] > 0 and piece['idle_s'] >= idle_share * piece['observed_s']
        continues = previous is not None and previous['machine_id'] == machine_id and \
            (piece['bucket_start'] - previous['bucket_start']).total_seconds() == cfg.bucket_s
        if mostly_idle:
            run_length = run_length + 1 if continues and previous_idle else 1
            if run_length == keep_pieces + 1:
                totals['idle_runs'] += 1
            if run_length > keep_pieces:
                totals['kwh'] += piece['idle_kwh']
                totals['aed'] += piece['idle_kwh'] * (piece['marginal_rate'] or 0.0)
                totals['co2_kg'] += piece['idle_kwh'] * (piece['ef_kg_per_kwh'] or 0.0)
        else:
            run_length = 0
        previous = piece
        previous_idle = mostly_idle
    days = (rng['end'] - rng['start']).total_seconds() / 86400.0
    rows = []
    plant = {'kwh': 0.0, 'aed': 0.0, 'co2_kg': 0.0}
    for machine_id in machine_ids:
        totals = results.get(machine_id, {'kwh': 0.0, 'aed': 0.0, 'co2_kg': 0.0, 'idle_runs': 0})
        for key in plant:
            plant[key] += totals[key]
        rows.append({'machine': machine_id, 'saved_kwh': round(totals['kwh'], 2), 'saved_aed': round(totals['aed'], 2),
                     'saved_co2_kg': round(totals['co2_kg'], 2), 'idle_runs_longer_than_rule': totals['idle_runs'],
                     'annualised_kwh': round(totals['kwh'] * 365.0 / days, 1),
                     'annualised_aed': round(totals['aed'] * 365.0 / days, 1),
                     'annualised_co2_kg': round(totals['co2_kg'] * 365.0 / days, 1)})
    return {'rule': 'switch off after ' + str(switch_off_after_min) + ' minutes idle', 'rows': rows,
            'plant_total': {'saved_kwh': round(plant['kwh'], 2), 'saved_aed': round(plant['aed'], 2),
                            'saved_co2_kg': round(plant['co2_kg'], 2),
                            'annualised_aed': round(plant['aed'] * 365.0 / days, 1),
                            'annualised_kwh': round(plant['kwh'] * 365.0 / days, 1)},
            'period_days': round(days, 2),
            'range_used': [fmt_local(rng['start'], cfg.tz), fmt_local(rng['end'], cfg.tz)],
            'method': 'idle kWh after the first N minutes of each idle run (10-minute resolution), at the '
                      'marginal tariff rate; annualised = period value x 365 / period days; restart energy '
                      'not counted', 'notes': rng['notes']}


def compare_periods(ctx, measures, a_start=None, a_end=None, a_period=None, b_start=None, b_end=None, b_period=None,
                    machines=None, agg='avg'):
    """Purpose: the same measures over two periods, with difference and change in %.
    Period A is the newer one by convention ('this week vs last week': A = this week).
    Like for like: when one period is not finished (so far) and the other is, the finished one is cut to
    the other's length, so a half week is never compared with a whole one (whichever order they come in)."""
    rng_a = resolve_range(ctx.cfg, ctx.data, a_start, a_end, a_period)
    rng_b = resolve_range(ctx.cfg, ctx.data, b_start, b_end, b_period)
    like_note = []
    for unfinished, finished, label in ((rng_a, rng_b, 'B'), (rng_b, rng_a, 'A')):
        length = unfinished['end'] - unfinished['start']
        if unfinished['so_far'] and not finished['so_far'] and finished['end'] - finished['start'] > length:
            finished['end'] = finished['start'] + length
            like_note = [label + ' cut to the same length (' + fmt_local(finished['start'], ctx.cfg.tz) + ' to ' +
                         fmt_local(finished['end'], ctx.cfg.tz) + ') because the other period is not finished: '
                         'like for like']
    result_a = query(ctx.conn, ctx.cfg, ctx.data, measures, machines, rng_a['start'].isoformat(),
                     rng_a['end'].isoformat(), None, 'total', agg=agg)
    result_b = query(ctx.conn, ctx.cfg, ctx.data, measures, machines, rng_b['start'].isoformat(),
                     rng_b['end'].isoformat(), None, 'total', agg=agg)
    rows_b = {}
    for row in result_b['rows']:
        rows_b[row['machine']] = row
    rows = []
    for row_a in result_a['rows']:
        row_b = rows_b.get(row_a['machine'], {})
        row = {'machine': row_a['machine']}
        for name in result_a['units']:
            value_a = row_a.get(name)
            value_b = row_b.get(name)
            row[name] = {'a': value_a, 'b': value_b}
            if value_a is not None and value_b is not None:
                row[name]['difference'] = round(value_a - value_b, 4)
                if value_b != 0:
                    row[name]['change_pct'] = round(100.0 * (value_a - value_b) / abs(value_b), 2)
        rows.append(row)
    return {'rows': rows, 'units': result_a['units'],
            'period_a': result_a['provenance']['range_used'], 'period_b': result_b['provenance']['range_used'],
            'notes': ['difference = A - B; change % relative to B'] + like_note + result_a['provenance']['notes'] +
                     result_b['provenance']['notes']}


def get_report(ctx, start=None, end=None, period=None, machines=None):
    """Purpose: a whole report in one call (month, year or any period): totals, per machine, per month,
    change against the period just before (same length), alerts, data coverage, the best saving and ONE action.
    Built only from the other tools, so its numbers always match the dashboard and the other answers.
    Assumption: a period longer than the data is cut to the data (with a note); it is never scaled up to a year."""
    cfg = ctx.cfg
    rng = resolve_range(cfg, ctx.data, start, end, period)
    span = (rng['start'].isoformat(), rng['end'].isoformat())
    cost = get_energy_cost(ctx, machines, *span)
    total = cost['plant_total']
    rows = cost['rows']                         # one row per machine: never sampled
    # A machine with no data at all counts as 0 % covered, so one silent meter cannot hide behind the others
    coverage = [r.get('coverage_pct') or 0.0 for r in rows]
    report = {'range_used': cost['provenance']['range_used'], 'so_far': rng['so_far'],
              'totals': {'energy_kwh': total['energy_kwh'], 'cost_aed': total['cost_aed'],
                         'idle_cost_aed': total['idle_cost_aed'],
                         'idle_share_of_energy_pct': total.get('idle_share_of_energy_pct'),
                         'co2_kg': total['co2_kg'], 'missing_h': total['missing_h'],
                         'data_coverage_pct': round(sum(coverage) / len(coverage), 1) if coverage else None},
              'per_machine': [{'machine': r['machine'], 'energy_kwh': r.get('energy_kwh'), 'cost_aed': r.get('cost_aed'),
                               'idle_cost_aed': r.get('idle_cost_aed'), 'coverage_pct': r.get('coverage_pct')} for r in rows],
              'notes': rng['notes'] + cost['notes']}

    # Per month when the period spans more than one month, with the days each month really covers
    first_month = local_day(rng['start'], cfg.tz).replace(day=1)
    last_month = local_day(rng['end'] - datetime.timedelta(microseconds=1), cfg.tz).replace(day=1)
    if first_month != last_month:
        months = {}
        for row in get_energy_cost(ctx, machines, *span, group_by='month')['rows']:
            month = months.setdefault(row['period'], {'month': row['period'], 'energy_kwh': 0.0, 'cost_aed': 0.0,
                                                      'idle_cost_aed': 0.0})
            for key in ('energy_kwh', 'cost_aed', 'idle_cost_aed'):
                month[key] = round(month[key] + (row.get(key) or 0.0), 2)
        for month in months.values():
            begin = datetime.date.fromisoformat(month['month'][:10])
            after = (begin + datetime.timedelta(days=32)).replace(day=1)
            covered = min(rng['end'], day_start(after, cfg.tz)) - max(rng['start'], day_start(begin, cfg.tz))
            month['days_covered'] = round(covered.total_seconds() / 86400.0, 1)
        report['per_month'] = [months[k] for k in sorted(months)]

    # Change against the period just before, same length (like for like); none if the data does not reach back
    length = rng['end'] - rng['start']
    before = (rng['start'] - length, rng['start'])
    if before[0] < ctx.data['first_ts']:
        report['vs_previous'] = None
        report['notes'].append('the data does not cover the ' + format(length.total_seconds() / 86400.0, '.1f') +
                               ' days before ' + fmt_local(rng['start'], cfg.tz) + ': no comparison')
    else:
        prev_total = get_energy_cost(ctx, machines, before[0].isoformat(), before[1].isoformat())['plant_total']
        change = {}
        for key in ('energy_kwh', 'cost_aed', 'idle_cost_aed'):
            if prev_total[key]:
                change[key + '_change_pct'] = round(100.0 * (total[key] - prev_total[key]) / prev_total[key], 1)
        report['vs_previous'] = {'range_used': [fmt_local(before[0], cfg.tz), fmt_local(before[1], cfg.tz)],
                                 'cost_aed': prev_total['cost_aed'], 'energy_kwh': prev_total['energy_kwh'], **change}

    # Alerts counted in SQL (no row limit), for the machines asked; the 3 shown are the most severe, newest first
    wanted = resolve_machines(cfg, machines)
    where = ("machine_id = ANY(%s) AND started_at < %s AND ended_at > %s AND rule <> 'long_idle' "
             "AND severity IN ('critical', 'warning')")
    args = (wanted, rng['end'], rng['start'])
    with ctx.conn.cursor() as cur:
        cur.execute('SELECT count(*) FILTER (WHERE severity = %s) AS critical, count(*) FILTER (WHERE severity = %s) '
                    'AS warning, count(*) FILTER (WHERE acked_at IS NULL) AS not_handled FROM alerts WHERE ' + where,
                    ('critical', 'warning', *args))
        report['alerts'] = dict(cur.fetchone())
        cur.execute('SELECT machine_id, rule, severity, started_at FROM alerts WHERE ' + where +
                    " ORDER BY severity = 'critical' DESC, started_at DESC LIMIT 3", args)
        report['alerts']['top'] = [{'machine': r['machine_id'], 'rule': r['rule'], 'severity': r['severity'],
                                    'from': fmt_local(r['started_at'], cfg.tz)} for r in cur.fetchall()]

    # Saving in THIS period (a report never scales a period up to a year)
    savings = estimate_savings(ctx, None, machines, *span)
    best = max(savings['rows'], key=lambda r: r['saved_aed']) if savings['rows'] else None
    report['savings'] = {'rule': savings['rule'], 'saved_aed': savings['plant_total']['saved_aed'],
                         'best_machine': best['machine'] if best else None,
                         'best_saved_aed': best['saved_aed'] if best else None}

    # ONE action first (the morning digest's rule): a machine of this report that needs attention NOW,
    # else the best saving of the period
    ranking = [r for r in rank_machine_risk(ctx)['ranking'] if r['machine'] in wanted]
    if ranking and ranking[0]['health'] in ('critical', 'warning'):
        worst = ranking[0]
        report['action'] = {'machine': worst['machine'], 'health_now': worst['health'], 'why': worst['reasons'][0]}
    elif best:
        report['action'] = {'machine': best['machine'], 'saved_aed_in_period': best['saved_aed'],
                            'why': 'switch it off when idle (' + savings['rule'] + ')'}
    return report


# Layer 3: flexible tools

def query_measures(ctx, measures, machines=None, start=None, end=None, period=None, grain='total', group_by=None,
                   agg='avg', filters=None):
    """Purpose: any catalog measure, for any machines, period and grain (see services/tools_api/query.py)."""
    return query(ctx.conn, ctx.cfg, ctx.data, measures, machines, start, end, period, grain, group_by, agg, filters)


def find_events(ctx, measure, op, value, min_duration_min=10, machines=None, start=None, end=None, period=None,
                grain='10min'):
    """Purpose: periods when a condition held for at least min_duration_min, with the peak value.
    Arguments: op - one of > >= < <=; grain - '10min' (10-minute averages, fast) or 'raw' (bounded).
    Returns: list of events (max 500)."""
    if op not in ('>', '>=', '<', '<='):
        raise QueryError('op must be one of > >= < <=')
    if grain not in ('10min', 'raw'):
        raise QueryError('grain must be 10min or raw')
    # The full series is scanned here; only the events (not the series) go back to the LLM
    result = query(ctx.conn, ctx.cfg, ctx.data, [measure], machines, start, end, period, grain, agg='avg',
                   sample=False)
    rows = result['rows']
    name = next(iter(result['units'].keys()))
    step_s = ctx.cfg.bucket_s if grain == '10min' else ctx.cfg.interval_s
    time_key = 'period' if grain == '10min' else 'time'
    events = []
    current = None
    for row in rows:
        number = row.get(name)
        holds = number is not None and compare(number, op, value)
        # Plant-time labels from query_measures; only the gaps between them are used, so no zone is needed
        moment = datetime.datetime.strptime(row[time_key][:16], '%Y-%m-%d %H:%M')  # noqa: DTZ007
        if grain == 'raw':
            moment = datetime.datetime.strptime(row[time_key], '%Y-%m-%d %H:%M:%S')  # noqa: DTZ007
        joins = current is not None and current['machine'] == row['machine'] and \
            (moment - current['last']).total_seconds() <= step_s * 1.5
        if holds and joins:
            current['last'] = moment
            current['values'].append(number)
        elif holds:
            if current is not None:
                events.append(current)
            current = {'machine': row['machine'], 'first': moment, 'last': moment, 'values': [number]}
        else:
            if current is not None:
                events.append(current)
            current = None
    if current is not None:
        events.append(current)

    shown = []
    for event in events:
        duration_min = ((event['last'] - event['first']).total_seconds() + step_s) / 60.0
        if duration_min < min_duration_min:
            continue
        peak = max(event['values']) if op in ('>', '>=') else min(event['values'])
        shown.append({'machine': event['machine'], 'from': event['first'].strftime('%Y-%m-%d %H:%M'),
                      'to': (event['last'] + datetime.timedelta(seconds=step_s)).strftime('%Y-%m-%d %H:%M'),
                      'duration_min': round(duration_min, 1), 'peak': round(peak, 4),
                      'average': round(sum(event['values']) / len(event['values']), 4)})
    return {'condition': name + ' ' + op + ' ' + str(value) + ' for >= ' + str(min_duration_min) + ' min',
            'unit': result['units'][name], 'grain': grain, 'events': shown[:500], 'count': len(shown),
            'provenance': result['provenance']}


def compare(number, op, value):
    """Purpose: evaluate 'number op value' without eval()."""
    if op == '>':
        return number > value
    if op == '>=':
        return number >= value
    if op == '<':
        return number < value
    return number <= value


def calculate(ctx, expression):
    """Purpose: arithmetic for direct API callers, who bring their own numbers (the chat checks its numbers
    against its tool results in chat.run_calculate)."""
    result = calc.calculate(expression)
    result.pop('literals')
    return result


# Layer 4: guarded SQL

def sql_readonly(ctx, statement):
    """Purpose: one checked SELECT on 5 safe views (last resort; answers are marked ad-hoc)."""
    if ctx.sandbox_conn_factory is None:
        raise QueryError('sql_readonly is switched off for this agent key')
    return sandbox.run(ctx.sandbox_conn_factory, ctx.cfg, statement)


# Tool registry: name -> (function, layer, description, JSON schema). Sent to the LLM.

TOOLS = [
    ('describe_data', describe_data, 1,
     'What data exists: machines (ids, names, aliases, idle rules), every measure with unit and meaning, grains, '
     'groupings, and the first/newest reading. Call first when unsure what to ask for.',
     {}),
    ('get_reference', get_reference, 1,
     'Researched facts with source links: tariff, emission_factor, standards, idle_rules, limits_40s (what 40-second '
     'data cannot detect and which sensor would be needed), machines, thresholds.',
     {'topic': {'type': 'string', 'enum': ['tariff', 'emission_factor', 'standards', 'idle_rules', 'limits_40s',
                                           'machines', 'thresholds']}}, ['topic']),
    ('get_plant_status', get_plant_status, 2,
     'Right now: each machine state (running/idle/off/offline), last reading time, latest V, I, P per phase, open alerts.',
     {'machines': MACHINES_PROP}),
    ('get_energy_cost', get_energy_cost, 2,
     'Energy (kWh), cost (AED, excl. VAT), idle kWh, idle cost, run/idle/off hours, CO2 (kg), coverage and missing hours, '
     'shares in %, plant total. ' + PERIOD_HELP,
     dict(RANGE_PROPS, machines=MACHINES_PROP,
          group_by={'type': 'string', 'enum': ['machine', 'day', 'week', 'month']})),
    ('get_carbon_footprint', get_carbon_footprint, 2,
     'Carbon (kg and t CO2, location-based Scope 2) with the emission factor and its source, missing hours, and a '
     'separately labelled estimate if nothing were missing. ' + PERIOD_HELP,
     dict(RANGE_PROPS, machines=MACHINES_PROP,
          group_by={'type': 'string', 'enum': ['month', 'day', 'machine', 'total']})),
    ('get_alerts', get_alerts, 2,
     'Alerts (electrical and sensor) with value, threshold, standard and clause, cause (supply/machine/sensor), '
     'plain explanation and data-suspect mark. long_idle alerts only with include_idle=true.',
     dict(RANGE_PROPS, machine=MACHINES_PROP, kind={'type': 'string', 'enum': ['electrical', 'sensor']},
          rule={'type': 'string'}, open_only={'type': 'boolean'}, include_idle={'type': 'boolean'})),
    ('get_data_quality', get_data_quality, 2,
     'Data and meter health: coverage %, missing hours and missing windows, duplicates, refused rows by reason, '
     'flagged and frozen readings, sensor alerts. ' + PERIOD_HELP,
     dict(RANGE_PROPS, machines=MACHINES_PROP)),
    ('rank_machine_risk', rank_machine_risk, 2,
     'Which machine to worry about: ranking with a score and the reasons (electrical alerts in the last 7 days, '
     'rising current-unbalance trend, data-suspect marks).',
     {'as_of': {'type': 'string', 'description': 'optional local date-time; default = newest reading'}}),
    ('estimate_savings', estimate_savings, 2,
     'What-if: kWh, AED and kg CO2 saved by switching idle machines off after N minutes. saved_* = in the period '
     'only; annualised_* = per year (use these for "a year" / "per year" questions). ' + PERIOD_HELP,
     dict(RANGE_PROPS, machines=MACHINES_PROP, switch_off_after_min={'type': 'integer'})),
    ('get_report', get_report, 2,
     'A whole report in one call (monthly, yearly or any period): totals, per machine, per month, change vs the '
     'period just before, alerts, data coverage, best saving and one action. ' + PERIOD_HELP,
     dict(RANGE_PROPS, machines=MACHINES_PROP)),
    ('calculate', calculate, 2,
     'Arithmetic on numbers from earlier tool results of this question: + - * /, brackets, round, min, max, abs. '
     'E.g. cost per running hour = cost_aed / run_h.',
     {'expression': {'type': 'string', 'description': 'e.g. "5964.47 / 168.5"'}}, ['expression']),
    ('compare_periods', compare_periods, 2,
     'Compare measures between period A (newer) and period B: both values, difference (A-B) and change %. '
     'Each period by start/end or a named period.',
     {'measures': {'type': 'array', 'items': {'type': 'string'}}, 'machines': MACHINES_PROP,
      'a_start': {'type': 'string'}, 'a_end': {'type': 'string'}, 'a_period': {'type': 'string', 'enum': PERIOD_NAMES},
      'b_start': {'type': 'string'}, 'b_end': {'type': 'string'}, 'b_period': {'type': 'string', 'enum': PERIOD_NAMES},
      'agg': {'type': 'string', 'enum': ['avg', 'min', 'max']}}, ['measures']),
    ('query_measures', query_measures, 3,
     'Any catalog measure (per-phase V/I/P, kW, kVA, pf, unbalance, energy, cost, CO2, hours in state, coverage, '
     'quality counts) for any machines, period and grain (raw single readings up to 7 machine-days, 10min, hour, day, '
     'week, month, total), grouped by hour_of_day / weekday / shift / state, agg avg|min|max|sum|count|p95, '
     'filters {"state": ["idle"], "exclude_flagged": true}. ' + PERIOD_HELP,
     dict(RANGE_PROPS, measures={'type': 'array', 'items': {'type': 'string'}}, machines=MACHINES_PROP,
          grain={'type': 'string', 'enum': ['raw', '10min', 'hour', 'day', 'week', 'month', 'total']},
          group_by={'type': 'array', 'items': {'type': 'string', 'enum': ['hour_of_day', 'weekday', 'shift', 'state']}},
          agg={'type': 'string', 'enum': ['avg', 'min', 'max', 'sum', 'count', 'p95']},
          filters={'type': 'object'}), ['measures']),
    ('find_events', find_events, 3,
     'When did a condition hold, e.g. v_unbal_pct > 1 for at least 30 minutes? Returns periods with duration, '
     'peak and average. grain 10min (10-minute averages) or raw. ' + PERIOD_HELP,
     dict(RANGE_PROPS, measure={'type': 'string'}, op={'type': 'string', 'enum': ['>', '>=', '<', '<=']},
          value={'type': 'number'}, min_duration_min={'type': 'number'}, machines=MACHINES_PROP,
          grain={'type': 'string', 'enum': ['10min', 'raw']}), ['measure', 'op', 'value']),
    ('sql_readonly', sql_readonly, 4,
     'LAST RESORT, only if no other tool can express the question: one SELECT on the views v_readings '
     '(raw, last 30 days, local_ts), v_agg_10m, v_agg_day, v_alerts, v_quality. Max 1,000 rows. Answer is ad-hoc.',
     {'statement': {'type': 'string'}}, ['statement']),
]


def tool_schemas(allow_sql=True):
    """Purpose: the tool list in the OpenAI function-calling format (Groq and /tools both use it)."""
    schemas = []
    for item in TOOLS:
        name, _, layer, description, properties = item[0], item[1], item[2], item[3], item[4]
        if name == 'sql_readonly' and not allow_sql:
            continue
        required = item[5] if len(item) > 5 else []
        schemas.append({'type': 'function', 'function': {
            'name': name, 'description': '[layer ' + str(layer) + '] ' + description,
            'parameters': {'type': 'object', 'properties': properties, 'required': required}}})
    return schemas


def run_tool(ctx, name, arguments):
    """Purpose: call one tool by name with checked arguments.
    Returns: the tool's dict. Raises QueryError for an unknown tool or bad arguments."""
    for item in TOOLS:
        if item[0] == name:
            if not isinstance(arguments, dict):
                raise QueryError('arguments must be an object')
            allowed = set(item[4].keys())
            for key in arguments:
                if key not in allowed:
                    raise QueryError('unknown argument "' + key + '" for ' + name, sorted(allowed))
            try:
                return item[1](ctx, **arguments)
            except TypeError as error:
                raise QueryError('bad arguments for ' + name + ': ' + str(error)) from error
    raise QueryError('unknown tool ' + str(name), [item[0] for item in TOOLS])


def to_json(result):
    """Purpose: JSON text of a tool result (dates as text)."""
    return json.dumps(result, default=str)
