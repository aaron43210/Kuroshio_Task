# Metric and Scenario Check (no LLM, runs in CI) - deliverable 3 proof, PRD 13.4
#
# Problem : prove that the stored day totals equal an independent calculation, and that every
#           designed scenario produced the right result (outage = missing, supply vs machine, ...).
# Inputs  : the database (after a load) and data/generated/readings.csv.gz
# Output  : a PASS/FAIL line per check; exit code 1 if any check fails.
#
# Algorithm:
#   Step 1: compute the pandas truth per machine-day (eval/truth.py).
#   Step 2: read agg_day and compare every machine-day and every metric (relative tolerance 1e-4).
#   Step 3: scenario checks against the alerts table and coverage.

import datetime
import sys

from eval.truth import daily_truth
from services.shared import db
from services.shared.config import get_config

TOLERANCE = 1e-4      # relative; 32-bit storage rounding is ~1e-7
METRICS = ['energy_kwh', 'idle_kwh', 'run_s', 'idle_s', 'off_s', 'observed_s', 'n_samples',
           'cost_aed', 'idle_cost_aed', 'co2_kg']


def close(a, b):
    """Purpose: equal within the tolerance (relative, with an absolute floor for values near 0)."""
    return abs(a - b) <= TOLERANCE * max(1.0, abs(a), abs(b))


def check_day_totals(cur, cfg, results):
    """Purpose: Steps 1-2. Appends (name, ok, detail) to results."""
    truth = daily_truth(cfg)
    cur.execute('SELECT * FROM agg_day ORDER BY machine_id, day')
    stored = {}
    for row in cur.fetchall():
        stored[(row['machine_id'], row['day'])] = row
    mismatches = []
    for (machine_id, day), expected in truth.iterrows():
        row = stored.get((machine_id, day))
        if row is None:
            mismatches.append(machine_id + ' ' + str(day) + ': no day row')
            continue
        for metric in METRICS:
            if metric not in expected:
                continue
            if not close(float(row[metric] or 0.0), float(expected[metric])):
                mismatches.append(machine_id + ' ' + str(day) + ' ' + metric + ': db ' +
                                  format(float(row[metric] or 0), '.4f') + ' vs truth ' + format(float(expected[metric]), '.4f'))
    extra = set(stored) - set(truth.index)
    for key in extra:
        mismatches.append(key[0] + ' ' + str(key[1]) + ': day row with no delivered readings')
    results.append(('day totals = independent pandas truth (' + str(len(truth)) + ' machine-days x ' +
                    str(len(METRICS)) + ' metrics)', len(mismatches) == 0, '; '.join(mismatches[:5])))


def find_alert(cur, rule, machine_id, day, cause=None):
    """Purpose: an alert of a rule for a machine that overlaps a local day (optionally with a cause)."""
    cfg = get_config()
    start = datetime.datetime.combine(datetime.date.fromisoformat(day), datetime.time(0), tzinfo=cfg.tz)
    end = start + datetime.timedelta(days=1)
    cur.execute('SELECT * FROM alerts WHERE rule = %s AND machine_id = %s AND started_at < %s AND ended_at > %s',
                (rule, machine_id, end, start))
    rows = cur.fetchall()
    if cause is not None:
        rows = [row for row in rows if row['cause'] == cause]
    return rows


def check_scenarios(cur, cfg, results):
    """Purpose: Step 3 - every designed event produced its expected result."""
    ev = cfg.scenario['events']

    # Outage: missing, never zero
    outage_day = ev['meter_outage']['from'][:10]
    cur.execute('SELECT observed_s FROM agg_day WHERE machine_id = %s AND day = %s',
                (ev['meter_outage']['machine'], outage_day))
    observed_h = cur.fetchone()['observed_s'] / 3600.0
    results.append(('outage day ' + outage_day + ' has 10 h missing (observed ' + format(observed_h, '.2f') + ' h)',
                    abs(observed_h - 14.0) < 0.05, ''))
    rows = find_alert(cur, 'meter_offline', ev['meter_outage']['machine'], outage_day)
    results.append(('meter_offline alert for the 18 h outage', len(rows) == 1 and abs(rows[0]['peak_value'] - 18.0) < 0.05,
                    str([r['peak_value'] for r in rows])))

    # Supply event: all machines, cause supply
    day = ev['supply_unbalance']['day']
    supply_ok = True
    for machine_id in cfg.machine_ids():
        if len(find_alert(cur, 'voltage_unbalance', machine_id, day, 'supply')) == 0:
            supply_ok = False
    results.append(('voltage_unbalance on all 5 machines on ' + day + ' with cause supply', supply_ok, ''))

    # Developing imbalance: machine cause, voltage balanced
    cur.execute("SELECT count(*) AS n FROM alerts WHERE rule = 'current_unbalance' AND machine_id = %s "
                "AND cause = 'machine' AND severity = 'critical'", (ev['developing_imbalance']['machine'],))
    results.append(('pump current_unbalance reaches critical with cause machine', cur.fetchone()['n'] >= 1, ''))

    # Sensor scenarios
    checks = [('stuck_sensor', ev['frozen_meter']['machine'], ev['frozen_meter']['from'][:10]),
              ('power_mismatch', ev['wrong_ct']['machine'], ev['wrong_ct']['from'][:10]),
              ('clock_drift', ev['clock_drift']['machine'], ev['clock_drift']['from'][:10]),
              ('duplicate_flood', ev['duplicate_flood']['machine'], ev['duplicate_flood']['from'][:10]),
              ('reject_rate_high', ev['bad_rows']['machine'], ev['bad_rows']['day'])]
    for rule, machine_id, day in checks:
        rows = find_alert(cur, rule, machine_id, day)
        results.append((rule + ' alert on ' + machine_id + ' ' + day, len(rows) >= 1, ''))

    # Frozen hour is missing (excluded), not counted
    cur.execute('SELECT sum(n_stuck) AS n FROM agg_day WHERE machine_id = %s AND day = %s',
                (ev['frozen_meter']['machine'], ev['frozen_meter']['from'][:10]))
    n_stuck = cur.fetchone()['n'] or 0
    results.append(('frozen hour excluded as missing (90 readings)', n_stuck == 90, 'n_stuck=' + str(n_stuck)))

    # Wrong CT: the chiller's current alert is marked data suspect
    rows = find_alert(cur, 'current_unbalance', ev['wrong_ct']['machine'], ev['wrong_ct']['from'][:10], 'machine')
    suspect = len(rows) > 0 and 'power_mismatch' in (rows[0]['facts'].get('data_suspect') or [])
    results.append(('wrong-CT current alert marked data suspect', suspect, ''))

    # Duplicate flood counted, totals unchanged (totals already compared in the day check)
    cur.execute('SELECT sum(n_duplicate) AS n FROM agg_day WHERE machine_id = %s AND day = %s',
                (ev['duplicate_flood']['machine'], ev['duplicate_flood']['from'][:10]))
    n_dup = cur.fetchone()['n'] or 0
    results.append(('duplicate flood counted (2 h x 90 x 2 extra copies = 360)', n_dup == 360, 'n=' + str(n_dup)))

    # Every refusal code seen once (plus the 2 drift refusals as future_ts)
    cur.execute('SELECT reason, count(*) AS n FROM readings_rejected GROUP BY reason')
    reasons = {row['reason']: row['n'] for row in cur.fetchall()}
    expected = {'schema': 1, 'not_finite': 1, 'negative_current': 1, 'voltage_out_of_range': 1,
                'power_out_of_range': 1, 'too_old': 1, 'conflicting_duplicate': 1, 'unknown_machine': 3}
    ok = all(reasons.get(k) == v for k, v in expected.items()) and reasons.get('future_ts', 0) >= 1
    results.append(('every refusal code stored with its reason', ok, str(reasons)))


def main():
    """Purpose: run all checks, print PASS/FAIL, exit 1 on any failure."""
    cfg = get_config()
    results = []
    with db.connect('writer') as conn, conn.cursor() as cur:
        check_day_totals(cur, cfg, results)
        check_scenarios(cur, cfg, results)
    failed = 0
    for name, ok, detail in results:
        print('PASS' if ok else 'FAIL', '-', name, ('  [' + detail + ']') if detail and not ok else '')
        if not ok:
            failed = failed + 1
    print('Checks passed:', len(results) - failed, 'of', len(results))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
