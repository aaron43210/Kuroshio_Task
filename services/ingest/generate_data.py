# Synthetic Test Data Generator (4 weeks of 40-second readings for 5 machines) - deliverable 2
#
# Problem : no data is provided, so we create realistic readings whose true values we know,
#           including a developing imbalance, a meter outage and every sensor fault of PRD 7.5.
# Inputs  : config/scenario.yaml (dates, events, seed), config/machines.yaml (ratings, bands)
# Outputs : data/generated/readings.csv.gz  - what the meters send (one row per reading)
#           data/generated/bad_rows.json    - one injected row per refusal code
#           data/generated/ground_truth.json - the designed facts (windows, true kWh, expected refusals)
#
# Algorithm:
#   Step 1: for every machine and every 40 s slot, decide the TRUE state from the shift plan.
#   Step 2: turn the state into total kW (with noise), then split it over 3 phases with the
#           current-unbalance pattern of that moment; compute V and I per phase.
#   Step 3: apply the meter faults: outage (rows removed), frozen meter (values repeated),
#           wrong CT (L2 current scaled), clock drift (timestamps shifted).
#   Step 4: decide how each row is delivered: hourly batch send time, late batch, copies.
#   Step 5: write the files.
#
# Assumptions (also in the research memo):
#   - UAE work week Monday-Friday, Saturday half day, Sunday off.
#   - Power factor 0.86 running, 0.72 idle, 0.50 off (typical induction-motor loads).
#   - Current unbalance pattern [+u, -u/2, -u/2], so PVUR of the currents equals u.
#
# Complexity: one pass over 28 x 2,160 slots x 5 machines = 302,400 rows -> O(n), a few seconds.

import argparse
import csv
import datetime
import gzip
import json
import os

import numpy as np

from services.shared.config import REPO_DIR, get_config
from services.shared.timeutil import UTC

OUT_DIR = os.path.join(REPO_DIR, 'data', 'generated')
POWER_FACTOR = {'running': 0.86, 'idle': 0.72, 'off': 0.50}
BASE_V_DEV = [0.002, -0.001, -0.001]   # normal supply: 0.2 % voltage unbalance


# Step 1 - true state of each machine (shift plan)

def in_hours(hour, start, end):
    """Purpose: True when start <= hour < end (hours as decimals, 13.75 = 13:45)."""
    return start <= hour < end


def extruder_state(weekday, hour):
    """Purpose: true state of the extrusion line. Monday=0 ... Sunday=6.
    Plan: Mon-Fri heat-up idle 05-06, run 06-22 with lunch idle 13:00-13:45,
          left idle 22:00-23:30 (waste); Sat heat-up 05-06, run 06-14, idle 14-16; Sun off."""
    if weekday == 6:
        return 'off'
    if weekday == 5:
        if in_hours(hour, 5, 6) or in_hours(hour, 14, 16):
            return 'idle'
        if in_hours(hour, 6, 14):
            return 'running'
        return 'off'
    if in_hours(hour, 5, 6) or in_hours(hour, 13, 13.75) or in_hours(hour, 22, 23.5):
        return 'idle'
    if in_hours(hour, 6, 22):
        return 'running'
    return 'off'


def chiller_on(weekday, hour):
    """Purpose: the chiller is left on overnight on working days (waste), off Sat 16:00 to Mon 05:00."""
    if weekday == 6:
        return False
    if weekday == 0 and hour < 5:
        return False
    return not (weekday == 5 and hour >= 16)


def press_state(weekday, hour):
    """Purpose: true state of the hydraulic press.
    Plan: Mon-Fri idle 06:30-07, run 07-12, idle 12-13, run 13-19, left idle 19-20;
          Sat idle 06:30-07, run 07-13, idle 13-14; Sun off."""
    if weekday == 6:
        return 'off'
    if weekday == 5:
        if in_hours(hour, 6.5, 7) or in_hours(hour, 13, 14):
            return 'idle'
        if in_hours(hour, 7, 13):
            return 'running'
        return 'off'
    if in_hours(hour, 6.5, 7) or in_hours(hour, 12, 13) or in_hours(hour, 19, 20):
        return 'idle'
    if in_hours(hour, 7, 12) or in_hours(hour, 13, 19):
        return 'running'
    return 'off'


def compressor_on(weekday, hour):
    """Purpose: compressor power plan: on 06-22 Mon-Fri, 06-16 Sat; left on Sun 08-12 (waste)."""
    if weekday == 6:
        return in_hours(hour, 8, 12)
    if weekday == 5:
        return in_hours(hour, 6, 16)
    return in_hours(hour, 6, 22)


# Step 2 - kW and the three phases

def machine_kw(machine_id, true_state, demand_running, rng):
    """Purpose: total kW for one reading of one machine in its true state.
    Arguments: demand_running - for the compressor: is any production machine running?
    Returns: (kW, state_used) - the compressor and press choose their own short dips."""
    noise = 1 + rng.normal(0, 0.015)
    if true_state == 'off':
        return 0.4 * (1 + rng.normal(0, 0.05)), 'off'
    if machine_id == 'extrusion_line':
        return (25.0 if true_state == 'idle' else 80.0) * noise, true_state
    if machine_id == 'chiller':
        if true_state == 'idle':
            return 12.0 * noise, 'idle'
        if rng.random() < 0.06:
            return 12.5 * noise, 'idle'          # compressor cycles off for a reading: merged as running
        return 46.0 * noise, 'running'
    if machine_id == 'cooling_pump':
        return 15.0 * noise, true_state
    if machine_id == 'hydraulic_press':
        if true_state == 'idle':
            return 13.0 * noise, 'idle'
        if rng.random() < 0.15:
            return 15.5 * noise, 'idle'          # dwell between strokes: merged as running
        return (22.0 + 14.0 * rng.random()) * noise, 'running'
    # air_compressor: unloaded 9 kW (idle), loaded 9 + 23 x load fraction
    if not demand_running or rng.random() < 0.10:
        return 9.0 * noise, 'idle'
    load_fraction = 0.45 + 0.5 * rng.random()
    return (9.0 + 23.0 * load_fraction) * noise, 'running'


def split_phases(total_kw, state, i_unbal, v_dev, nominal_v, rng):
    """Purpose: per-phase V, I and P for one reading.
    Arguments: total_kw - machine kW; i_unbal - current unbalance as a fraction (0.05 = 5 %);
               v_dev - voltage deviation per phase as fractions.
    Returns: dict with v_l1..p_l3 rounded the way a meter reports them.
    Check: P_k = V_k x I_k x pf / 1000 with pf <= 1, so P never exceeds V x I."""
    current_dev = [i_unbal, -i_unbal / 2.0, -i_unbal / 2.0]
    pf = POWER_FACTOR[state]
    values = {}
    for k in range(3):
        phase = 'l' + str(k + 1)
        volts = nominal_v * (1 + v_dev[k]) + rng.normal(0, 0.3)
        p_kw = total_kw / 3.0 * (1 + current_dev[k])
        amps = p_kw * 1000.0 / (volts * pf)
        values['v_' + phase] = round(volts, 2)
        values['i_' + phase] = round(amps, 2)
        values['p_' + phase] = round(p_kw, 3)
    return values


# Steps 1-5 together

def local_dt(text, tz):
    """Purpose: read 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD' as plant local time, return UTC."""
    if len(text) == 10:
        text = text + ' 00:00'
    value = datetime.datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=tz)
    return value.astimezone(UTC)


def window(event, tz, day_key=None):
    """Purpose: (start, end) of a scenario event in UTC."""
    if day_key is not None:
        return (local_dt(event[day_key] + ' ' + event['from'], tz), local_dt(event[day_key] + ' ' + event['to'], tz))
    return local_dt(event['from'], tz), local_dt(event['to'], tz)


def generate(cfg, start_day=None, days=None, with_events=True):
    """Purpose: Steps 1-3 for every machine.
    Arguments: cfg - Config; start_day/days - override the scenario period (live replay);
               with_events - False gives clean data (used for the live replay of new days).
    Returns: list of row dicts (sorted by machine, then time) and a dict of true kWh per machine-day."""
    sc = cfg.scenario
    ev = sc['events']
    tz = cfg.tz
    rng = np.random.default_rng(sc['seed'] if with_events else sc['seed'] + 1)
    first_day = datetime.date.fromisoformat(start_day or sc['start'])
    n_days = days or sc['days']
    start = local_dt(first_day.isoformat(), tz)
    slots = n_days * 86400 // cfg.interval_s

    # Event windows in UTC
    supply_from, supply_to = window(ev['supply_unbalance'], tz, 'day')
    imb = ev['developing_imbalance']
    imb_from = local_dt(imb['begin_day'], tz)
    imb_to = start + datetime.timedelta(days=n_days)
    outage_from, outage_to = window(ev['meter_outage'], tz)
    frozen_from, frozen_to = window(ev['frozen_meter'], tz)
    ct_from, ct_to = window(ev['wrong_ct'], tz)
    drift_from, drift_to = window(ev['clock_drift'], tz)

    rows = []
    true_kwh = {}
    machine_ids = cfg.machine_ids()
    frozen_values = None
    for k in range(slots):
        ts = start + datetime.timedelta(seconds=k * cfg.interval_s)
        local = ts.astimezone(tz)
        weekday = local.weekday()
        hour = local.hour + local.minute / 60.0 + local.second / 3600.0

        # Step 1: true plan states for this slot
        ext_state = extruder_state(weekday, hour)
        prs_state = press_state(weekday, hour)
        chiller_state = 'off'
        if chiller_on(weekday, hour):
            chiller_state = 'running' if ext_state == 'running' else 'idle'
        pump_state = 'off'
        if chiller_state != 'off':
            pump_state = 'running' if ext_state == 'running' else 'idle'
        comp_state = 'idle' if compressor_on(weekday, hour) else 'off'
        demand = ext_state == 'running' or prs_state == 'running'
        plan = {'extrusion_line': ext_state, 'chiller': chiller_state, 'cooling_pump': pump_state,
                'hydraulic_press': prs_state, 'air_compressor': comp_state}

        # Supply voltage this slot (same for all machines: one bus)
        v_dev = BASE_V_DEV
        supply_event = with_events and supply_from <= ts < supply_to
        if supply_event:
            v_dev = [pct / 100.0 for pct in ev['supply_unbalance']['phase_dev_pct']]

        for machine_id in machine_ids:
            # Step 2: kW and phases
            kw, state = machine_kw(machine_id, plan[machine_id], demand, rng)
            i_unbal = 0.010 + abs(rng.normal(0, 0.002))
            if with_events and machine_id == imb['machine'] and ts >= imb_from:
                share = (ts - imb_from).total_seconds() / (imb_to - imb_from).total_seconds()
                i_unbal = (imb['start_pct'] + (imb['end_pct'] - imb['start_pct']) * share) / 100.0
            elif with_events and machine_id == imb['machine']:
                i_unbal = imb['start_pct'] / 100.0
            if supply_event:
                i_unbal = i_unbal + 6 * max(abs(d) for d in v_dev)   # current unbalance ~6x voltage
            values = split_phases(kw, state, i_unbal, v_dev, cfg.nominal_voltage_v, rng)

            # True energy (before any meter fault) for the ground truth
            day_key = machine_id + '|' + local.date().isoformat()
            true_kwh[day_key] = true_kwh.get(day_key, 0.0) + kw * cfg.interval_s / 3600.0

            row = {'machine_id': machine_id, 'ts': ts, 'true_state': plan[machine_id]}
            row.update(values)

            # Step 3: meter faults
            if with_events:
                if machine_id == ev['meter_outage']['machine'] and outage_from <= ts < outage_to:
                    continue                                   # outage: the row never exists
                if machine_id == ev['frozen_meter']['machine'] and frozen_from <= ts < frozen_to:
                    if frozen_values is None:
                        frozen_values = dict(values)           # the meter keeps sending this reading
                    row.update(frozen_values)
                if machine_id == ev['wrong_ct']['machine'] and ct_from <= ts < ct_to:
                    row['i_l2'] = round(row['i_l2'] * ev['wrong_ct']['i_l2_factor'], 2)
                if machine_id == ev['clock_drift']['machine'] and drift_from <= ts < drift_to:
                    row['ts'] = ts + datetime.timedelta(seconds=ev['clock_drift']['offset_s'])
            row['true_ts'] = ts
            rows.append(row)

    rows.sort(key=lambda item: (item['machine_id'], item['ts']))
    return rows, true_kwh


def assign_delivery(cfg, rows):
    """Purpose: Step 4 - when each row is sent, and how many times.
    Rule: the gateway sends one batch per machine per hour, at the end of the hour (true clock);
          the press's day 3 is delivered late; the chiller's batches are sent 3 times in the flood."""
    ev = cfg.scenario['events']
    tz = cfg.tz
    batch = datetime.timedelta(minutes=cfg.scenario['batch_minutes'])
    late = ev['late_batch']
    late_day = datetime.date.fromisoformat(late['day'])
    late_sent = local_dt(late['delivered'], tz)
    flood_from, flood_to = window(ev['duplicate_flood'], tz)
    epoch = datetime.datetime(1970, 1, 1, tzinfo=UTC)
    for row in rows:
        seconds = (row['true_ts'] - epoch).total_seconds()
        batch_s = batch.total_seconds()
        row['sent_at'] = epoch + datetime.timedelta(seconds=(seconds // batch_s + 1) * batch_s)
        row['copies'] = 1
        if row['machine_id'] == late['machine'] and row['true_ts'].astimezone(tz).date() == late_day:
            row['sent_at'] = late_sent
        if row['machine_id'] == ev['duplicate_flood']['machine'] and flood_from <= row['true_ts'] < flood_to:
            row['copies'] = ev['duplicate_flood']['copies']


def make_bad_rows(cfg, rows):
    """Purpose: one injected row for every refusal code (PRD 7.1), for the filter tests.
    Returns: list of {'machine_id', 'sent_at', 'row', 'expected_reason'}."""
    bad = cfg.scenario['events']['bad_rows']
    machine_id = bad['machine']
    hour_start = local_dt(bad['day'] + ' 10:00', cfg.tz)
    sent_at = hour_start + datetime.timedelta(hours=1)
    next_sent = sent_at + datetime.timedelta(hours=1)
    original = None
    for row in rows:
        if row['machine_id'] == machine_id and row['ts'] == hour_start:
            original = row
            break

    def reading(ts, **changes):
        item = {'ts': ts.isoformat()}
        for key in ('v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3'):
            item[key] = original[key]
        item.update(changes)
        return item

    t = hour_start + datetime.timedelta(seconds=20)   # between grid points, so no real reading is hit
    schema_row = reading(t)
    del schema_row['p_l3']
    injected = [
        (schema_row, 'schema', sent_at),
        (reading(t, v_l1=float('nan')), 'not_finite', sent_at),
        (reading(t, i_l2=-5.0), 'negative_current', sent_at),
        (reading(t, v_l1=400.0), 'voltage_out_of_range', sent_at),
        (reading(t, p_l1=70.0, p_l2=70.0, p_l3=70.0), 'power_out_of_range', sent_at),
        (reading(sent_at + datetime.timedelta(hours=1)), 'future_ts', sent_at),
        (reading(sent_at - datetime.timedelta(days=20)), 'too_old', sent_at),
        (reading(hour_start, p_l1=original['p_l1'] + 1.0), 'conflicting_duplicate', next_sent),
    ]
    out = []
    for row, reason, when in injected:
        out.append({'machine_id': machine_id, 'sent_at': when.isoformat(), 'row': row, 'expected_reason': reason})
    # A batch for a machine nobody registered
    for k in range(3):
        out.append({'machine_id': 'granulator', 'sent_at': sent_at.isoformat(),
                    'row': reading(hour_start + datetime.timedelta(seconds=40 * k)),
                    'expected_reason': 'unknown_machine'})
    return out


def write_files(cfg, rows, true_kwh, bad_rows):
    """Purpose: Step 5 - write readings.csv.gz, bad_rows.json and ground_truth.json."""
    os.makedirs(OUT_DIR, exist_ok=True)
    columns = ['machine_id', 'ts', 'sent_at', 'copies', 'v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3',
               'p_l1', 'p_l2', 'p_l3', 'true_state', 'true_ts']
    path = os.path.join(OUT_DIR, 'readings.csv.gz')
    # 'with' closes the file automatically
    with gzip.open(path, 'wt', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        for row in rows:
            line = []
            for column in columns:
                value = row[column]
                if isinstance(value, datetime.datetime):
                    value = value.isoformat()
                line.append(value)
            writer.writerow(line)
    with open(os.path.join(OUT_DIR, 'bad_rows.json'), 'w') as file:
        json.dump(bad_rows, file, indent=1, allow_nan=True)

    # Ground truth: the designed facts the evaluation can rely on
    reasons = {}
    for item in bad_rows:
        reasons[item['expected_reason']] = reasons.get(item['expected_reason'], 0) + 1
    truth = {
        'period_local': [cfg.scenario['start'], cfg.scenario['days']],
        'rows_sent': len(rows),
        'expected_refusals_injected': reasons,
        'true_kwh_per_machine_day': {key: round(value, 3) for key, value in sorted(true_kwh.items())},
        'events': cfg.scenario['events'],
        'notes': ['true_kwh includes energy during the outage and the frozen hour (what really flowed);',
                  'measured kWh in the database must be LOWER for those machine-days: missing, not zero.'],
    }
    with open(os.path.join(OUT_DIR, 'ground_truth.json'), 'w') as file:
        json.dump(truth, file, indent=1, default=str)
    return path


def main(argv=None):
    """Purpose: command line: python -m services.ingest.generate_data
    Arguments: argv - argument list; None reads sys.argv, [] when called from services.ingest.cli."""
    parser = argparse.ArgumentParser(description='Generate 4 weeks of synthetic meter readings')
    parser.parse_args(argv)
    cfg = get_config()
    rows, true_kwh = generate(cfg)
    assign_delivery(cfg, rows)
    bad_rows = make_bad_rows(cfg, rows)
    path = write_files(cfg, rows, true_kwh, bad_rows)
    print('Rows written:', len(rows), 'to', path)
    print('Injected bad rows:', len(bad_rows))


if __name__ == "__main__":
    main()
