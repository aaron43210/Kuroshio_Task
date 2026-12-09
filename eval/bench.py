# Performance Benchmark (repeatable; never touches the live database) - PRD 13.4
#
# Problem : prove the speed claims (batch save, tool calls) with a documented, repeatable workload.
# Inputs  : data/generated/readings.csv.gz (the 4-week data set); OWNER_URL and DATABASE_URL.
# Output  : docs/performance.md (setup + results) and the same numbers on stdout.
#
# Algorithm:
#   Step 1: create an empty scratch database 'plant_bench' with the schema (the live 'plant' is not used).
#   Step 2: ingest workload - 5 meters send at the same time: one thread per machine, each sending its own
#           batches in send order (resent copies included) through the real save path, as plant_writer.
#           Then the alerts are built once (template wording, no LLM), as after a seed.
#   Step 3: tool workload - every tool, including 4-week history queries, called REPEATS times each,
#           straight against the database (no cache, no HTTP), as the read-only role would.
#   Step 4: write the report, then drop the scratch database.
#
# Run (stack up): docker compose run --rm seed python -m eval.bench

import datetime
import os
import platform
import statistics
import sys
import threading
import time

import psycopg
from psycopg.rows import dict_row

from services.ingest import alerts, cli, store
from services.shared.config import get_config
from services.tools_api.tools import ToolContext, run_tool

BENCH_DB = 'plant_bench'
REPEATS = 20
REPORT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'performance.md')

# Tool workload: (label, tool, arguments). Three read the whole 4 weeks; the last reads raw readings.
TOOL_CALLS = [
    ('plant status now', 'get_plant_status', {}),
    ('cost, last 7 days', 'get_energy_cost', {'period': 'last_7_days'}),
    ('alerts, last 7 days', 'get_alerts', {'period': 'last_7_days'}),
    ('machine risk ranking', 'rank_machine_risk', {}),
    ('data quality, last 7 days', 'get_data_quality', {'period': 'last_7_days'}),
    ('cost per day, all 4 weeks', 'get_energy_cost', {'period': 'all', 'group_by': 'day'}),
    ('savings estimate, all 4 weeks', 'estimate_savings', {'period': 'all'}),
    ('hourly kW, all 4 weeks', 'query_measures', {'period': 'all', 'measures': ['p_total'], 'grain': 'hour'}),
    ('raw kW p95, 7 machine-days (the raw limit)', 'query_measures', {'period': 'last_7_days', 'machines': ['chiller'],
                                                                      'measures': ['p_total'], 'grain': 'total',
                                                                      'agg': 'p95'}),
]


def scratch_url(role_env):
    """Purpose: the connection string of a role, pointed at the scratch database."""
    return os.environ[role_env].rsplit('/', 1)[0] + '/' + BENCH_DB


def percentile(values, share):
    """Purpose: the value below which share (0-1) of the sorted values lie (nearest rank)."""
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(share * len(ordered) + 0.5) - 1))
    return ordered[index]


def create_scratch_db(cfg):
    """Purpose: Step 1 - a fresh, empty database with the schema and roles."""
    with psycopg.connect(os.environ['OWNER_URL'], autocommit=True) as admin:
        admin.execute('DROP DATABASE IF EXISTS ' + BENCH_DB + ' WITH (FORCE)')
        admin.execute('CREATE DATABASE ' + BENCH_DB)
    with psycopg.connect(scratch_url('OWNER_URL'), row_factory=dict_row, autocommit=True,
                         options='-c TimeZone=UTC') as owner:
        store.migrate(owner, cfg)


def ingest_workload(cfg):
    """Purpose: Step 2 - 5 meters at once. Returns (batch ms list, rows saved, seconds, errors)."""
    per_machine = {}
    for sent_at, machine_id, rows, copies in cli.read_batches():
        per_machine.setdefault(machine_id, []).append((sent_at, rows, copies))
    durations = []
    saved = [0]
    errors = []
    lock = threading.Lock()

    def meter(machine_id):
        with psycopg.connect(scratch_url('DATABASE_URL'), row_factory=dict_row, autocommit=True,
                             options='-c TimeZone=UTC') as conn:
            for sent_at, rows, copies in per_machine[machine_id]:
                for _copy_no in range(copies):
                    try:
                        result = cli.send_direct(conn, cfg, machine_id, rows, sent_at)
                    except psycopg.Error as error:
                        errors.append(str(error))
                        continue
                    with lock:
                        if 'duration_ms' in result:
                            durations.append(result['duration_ms'])
                        saved[0] = saved[0] + result.get('saved', 0)

    started = time.perf_counter()
    threads = [threading.Thread(target=meter, args=(machine_id,)) for machine_id in per_machine]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return durations, saved[0], time.perf_counter() - started, errors


def tool_workload(cfg):
    """Purpose: Step 3 - each tool REPEATS times. Returns list of (label, p50 ms, p95 ms, max ms)."""
    results = []
    with psycopg.connect(scratch_url('OWNER_URL'), row_factory=dict_row, autocommit=True,
                         options='-c TimeZone=UTC') as conn:
        conn.execute('SET default_transaction_read_only = on')
        for label, name, arguments in TOOL_CALLS:
            times = []
            for _repeat_no in range(REPEATS):
                started = time.perf_counter()
                run_tool(ToolContext(cfg, conn), name, dict(arguments))
                times.append((time.perf_counter() - started) * 1000.0)
            results.append((label, statistics.median(times), percentile(times, 0.95), max(times)))
    return results


def write_report(setup, ingest, tools):
    """Purpose: Step 4 - docs/performance.md, so the numbers come with their setup and date."""
    durations, saved, seconds, errors = ingest
    lines = ['# Performance', '',
             'Generated ' + setup['when'] + ' by `docker compose run --rm seed python -m eval.bench`. '
             'Every number below is **measured**, on the machine named here; rerun the command to reproduce.', '',
             '## Setup', '',
             '| Item | Value |', '|---|---|']
    for key, value in setup.items():
        lines.append('| ' + key + ' | ' + str(value) + ' |')
    lines += ['', '## Ingest: 5 meters sending at the same time', '',
              'One thread per machine, each with its own connection as `plant_writer`, sends that machine\'s '
              'batches of the 4-week data set in send order, resent copies included. Each batch is saved and its '
              '10-minute, day and month totals are recomputed in one transaction (the real save path, without HTTP).', '',
              '| Measure | Value |', '|---|---|',
              '| batches | ' + format(len(durations), ',') + ' |',
              '| readings saved | ' + format(saved, ',') + ' |',
              '| wall time | ' + format(seconds, '.1f') + ' s (' + format(saved / seconds, ',.0f') + ' readings/s) |',
              '| batch save p50 | ' + format(statistics.median(durations), '.1f') + ' ms |',
              '| batch save p95 | ' + format(percentile(durations, 0.95), '.1f') + ' ms |',
              '| batch save max | ' + format(max(durations), '.1f') + ' ms |',
              '| errors or deadlocks | ' + str(len(errors)) + ' |', '',
              '## Tool calls (' + str(REPEATS) + ' calls each, no cache)', '',
              'Run straight against the database in a read-only transaction, one after another. '
              'In the app, repeats within 30 s come from the tool cache and are faster.', '',
              '| Call | p50 ms | p95 ms | max ms |', '|---|---|---|---|']
    for label, p50, p95, worst in tools:
        lines.append('| ' + label + ' | ' + format(p50, '.1f') + ' | ' + format(p95, '.1f') + ' | ' +
                     format(worst, '.1f') + ' |')
    lines += ['', 'Limits that apply in the app: tool queries stop after 500 ms, the AI\'s own SQL after 2 s '
              '(config/settings.yaml).', '']
    with open(REPORT_FILE, 'w') as file:
        file.write('\n'.join(lines))
    print('\n'.join(lines))


def main():
    """Purpose: Steps 1-4."""
    cfg = get_config()
    create_scratch_db(cfg)
    try:
        with psycopg.connect(scratch_url('OWNER_URL')) as conn:
            server = conn.execute('SHOW server_version').fetchone()[0]
            timescale = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'").fetchone()[0]
        setup = {'when': datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M UTC'),
                 'host': platform.system() + ' ' + platform.machine() + ', ' + str(os.cpu_count()) + ' CPUs '
                 '(as seen by Docker)',
                 'database': 'PostgreSQL ' + server.split()[0] + ' + TimescaleDB ' + timescale +
                 ', Docker, shared_buffers 512MB, fsync on',
                 'data': '4-week generated data set, 5 machines, one reading per 40 s',
                 'database used': BENCH_DB + ' (scratch copy, dropped after the run; the live database is untouched)'}
        print('Ingest workload (5 meters in parallel)...')
        ingest = ingest_workload(cfg)
        with psycopg.connect(scratch_url('DATABASE_URL'), row_factory=dict_row, autocommit=True,
                             options='-c TimeZone=UTC') as conn:
            first, last = cli.data_range(conn)
            alerts.realert(conn, cfg, first, last + datetime.timedelta(seconds=cfg.interval_s))   # for get_alerts
        print('Tool workload...')
        tools = tool_workload(cfg)
        write_report(setup, ingest, tools)
        if ingest[3]:
            print('ERRORS:', ingest[3][:5])
            sys.exit(1)
    finally:
        with psycopg.connect(os.environ['OWNER_URL'], autocommit=True) as admin:
            admin.execute('DROP DATABASE IF EXISTS ' + BENCH_DB + ' WITH (FORCE)')


if __name__ == '__main__':
    main()
