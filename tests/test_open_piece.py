# The newest 10-minute piece is "open" until it ended final_grace_s ago: values there are so far,
# alerts do not judge it, and a comparison with an unfinished period is cut like for like.
import datetime
from types import SimpleNamespace

import pytest

from services.ingest import alerts, store
from services.shared.timeutil import open_from
from services.tools_api import tools
from services.tools_api.query import resolve_range
from tests.conftest import T0, reading

UTC = datetime.UTC


def at(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_open_from_is_the_first_piece_not_final():
    # 11:03 -> 11:00 piece still filling; 11:11:30 -> 11:00 piece ended 90 s ago (> 80 s grace), so 11:10 is open
    assert open_from(at('2026-11-20 11:03'), 600, 80) == at('2026-11-20 11:00')
    assert open_from(at('2026-11-20 11:11:30'), 600, 80) == at('2026-11-20 11:10')
    # inside the grace: a late reading may still land in the 11:00 piece
    assert open_from(at('2026-11-20 11:11'), 600, 80) == at('2026-11-20 11:00')


def ctx_at(clock):
    return {'clock': clock, 'first_ts': clock - datetime.timedelta(days=30), 'newest_ts': clock}


def test_range_reaching_the_open_piece_is_marked_so_far(cfg):
    ctx = ctx_at(at('2026-11-20 07:03'))                 # 11:03 plant time
    today = resolve_range(cfg, ctx, period='today')
    assert today['so_far'] is True
    assert today['open_from'] == '2026-11-20 11:00'
    assert any('still filling in' in n for n in today['notes'])
    yesterday = resolve_range(cfg, ctx, period='yesterday')
    assert yesterday['open_from'] is None


@pytest.mark.parametrize('a_period, b_period', [('this_week', 'last_week'), ('last_week', 'this_week')])
def test_compare_cuts_the_finished_period_to_the_unfinished_length(cfg, monkeypatch, a_period, b_period):
    calls = []

    def fake_query(conn, cfg_, data, measures, machines, start, end, period, grain, agg='avg'):
        calls.append((start, end))
        return {'rows': [], 'units': {}, 'provenance': {'range_used': [start, end], 'notes': []}}

    monkeypatch.setattr(tools, 'query', fake_query)
    ctx = SimpleNamespace(conn=None, cfg=cfg, data=ctx_at(at('2026-11-20 07:03')))
    result = tools.compare_periods(ctx, ['energy_kwh'], a_period=a_period, b_period=b_period)
    (a_start, a_end), (b_start, b_end) = calls
    length_a = datetime.datetime.fromisoformat(a_end) - datetime.datetime.fromisoformat(a_start)
    assert datetime.datetime.fromisoformat(b_end) - datetime.datetime.fromisoformat(b_start) == length_a
    assert any('like for like' in n for n in result['notes'])


def test_alert_waits_until_the_third_piece_is_final(cfg, test_db):
    machine_id = cfg.machine_ids()[0]
    kw = cfg.machine(machine_id)['rated_kw'] * 0.6

    def send(first, count):
        rows = []
        for k in range(first, first + count):
            # about 4 % voltage unbalance (warning above 1 %); a small wobble so the meter does not look frozen
            row = reading(k, kw=kw + 0.1 * (k % 3), volts=(240.0 + 0.1 * (k % 2), 230.0, 220.0))
            row['ts'] = row['ts'].isoformat()
            rows.append(row)
        last = T0 + datetime.timedelta(seconds=(first + count - 1) * 40)
        store.save_batch(test_db, cfg, machine_id, rows, last)
        return last

    def unbalance_alerts(clock):
        alerts.run_rules(test_db, cfg, T0, clock + datetime.timedelta(seconds=1), clock)
        return test_db.execute("SELECT count(*) AS n FROM alerts WHERE rule = 'voltage_unbalance'").fetchone()['n']

    clock = send(0, 33)                                  # 2 full pieces + 3 readings of the third
    assert unbalance_alerts(clock) == 0                  # third piece still open: no 30-minute run yet
    clock = send(33, 16)                                 # third piece full, clock 2 min into the fourth
    assert unbalance_alerts(clock) == 1

