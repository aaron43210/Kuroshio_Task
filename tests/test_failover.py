# Two copies of each service: only one ingest copy runs the background jobs, the other takes over when it dies,
# and copies starting together do not trip over each other's schema set-up
import os
import threading

import pytest

from services.shared.config import get_config

psycopg = pytest.importorskip('psycopg')


def plant_test_url():
    return os.environ['OWNER_URL'].rsplit('/', 1)[0] + '/plant_test'


def connect_test_db(role=None):
    from psycopg.rows import dict_row
    return psycopg.connect(plant_test_url(), row_factory=dict_row, autocommit=True)


def test_only_one_copy_runs_the_background_jobs_and_the_other_takes_over(test_db, monkeypatch):
    main = pytest.importorskip('services.ingest.main')
    monkeypatch.setattr(main.db, 'connect', connect_test_db)
    first, second = {'conn': None}, {'conn': None}
    assert main.is_leader(first) is True               # copy 1 wins the lock
    assert main.is_leader(second) is False             # copy 2 waits
    assert main.is_leader(first) is True               # copy 1 keeps it
    first['conn'].close()                               # copy 1 dies: its connection (and lock) are gone
    assert main.is_leader(second) is True               # copy 2 takes over on its next loop
    second['conn'].close()


def test_copies_starting_together_migrate_one_at_a_time(test_db):
    from services.ingest import store
    errors = []

    def start_copy():
        try:
            with connect_test_db() as conn:
                store.migrate(conn, get_config())
        except Exception as error:
            errors.append(error)

    copies = [threading.Thread(target=start_copy) for _ in range(3)]
    for copy in copies:
        copy.start()
    for copy in copies:
        copy.join()
    assert errors == []
