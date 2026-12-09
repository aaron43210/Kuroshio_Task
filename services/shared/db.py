# Database Connections (one pool per database user: writer, reader, sandbox)
#
# Separate users keep the services honest (PRD 4.5):
#   owner   (OWNER_URL)    - start-up only: creates tables, views and roles (never used for data)
#   writer  (DATABASE_URL) - ingest: reads and writes rows; cannot create, alter or drop anything
#   reader  (READER_URL)   - tools-api: read-only, stopped after 500 ms
#   sandbox (SANDBOX_URL)  - sql_readonly tool: SELECT on 5 views only, stopped after 2 s
#   ack     (ACK_URL)      - alert acknowledge: may change the 3 ack columns of alerts, nothing else
# Secrets come from environment variables, never from files.

import logging
import os

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

# Columns of agg_10m that hold measured totals (also present in agg_day)
AGG_COLUMNS = ['n_samples', 'observed_s', 'energy_kwh', 'idle_kwh', 's_kvah', 'kw_min', 'kw_max',
               'run_s', 'idle_s', 'off_s', 'v_unbal_avg', 'v_unbal_max', 'i_unbal_avg', 'i_unbal_max',
               'i_unbal_s',
               'v_l1_avg', 'v_l1_min', 'v_l1_max', 'v_l2_avg', 'v_l2_min', 'v_l2_max',
               'v_l3_avg', 'v_l3_min', 'v_l3_max',
               'i_l1_avg', 'i_l1_min', 'i_l1_max', 'i_l2_avg', 'i_l2_min', 'i_l2_max',
               'i_l3_avg', 'i_l3_min', 'i_l3_max',
               'p_l1_avg', 'p_l1_min', 'p_l1_max', 'p_l2_avg', 'p_l2_min', 'p_l2_max',
               'p_l3_avg', 'p_l3_min', 'p_l3_max',
               'n_flagged', 'n_power_mismatch', 'n_stuck', 'n_duplicate', 'n_rejected']

_pools = {}  # one pool per user, created on first use


def database_url(role):
    """Purpose: connection string for a role, from the environment.
    Arguments: role - 'owner', 'writer', 'reader', 'sandbox' or 'ack'.
    Returns: the URL text.
    Assumption: set by docker-compose (laptop defaults, or real values from .env)."""
    names = {'owner': 'OWNER_URL', 'writer': 'DATABASE_URL', 'reader': 'READER_URL', 'sandbox': 'SANDBOX_URL', 'ack': 'ACK_URL'}
    url = os.environ.get(names[role])
    if not url:
        raise RuntimeError(names[role] + ' is not set')
    return url


def get_pool(role, max_size=10):
    """Purpose: a warm pool of connections for a role (no connection set-up per call).
    Returns: psycopg_pool.ConnectionPool whose connections return rows as dicts.
    Assumption: autocommit is on, so every write is wrapped in an explicit
                'with conn.transaction():' block - the only place a COMMIT happens."""
    if role not in _pools:
        pool = ConnectionPool(database_url(role), min_size=1, max_size=max_size,
                              kwargs={'row_factory': dict_row, 'autocommit': True, 'options': '-c TimeZone=UTC'},
                              open=True, name=role,
                              check=ConnectionPool.check_connection)   # drop connections a DB restart killed
        _pools[role] = pool
        logger.info('Opened %s pool (max %s connections)', role, max_size)
    return _pools[role]


def connect(role):
    """Purpose: one plain connection (for command-line jobs and tests)."""
    return psycopg.connect(database_url(role), row_factory=dict_row, autocommit=True, options='-c TimeZone=UTC')


def close_pools():
    """Purpose: close every pool at shutdown."""
    for pool in _pools.values():
        pool.close()
    _pools.clear()
