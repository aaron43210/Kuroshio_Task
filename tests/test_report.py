# Monthly and yearly reports: named year periods, and get_report built from the other tools
import datetime
import json

from services.ingest import store
from services.shared.timeutil import resolve_period
from services.tools_api import tools
from tests.conftest import T0, reading

UTC = datetime.UTC


def test_year_periods(cfg):
    clock = datetime.datetime(2026, 12, 6, 20, 0, tzinfo=UTC)                  # 7 Dec 00:00 plant time
    start, end, so_far = resolve_period('this_year', clock, cfg.tz)
    assert start.astimezone(cfg.tz).date() == datetime.date(2026, 1, 1) and end == clock and so_far
    start, end, so_far = resolve_period('last_year', clock, cfg.tz)
    assert start.astimezone(cfg.tz).date() == datetime.date(2025, 1, 1)
    assert end.astimezone(cfg.tz).date() == datetime.date(2026, 1, 1) and not so_far


def test_report_matches_the_cost_tool_and_never_scales_up(cfg, test_db):
    # Two days of one machine: a "yearly" report must cover only those days, with a note, and no comparison
    machine_id = cfg.machine_ids()[0]
    kw = cfg.machine(machine_id)['rated_kw'] * 0.5
    for hour in range(48):
        rows = []
        for k in range(hour * 90, hour * 90 + 90):
            row = reading(k, kw=kw + (k % 7) * 0.1)
            row['ts'] = row['ts'].isoformat()
            rows.append(row)
        store.save_batch(test_db, cfg, machine_id, json.loads(json.dumps(rows)), T0 + datetime.timedelta(hours=hour + 1))
    ctx = tools.ToolContext(cfg, test_db)
    report = tools.get_report(ctx, period='this_year')
    cost = tools.get_energy_cost(ctx, period='this_year')
    assert report['totals']['cost_aed'] == cost['plant_total']['cost_aed'] > 0
    assert report['range_used'][0].startswith('2026-11-20')                      # cut to the data, not 1 January
    assert any(n.startswith('data starts') for n in report['notes'])
    assert report['vs_previous'] is None                                         # nothing before the data
    assert 'action' in report and 'savings' in report and 'alerts' in report
    assert 'per_month' not in report                                            # 2 days in one month
