# Plant Maths (one definition of every number: energy, state, unbalance, 10-minute summaries)
#
# Problem : turn a list of 40-second meter readings into trustworthy 10-minute totals.
#           Used by ingest (incremental), the rebuild command and the tools (raw grain),
#           so every number in the system has exactly one definition.
#
# A reading is a dict: {'ts': aware UTC datetime, 'v_l1'..'v_l3' (V), 'i_l1'..'i_l3' (A),
#                       'p_l1'..'p_l3' (kW), 'qflags': int}
#
# Algorithm (summarise one window of readings for one machine):
#   Step 1: sort readings by time and work out how many seconds each one stands for (dt rule).
#   Step 2: give every reading a band state (off / idle / running) from its kW.
#   Step 3: find frozen-meter streaks (15+ identical readings while on) and exclude them.
#   Step 4: fix states: short idle gaps between running become running; or, for a machine
#           with a leader (the cooling pump), idle = on while the leader is not running.
#   Step 5: add everything up per 10-minute piece.
#
# Complexity: every step is one pass over the n readings (plus a binary search per reading
#             for the leader look-up), so T(n) = O(n log m); space O(n).

import bisect
import math

VALUE_KEYS = ['v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3']
PHASE_KEYS = ['v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3']

# Quality flag bits stored in readings.qflags (set by services/ingest/filters.py)
FLAG_POWER_MISMATCH = 1   # a phase's kW is above V x I: wrong CT ratio or wiring
FLAG_STUCK_VALUE = 2      # all 9 values equal to the previous reading while on
FLAG_PHASE_LOSS = 4       # one phase near 0 V, the others normal
FLAG_TOO_CLOSE = 8        # less than 20 s after the previous reading
FLAG_NAMES = {FLAG_POWER_MISMATCH: 'power_mismatch', FLAG_STUCK_VALUE: 'stuck_value',
              FLAG_PHASE_LOSS: 'phase_loss', FLAG_TOO_CLOSE: 'too_close'}


# values of one reading (Time O(1) each)

def p_total(row):
    """Purpose: total real power of a reading in kW (sum of the 3 phases)."""
    return row['p_l1'] + row['p_l2'] + row['p_l3']


def s_total(row):
    """Purpose: apparent power in kVA = sum over phases of V x I / 1000."""
    return (row['v_l1'] * row['i_l1'] + row['v_l2'] * row['i_l2'] + row['v_l3'] * row['i_l3']) / 1000.0


def pvur(a, b, c):
    """Purpose: phase unbalance in percent (PVUR): largest deviation from the average,
    divided by the average, times 100.
    Arguments: a, b, c - the three phase values (volts or amps).
    Returns: percent, or None when the average is 0 (nothing to compare).
    Assumption: the meter gives no phase angles, so NEMA's PVUR is used; it agrees with
                the IEC negative-sequence definition below 5 % (Girigoudar 2019)."""
    average = (a + b + c) / 3.0
    if average <= 0:
        return None
    largest_dev = max(abs(a - average), abs(b - average), abs(c - average))
    return largest_dev / average * 100.0


def power_factor(row):
    """Purpose: power factor of one reading = P / S, or None when S is 0."""
    apparent = s_total(row)
    if apparent <= 0:
        return None
    return p_total(row) / apparent


def derive(row, name):
    """Purpose: value of a catalog 'raw' measure for one reading.
    Arguments: row - a reading (with 'state' if name is 'state'); name - catalog raw name.
    Returns: the number (or state text)."""
    if name in VALUE_KEYS:
        return row[name]
    if name == 'p_total':
        return p_total(row)
    if name == 's_total':
        return s_total(row)
    if name == 'pf':
        return power_factor(row)
    if name == 'v_unbal_pct':
        return pvur(row['v_l1'], row['v_l2'], row['v_l3'])
    if name == 'i_unbal_pct':
        return pvur(row['i_l1'], row['i_l2'], row['i_l3'])
    if name == 'state':
        return row.get('state')
    raise ValueError('no raw definition for measure ' + str(name))


def band_state(kw, machine):
    """Purpose: state of one reading from the machine's kW bands (machines.yaml).
    Returns: 'off', 'idle' or 'running'."""
    if kw < machine['off_below_kw']:
        return 'off'
    if kw < machine['run_above_kw']:
        return 'idle'
    return 'running'


# Step 1 - seconds each reading stands for (dt rule) (Time O(n) Space O(n))

def seconds_per_reading(ts_list, interval_s):
    """Purpose: dt of each reading = min(next_ts - ts, interval).
    Arguments: ts_list - sorted aware datetimes; interval_s - 40.
    Returns: list of seconds, same length.
    Assumption: a meter value is the average over the 40 s after its timestamp (PRD A4).
                A longer gap is missing time, never zero energy; the last reading counts 40 s."""
    dts = []
    for k in range(len(ts_list)):
        if k + 1 < len(ts_list):
            gap = (ts_list[k + 1] - ts_list[k]).total_seconds()
            dts.append(min(gap, float(interval_s)))
        else:
            dts.append(float(interval_s))
    return dts


# Step 3 - frozen meter streaks (Time O(n) Space O(n))

def find_stuck(rows, bands, min_run, max_gap_s):
    """Purpose: mark readings that belong to a frozen-meter streak.
    Arguments: rows - sorted readings; bands - band state per reading;
               min_run - 15 readings; max_gap_s - a longer gap breaks the streak.
    Returns: list of booleans, True = exclude from totals (counted as missing).
    Assumption: a running machine always varies slightly, so 15 identical readings
                (10 minutes) while on can only be a frozen meter (PRD 7.3 decision)."""
    excluded = [False] * len(rows)
    k = 0
    while k < len(rows):
        # Grow the streak of readings identical to the one before
        j = k
        while j + 1 < len(rows) and same_values(rows[j], rows[j + 1]) and \
                (rows[j + 1]['ts'] - rows[j]['ts']).total_seconds() <= max_gap_s:
            j = j + 1
        streak_len = j - k + 1
        if streak_len >= min_run and bands[k] != 'off':
            for m in range(k, j + 1):
                excluded[m] = True
        k = j + 1
    return excluded


def same_values(row_a, row_b):
    """Purpose: True when all 9 meter values of two readings are exactly equal."""
    return all(row_a[key] == row_b[key] for key in VALUE_KEYS)


# Step 4 - fix states (short idle merge, leader dependency) (Time O(n) merge, O(n log m) dependency)

def merge_short_idle(states, ts_list, min_idle_s, max_gap_s):
    """Purpose: an idle stretch shorter than min_idle_s with running on both sides
    (and no gap) is a pause in production, so it is counted as running.
    Arguments: states - band states; ts_list - sorted times; min_idle_s - 600; max_gap_s - 60.
    Returns: new list of states.
    Example: running, idle x 5 (200 s), running  ->  all running."""
    result = list(states)
    k = 0
    n = len(states)
    while k < n:
        if states[k] != 'idle':
            k = k + 1
            continue
        # Find the end j of this idle stretch (stop at a gap)
        j = k
        while j + 1 < n and states[j + 1] == 'idle' and \
                (ts_list[j + 1] - ts_list[j]).total_seconds() <= max_gap_s:
            j = j + 1
        # Is it bounded by running on both sides, with no gap?
        before_ok = k > 0 and states[k - 1] == 'running' and \
            (ts_list[k] - ts_list[k - 1]).total_seconds() <= max_gap_s
        after_ok = j + 1 < n and states[j + 1] == 'running' and \
            (ts_list[j + 1] - ts_list[j]).total_seconds() <= max_gap_s
        if before_ok and after_ok:
            idle_seconds = (ts_list[j + 1] - ts_list[k]).total_seconds()
            if idle_seconds < min_idle_s:
                for m in range(k, j + 1):
                    result[m] = 'running'
        k = j + 1
    return result


def follow_leader(bands, ts_list, leader_ts, leader_states, max_gap_s):
    """Purpose: state of a machine that depends on a leader (cooling pump -> extruder).
    Arguments: bands - own band states; ts_list - own times;
               leader_ts, leader_states - the leader's sorted times and final states.
    Returns: list of states: off if own band is off; running if the leader is running;
             idle if the leader is idle or off.
    Assumption: when the leader has no reading near that time (leader outage), the pump is
                counted as running: we do not call energy 'waste' without evidence."""
    result = []
    for k in range(len(bands)):
        if bands[k] == 'off':
            result.append('off')
            continue
        # Binary search: last leader reading at or before this time
        idx = bisect.bisect_right(leader_ts, ts_list[k]) - 1
        leader_state = None
        if idx >= 0 and (ts_list[k] - leader_ts[idx]).total_seconds() < max_gap_s:
            leader_state = leader_states[idx]
        if leader_state == 'idle' or leader_state == 'off':
            result.append('idle')
        else:
            result.append('running')
    return result


def classify(rows, machine, settings, interval_s, leader_rows=None, leader_machine=None):
    """Purpose: Steps 1-4 for one machine's sorted readings.
    Arguments: rows - sorted readings of the machine; machine - its config dict;
               settings - the 'summaries' settings; interval_s - 40;
               leader_rows, leader_machine - readings and config of its leader, if any.
    Returns: (states, excluded, dts) - three lists, one item per reading."""
    max_gap_s = interval_s * settings['gap_factor']
    ts_list = []
    bands = []
    for row in rows:
        ts_list.append(row['ts'])
        bands.append(band_state(p_total(row), machine))

    dts = seconds_per_reading(ts_list, interval_s)
    excluded = find_stuck(rows, bands, settings['stuck_min_readings'], max_gap_s)

    if leader_machine is not None:
        # Classify the leader first (it has no leader itself), then follow it
        leader_states, _, _ = classify(leader_rows, leader_machine, settings, interval_s)
        leader_ts = [row['ts'] for row in leader_rows]
        states = follow_leader(bands, ts_list, leader_ts, leader_states, max_gap_s)
    else:
        states = merge_short_idle(bands, ts_list, settings['min_idle_s'], max_gap_s)
    return states, excluded, dts


# Step 5 - 10-minute summaries (Time O(n) Space O(number of pieces))

def new_accumulator():
    """Purpose: empty running totals for one 10-minute piece."""
    acc = {'n_samples': 0, 'observed_s': 0.0, 'energy_kwh': 0.0, 'idle_kwh': 0.0, 's_kvah': 0.0,
           'kw_min': None, 'kw_max': None, 'run_s': 0.0, 'idle_s': 0.0, 'off_s': 0.0,
           'v_unbal_sum': 0.0, 'v_unbal_s': 0.0, 'v_unbal_max': None,
           'i_unbal_sum': 0.0, 'i_unbal_s': 0.0, 'i_unbal_max': None,
           'n_flagged': 0, 'n_power_mismatch': 0, 'n_stuck': 0}
    for key in PHASE_KEYS:
        acc[key + '_sum'] = 0.0
        acc[key + '_min'] = None
        acc[key + '_max'] = None
    return acc


def keep_min(old, new):
    """Purpose: smaller of two values where None means 'no value yet'."""
    if old is None or new < old:
        return new
    return old


def keep_max(old, new):
    """Purpose: larger of two values where None means 'no value yet'."""
    if old is None or new > old:
        return new
    return old


def add_reading(acc, row, state, excluded, dt):
    """Purpose: add one reading to its piece's running totals."""
    acc['n_samples'] = acc['n_samples'] + 1
    if row['qflags'] != 0:
        acc['n_flagged'] = acc['n_flagged'] + 1
    if row['qflags'] & FLAG_POWER_MISMATCH:
        acc['n_power_mismatch'] = acc['n_power_mismatch'] + 1
    if excluded:
        acc['n_stuck'] = acc['n_stuck'] + 1   # frozen meter: kept in the table, not in totals
        return

    kw = p_total(row)
    energy = kw * dt / 3600.0                  # kW x seconds / 3600 = kWh
    acc['observed_s'] = acc['observed_s'] + dt
    acc['energy_kwh'] = acc['energy_kwh'] + energy
    acc['s_kvah'] = acc['s_kvah'] + s_total(row) * dt / 3600.0
    acc['kw_min'] = keep_min(acc['kw_min'], kw)
    acc['kw_max'] = keep_max(acc['kw_max'], kw)

    # Time in each state
    if state == 'running':
        acc['run_s'] = acc['run_s'] + dt
    elif state == 'idle':
        acc['idle_s'] = acc['idle_s'] + dt
        acc['idle_kwh'] = acc['idle_kwh'] + energy
    else:
        acc['off_s'] = acc['off_s'] + dt

    # Voltage unbalance always; current unbalance only while on (off currents are noise)
    v_unbal = pvur(row['v_l1'], row['v_l2'], row['v_l3'])
    if v_unbal is not None:
        acc['v_unbal_sum'] = acc['v_unbal_sum'] + v_unbal * dt
        acc['v_unbal_s'] = acc['v_unbal_s'] + dt
        acc['v_unbal_max'] = keep_max(acc['v_unbal_max'], v_unbal)
    if state != 'off':
        i_unbal = pvur(row['i_l1'], row['i_l2'], row['i_l3'])
        if i_unbal is not None:
            acc['i_unbal_sum'] = acc['i_unbal_sum'] + i_unbal * dt
            acc['i_unbal_s'] = acc['i_unbal_s'] + dt
            acc['i_unbal_max'] = keep_max(acc['i_unbal_max'], i_unbal)

    # Per-phase values: time-weighted sums, min and max
    for key in PHASE_KEYS:
        acc[key + '_sum'] = acc[key + '_sum'] + row[key] * dt
        acc[key + '_min'] = keep_min(acc[key + '_min'], row[key])
        acc[key + '_max'] = keep_max(acc[key + '_max'], row[key])


def finish_accumulator(acc):
    """Purpose: turn running totals into the columns of agg_10m.
    Returns: dict of column -> value (averages are None when nothing was observed)."""
    observed = acc['observed_s']
    out = {'n_samples': acc['n_samples'], 'observed_s': observed, 'energy_kwh': acc['energy_kwh'],
           'idle_kwh': acc['idle_kwh'], 's_kvah': acc['s_kvah'], 'kw_min': acc['kw_min'],
           'kw_max': acc['kw_max'], 'run_s': acc['run_s'], 'idle_s': acc['idle_s'], 'off_s': acc['off_s'],
           'v_unbal_avg': None, 'v_unbal_max': acc['v_unbal_max'],
           'i_unbal_avg': None, 'i_unbal_max': acc['i_unbal_max'], 'i_unbal_s': acc['i_unbal_s'],
           'n_flagged': acc['n_flagged'], 'n_power_mismatch': acc['n_power_mismatch'],
           'n_stuck': acc['n_stuck']}
    if acc['v_unbal_s'] > 0:
        out['v_unbal_avg'] = acc['v_unbal_sum'] / acc['v_unbal_s']
    if acc['i_unbal_s'] > 0:
        out['i_unbal_avg'] = acc['i_unbal_sum'] / acc['i_unbal_s']
    for key in PHASE_KEYS:
        out[key + '_avg'] = None
        if observed > 0:
            out[key + '_avg'] = acc[key + '_sum'] / observed
        out[key + '_min'] = acc[key + '_min']
        out[key + '_max'] = acc[key + '_max']
    return out


def summarise(rows, states, excluded, dts, bucket_of, wanted_buckets):
    """Purpose: Step 5 - totals per 10-minute piece for the wanted pieces only.
    Arguments: rows, states, excluded, dts - from classify(); bucket_of - function ts -> piece start;
               wanted_buckets - set of piece starts to compute.
    Returns: dict piece_start -> agg_10m columns. A wanted piece with no reading is absent
             (absent = missing data, never zero)."""
    accumulators = {}
    for k in range(len(rows)):
        bucket = bucket_of(rows[k]['ts'])
        if bucket not in wanted_buckets:
            continue
        if bucket not in accumulators:
            accumulators[bucket] = new_accumulator()
        add_reading(accumulators[bucket], rows[k], states[k], excluded[k], dts[k])

    results = {}
    for bucket, acc in accumulators.items():
        results[bucket] = finish_accumulator(acc)
    return results


def is_number(value):
    """Purpose: True for a real, finite int or float (bool is not a number here)."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


if __name__ == "__main__":
    # Demo: 3 phases, a short idle pause merged into running, and the dt rule
    import datetime
    print('PVUR of 235, 226, 230 V:', format(pvur(235, 226, 230), '.2f'), '%')
    t0 = datetime.datetime(2026, 11, 20, 4, 0, tzinfo=datetime.UTC)
    times = [t0 + datetime.timedelta(seconds=40 * k) for k in range(6)]
    print('dt with a gap:', seconds_per_reading([times[0], times[1], times[4]], 40))
    print('merge:', merge_short_idle(['running', 'idle', 'idle', 'running', 'idle', 'idle'], times, 600, 60))
