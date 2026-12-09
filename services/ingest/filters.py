# Ingest Filters (Stage A refuse, Stage B skip copies, Stage C flag odd rows) - PRD chapter 7
#
# Analogy: a post room. Torn letters go back with a note (refused), a second copy of a
# delivered letter is binned and tallied (skipped), a strange but possible letter is
# delivered with a sticker (flagged).

import datetime

import numpy as np

from services.shared import maths
from services.shared.timeutil import parse_ts

REQUIRED_KEYS = ['ts', *maths.VALUE_KEYS]


def as_stored(value):
    """Purpose: the value as the database will store it (column type real = 32-bit float).
    Why: comparing a resent 64-bit value with the stored 32-bit one would never be equal."""
    return float(np.float32(value))


# Stage A - row checks (refuse, keep with a reason) (Time O(1) per row)

def check_row(raw_row, machine, nominal_v, filters, as_of, backfill):
    """Purpose: decide whether one incoming row can be true.
    Arguments: raw_row - dict from the request; machine - machine config;
               nominal_v - 230; filters - settings['filters'];
               as_of - the time the batch was sent (server time, or the replayed send time);
               backfill - True allows rows older than too_old_days.
    Returns: (row, None) with a clean reading, or (None, reason_code).
    Assumption: 0 V on a phase is allowed (a lost phase is real; Stage C flags it)."""
    # Check schema: every field present, values are numbers, timestamp has a zone
    if not isinstance(raw_row, dict):
        return None, 'schema'
    for key in REQUIRED_KEYS:
        if key not in raw_row:
            return None, 'schema'
    try:
        ts = parse_ts(raw_row['ts'])
    except ValueError:
        return None, 'schema'
    for key in maths.VALUE_KEYS:
        value = raw_row[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, 'schema'
    for key in maths.VALUE_KEYS:
        if not maths.is_number(raw_row[key]):
            return None, 'not_finite'

    # Build the clean reading, rounded the way the database stores it
    row = {'ts': ts, 'qflags': 0}
    for key in maths.VALUE_KEYS:
        row[key] = as_stored(raw_row[key])

    # Check physical limits
    for key in ('i_l1', 'i_l2', 'i_l3'):
        if row[key] < 0:
            return None, 'negative_current'
    for key in ('v_l1', 'v_l2', 'v_l3'):
        if row[key] < 0 or row[key] > nominal_v * filters['voltage_max_factor']:
            return None, 'voltage_out_of_range'
    kw = maths.p_total(row)
    if kw > machine['rated_kw'] * filters['power_max_factor'] or \
            kw < machine['rated_kw'] * filters['power_min_factor']:
        return None, 'power_out_of_range'

    # Check the timestamp against the send time
    if ts > as_of + datetime.timedelta(seconds=filters['future_tolerance_s']):
        return None, 'future_ts'
    if not backfill and ts < as_of - datetime.timedelta(days=filters['too_old_days']):
        return None, 'too_old'
    return row, None


# Stage B - duplicates (skip exact copies, refuse conflicting ones) (Time O(n) with a dict of known readings)

def split_duplicates(rows, existing_by_ts):
    """Purpose: separate new readings from copies.
    Arguments: rows - clean rows of this batch (any order);
               existing_by_ts - dict ts -> stored reading for this machine (from the database).
    Returns: (new_rows, copies, conflicts): copies are exact repeats (skipped, counted);
             conflicts have the same time as a known reading but different values.
    Assumption: the first version of a reading is kept (PRD 7.2)."""
    new_rows = []
    copies = []
    conflicts = []
    seen = dict(existing_by_ts)  # also catches copies inside the same batch
    for row in rows:
        known = seen.get(row['ts'])
        if known is None:
            new_rows.append(row)
            seen[row['ts']] = row
        elif maths.same_values(known, row):
            copies.append(row)
        else:
            conflicts.append(row)
    return new_rows, copies, conflicts


# Stage C - plausibility flags (keep, mark) (Time O(1) per row)

def flag_row(row, previous, machine, nominal_v, filters, interval_s, gap_factor):
    """Purpose: quality flag bits for a reading that may be real but looks odd.
    Arguments: row - clean reading; previous - the reading just before it (or None);
               machine - config; nominal_v - 230; filters - settings['filters'].
    Returns: int bitmask (see services/shared/maths.py FLAG_*)."""
    flags = 0

    # Real power cannot exceed apparent power V x I on any phase (beyond meter tolerance)
    for phase in ('l1', 'l2', 'l3'):
        p_kw = row['p_' + phase]
        s_kva = row['v_' + phase] * row['i_' + phase] / 1000.0
        if p_kw > filters['power_mismatch_min_kw'] and p_kw > s_kva * (1 + filters['power_mismatch_tolerance']):
            flags = flags | maths.FLAG_POWER_MISMATCH

    # One phase lost while the other two are normal
    low_limit = nominal_v * filters['phase_loss_factor']
    lost = 0
    for phase in ('v_l1', 'v_l2', 'v_l3'):
        if row[phase] < low_limit:
            lost = lost + 1
    if lost == 1:
        flags = flags | maths.FLAG_PHASE_LOSS

    if previous is not None:
        gap = (row['ts'] - previous['ts']).total_seconds()
        # Frozen meter: identical to the previous reading while the machine is on
        if gap <= interval_s * gap_factor and maths.same_values(row, previous) and \
                maths.band_state(maths.p_total(row), machine) != 'off':
            flags = flags | maths.FLAG_STUCK_VALUE
        # Two readings too close together (often a meter double-sending)
        if 0 < gap < filters['too_close_s']:
            flags = flags | maths.FLAG_TOO_CLOSE
    return flags
