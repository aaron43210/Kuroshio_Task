# Performance

Generated 2026-12-09 12:08 UTC by `docker compose run --rm seed python -m eval.bench`. Every number below is **measured**, on the machine named here; rerun the command to reproduce.

## Setup

| Item | Value |
|---|---|
| when | 2026-12-09 12:08 UTC |
| host | Linux aarch64, 12 CPUs (as seen by Docker) |
| database | PostgreSQL 16.6 + TimescaleDB 2.17.2, Docker, shared_buffers 512MB, fsync on |
| data | 4-week generated data set, 5 machines, one reading per 40 s |
| database used | plant_bench (scratch copy, dropped after the run; the live database is untouched) |

## Ingest: 5 meters sending at the same time

One thread per machine, each with its own connection as `plant_writer`, sends that machine's batches of the 4-week data set in send order, resent copies included. Each batch is saved and its 10-minute, day and month totals are recomputed in one transaction (the real save path, without HTTP).

| Measure | Value |
|---|---|
| batches | 3,323 |
| readings saved | 300,778 |
| wall time | 26.1 s (11,535 readings/s) |
| batch save p50 | 38.4 ms |
| batch save p95 | 46.4 ms |
| batch save max | 128.2 ms |
| errors or deadlocks | 0 |

## Tool calls (20 calls each, no cache)

Run straight against the database in a read-only transaction, one after another. In the app, repeats within 30 s come from the tool cache and are faster.

| Call | p50 ms | p95 ms | max ms |
|---|---|---|---|
| plant status now | 0.6 | 4.8 | 4.8 |
| cost, last 7 days | 0.7 | 1.6 | 1.6 |
| alerts, last 7 days | 0.4 | 0.7 | 0.7 |
| machine risk ranking | 0.5 | 0.9 | 0.9 |
| data quality, last 7 days | 7.3 | 10.5 | 10.5 |
| cost per day, all 4 weeks | 1.9 | 2.4 | 2.4 |
| savings estimate, all 4 weeks | 49.3 | 53.8 | 53.8 |
| hourly kW, all 4 weeks | 37.5 | 47.6 | 47.6 |
| raw kW p95, 7 machine-days (the raw limit) | 42.1 | 46.8 | 46.8 |

Limits that apply in the app: tool queries stop after 500 ms, the AI's own SQL after 2 s (config/settings.yaml).
