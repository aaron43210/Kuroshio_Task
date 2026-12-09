# Shared test fixtures: config, reading builder, and a throw-away test database
import datetime
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.shared.config import get_config

UTC = datetime.UTC
T0 = datetime.datetime(2026, 11, 20, 4, 0, tzinfo=UTC)   # 08:00 local


@pytest.fixture
def cfg():
    return get_config()


def reading(k, kw=60.0, volts=(230.0, 230.0, 230.0), amps=None, step_s=40, ts=None):
    """Build one clean reading k steps after T0 with total kW split evenly over 3 phases."""
    phase_kw = kw / 3.0
    if amps is None:
        amps = tuple(phase_kw * 1000.0 / (v * 0.86) for v in volts)
    return {'ts': ts or T0 + datetime.timedelta(seconds=k * step_s), 'qflags': 0,
            'v_l1': volts[0], 'v_l2': volts[1], 'v_l3': volts[2],
            'i_l1': amps[0], 'i_l2': amps[1], 'i_l3': amps[2],
            'p_l1': phase_kw, 'p_l2': phase_kw, 'p_l3': phase_kw}


@pytest.fixture
def test_db():
    """A fresh database 'plant_test' with the schema; skipped when no database is reachable."""
    psycopg = pytest.importorskip('psycopg')
    url = os.environ.get('OWNER_URL')            # creating a database and the schema needs the owner
    if not url:
        pytest.skip('OWNER_URL not set')
    try:
        admin = psycopg.connect(url, autocommit=True)
    except psycopg.OperationalError:
        pytest.skip('database not reachable')
    admin.execute('DROP DATABASE IF EXISTS plant_test WITH (FORCE)')
    admin.execute('CREATE DATABASE plant_test')
    admin.close()
    test_url = url.rsplit('/', 1)[0] + '/plant_test'
    from psycopg.rows import dict_row
    conn = psycopg.connect(test_url, row_factory=dict_row, autocommit=True, options='-c TimeZone=UTC')
    from services.ingest import store
    store.migrate(conn, get_config())
    yield conn
    conn.close()
