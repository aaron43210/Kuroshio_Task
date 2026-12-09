# Tests for services/ingest/filters.py: every refusal code, duplicates and flags
import datetime
import math

from services.ingest import filters
from services.shared import maths
from tests.conftest import T0, reading

MACHINE = {'off_below_kw': 3.0, 'run_above_kw': 38.5, 'rated_kw': 110}


def raw(**changes):
    row = reading(0)
    row['ts'] = T0.isoformat()
    del row['qflags']
    row.update(changes)
    return row


def check(cfg, row, as_of=T0 + datetime.timedelta(minutes=1), backfill=False):
    return filters.check_row(row, MACHINE, 230.0, cfg.settings['filters'], as_of, backfill)


def test_clean_row_passes(cfg):
    row, reason = check(cfg, raw())
    assert reason is None and row['ts'] == T0


def test_each_refusal_code(cfg):
    missing = raw()
    del missing['p_l3']
    cases = [(missing, 'schema'), (raw(ts='2026-11-20T08:00:00'), 'schema'), (raw(v_l1='230'), 'schema'),
             (raw(v_l1=math.nan), 'not_finite'), (raw(i_l2=-1.0), 'negative_current'),
             (raw(v_l1=300.0), 'voltage_out_of_range'), (raw(p_l1=70.0, p_l2=70.0, p_l3=70.0), 'power_out_of_range'),
             (raw(p_l1=-5.0, p_l2=-5.0, p_l3=-5.0), 'power_out_of_range'),
             (raw(ts=(T0 + datetime.timedelta(minutes=10)).isoformat()), 'future_ts'),
             (raw(ts=(T0 - datetime.timedelta(days=20)).isoformat()), 'too_old')]
    for row, expected in cases:
        assert check(cfg, row)[1] == expected, expected


def test_zero_volt_phase_is_allowed_then_flagged(cfg):
    row, reason = check(cfg, raw(v_l3=0.0))
    assert reason is None
    flags = filters.flag_row(row, None, MACHINE, 230.0, cfg.settings['filters'], 40, 1.5)
    assert flags & maths.FLAG_PHASE_LOSS


def test_backfill_allows_old_rows(cfg):
    assert check(cfg, raw(ts=(T0 - datetime.timedelta(days=20)).isoformat()), backfill=True)[1] is None


def test_duplicates_exact_and_conflicting(cfg):
    stored, _ = check(cfg, raw())
    same, _ = check(cfg, raw())
    changed, _ = check(cfg, raw(p_l1=21.0))
    new_rows, copies, conflicts = filters.split_duplicates([same, changed], {stored['ts']: stored})
    assert new_rows == [] and len(copies) == 1 and len(conflicts) == 1


def test_copy_inside_one_batch(cfg):
    first, _ = check(cfg, raw())
    second, _ = check(cfg, raw())
    new_rows, copies, conflicts = filters.split_duplicates([first, second], {})
    assert len(new_rows) == 1 and len(copies) == 1 and conflicts == []


def test_power_mismatch_and_stuck_and_too_close(cfg):
    row, _ = check(cfg, raw(i_l2=10.0))                       # 20 kW on L2 with only 2.3 kVA
    flags = filters.flag_row(row, None, MACHINE, 230.0, cfg.settings['filters'], 40, 1.5)
    assert flags & maths.FLAG_POWER_MISMATCH
    previous, _ = check(cfg, raw(ts=(T0 - datetime.timedelta(seconds=40)).isoformat()))
    current, _ = check(cfg, raw())
    assert filters.flag_row(current, previous, MACHINE, 230.0, cfg.settings['filters'], 40, 1.5) & maths.FLAG_STUCK_VALUE
    close_prev, _ = check(cfg, raw(ts=(T0 - datetime.timedelta(seconds=10)).isoformat(), p_l1=19.0))
    assert filters.flag_row(current, close_prev, MACHINE, 230.0, cfg.settings['filters'], 40, 1.5) & maths.FLAG_TOO_CLOSE
