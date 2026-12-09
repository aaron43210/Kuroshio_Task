# Ingest Service API (POST /ingest, GET /health, alert loop in the background) - PRD chapter 2
#
# The promise: HTTP 200 is sent only AFTER the database commit. Any error before that gives
# a 5xx, so the meter keeps the batch and sends it again (the unique key makes resends harmless).

import datetime
import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from services.ingest import alerts, digest, store
from services.shared import db, metrics
from services.shared.config import get_config
from services.shared.timeutil import UTC, parse_ts
from services.tools_api.query import QueryError

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
logger = logging.getLogger('ingest')


class Batch(BaseModel):
    """Request body: one machine's readings. sent_at and backfill are for the admin key only
    (they replay history: sent_at is the original send time used by the time checks)."""
    machine_id: str
    readings: list
    sent_at: str | None = None
    backfill: bool = False


def meter_keys():
    """Purpose: machine_id -> API key, from METER_KEYS='machine:key,machine:key'. Never in code."""
    keys = {}
    text = os.environ.get('METER_KEYS', '')
    for pair in text.split(','):
        if ':' in pair:
            machine_id, key = pair.split(':', 1)
            keys[machine_id.strip()] = key.strip()
    return keys


def is_admin(api_key):
    """Purpose: True for the admin key (backfill and replay tools)."""
    admin_key = os.environ.get('ADMIN_KEY', '')
    return admin_key != '' and api_key is not None and hmac.compare_digest(api_key, admin_key)


def known_key(x_api_key: str | None = Header(default=None)):
    """Purpose: refuse an unknown key with 401 before the body is read or validated.
    Returns: the key, for the per-machine check inside the handler."""
    if is_admin(x_api_key):
        return x_api_key
    for key in meter_keys().values():
        if x_api_key is not None and hmac.compare_digest(x_api_key, key):
            return x_api_key
    raise HTTPException(status_code=401, detail='invalid API key')


LEADER_LOCK = 'plant_background_jobs'   # held by the one ingest copy that runs alerts and the morning report


def is_leader(state):
    """Purpose: True while this ingest copy runs the background jobs (alerts, morning report).
    How: one plain connection holds a session advisory lock. Every copy saves readings, but only the lock holder
    runs the jobs, so an alert or a report is never made twice. If the holder dies, its connection closes, the
    lock is freed, and another copy takes over within one loop (failover, no coordinator needed).
    Arguments: state - dict that keeps the lock connection between calls ({'conn': connection or None})."""
    conn = state.get('conn')
    if conn is not None:
        try:
            conn.execute('SELECT 1')                 # still connected = still holding the lock
            return True
        except psycopg.Error:
            conn.close()                             # lost (database restart): try to win the lock again
            state['conn'] = None
    conn = db.connect('writer')
    if conn.execute('SELECT pg_try_advisory_lock(hashtext(%s)) AS won', (LEADER_LOCK,)).fetchone()['won']:
        state['conn'] = conn
        logger.info('This ingest copy now runs the background jobs (alerts, morning report)')
        return True
    conn.close()
    return False


def alert_loop(stop_event):
    """Purpose: run the alert rules every minute (PRD 2.1 step 3) until the service stops.
    Assumption: a failed cycle is logged and retried next minute; it never stops ingest. With several ingest
                copies only the leader runs it (is_leader)."""
    cfg = get_config()
    every_s = cfg.settings['alerts']['loop_every_s']
    leader = {'conn': None}
    while not stop_event.is_set():
        try:
            if not is_leader(leader):
                stop_event.wait(every_s)
                continue
            with db.get_pool('writer').connection() as conn:
                summary = alerts.run_cycle(conn, cfg)
                if summary['opened'] or summary['explained']:
                    logger.info('Alert cycle: %s', summary)
                digest.maybe_send(conn, cfg)
        except psycopg.Error as error:
            logger.warning('Alert cycle failed, will retry: %s', error)
        except QueryError as error:
            logger.warning('Digest skipped, will retry: %s', error.message)
        except Exception:
            # Any other bug must not end the thread: alerts would silently stop for good
            logger.exception('Alert cycle crashed, will retry next minute')
        stop_event.wait(every_s)
    if leader['conn'] is not None:
        leader['conn'].close()                       # frees the lock at once for the other copy


@asynccontextmanager
async def lifespan(app):
    """Purpose: start-up (schema, roles, alert loop) and shutdown (stop loop, close pools)."""
    cfg = get_config()
    with db.connect('owner') as conn:              # the owner is used for the schema only, then closed
        store.migrate(conn, cfg)
    stop_event = threading.Event()
    worker = None
    if os.environ.get('ALERT_LOOP', '1') == '1':
        worker = threading.Thread(target=alert_loop, args=(stop_event,), daemon=True)
        worker.start()
    yield
    stop_event.set()
    if worker is not None:
        worker.join(timeout=5)
    db.close_pools()


app = FastAPI(title='Plant Copilot ingest', lifespan=lifespan)


@app.get('/health')
def health():
    """Purpose: liveness + database check for Docker."""
    with db.get_pool('writer').connection() as conn:
        conn.execute('SELECT 1')
    return {'status': 'ok'}


@app.post('/ingest')
def ingest(batch: Batch, x_api_key: str = Depends(known_key)):
    """Purpose: receive one batch, save it in one transaction, answer after the commit.
    Returns: 200 with counts; 401 wrong key; 404 unknown machine; 413 batch too big;
             503 database unavailable (meter retries); 507 disk full (meter keeps the data)."""
    cfg = get_config()
    admin = is_admin(x_api_key)

    # Check the key: a meter key only accepts its own machine id
    if not admin:
        expected = meter_keys().get(batch.machine_id)
        if expected is None or x_api_key is None or not hmac.compare_digest(x_api_key, expected):
            raise HTTPException(status_code=401, detail='invalid API key for this machine')
        if batch.sent_at is not None or batch.backfill:
            raise HTTPException(status_code=403, detail='sent_at and backfill need the admin key')

    # Check the batch size before touching the database
    if len(batch.readings) > cfg.settings['filters']['max_batch_rows']:
        raise HTTPException(status_code=413, detail='batch over max_batch_rows; split it')

    # The time the batch was sent: server time, or the replayed send time (admin)
    as_of = datetime.datetime.now(UTC)
    if batch.sent_at is not None:
        try:
            as_of = parse_ts(batch.sent_at)
        except ValueError:
            raise HTTPException(status_code=422, detail='sent_at must be ISO 8601 with a time zone') from None

    try:
        with db.get_pool('writer').connection() as conn:
            if cfg.machine(batch.machine_id) is None:
                batch_id = store.reject_unknown_machine(conn, batch.machine_id, batch.readings, as_of)
                raise HTTPException(status_code=404, detail={'error': 'unknown_machine', 'batch_id': batch_id,
                                                             'rejected': len(batch.readings)})
            result = store.save_batch(conn, cfg, batch.machine_id, batch.readings, as_of, batch.backfill)
    except psycopg.errors.DiskFull:
        logger.error('Disk full: batch for %s refused, meter keeps it', batch.machine_id)
        raise HTTPException(status_code=507, detail='storage full; resend later') from None
    except psycopg.Error as error:
        logger.error('Database error, batch for %s not saved: %s', batch.machine_id, error)
        raise HTTPException(status_code=503, detail='database unavailable; resend later') from error
    # Reaching this line means COMMIT succeeded: now the OK is a true promise
    # One line per saved batch: a log search for 'batch_saved' shows when data stopped
    logger.info('batch_saved machine=%s saved=%s rejected=%s', batch.machine_id, result['saved'], result['rejected'])
    for outcome in ('saved', 'duplicates', 'rejected', 'flagged'):
        metrics.count('ingest_rows_total', result[outcome], machine=batch.machine_id, outcome=outcome)
    metrics.observe('ingest_batch_seconds', result['duration_ms'] / 1000.0)
    return result


@app.get('/metrics', response_class=PlainTextResponse)
def get_metrics(x_api_key: str | None = Header(default=None)):
    """Purpose: Prometheus metrics (rows saved / duplicate / rejected / flagged, batch time); admin key only."""
    if not is_admin(x_api_key):
        raise HTTPException(status_code=401, detail='metrics need the admin key')
    return metrics.render()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run('services.ingest.main:app', host='0.0.0.0', port=int(os.environ.get('PORT', '8001')))
