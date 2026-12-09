# "The last 10 minutes" is a rolling window from raw readings, not the clock-aligned 10-minute piece;
# the live status is never served from the cache.
import datetime
import json

from services.ingest import store
from services.shared.timeutil import resolve_period
from services.tools_api import cache
from services.tools_api.query import query
from tests.conftest import T0, reading

UTC = datetime.UTC


def test_last_10_minutes_ends_at_the_newest_reading(cfg):
    clock = datetime.datetime(2026, 11, 20, 7, 3, tzinfo=UTC)          # 11:03 plant time
    start, end, _ = resolve_period('last_10_minutes', clock, cfg.tz)
    assert (start, end) == (clock - datetime.timedelta(minutes=10), clock)   # 10:53-11:03, not 11:00-11:10


def test_status_is_never_cached(cfg):
    cache.put(cfg, 'get_plant_status', {}, {'as_of': 'old'})
    assert cache.get(cfg, 'get_plant_status', {}) is None


def test_rolling_window_reads_raw_readings(cfg, test_db):
    machine_id = cfg.machine_ids()[0]
    kw = cfg.machine(machine_id)['rated_kw'] * 0.5
    rows = []
    for k in range(30):                                                # 20 minutes, power steps up each reading
        row = reading(k, kw=kw + k * 0.1)
        row['ts'] = row['ts'].isoformat()
        rows.append(row)
    store.save_batch(test_db, cfg, machine_id, json.loads(json.dumps(rows)), T0 + datetime.timedelta(minutes=20))

    start = T0 + datetime.timedelta(minutes=3)                         # 08:03-08:13 local: off the 10-minute grid
    end = start + datetime.timedelta(minutes=10)
    ctx = {'clock': T0 + datetime.timedelta(minutes=20), 'first_ts': T0, 'newest_ts': T0 + datetime.timedelta(minutes=20)}
    result = query(test_db, cfg, ctx, ['energy_kwh', 'p_total'], [machine_id], start.isoformat(), end.isoformat(),
                   None, 'total')

    inside = [kw + k * 0.1 for k in range(30) if start <= T0 + datetime.timedelta(seconds=40 * k) < end]
    row = result['rows'][0]
    assert result['provenance']['source'] == 'raw'
    assert row['readings'] == len(inside) == 15
    assert abs(row['energy_kwh'] - sum(inside) * 40 / 3600) < 1e-3
    assert abs(row['p_total'] - sum(inside) / len(inside)) < 1e-3
    assert any('rolling window' in n for n in result['provenance']['notes'])
