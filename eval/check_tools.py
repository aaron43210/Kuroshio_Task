# Tool-Level Checks D5 (no LLM, runs in CI) - PRD 9.8
#
# Problem : prove that query_measures (and so every tool built on it) returns the same number as
#           an independent pandas calculation, for every catalog measure x grain x aggregation,
#           including random ragged ranges that exercise the router (days + 10-minute ends).
# Output  : PASS/FAIL counts per group; exit code 1 unless 100 % pass.
#
# Algorithm:
#   Step 1: build the pandas truth frame (eval/truth.py): each reading with dt, state, excluded.
#   Step 2: for each check, call the tool in-process and compute the same value with pandas.
#   Step 3: compare with a relative tolerance of 1e-4 and print the summary.

import datetime
import random
import sys

import numpy as np
import pandas as pd

from eval.truth import raw_frame
from services.shared import db
from services.shared.config import get_config
from services.shared.timeutil import ceil_bucket, floor_bucket
from services.tools_api.tools import ToolContext, run_tool

TOLERANCE = 1e-4
SUM_MEASURES = {'energy_kwh': 'kwh', 'idle_kwh': 'idle_kwh', 'run_h': 'run_h', 'idle_h': 'idle_h',
                'off_h': 'off_h', 'observed_h': 'obs_h'}
MEAN_MEASURES = ['v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3']


def prepared_frame(cfg):
    """Purpose: the truth frame with the per-reading columns the checks add up."""
    frame = raw_frame(cfg).copy()
    included = ~frame['excluded']
    frame['idle_kwh'] = np.where(frame['state'] == 'idle', frame['kwh'], 0.0)
    frame['run_h'] = np.where(frame['state'] == 'running', frame['obs_s'], 0.0) / 3600.0
    frame['idle_h'] = np.where(frame['state'] == 'idle', frame['obs_s'], 0.0) / 3600.0
    frame['off_h'] = np.where(frame['state'] == 'off', frame['obs_s'], 0.0) / 3600.0
    frame['obs_h'] = frame['obs_s'] / 3600.0
    frame['s_kvah'] = np.where(included, (frame['v_l1'] * frame['i_l1'] + frame['v_l2'] * frame['i_l2'] +
                                          frame['v_l3'] * frame['i_l3']) / 1000.0 * frame['dt'] / 3600.0, 0.0)
    volts = frame[['v_l1', 'v_l2', 'v_l3']]
    frame['v_unbal'] = (volts.sub(volts.mean(axis=1), axis=0).abs().max(axis=1) / volts.mean(axis=1) * 100.0)
    amps = frame[['i_l1', 'i_l2', 'i_l3']]
    frame['i_unbal'] = (amps.sub(amps.mean(axis=1), axis=0).abs().max(axis=1) / amps.mean(axis=1) * 100.0)
    frame['bucket'] = frame['ts'].dt.floor('10min')
    return frame


def pandas_value(frame, cfg, machine_id, start, end, measure, agg):
    """Purpose: the expected value of one measure over readings whose 10-minute piece lies in [start, end)."""
    part = frame[(frame['machine_id'] == machine_id) & (frame['bucket'] >= start) & (frame['bucket'] < end)]
    good = part[~part['excluded']]
    if measure in SUM_MEASURES:
        return part[SUM_MEASURES[measure]].sum()
    if measure == 'p_total':
        if agg == 'avg':
            return good['kwh'].sum() * 3600.0 / good['dt'].sum()
        return good['kw'].max() if agg == 'max' else good['kw'].min()
    if measure == 'pf':
        return good['kwh'].sum() / good['s_kvah'].sum()
    if measure == 'v_unbal_pct':
        if agg == 'avg':
            return (good['v_unbal'] * good['dt']).sum() / good['dt'].sum()
        return good['v_unbal'].max()
    if measure == 'i_unbal_pct':
        on = good[good['state'] != 'off']
        if agg == 'avg':
            return (on['i_unbal'] * on['dt']).sum() / on['dt'].sum() if len(on) else None
        return on['i_unbal'].max() if len(on) else None
    # per-phase mean measures
    if agg == 'avg':
        return (good[measure] * good['dt']).sum() / good['dt'].sum()
    if agg == 'min':
        return good[measure].min()
    return good[measure].max()


def close(a, b):
    """Purpose: equal within the relative tolerance (None only equals None)."""
    if a is None or b is None or (isinstance(b, float) and np.isnan(b)):
        return a is None and (b is None or (isinstance(b, float) and np.isnan(b)))
    return abs(a - b) <= TOLERANCE * max(1.0, abs(a), abs(b))


def main():
    """Purpose: Steps 1-3."""
    cfg = get_config()
    frame = prepared_frame(cfg)
    rng = random.Random(7)
    results = {}
    failures = []
    conn = db.connect('reader')
    ctx = ToolContext(cfg, conn)
    tz = cfg.tz

    def record(group, ok, detail):
        results.setdefault(group, [0, 0])
        results[group][0 if ok else 1] += 1
        if not ok:
            failures.append(group + ': ' + detail)

    def tool_total(measure, machine_id, start, end, agg):
        reply = run_tool(ctx, 'query_measures', {'measures': [measure], 'machines': [machine_id],
                                                 'start': start.astimezone(tz).isoformat(),
                                                 'end': end.astimezone(tz).isoformat(), 'grain': 'total', 'agg': agg})
        return reply['rows'][0][measure]

    measure_aggs = [(m, 'sum') for m in SUM_MEASURES] + [('p_total', 'avg'), ('p_total', 'max'), ('p_total', 'min'),
                                                         ('pf', 'avg'), ('v_unbal_pct', 'avg'), ('v_unbal_pct', 'max'),
                                                         ('i_unbal_pct', 'avg'), ('i_unbal_pct', 'max')]
    for name in MEAN_MEASURES:
        for agg in ('avg', 'min', 'max'):
            measure_aggs.append((name, agg))

    # Check 1: random ragged ranges through the router (days + 10-minute ends), every measure
    first = frame['ts'].min()
    last = frame['ts'].max()
    for _k in range(12):
        start = first + datetime.timedelta(minutes=rng.randint(0, 20 * 24 * 60))
        end = start + datetime.timedelta(minutes=rng.randint(30, 6 * 24 * 60))
        end = min(end, last)
        machine_id = rng.choice(cfg.machine_ids())
        used_start = ceil_bucket(start.to_pydatetime(), cfg.bucket_s)
        used_end = floor_bucket(end.to_pydatetime(), cfg.bucket_s)
        for measure, agg in measure_aggs:
            got = tool_total(measure, machine_id, start.to_pydatetime(), end.to_pydatetime(), agg)
            want = pandas_value(frame, cfg, machine_id, pd.Timestamp(used_start), pd.Timestamp(used_end), measure, agg)
            record('router ranges x all measures', close(got, want),
                   machine_id + ' ' + str(start) + ' ' + measure + ' ' + agg + ' got ' + str(got) + ' want ' + str(want))

    # Check 2: day grain for one week, all machines, sum measures and per-phase averages
    reply = run_tool(ctx, 'query_measures', {'measures': list(SUM_MEASURES) + MEAN_MEASURES, 'start': '2026-11-16',
                                             'end': '2026-11-22', 'grain': 'day'})
    for row in reply['rows']:
        day = datetime.date.fromisoformat(row['period'])
        start = pd.Timestamp(datetime.datetime(day.year, day.month, day.day, tzinfo=tz))
        end = start + pd.Timedelta(days=1)
        for measure in list(SUM_MEASURES) + MEAN_MEASURES:
            want = pandas_value(frame, cfg, row['machine'], start, end, measure, 'avg')
            record('day grain x measures', close(row[measure], want),
                   row['machine'] + ' ' + row['period'] + ' ' + measure + ' got ' + str(row[measure]) + ' want ' + str(want))

    # Check 3: raw readings (single values) and p95 on the raw path
    sample = frame.sample(n=40, random_state=3)
    for _, reading in sample.iterrows():
        local = reading['ts'].tz_convert(cfg.settings['timezone'])
        reply = run_tool(ctx, 'query_measures', {'measures': ['v', 'i', 'p'], 'machines': [reading['machine_id']],
                                                 'start': local.strftime('%Y-%m-%dT%H:%M:%S'),
                                                 'end': (local + pd.Timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%S'),
                                                 'grain': 'raw'})
        row = reply['rows'][0]
        ok = True
        for name in MEAN_MEASURES:
            ok = ok and close(row[name], float(np.float32(reading[name])))
        record('raw single readings', ok, reading['machine_id'] + ' ' + str(local))
    for machine_id in cfg.machine_ids():
        reply = run_tool(ctx, 'query_measures', {'measures': ['p_total'], 'machines': [machine_id],
                                                 'start': '2026-12-01', 'end': '2026-12-01', 'agg': 'p95'})
        start = pd.Timestamp(datetime.datetime(2026, 12, 1, tzinfo=tz))
        part = frame[(frame['machine_id'] == machine_id) & (frame['ts'] >= start) &
                     (frame['ts'] < start + pd.Timedelta(days=1)) & (~frame['excluded'])]
        want = float(np.percentile(part['kw'], 95))
        record('raw p95', close(reply['rows'][0]['p_total'], want), machine_id)

    conn.close()
    total_pass = 0
    total = 0
    for group, (passed, failed) in results.items():
        print(('PASS' if failed == 0 else 'FAIL'), '-', group + ':', passed, 'of', passed + failed)
        total_pass = total_pass + passed
        total = total + passed + failed
    for line in failures[:10]:
        print('  ', line)
    print('D5 tool checks:', total_pass, 'of', total, '=', format(100.0 * total_pass / total, '.1f'), '%')
    sys.exit(0 if total_pass == total else 1)


if __name__ == "__main__":
    main()
