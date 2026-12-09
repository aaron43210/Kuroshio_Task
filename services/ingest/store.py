# Ingest Store (save a batch and update every total in ONE transaction) - PRD chapters 3, 4, 5
#
# Problem : save a meter batch so that (a) an acknowledged reading is never lost,
#           (b) a resend never double-counts, and (c) the 10-minute and day totals are
#           always equal to a full rebuild from the raw readings.
#
# Algorithm save_batch (all steps inside one transaction; the caller answers OK after COMMIT):
#   Step 1: lock the machine (and the machines that depend on it) in name order.
#   Step 2: filter the rows: refuse (Stage A), skip copies (Stage B), flag (Stage C).
#   Step 3: insert the new rows with ON CONFLICT DO NOTHING.
#   Step 4: recompute the touched 10-minute pieces (and their neighbours) FROM RAW.
#   Step 5: recompute the touched days from their pieces, price the months, update status.
#   Step 6: return the counts; the caller commits and only then answers HTTP 200.
#
# Why recompute and never "total = total + new": a resent row would be counted twice
# and the error would stay forever. Recomputing from the source is idempotent.

import datetime
import json
import logging
import math
import os
import time

from psycopg import sql

from services.ingest import filters
from services.shared import maths
from services.shared.config import RULES_VERSION
from services.shared.db import AGG_COLUMNS
from services.shared.timeutil import day_start, floor_bucket, local_day, parse_ts

logger = logging.getLogger(__name__)

# services/ingest/store.py -> repository root -> sql/schema.sql
REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCHEMA_FILE = os.path.join(REPO_DIR, 'sql', 'schema.sql')
READING_COLUMNS = ['ts', *maths.VALUE_KEYS, 'qflags']


# database set-up (schema, roles, grants) - safe to run at every start

def apply_storage(cur, cfg):
    """Purpose: chunk sizes, compression and retention from config/settings.yaml retention (no fixed values in SQL).
    readings: weekly chunks, compressed per machine after N days, dropped after M days.
    agg_10m: monthly chunks, compressed after N days (late data is still accepted: compressed rows can be updated).
    Policies are removed and added again, so a changed setting takes effect on the next start."""
    keep = cfg.settings['retention']
    days = lambda n: str(int(n)) + ' days'                       # noqa: E731 (one-line helper)
    cur.execute("SELECT set_chunk_time_interval('readings', %s::interval)", (days(keep['raw_chunk_days']),))
    cur.execute("SELECT create_hypertable('agg_10m', by_range('bucket_start', %s::interval), if_not_exists => TRUE, "
                "migrate_data => TRUE)", (days(keep['agg_10m_chunk_days']),))
    cur.execute("SELECT set_chunk_time_interval('agg_10m', %s::interval)", (days(keep['agg_10m_chunk_days']),))
    cur.execute("ALTER TABLE agg_10m SET (timescaledb.compress, timescaledb.compress_segmentby = 'machine_id', "
                "timescaledb.compress_orderby = 'bucket_start')")
    policies = [('compression', 'readings', keep['compress_after_days']),
                ('retention', 'readings', keep['drop_raw_after_days']),
                ('compression', 'agg_10m', keep['agg_10m_compress_after_days'])]
    for kind, table, after in policies:
        cur.execute(sql.SQL('SELECT remove_{}_policy(%s, if_exists => TRUE)').format(sql.SQL(kind)), (table,))
        cur.execute(sql.SQL('SELECT add_{}_policy(%s, %s::interval)').format(sql.SQL(kind)), (table, days(after)))


def migrate(conn, cfg):
    """Purpose: create tables, views, roles and grants; warn if rules changed since the last rebuild.
    Arguments: conn - owner connection (OWNER_URL); cfg - Config.
    Returns: list of warning texts (empty when nothing needs a rebuild).
    Assumption: WRITER_PASSWORD, READER_PASSWORD, SANDBOX_PASSWORD and ACK_PASSWORD are set in the environment."""
    # 'with' closes the file automatically
    with open(SCHEMA_FILE) as file:
        schema_sql = file.read()
    # Several ingest copies start at the same time: one migrates, the others wait, then find nothing to do
    conn.execute('SELECT pg_advisory_lock(hashtext(%s))', (MIGRATE_LOCK,))
    try:
        return migrate_locked(conn, cfg, schema_sql)
    finally:
        conn.execute('SELECT pg_advisory_unlock(hashtext(%s))', (MIGRATE_LOCK,))


def migrate_locked(conn, cfg, schema_sql):
    """Purpose: migrate() itself, run while holding MIGRATE_LOCK."""
    with conn.cursor() as cur:
        cur.execute(schema_sql)
        apply_storage(cur, cfg)

        # Roles: tools read only (500 ms limit); sandbox reads 5 views only (2 s limit)
        roles = [('copilot_reader', 'READER_PASSWORD', cfg.settings['database']['reader_timeout_ms']),
                 ('copilot_sandbox', 'SANDBOX_PASSWORD', cfg.settings['database']['sandbox_timeout_ms'])]
        for role, env_name, timeout_ms in roles:
            password = os.environ.get(env_name)
            if not password:
                raise RuntimeError(env_name + ' is not set')
            cur.execute('SELECT 1 FROM pg_roles WHERE rolname = %s', (role,))
            if cur.fetchone() is None:
                cur.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(role)))
            cur.execute(sql.SQL('ALTER ROLE {} PASSWORD {}').format(sql.Identifier(role), sql.Literal(password)))
            cur.execute(sql.SQL('ALTER ROLE {} SET default_transaction_read_only = on').format(sql.Identifier(role)))
            cur.execute(sql.SQL('ALTER ROLE {} SET statement_timeout = {}').format(
                sql.Identifier(role), sql.Literal(str(timeout_ms) + 'ms')))

        # Writer role (ingest): rows only - no CREATE, ALTER, DROP or TRUNCATE, not a superuser
        password = os.environ.get('WRITER_PASSWORD')
        if not password:
            raise RuntimeError('WRITER_PASSWORD is not set')
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'plant_writer'")
        if cur.fetchone() is None:
            cur.execute('CREATE ROLE plant_writer LOGIN')
        cur.execute(sql.SQL('ALTER ROLE plant_writer PASSWORD {}').format(sql.Literal(password)))
        cur.execute('GRANT USAGE ON SCHEMA public TO plant_writer')
        cur.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO plant_writer')
        cur.execute('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO plant_writer')

        cur.execute('GRANT USAGE ON SCHEMA public TO copilot_reader, copilot_sandbox')
        cur.execute('GRANT SELECT ON ALL TABLES IN SCHEMA public TO copilot_reader')
        cur.execute('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM copilot_sandbox')
        cur.execute('GRANT SELECT ON v_readings, v_agg_10m, v_agg_day, v_alerts, v_quality TO copilot_sandbox')

        # Acknowledge role: may change only the 3 ack columns of alerts, nothing else anywhere
        password = os.environ.get('ACK_PASSWORD')
        if not password:
            raise RuntimeError('ACK_PASSWORD is not set')
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'copilot_ack'")
        if cur.fetchone() is None:
            cur.execute('CREATE ROLE copilot_ack LOGIN')
        cur.execute(sql.SQL('ALTER ROLE copilot_ack PASSWORD {}').format(sql.Literal(password)))
        cur.execute(sql.SQL('ALTER ROLE copilot_ack SET statement_timeout = {}').format(
            sql.Literal(str(cfg.settings['database']['reader_timeout_ms']) + 'ms')))
        cur.execute('GRANT USAGE ON SCHEMA public TO copilot_ack')
        cur.execute('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM copilot_ack')
        cur.execute('GRANT SELECT (alert_id, acked_at, acked_by, ack_note) ON alerts TO copilot_ack')
        cur.execute('GRANT UPDATE (acked_at, acked_by, ack_note) ON alerts TO copilot_ack')

        # Config fingerprints: warn (do not fail) when totals were built with other rules
        warnings = []
        commands = {'summaries': 'rebuild', 'pricing': 'reprice', 'alerts': 'realert'}
        for section, command in commands.items():
            current = cfg.fingerprint(section)
            cur.execute('SELECT fingerprint FROM config_state WHERE section = %s', (section,))
            found = cur.fetchone()
            if found is None:
                remember_fingerprint(cur, cfg, section)
            elif found['fingerprint'] != current:
                warnings.append('config section ' + section + ' changed: run python -m services.ingest.cli '
                                + command + ' --from <date> --to <date>')
    conn.commit()
    for text in warnings:
        logger.warning(text)
    return warnings


def remember_fingerprint(cur, cfg, section):
    """Purpose: record that stored totals now follow the current config of a section."""
    cur.execute('INSERT INTO config_state (section, fingerprint) VALUES (%s, %s) '
                'ON CONFLICT (section) DO UPDATE SET fingerprint = EXCLUDED.fingerprint, applied_at = now()',
                (section, cfg.fingerprint(section)))


# small helpers

def json_safe(value):
    """Purpose: make a refused row storable as JSON (NaN and infinity are not valid JSON)."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            clean[str(key)] = json_safe(item)
        return clean
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def try_ts(raw_row):
    """Purpose: the timestamp of a refused row if it can be read, else None."""
    if isinstance(raw_row, dict) and 'ts' in raw_row:
        try:
            return parse_ts(raw_row['ts'])
        except ValueError:
            return None
    return None


PLANT_LOCK = 'plant_pricing'     # advisory lock name shared by every writer of agg_day prices
MIGRATE_LOCK = 'plant_migrate'   # one copy of ingest runs migrate() at a time


def lock_machines(cur, machine_ids):
    """Purpose: one writer per machine at a time (pg_advisory_xact_lock is freed at COMMIT).
    Assumption: always locking in name order means two requests can never wait on each
                other forever (no deadlock).
    Why the plant lock first: price_months rewrites every machine's day rows of the month (the
    tariff slabs are plant-wide), so two machines' batches deadlocked on agg_day without it."""
    # shortcut: one writer at a time (a batch takes ~10 ms, 5 meters every 40 s); at hundreds of meters, price in its own job
    cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (PLANT_LOCK,))
    for machine_id in sorted(set(machine_ids)):
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (machine_id,))


def load_readings(cur, machine_id, start, end):
    """Purpose: raw readings of one machine in [start, end), sorted by time (primary-key range scan).
    Assumption: Postgres sends real values as short text ('230.74'); they are turned back into
                the exact 32-bit value, so a resent reading compares equal to the stored one."""
    cur.execute('SELECT ' + ', '.join(READING_COLUMNS) + ' FROM readings '
                'WHERE machine_id = %s AND ts >= %s AND ts < %s ORDER BY ts', (machine_id, start, end))
    rows = cur.fetchall()
    for row in rows:
        for key in maths.VALUE_KEYS:
            row[key] = filters.as_stored(row[key])
    return rows


# save_batch - the ingest transaction (Time O(n + w) for n batch rows and w context rows)

def save_batch(conn, cfg, machine_id, raw_rows, as_of, backfill=False):
    """Purpose: Steps 1-6 for one batch of one machine.
    Arguments: conn - writer connection; cfg - Config; machine_id - known machine id;
               raw_rows - list of dicts from the request; as_of - send time (aware UTC);
               backfill - allow rows older than too_old_days.
    Returns: dict with batch_id and counts (received, saved, duplicates, rejected, flagged, reasons).
    Assumption: the caller commits (with conn.transaction()) and answers OK only afterwards."""
    started = time.perf_counter()
    machine = cfg.machine(machine_id)
    flt = cfg.settings['filters']
    summ = cfg.settings['summaries']
    context = datetime.timedelta(seconds=summ['context_s'])

    with conn.transaction():
        cur = conn.cursor()
        dependents = cfg.dependents_of(machine_id)

        # Step 1: lock this machine and the machines whose state depends on it
        lock_machines(cur, [machine_id, *dependents])
        cur.execute('INSERT INTO ingest_batches (machine_id, as_of, backfill) VALUES (%s, %s, %s) RETURNING batch_id',
                    (machine_id, as_of, backfill))
        batch_id = cur.fetchone()['batch_id']

        # Step 2a: Stage A - refuse rows that cannot be true
        good_rows = []
        rejected = []          # (raw_row, reason, ts or None)
        for raw_row in raw_rows:
            row, reason = filters.check_row(raw_row, machine, cfg.nominal_voltage_v, flt, as_of, backfill)
            if reason is None:
                good_rows.append(row)
            else:
                rejected.append((raw_row, reason, try_ts(raw_row)))

        # Step 2b: Stage B - load what is stored around the batch, skip copies
        context_rows = []
        if len(good_rows) > 0:
            first_ts = min(row['ts'] for row in good_rows)
            last_ts = max(row['ts'] for row in good_rows)
            context_rows = load_readings(cur, machine_id, first_ts - context, last_ts + context)
        existing_by_ts = {}
        for row in context_rows:
            existing_by_ts[row['ts']] = row
        new_rows, copies, conflicts = filters.split_duplicates(good_rows, existing_by_ts)
        for row in conflicts:
            raw_like = {'ts': row['ts'].isoformat()}
            for key in maths.VALUE_KEYS:
                raw_like[key] = row[key]
            rejected.append((raw_like, 'conflicting_duplicate', row['ts']))

        # Step 2c: Stage C - flag odd rows, using the reading just before each new row
        merged = sorted(context_rows + new_rows, key=lambda item: item['ts'])
        new_ts = {row['ts'] for row in new_rows}
        previous = None
        for row in merged:
            if row['ts'] in new_ts:
                row['qflags'] = filters.flag_row(row, previous, machine, cfg.nominal_voltage_v, flt,
                                                 cfg.interval_s, summ['gap_factor'])
            previous = row

        # Step 3: insert new rows; the primary key makes a racing copy harmless
        inserted_ts = insert_readings(cur, machine_id, new_rows, batch_id)
        n_flagged = 0
        for row in new_rows:
            if row['ts'] in inserted_ts and row['qflags'] != 0:
                n_flagged = n_flagged + 1
        n_copies = len(copies) + (len(new_rows) - len(inserted_ts))

        # Refused rows are kept with their reason; copies and refusals are counted per piece
        save_rejected(cur, machine_id, rejected, batch_id)
        counters = count_quality_events(cfg, copies, rejected, as_of)
        save_quality_counters(cur, machine_id, counters)

        # Step 4: recompute touched pieces (plus neighbours: idle merge and dt look across the edge)
        touched = set()
        for ts in inserted_ts:
            bucket = floor_bucket(ts, cfg.bucket_s)
            for step in (-1, 0, 1):
                touched.add(bucket + datetime.timedelta(seconds=step * cfg.bucket_s))
        for bucket in counters:
            touched.add(bucket)
        refresh_machines(cur, cfg, [machine_id, *dependents], touched)

        # Step 6: record the batch (the caller commits, then answers 200)
        duration_ms = (time.perf_counter() - started) * 1000.0
        reasons = {}
        for _, reason, _ in rejected:
            reasons[reason] = reasons.get(reason, 0) + 1
        cur.execute('UPDATE ingest_batches SET n_received = %s, n_saved = %s, n_duplicate = %s, n_rejected = %s, '
                    'n_flagged = %s, duration_ms = %s WHERE batch_id = %s',
                    (len(raw_rows), len(inserted_ts), n_copies, len(rejected), n_flagged, duration_ms, batch_id))

    return {'batch_id': batch_id, 'received': len(raw_rows), 'saved': len(inserted_ts),
            'duplicates': n_copies, 'rejected': len(rejected), 'flagged': n_flagged,
            'reasons': reasons, 'duration_ms': round(duration_ms, 1)}


def refresh_machines(cur, cfg, machine_ids, touched):
    """Purpose: Steps 4-5 for a set of machines and touched pieces (used by ingest and rebuild).
    Arguments: cur - cursor inside the transaction; machine_ids - machines to refresh;
               touched - set of piece starts."""
    if len(touched) == 0:
        return
    days = set()
    for bucket in touched:
        days.add(local_day(bucket, cfg.tz))
    for refresh_id in machine_ids:
        states_by_ts = rebuild_buckets(cur, cfg, refresh_id, touched)
        rebuild_days(cur, cfg, refresh_id, days)
        update_status(cur, cfg, refresh_id, states_by_ts)
    months = set()
    for day in days:
        months.add((day.year, day.month))
    price_months(cur, cfg, months)


def insert_readings(cur, machine_id, rows, batch_id):
    """Purpose: insert rows in one statement; return the set of timestamps really inserted.
    Why one statement: 5,000 rows in one round trip (unnest of arrays)."""
    if len(rows) == 0:
        return set()
    arrays = []
    for key in READING_COLUMNS:
        column = []
        for row in rows:
            column.append(row[key])
        arrays.append(column)
    cur.execute(
        'INSERT INTO readings (machine_id, batch_id, ' + ', '.join(READING_COLUMNS) + ') '
        'SELECT %s, %s, * FROM unnest(%s::timestamptz[], %s::real[], %s::real[], %s::real[], %s::real[], '
        '%s::real[], %s::real[], %s::real[], %s::real[], %s::real[], %s::smallint[]) '
        'ON CONFLICT (machine_id, ts) DO NOTHING RETURNING ts',
        [machine_id, batch_id, *arrays])
    inserted = set()
    for found in cur.fetchall():
        inserted.add(found['ts'])
    return inserted


def save_rejected(cur, machine_id, rejected, batch_id):
    """Purpose: keep every refused row with its reason (never used in totals)."""
    for raw_row, reason, ts in rejected:
        cur.execute('INSERT INTO readings_rejected (machine_id, ts, reason, row_data, batch_id) '
                    'VALUES (%s, %s, %s, %s, %s)',
                    (machine_id, ts, reason, json.dumps(json_safe(raw_row)), batch_id))


def count_quality_events(cfg, copies, rejected, as_of):
    """Purpose: count skipped copies, refusals and future_ts refusals per 10-minute piece.
    Returns: dict piece_start -> [n_duplicate, n_rejected, n_future].
    Assumption: a copy is counted at its own time (it is a valid reading). A refused row is
                counted at the send time (the piece just before as_of), because its own
                timestamp may be the very thing that is wrong (future_ts, too_old, unreadable)."""
    counters = {}
    for row in copies:
        bucket = floor_bucket(row['ts'], cfg.bucket_s)
        counters.setdefault(bucket, [0, 0, 0])[0] += 1
    send_bucket = floor_bucket(as_of - datetime.timedelta(seconds=1), cfg.bucket_s)
    for _, reason, _ in rejected:
        bucket = send_bucket
        counters.setdefault(bucket, [0, 0, 0])[1] += 1
        if reason == 'future_ts':
            counters[bucket][2] += 1
    return counters


def save_quality_counters(cur, machine_id, counters):
    """Purpose: add event counts to quality_10m (events are counted, so adding is correct here)."""
    for bucket in sorted(counters):
        dup, rej, fut = counters[bucket]
        cur.execute('INSERT INTO quality_10m (machine_id, bucket_start, n_duplicate, n_rejected, n_future) '
                    'VALUES (%s, %s, %s, %s, %s) ON CONFLICT (machine_id, bucket_start) DO UPDATE SET '
                    'n_duplicate = quality_10m.n_duplicate + EXCLUDED.n_duplicate, '
                    'n_rejected = quality_10m.n_rejected + EXCLUDED.n_rejected, '
                    'n_future = quality_10m.n_future + EXCLUDED.n_future',
                    (machine_id, bucket, dup, rej, fut))


# Step 4 - rebuild 10-minute pieces from raw (Time O(w log w) for w readings in the window)

def rebuild_buckets(cur, cfg, machine_id, buckets):
    """Purpose: recompute agg_10m rows of one machine for the given pieces, from raw readings.
    Arguments: cur - cursor in a transaction; buckets - set of piece starts.
    Returns: dict ts -> state for the readings in the window (used for the live status).
    Assumption: the window is the pieces plus context_s on each side, so idle merges,
                frozen streaks and the dt rule see the readings across the edges."""
    machine = cfg.machine(machine_id)
    context = datetime.timedelta(seconds=cfg.settings['summaries']['context_s'])
    first = min(buckets)
    last = max(buckets) + datetime.timedelta(seconds=cfg.bucket_s)
    rows = load_readings(cur, machine_id, first - context, last + context)

    # Leader readings (only for a machine that depends on another)
    leader_id = machine.get('depends_on')
    leader_rows = None
    leader_machine = None
    if leader_id is not None:
        leader_rows = load_readings(cur, leader_id, first - 2 * context, last + 2 * context)
        leader_machine = cfg.machine(leader_id)

    states, excluded, dts = maths.classify(rows, machine, cfg.settings['summaries'], cfg.interval_s,
                                           leader_rows, leader_machine)
    results = maths.summarise(rows, states, excluded, dts,
                              lambda ts: floor_bucket(ts, cfg.bucket_s), set(buckets))

    # Event counters (copies, refusals) for the same pieces
    bucket_list = sorted(buckets)
    cur.execute('SELECT bucket_start, n_duplicate, n_rejected FROM quality_10m '
                'WHERE machine_id = %s AND bucket_start = ANY(%s)', (machine_id, bucket_list))
    quality = {}
    for found in cur.fetchall():
        quality[found['bucket_start']] = found

    # Replace the pieces: delete, then insert those that have readings or events
    cur.execute('DELETE FROM agg_10m WHERE machine_id = %s AND bucket_start = ANY(%s)', (machine_id, bucket_list))
    insert_sql = ('INSERT INTO agg_10m (machine_id, bucket_start, ' + ', '.join(AGG_COLUMNS) + ', rules_version) '
                  'VALUES (%s, %s, ' + ', '.join(['%s'] * len(AGG_COLUMNS)) + ', %s)')
    params = []
    for bucket in bucket_list:
        result = results.get(bucket)
        events = quality.get(bucket)
        if result is None and events is None:
            continue   # no reading and no event: no row = missing time
        if result is None:
            result = maths.finish_accumulator(maths.new_accumulator())
        result['n_duplicate'] = events['n_duplicate'] if events else 0
        result['n_rejected'] = events['n_rejected'] if events else 0
        values = [machine_id, bucket]
        for column in AGG_COLUMNS:
            values.append(result[column])
        values.append(RULES_VERSION)
        params.append(values)
    if len(params) > 0:
        cur.executemany(insert_sql, params)

    states_by_ts = {}
    for k in range(len(rows)):
        states_by_ts[rows[k]['ts']] = states[k]
    return states_by_ts


# Step 5 - days, prices, live status

def day_select_sql():
    """Purpose: SQL that adds one day's 10-minute rows into one day row.
    Rules: *_min -> MIN, *_max -> MAX, *_avg -> time-weighted average, everything else -> SUM."""
    parts = []
    for column in AGG_COLUMNS:
        if column == 'i_unbal_avg':
            parts.append('SUM(i_unbal_avg * i_unbal_s) / NULLIF(SUM(i_unbal_s) FILTER (WHERE i_unbal_avg IS NOT NULL), 0)')
        elif column.endswith('_avg'):
            parts.append('SUM(' + column + ' * observed_s) / NULLIF(SUM(observed_s) FILTER (WHERE '
                         + column + ' IS NOT NULL), 0)')
        elif column.endswith('_min'):
            parts.append('MIN(' + column + ')')
        elif column.endswith('_max'):
            parts.append('MAX(' + column + ')')
        else:
            parts.append('SUM(' + column + ')')
    return ', '.join(parts)


DAY_UPSERT_SQL = (
    'INSERT INTO agg_day (machine_id, day, period_start, ' + ', '.join(AGG_COLUMNS) + ', rules_version) '
    'SELECT machine_id, %s, %s, ' + day_select_sql() + ', %s FROM agg_10m '
    'WHERE machine_id = %s AND bucket_start >= %s AND bucket_start < %s GROUP BY machine_id '
    'ON CONFLICT (machine_id, day) DO UPDATE SET '
    + ', '.join(column + ' = EXCLUDED.' + column for column in AGG_COLUMNS)
    + ', rules_version = EXCLUDED.rules_version, computed_at = now()')


def rebuild_days(cur, cfg, machine_id, days):
    """Purpose: recompute agg_day rows of one machine from its 10-minute rows.
    Assumption: a day with no 10-minute row has no day row (missing, never zero)."""
    for day in sorted(days):
        start = day_start(day, cfg.tz)
        end = day_start(day + datetime.timedelta(days=1), cfg.tz)
        cur.execute(DAY_UPSERT_SQL, (day, start, RULES_VERSION, machine_id, start, end))
        if cur.rowcount == 0:
            cur.execute('DELETE FROM agg_day WHERE machine_id = %s AND day = %s', (machine_id, day))


def slab_cost(tariff, from_kwh, to_kwh):
    """Purpose: cost of the kWh between from_kwh and to_kwh of a month's plant total.
    Example: slabs 0.23 up to 10,000 then 0.38; from 9,000 to 11,000 ->
             1,000 x 0.23 + 1,000 x 0.38, plus the surcharge on all 2,000 kWh."""
    cost = 0.0
    lower = 0.0
    for slab in tariff['slabs']:
        upper = math.inf if slab['up_to_kwh'] is None else float(slab['up_to_kwh'])
        overlap = min(to_kwh, upper) - max(from_kwh, lower)
        if overlap > 0:
            cost = cost + overlap * slab['rate']
        lower = upper
    return cost + (to_kwh - from_kwh) * tariff['surcharge_per_kwh']


def marginal_rate(tariff, at_kwh):
    """Purpose: price of the next kWh when the month's plant total is at_kwh (for idle cost)."""
    for slab in tariff['slabs']:
        upper = math.inf if slab['up_to_kwh'] is None else float(slab['up_to_kwh'])
        if at_kwh < upper:
            return slab['rate'] + tariff['surcharge_per_kwh']
    return tariff['slabs'][-1]['rate'] + tariff['surcharge_per_kwh']


def price_months(cur, cfg, months):
    """Purpose: set cost, idle cost and CO2 on every day row of the given months.
    Algorithm: walk the month's days in order with the plant's running kWh total;
               price each day's plant kWh on the slabs (tariff valid that day), share the
               day's cost over the machines by kWh; idle kWh is priced at the marginal rate.
    Assumption: slabs apply to the plant's monthly account (one meter account), so the
                monthly bill is shared out by kWh (PRD 8.2). For a flat tariff this is kWh x rate."""
    for year, month in sorted(months):
        first = datetime.date(year, month, 1)
        next_first = (first + datetime.timedelta(days=32)).replace(day=1)
        cur.execute('SELECT machine_id, day, energy_kwh, idle_kwh FROM agg_day '
                    'WHERE day >= %s AND day < %s ORDER BY day, machine_id', (first, next_first))
        rows = cur.fetchall()

        # Plant kWh per day
        plant_kwh = {}
        for row in rows:
            plant_kwh[row['day']] = plant_kwh.get(row['day'], 0.0) + row['energy_kwh']

        # Walk the days in order with the running month total
        day_prices = {}
        running_kwh = 0.0
        for day in sorted(plant_kwh):
            tariff = cfg.tariff_for(day)
            factor = cfg.ef_for(day)
            if tariff is None or factor is None:
                day_prices[day] = None    # no researched tariff for that date: cost unknown, not 0
                continue
            day_kwh = plant_kwh[day]
            cost = slab_cost(tariff, running_kwh, running_kwh + day_kwh)
            marginal = marginal_rate(tariff, running_kwh + day_kwh)
            rate_avg = cost / day_kwh if day_kwh > 0 else marginal
            day_prices[day] = (tariff['id'], factor['id'], rate_avg, marginal, factor['kg_per_kwh'])
            running_kwh = running_kwh + day_kwh

        # Update rows in (machine, day) order: a fixed order avoids deadlocks between batches
        updates = []
        for row in sorted(rows, key=lambda item: (item['machine_id'], item['day'])):
            price = day_prices[row['day']]
            if price is None:
                updates.append((None, None, None, None, None, None, None, None, row['machine_id'], row['day']))
                continue
            tariff_id, ef_id, rate_avg, marginal, ef = price
            updates.append((row['energy_kwh'] * rate_avg, row['idle_kwh'] * marginal, row['energy_kwh'] * ef,
                            rate_avg, marginal, ef, tariff_id, ef_id, row['machine_id'], row['day']))
        if len(updates) > 0:
            cur.executemany('UPDATE agg_day SET cost_aed = %s, idle_cost_aed = %s, co2_kg = %s, rate_avg = %s, '
                            'marginal_rate = %s, ef_kg_per_kwh = %s, tariff_id = %s, ef_id = %s '
                            'WHERE machine_id = %s AND day = %s', updates)


def update_status(cur, cfg, machine_id, states_by_ts):
    """Purpose: keep one live row per machine, written only from the newest reading.
    Assumption: an old late reading never overwrites a newer status (PRD 10.1)."""
    cur.execute('SELECT ' + ', '.join(READING_COLUMNS) + ' FROM readings WHERE machine_id = %s '
                'ORDER BY ts DESC LIMIT 1', (machine_id,))
    newest = cur.fetchone()
    if newest is None:
        return
    state = states_by_ts.get(newest['ts'])
    if state is None:
        cur.execute('SELECT last_ts FROM machine_status WHERE machine_id = %s', (machine_id,))
        found = cur.fetchone()
        if found is not None and found['last_ts'] == newest['ts']:
            return     # nothing new to say
        state = maths.band_state(maths.p_total(newest), cfg.machine(machine_id))
    values = [machine_id, newest['ts'], state]
    for key in maths.VALUE_KEYS:
        values.append(newest[key])
    values.append(newest['qflags'])
    cur.execute('INSERT INTO machine_status (machine_id, last_ts, state, ' + ', '.join(maths.VALUE_KEYS)
                + ', qflags) VALUES (' + ', '.join(['%s'] * (len(values))) + ') '
                'ON CONFLICT (machine_id) DO UPDATE SET last_ts = EXCLUDED.last_ts, state = EXCLUDED.state, '
                + ', '.join(key + ' = EXCLUDED.' + key for key in maths.VALUE_KEYS)
                + ', qflags = EXCLUDED.qflags, updated_at = now()', values)


def reject_unknown_machine(conn, machine_id, raw_rows, as_of):
    """Purpose: keep the rows of a batch for an unregistered machine, with reason unknown_machine."""
    with conn.transaction():
        cur = conn.cursor()
        cur.execute('INSERT INTO ingest_batches (machine_id, as_of, n_received, n_saved, n_rejected) '
                    'VALUES (%s, %s, %s, 0, %s) RETURNING batch_id',
                    (machine_id, as_of, len(raw_rows), len(raw_rows)))
        batch_id = cur.fetchone()['batch_id']
        rejected = []
        for raw_row in raw_rows:
            rejected.append((raw_row, 'unknown_machine', try_ts(raw_row)))
        save_rejected(cur, machine_id, rejected, batch_id)
    return batch_id


# pipeline commands (rebuild, reprice) - PRD 5.3

def rebuild_range(conn, cfg, start_day, end_day):
    """Purpose: recompute every piece and day from raw for local days [start_day, end_day].
    Why: after a rule change or a bug fix; raw data is the source of truth.
    Returns: number of machine-days rebuilt."""
    count = 0
    day = start_day
    while day <= end_day:
        start = day_start(day, cfg.tz)
        buckets = set()
        for k in range(86400 // cfg.bucket_s):
            buckets.add(start + datetime.timedelta(seconds=k * cfg.bucket_s))
        for machine_id in cfg.machine_ids():
            with conn.transaction():
                cur = conn.cursor()
                lock_machines(cur, [machine_id])
                refresh_machines(cur, cfg, [machine_id], buckets)
            count = count + 1
        day = day + datetime.timedelta(days=1)
    with conn.transaction():
        remember_fingerprint(conn.cursor(), cfg, 'summaries')
    return count


def reprice_range(conn, cfg, start_day, end_day):
    """Purpose: re-apply tariffs and emission factors to day rows (raw data not touched)."""
    months = set()
    day = start_day
    while day <= end_day:
        months.add((day.year, day.month))
        day = day + datetime.timedelta(days=1)
    with conn.transaction():
        cur = conn.cursor()
        lock_machines(cur, [])                    # same plant lock as ingest: no deadlock with live batches
        price_months(cur, cfg, months)
        remember_fingerprint(cur, cfg, 'pricing')
    return len(months)
