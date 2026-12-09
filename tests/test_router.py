# Tests for the router plan (services/tools_api/query.py) and helpers: no database needed
import datetime

from services.shared.timeutil import parse_user_time
from services.tools_api.query import percentile, plan_router


def test_router_splits_whole_days_and_ragged_ends(cfg):
    start = parse_user_time('2026-03-03T10:17', cfg.tz)
    end = parse_user_time('2026-11-20T14:05', cfg.tz)
    plan = plan_router(cfg, start, end)
    assert plan['day_from'] == datetime.date(2026, 3, 4) and plan['day_to'] == datetime.date(2026, 11, 20)
    first_end, last_end = plan['ends']
    assert (first_end[1] - first_end[0]).total_seconds() / 600 == 82     # 10:20 -> 24:00
    assert (last_end[1] - last_end[0]).total_seconds() / 600 == 84       # 00:00 -> 14:00
    assert (plan['day_to'] - plan['day_from']).days == 261


def test_router_inside_one_day_uses_only_10_minute_rows(cfg):
    plan = plan_router(cfg, parse_user_time('2026-11-20T08:00', cfg.tz), parse_user_time('2026-11-20T09:00', cfg.tz))
    assert plan['day_from'] is None and len(plan['ends']) == 1


def test_router_whole_days_have_no_ends(cfg):
    plan = plan_router(cfg, parse_user_time('2026-11-20', cfg.tz), parse_user_time('2026-11-21', cfg.tz, is_end=True))
    assert plan['ends'] == [] and (plan['day_to'] - plan['day_from']).days == 2


def test_percentile_matches_linear_interpolation():
    assert abs(percentile([1, 2, 3, 4], 0.95) - 3.85) < 1e-12
    assert percentile([], 0.95) is None
