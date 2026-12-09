# Database roles: the ack role changes only the 3 ack columns; the writer changes rows, never the schema
import datetime
import os

import pytest

T0 = datetime.datetime(2026, 11, 20, 8, 0, tzinfo=datetime.UTC)


def add_alert(conn):
    """Purpose: one open current-unbalance alert; returns its id."""
    return conn.execute("INSERT INTO alerts (rule, kind, machine_id, severity, cause, started_at, ended_at, is_open) "
                        "VALUES ('current_unbalance', 'electrical', 'cooling_pump', 'critical', 'machine', %s, %s, true) "
                        "RETURNING alert_id", (T0, T0 + datetime.timedelta(hours=1))).fetchone()['alert_id']


def ack_connection(psycopg):
    url = os.environ.get('ACK_URL')
    if not url:
        pytest.skip('ACK_URL not set')
    return psycopg.connect(url.rsplit('/', 1)[0] + '/plant_test', autocommit=True)


def test_ack_role_changes_only_the_ack_columns(test_db):
    psycopg = pytest.importorskip('psycopg')
    alert_id = add_alert(test_db)
    with ack_connection(psycopg) as ack:
        ack.execute("UPDATE alerts SET acked_at = now(), acked_by = 'Omar', ack_note = 'wiring checked' "
                    "WHERE alert_id = %s", (alert_id,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ack.execute("UPDATE alerts SET severity = 'info' WHERE alert_id = %s", (alert_id,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ack.execute('SELECT count(*) FROM readings')
    row = test_db.execute('SELECT severity, acked_by FROM alerts WHERE alert_id = %s', (alert_id,)).fetchone()
    assert row == {'severity': 'critical', 'acked_by': 'Omar'}


def test_writer_role_changes_rows_but_never_the_schema(test_db):
    # Ingest runs as plant_writer: a bug or injection there cannot drop or alter a table
    psycopg = pytest.importorskip('psycopg')
    url = os.environ.get('DATABASE_URL')
    if not url:
        pytest.skip('DATABASE_URL not set')
    from psycopg.rows import dict_row
    with psycopg.connect(url.rsplit('/', 1)[0] + '/plant_test', autocommit=True, row_factory=dict_row) as writer:
        add_alert(writer)
        for statement in ('DROP TABLE alerts', 'TRUNCATE readings', 'ALTER TABLE alerts ADD COLUMN x int',
                          'CREATE TABLE junk (x int)'):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                writer.execute(statement)
