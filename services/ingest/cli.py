# Pipeline Commands (python -m services.ingest.cli <command>) - PRD 5.3 and 13.1
#
#   migrate                 create tables, views, roles (also done by the ingest service at start-up)
#   generate                write the 4-week synthetic data set (services/ingest/generate_data.py)
#   load [--direct]         send the generated data through the ingest API, as the meters would
#   seed                    generate + load only if the database is empty (used by docker compose)
#   replay --minutes N      live demo: new readings every 40 s (or faster with --speed)
#   rebuild --from --to     recompute 10-minute and day summaries from raw (after a rule change)
#   reprice --from --to     re-apply tariffs and emission factors (after a tariff change)
#   realert --from --to     recompute alerts (after a threshold change)

import argparse
import csv
import datetime
import gzip
import json
import logging
import os
import time

import httpx
import psycopg

from services.ingest import alerts, digest, generate_data, store
from services.shared import db
from services.shared.config import get_config
from services.shared.timeutil import UTC, day_start, local_day

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('cli')
logging.getLogger('httpx').setLevel(logging.WARNING)   # one line per HTTP batch is noise; errors still show
VALUE_KEYS = ['v_l1', 'v_l2', 'v_l3', 'i_l1', 'i_l2', 'i_l3', 'p_l1', 'p_l2', 'p_l3']


def read_batches():
    """Purpose: rebuild the meters' send plan from the generated files.
    Returns: list of (sent_at text, machine_id, rows, copies) sorted by send time, then machine.
    Assumption: each batch holds the rows the gateway sent together (generate_data.assign_delivery)."""
    path = os.path.join(generate_data.OUT_DIR, 'readings.csv.gz')
    if not os.path.exists(path):
        raise SystemExit('No generated data: run python -m services.ingest.cli generate first')
    batches = {}
    # 'with' closes the file automatically
    with gzip.open(path, 'rt', newline='') as file:
        for line in csv.DictReader(file):
            key = (line['sent_at'], line['machine_id'])
            if key not in batches:
                batches[key] = {'rows': [], 'copies': 1}
            row = {'ts': line['ts']}
            for name in VALUE_KEYS:
                row[name] = float(line[name])
            batches[key]['rows'].append(row)
            batches[key]['copies'] = max(batches[key]['copies'], int(line['copies']))

    # Add the injected bad rows to the batch they were sent with
    with open(os.path.join(generate_data.OUT_DIR, 'bad_rows.json')) as file:
        bad_rows = json.load(file)
    for item in bad_rows:
        sent_at = datetime.datetime.fromisoformat(item['sent_at']).astimezone(UTC).isoformat()
        key = (sent_at, item['machine_id'])
        if key not in batches:
            batches[key] = {'rows': [], 'copies': 1}
        batches[key]['rows'].append(item['row'])

    ordered = []
    for key in sorted(batches, key=lambda k: (datetime.datetime.fromisoformat(k[0]), k[1])):
        ordered.append((key[0], key[1], batches[key]['rows'], batches[key]['copies']))
    return ordered


def send_http(client, machine_id, rows, sent_at):
    """Purpose: POST one batch like a meter: retry until the server says OK (at-least-once).
    Returns: the JSON reply (200), or the error reply for a 4xx refusal (no retry on 4xx)."""
    body = json.dumps({'machine_id': machine_id, 'readings': rows, 'sent_at': sent_at}, allow_nan=True)
    wait_s = 0.5
    while True:
        try:
            reply = client.post('/ingest', content=body, headers={'Content-Type': 'application/json'})
        except httpx.TransportError as error:
            logger.warning('Send failed (%s); retrying in %.1f s', error, wait_s)
            time.sleep(wait_s)
            wait_s = min(wait_s * 2, 30)
            continue
        if reply.status_code >= 500:
            logger.warning('Server said %s; retrying in %.1f s', reply.status_code, wait_s)
            time.sleep(wait_s)
            wait_s = min(wait_s * 2, 30)
            continue
        return reply.json()


def send_direct(conn, cfg, machine_id, rows, sent_at):
    """Purpose: the same save path without HTTP (tests and fast local loads).
    Assumption: rows go through json round-trip so NaN etc. arrive exactly as over HTTP."""
    rows = json.loads(json.dumps(rows, allow_nan=True))
    as_of = datetime.datetime.fromisoformat(sent_at)
    if cfg.machine(machine_id) is None:
        store.reject_unknown_machine(conn, machine_id, rows, as_of)
        return {'rejected': len(rows)}
    return store.save_batch(conn, cfg, machine_id, rows, as_of)


def load(direct=False):
    """Purpose: send every generated batch in send-time order (copies resent), then build alerts.
    Returns: dict of totals."""
    cfg = get_config()
    batches = read_batches()
    totals = {'batches': 0, 'saved': 0, 'duplicates': 0, 'rejected': 0}
    started = time.perf_counter()
    conn = db.connect('writer')
    client = None
    if not direct:
        client = httpx.Client(base_url=os.environ.get('INGEST_URL', 'http://localhost:8080'),
                              headers={'X-API-Key': os.environ.get('ADMIN_KEY', '')}, timeout=60)
    for sent_at, machine_id, rows, copies in batches:
        for _copy_no in range(copies):
            if direct:
                result = send_direct(conn, cfg, machine_id, rows, sent_at)
            else:
                result = send_http(client, machine_id, rows, sent_at)
            totals['batches'] = totals['batches'] + 1
            totals['saved'] = totals['saved'] + result.get('saved', 0)
            totals['duplicates'] = totals['duplicates'] + result.get('duplicates', 0)
            rejected = result.get('rejected')
            if rejected is None and isinstance(result.get('detail'), dict):
                rejected = result['detail'].get('rejected', 0)
            totals['rejected'] = totals['rejected'] + (rejected or 0)
    totals['seconds'] = round(time.perf_counter() - started, 1)
    logger.info('Loaded: %s', totals)

    # Alerts over the whole loaded period (the live loop only looks at the last hours)
    first, last = data_range(conn)
    counts = alerts.realert(conn, cfg, first, last + datetime.timedelta(seconds=cfg.interval_s))
    logger.info('Alerts: %s', counts)
    conn.close()
    return totals


def data_range(conn):
    """Purpose: oldest and newest reading time in the database."""
    with conn.cursor() as cur:
        cur.execute('SELECT min(ts) AS first, max(ts) AS last FROM readings')
        found = cur.fetchone()
    if found['first'] is None:
        raise SystemExit('No readings in the database yet')
    return found['first'], found['last']


def seed():
    """Purpose: docker compose one-command start: generate and load only on an empty database."""
    conn = db.connect('writer')
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('readings') IS NOT NULL AS ready")
        ready = cur.fetchone()['ready']
        count = 0
        if ready:
            cur.execute('SELECT count(*) AS n FROM (SELECT 1 FROM readings LIMIT 1) r')
            count = cur.fetchone()['n']
    conn.close()
    if count > 0:
        logger.info('Database already has data: seed skipped')
        return
    if not os.path.exists(os.path.join(generate_data.OUT_DIR, 'readings.csv.gz')):
        generate_data.main([])
    load(direct=False)


def replay(minutes, speed):
    """Purpose: live demo - one new reading per machine every 40 s (divided by speed), sent
    through the ingest API exactly like a meter, continuing after the generated period."""
    cfg = get_config()
    start_day = datetime.date.fromisoformat(cfg.scenario['start']) + datetime.timedelta(days=cfg.scenario['days'])
    rows, _ = generate_data.generate(cfg, start_day=start_day.isoformat(), days=max(1, minutes // 1440 + 1),
                                     with_events=False)
    by_ts = {}
    for row in rows:
        by_ts.setdefault(row['ts'], []).append(row)
    client = httpx.Client(base_url=os.environ.get('INGEST_URL', 'http://localhost:8080'),
                          headers={'X-API-Key': os.environ.get('ADMIN_KEY', '')}, timeout=60)
    steps = minutes * 60 // cfg.interval_s
    for k, ts in enumerate(sorted(by_ts)):
        if k >= steps:
            break
        for row in by_ts[ts]:
            reading = {'ts': row['ts'].isoformat()}
            for name in VALUE_KEYS:
                reading[name] = row[name]
            sent_at = (row['ts'] + datetime.timedelta(seconds=cfg.interval_s)).isoformat()
            result = send_http(client, row['machine_id'], [reading], sent_at)
            logger.info('%s %s saved=%s', row['ts'].astimezone(cfg.tz).strftime('%m-%d %H:%M:%S'),
                        row['machine_id'], result.get('saved'))
        time.sleep(cfg.interval_s / speed)


def day_range(args, conn, cfg):
    """Purpose: --from/--to local days, defaulting to all stored data."""
    first, last = data_range(conn)
    start_day = datetime.date.fromisoformat(args.date_from) if args.date_from else local_day(first, cfg.tz)
    end_day = datetime.date.fromisoformat(args.date_to) if args.date_to else local_day(last, cfg.tz)
    return start_day, end_day


def main():
    """Purpose: parse the command line and run one command."""
    parser = argparse.ArgumentParser(description='Plant Copilot pipeline commands')
    parser.add_argument('command', choices=['migrate', 'generate', 'load', 'seed', 'replay',
                                            'rebuild', 'reprice', 'realert', 'digest'])
    parser.add_argument('--direct', action='store_true', help='load without HTTP (same save function)')
    parser.add_argument('--from', dest='date_from', help='first local day YYYY-MM-DD')
    parser.add_argument('--to', dest='date_to', help='last local day YYYY-MM-DD (inclusive)')
    parser.add_argument('--minutes', type=int, default=60, help='replay length')
    parser.add_argument('--speed', type=float, default=1.0, help='replay speed-up (1 = real time)')
    parser.add_argument('--resend', action='store_true', help='digest: send again even if already sent')
    args = parser.parse_args()
    cfg = get_config()

    if args.command == 'generate':
        generate_data.main([])
        return
    if args.command == 'load':
        load(direct=args.direct)
        return
    if args.command == 'seed':
        seed()
        return
    if args.command == 'replay':
        replay(args.minutes, args.speed)
        return

    conn = db.connect('writer')
    try:
        if args.command == 'migrate':
            with db.connect('owner') as owner:
                print('Warnings:', store.migrate(owner, cfg))
        elif args.command == 'rebuild':
            start_day, end_day = day_range(args, conn, cfg)
            print('Machine-days rebuilt:', store.rebuild_range(conn, cfg, start_day, end_day))
        elif args.command == 'reprice':
            start_day, end_day = day_range(args, conn, cfg)
            print('Months repriced:', store.reprice_range(conn, cfg, start_day, end_day))
        elif args.command == 'realert':
            start_day, end_day = day_range(args, conn, cfg)
            counts = alerts.realert(conn, cfg, day_start(start_day, cfg.tz),
                                    day_start(end_day + datetime.timedelta(days=1), cfg.tz))
            print('Alerts:', counts)
        elif args.command == 'digest':
            day, text = digest.build_digest(conn, cfg)
            print(text)
            channels = digest.deliver(conn, day, text, resend=args.resend)
            print('\nSent via:', ', '.join(channels) if channels else 'nothing (already sent; use --resend)')
    except psycopg.Error as error:
        raise SystemExit('Database error: ' + str(error)) from error
    finally:
        conn.close()


if __name__ == "__main__":
    main()
