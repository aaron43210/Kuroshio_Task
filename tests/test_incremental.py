# Database tests: incremental updates equal a full rebuild; a failed batch saves nothing (PRD 13.4)
import datetime
import json
import random

import pytest

from services.ingest import generate_data, store
from services.shared import maths

COMPARE = ['energy_kwh', 'idle_kwh', 'run_s', 'idle_s', 'off_s', 'observed_s', 'n_samples', 'n_stuck']


def two_days(cfg):
    rows, _ = generate_data.generate(cfg, start_day='2026-11-10', days=2, with_events=False)
    batches = {}
    for row in rows:
        key = (row['machine_id'], row['ts'].replace(minute=0, second=0))
        reading = {'ts': row['ts'].isoformat()}
        for name in maths.VALUE_KEYS:
            reading[name] = row[name]
        batches.setdefault(key, []).append(reading)
    return batches


def snapshot(conn):
    with conn.cursor() as cur:
        cur.execute('SELECT machine_id, day, ' + ', '.join(COMPARE) + ', cost_aed FROM agg_day ORDER BY 1, 2')
        return [dict(r) for r in cur.fetchall()]


def test_shuffled_duplicated_late_batches_equal_full_rebuild(cfg, test_db):
    batches = two_days(cfg)
    keys = list(batches)
    random.Random(1).shuffle(keys)                              # out of order, late data everywhere
    as_of = datetime.datetime(2026, 11, 12, 23, 0, tzinfo=datetime.UTC)
    for key in keys + keys[:40]:                                # 40 batches sent twice
        store.save_batch(test_db, cfg, key[0], json.loads(json.dumps(batches[key])), as_of)
    incremental = snapshot(test_db)
    store.rebuild_range(test_db, cfg, datetime.date(2026, 11, 10), datetime.date(2026, 11, 11))
    rebuilt = snapshot(test_db)
    assert len(incremental) == 10
    for before, after in zip(incremental, rebuilt, strict=True):
        for column in [*COMPARE, 'cost_aed']:
            assert abs((before[column] or 0) - (after[column] or 0)) < 1e-6, (before['machine_id'], column)


def test_failed_batch_saves_nothing(cfg, test_db, monkeypatch):
    batches = two_days(cfg)
    key = next(iter(batches))
    as_of = datetime.datetime(2026, 11, 12, 23, 0, tzinfo=datetime.UTC)

    def crash(*args, **kwargs):
        raise RuntimeError('simulated crash before commit')
    monkeypatch.setattr(store, 'refresh_machines', crash)
    with pytest.raises(RuntimeError):
        store.save_batch(test_db, cfg, key[0], batches[key], as_of)
    count = test_db.execute('SELECT count(*) AS n FROM readings').fetchone()['n']
    assert count == 0                                           # no OK was sent, nothing was saved: meter resends


def test_parallel_batches_of_all_machines_never_deadlock(cfg, test_db):
    # Pricing rewrites every machine's day rows, so 5 meters sending at once once deadlocked (503s)
    import os
    import threading

    import psycopg
    from psycopg.rows import dict_row
    batches = two_days(cfg)
    url = os.environ['DATABASE_URL'].rsplit('/', 1)[0] + '/plant_test'
    as_of = datetime.datetime(2026, 11, 12, 23, 0, tzinfo=datetime.UTC)
    errors = []

    def send(machine_id):
        with psycopg.connect(url, row_factory=dict_row, autocommit=True, options='-c TimeZone=UTC') as conn:
            for key in sorted(k for k in batches if k[0] == machine_id):
                try:
                    store.save_batch(conn, cfg, machine_id, json.loads(json.dumps(batches[key])), as_of)
                except psycopg.Error as error:
                    errors.append(error)

    threads = [threading.Thread(target=send, args=(m,)) for m in cfg.machine_ids() for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    incremental = snapshot(test_db)
    store.rebuild_range(test_db, cfg, datetime.date(2026, 11, 10), datetime.date(2026, 11, 11))
    for before, after in zip(incremental, snapshot(test_db), strict=True):
        assert abs((before['cost_aed'] or 0) - (after['cost_aed'] or 0)) < 1e-6, before['machine_id']
