# Independent Truth (pandas re-implementation of the metric definitions, from the generated file)
#
# Problem : to prove the system's numbers, compute them a second way that shares NO code with
#           services/shared/maths.py or the SQL: vectorised pandas over data/generated/readings.csv.gz.
# Same definitions (PRD 8.2), different code:
#   dt = min(next_ts - ts, 40 s); stuck streaks (15+ identical readings while on) are missing;
#   band state from kW; idle stretches < 10 min between running count as running;
#   pump idle = pump on while the extruder is not running; cost = kWh x flat rate; CO2 = kWh x factor.
# Delivery is replayed too: a row whose timestamp is > 120 s after its send time is refused (future_ts).
#
# Complexity: a handful of vectorised passes over 300,000 rows -> about a second.

import os

import numpy as np
import pandas as pd

from services.shared.config import REPO_DIR, get_config

DATA_FILE = os.path.join(REPO_DIR, 'data', 'generated', 'readings.csv.gz')
VALUES = ['v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3']

_cache = {}


def load_delivered(cfg):
    """Purpose: the readings the database should hold (refused future_ts rows removed).
    Returns: DataFrame sorted by machine and time, values as 32-bit floats (as stored)."""
    df = pd.read_csv(DATA_FILE, parse_dates=['ts', 'sent_at', 'true_ts'])
    tolerance = pd.Timedelta(seconds=cfg.settings['filters']['future_tolerance_s'])
    df = df[df['ts'] <= df['sent_at'] + tolerance].copy()
    for column in VALUES:
        df[column] = df[column].astype(np.float32).astype(np.float64)
    df = df.sort_values(['machine_id', 'ts']).reset_index(drop=True)
    return df


def machine_states(cfg, part, machine):
    """Purpose: band states, stuck mask and merged states for one machine (vectorised)."""
    settings = cfg.settings['summaries']
    interval = cfg.interval_s
    max_gap = interval * settings['gap_factor']
    part = part.copy()
    part['kw'] = part['p_l1'] + part['p_l2'] + part['p_l3']
    part['band'] = np.where(part['kw'] < machine['off_below_kw'], 'off',
                            np.where(part['kw'] < machine['run_above_kw'], 'idle', 'running'))
    gap_next = part['ts'].shift(-1) - part['ts']
    part['dt'] = gap_next.dt.total_seconds().clip(upper=interval).fillna(interval)
    gap_prev = (part['ts'] - part['ts'].shift(1)).dt.total_seconds()

    # Stuck: a new streak starts where any value differs from the previous row or a gap occurs
    same_as_prev = (part[VALUES] == part[VALUES].shift(1)).all(axis=1) & (gap_prev <= max_gap)
    streak_id = (~same_as_prev).cumsum()
    streak_len = part.groupby(streak_id)['ts'].transform('size')
    part['excluded'] = (streak_len >= settings['stuck_min_readings']) & (part['band'] != 'off')

    # Short idle merge: segments of equal band without gaps
    new_segment = (part['band'] != part['band'].shift(1)) | (gap_prev > max_gap)
    seg = new_segment.cumsum()
    segments = part.groupby(seg).agg(band=('band', 'first'), first_ts=('ts', 'first'), last_ts=('ts', 'last'))
    segments['prev_band'] = segments['band'].shift(1)
    segments['next_band'] = segments['band'].shift(-1)
    segments['next_first'] = segments['first_ts'].shift(-1)
    segments['prev_last'] = segments['last_ts'].shift(1)
    gap_before = (segments['first_ts'] - segments['prev_last']).dt.total_seconds()
    gap_after = (segments['next_first'] - segments['last_ts']).dt.total_seconds()
    length = (segments['next_first'] - segments['first_ts']).dt.total_seconds()
    merge = (segments['band'] == 'idle') & (segments['prev_band'] == 'running') & \
        (segments['next_band'] == 'running') & (gap_before <= max_gap) & (gap_after <= max_gap) & \
        (length < settings['min_idle_s'])
    part['state'] = np.where(seg.map(merge).fillna(False).astype(bool), 'running', part['band'])
    return part


def classified(cfg):
    """Purpose: every delivered reading with dt, state and excluded mark (cached)."""
    if 'frame' in _cache:
        return _cache['frame']
    df = load_delivered(cfg)
    parts = {}
    for machine_id in cfg.machine_ids():
        parts[machine_id] = machine_states(cfg, df[df['machine_id'] == machine_id], cfg.machine(machine_id))
    # Dependent machines follow their leader (merge_asof: last leader reading before, within the gap)
    for machine_id in cfg.machine_ids():
        leader_id = cfg.machine(machine_id).get('depends_on')
        if leader_id is None:
            continue
        own = parts[machine_id]
        leader = parts[leader_id][['ts', 'state']].rename(columns={'state': 'leader_state'})
        joined = pd.merge_asof(own.sort_values('ts'), leader.sort_values('ts'), on='ts', direction='backward',
                               tolerance=pd.Timedelta(seconds=cfg.interval_s * cfg.settings['summaries']['gap_factor'])
                               - pd.Timedelta(microseconds=1))
        joined['state'] = np.where(joined['band'] == 'off', 'off',
                                   np.where(joined['leader_state'].isin(['idle', 'off']), 'idle', 'running'))
        parts[machine_id] = joined.drop(columns=['leader_state'])
    frame = pd.concat(parts.values(), ignore_index=True)
    frame['local_day'] = frame['ts'].dt.tz_convert(cfg.settings['timezone']).dt.date
    frame['kwh'] = np.where(frame['excluded'], 0.0, frame['kw'] * frame['dt'] / 3600.0)
    frame['obs_s'] = np.where(frame['excluded'], 0.0, frame['dt'])
    _cache['frame'] = frame
    return frame


def daily_truth(cfg):
    """Purpose: per machine and local day: energy, idle kWh, hours by state, observed s, cost, CO2.
    Returns: DataFrame indexed by (machine_id, local_day)."""
    frame = classified(cfg).copy()
    for state in ('running', 'idle', 'off'):
        frame[state + '_s'] = np.where(frame['state'] == state, frame['obs_s'], 0.0)
    frame['idle_kwh'] = np.where(frame['state'] == 'idle', frame['kwh'], 0.0)
    days = frame.groupby(['machine_id', 'local_day']).agg(
        energy_kwh=('kwh', 'sum'), idle_kwh=('idle_kwh', 'sum'), run_s=('running_s', 'sum'),
        idle_s=('idle_s', 'sum'), off_s=('off_s', 'sum'), observed_s=('obs_s', 'sum'), n_samples=('ts', 'size'))
    tariff = cfg.site['tariffs'][-1]
    if len(tariff['slabs']) == 1:
        rate = tariff['slabs'][0]['rate'] + tariff['surcharge_per_kwh']
        days['cost_aed'] = days['energy_kwh'] * rate
        days['idle_cost_aed'] = days['idle_kwh'] * rate
    days['co2_kg'] = days['energy_kwh'] * cfg.site['emission_factors'][-1]['kg_per_kwh']
    return days


def raw_frame(cfg):
    """Purpose: the classified readings (for per-reading checks of query_measures)."""
    return classified(cfg)


if __name__ == "__main__":
    cfg = get_config()
    days = daily_truth(cfg)
    print(days.groupby(level=0)[['energy_kwh', 'idle_kwh', 'cost_aed', 'co2_kg']].sum().round(2))
