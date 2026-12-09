# Tests for services/shared/maths.py: one small test per behaviour, normal case and edge case
import datetime

from services.shared import maths
from tests.conftest import T0, reading

MACHINE = {'off_below_kw': 3.0, 'run_above_kw': 38.5, 'rated_kw': 110}
SETTINGS = {'min_idle_s': 600, 'stuck_min_readings': 15, 'gap_factor': 1.5, 'context_s': 1800}


def test_pvur_balanced_and_unbalanced():
    assert maths.pvur(230, 230, 230) == 0
    assert abs(maths.pvur(235, 226, 230) - 2.0260) < 1e-3     # largest deviation 4.67 V over mean 230.33 V


def test_pvur_all_zero_is_none():
    assert maths.pvur(0, 0, 0) is None


def test_dt_rule_caps_at_interval_and_counts_gap_as_missing():
    times = [T0, T0 + datetime.timedelta(seconds=40), T0 + datetime.timedelta(seconds=400)]
    assert maths.seconds_per_reading(times, 40) == [40.0, 40.0, 40.0]   # the 320 s gap is missing


def test_dt_rule_too_close_readings_share_time():
    times = [T0, T0 + datetime.timedelta(seconds=20), T0 + datetime.timedelta(seconds=60)]
    assert maths.seconds_per_reading(times, 40) == [20.0, 40.0, 40.0]


def test_short_idle_is_merged_into_running():
    times = [T0 + datetime.timedelta(seconds=40 * k) for k in range(16)]
    states = ['running'] + ['idle'] * 14 + ['running']          # 14 x 40 = 560 s < 600 s
    assert maths.merge_short_idle(states, times, 600, 60) == ['running'] * 16


def test_ten_minute_idle_is_kept():
    times = [T0 + datetime.timedelta(seconds=40 * k) for k in range(17)]
    states = ['running'] + ['idle'] * 15 + ['running']          # 15 x 40 = 600 s, not under 600
    assert maths.merge_short_idle(states, times, 600, 60)[1:16] == ['idle'] * 15


def test_idle_at_edge_is_not_merged():
    times = [T0 + datetime.timedelta(seconds=40 * k) for k in range(4)]
    assert maths.merge_short_idle(['idle', 'idle', 'running', 'running'], times, 600, 60)[:2] == ['idle', 'idle']


def test_frozen_streak_of_15_is_excluded_but_14_is_not():
    frozen = [reading(0)] * 15
    rows = [dict(r, ts=T0 + datetime.timedelta(seconds=40 * k)) for k, r in enumerate(frozen)]
    bands = ['running'] * 15
    assert maths.find_stuck(rows, bands, 15, 60) == [True] * 15
    assert maths.find_stuck(rows[:14], bands[:14], 15, 60) == [False] * 14


def test_frozen_while_off_is_not_excluded():
    rows = [dict(reading(0, kw=0.4), ts=T0 + datetime.timedelta(seconds=40 * k)) for k in range(20)]
    assert maths.find_stuck(rows, ['off'] * 20, 15, 60) == [False] * 20


def test_pump_is_idle_when_leader_not_running_and_running_when_unknown():
    times = [T0 + datetime.timedelta(seconds=40 * k) for k in range(3)]
    leader_times = times[:2]
    states = maths.follow_leader(['running'] * 3, times, leader_times, ['running', 'idle'], 60)
    assert states == ['running', 'idle', 'idle']                # 3rd: leader reading 40 s before is idle
    no_leader = maths.follow_leader(['running'], [T0], [], [], 60)
    assert no_leader == ['running']


def test_summarise_energy_and_states():
    # kW alternates 59.9 / 60.1 so the readings are not a frozen meter (15 identical are excluded)
    kws = [60.0 + (0.1 if k % 2 else -0.1) for k in range(15)]
    rows = [reading(k, kw=kws[k]) for k in range(15)]           # one 10-minute piece near 60 kW
    states, excluded, dts = maths.classify(rows, MACHINE, SETTINGS, 40)
    result = maths.summarise(rows, states, excluded, dts, lambda ts: T0, {T0})[T0]
    assert abs(result['energy_kwh'] - sum(kws) * 40 / 3600) < 1e-9     # kW x 40 s / 3600 each
    assert result['run_s'] == 600 and result['idle_s'] == 0
    assert result['n_samples'] == 15
