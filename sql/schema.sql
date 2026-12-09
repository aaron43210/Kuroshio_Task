-- Plant Copilot database schema (PRD chapter 4). Safe to run again: every statement is IF NOT EXISTS.
-- Roles and passwords are NOT here (no secrets in files): migrate() in services/ingest/store.py creates them from env variables.

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- 1. Raw readings: one row per machine per 40 s. The primary key blocks duplicates and is the only search path.
CREATE TABLE IF NOT EXISTS readings (
    machine_id text        NOT NULL,
    ts         timestamptz NOT NULL,          -- UTC, start of the 40 s interval
    v_l1 real, v_l2 real, v_l3 real,          -- volts, phase-to-neutral
    i_l1 real, i_l2 real, i_l3 real,          -- amps
    p_l1 real, p_l2 real, p_l3 real,          -- kW
    qflags     smallint    NOT NULL DEFAULT 0,  -- quality flag bits (ingest/filters.py)
    batch_id   bigint      NOT NULL,
    PRIMARY KEY (machine_id, ts)
);
-- Weekly chunks are created automatically when the first reading of a new week arrives.
SELECT create_hypertable('readings', by_range('ts', INTERVAL '7 days'), if_not_exists => TRUE);
ALTER TABLE readings SET (timescaledb.compress, timescaledb.compress_segmentby = 'machine_id',
                          timescaledb.compress_orderby = 'ts');

-- 2. Refused rows, kept with their reason (never used in totals).
CREATE TABLE IF NOT EXISTS readings_rejected (
    reject_id   bigserial PRIMARY KEY,
    machine_id  text,
    ts          timestamptz,                  -- NULL when the timestamp itself was unreadable
    reason      text        NOT NULL,
    row_data    jsonb       NOT NULL,
    batch_id    bigint,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS readings_rejected_machine_ts ON readings_rejected (machine_id, ts);

-- 3. Counters of skipped copies and refusals per 10-minute piece (events, so they are added up, not recomputed).
CREATE TABLE IF NOT EXISTS quality_10m (
    machine_id   text        NOT NULL,
    bucket_start timestamptz NOT NULL,
    n_duplicate  integer     NOT NULL DEFAULT 0,
    n_rejected   integer     NOT NULL DEFAULT 0,
    n_future     integer     NOT NULL DEFAULT 0,   -- future_ts refusals (clock drift rule)
    PRIMARY KEY (machine_id, bucket_start)
);

-- 4. One row per ingest request.
CREATE TABLE IF NOT EXISTS ingest_batches (
    batch_id    bigserial PRIMARY KEY,
    machine_id  text,
    received_at timestamptz NOT NULL DEFAULT now(),
    as_of       timestamptz NOT NULL,
    backfill    boolean     NOT NULL DEFAULT false,
    n_received  integer, n_saved integer, n_duplicate integer, n_rejected integer, n_flagged integer,
    duration_ms double precision
);

-- 5. 10-minute summaries, recomputed from raw readings for every touched piece.
CREATE TABLE IF NOT EXISTS agg_10m (
    machine_id   text        NOT NULL,
    bucket_start timestamptz NOT NULL,
    n_samples    integer, observed_s double precision,
    energy_kwh   double precision, idle_kwh double precision, s_kvah double precision,
    kw_min real, kw_max real,
    run_s double precision, idle_s double precision, off_s double precision,
    v_unbal_avg real, v_unbal_max real,
    i_unbal_avg real, i_unbal_max real, i_unbal_s double precision,
    v_l1_avg real, v_l1_min real, v_l1_max real,
    v_l2_avg real, v_l2_min real, v_l2_max real,
    v_l3_avg real, v_l3_min real, v_l3_max real,
    i_l1_avg real, i_l1_min real, i_l1_max real,
    i_l2_avg real, i_l2_min real, i_l2_max real,
    i_l3_avg real, i_l3_min real, i_l3_max real,
    p_l1_avg real, p_l1_min real, p_l1_max real,
    p_l2_avg real, p_l2_min real, p_l2_max real,
    p_l3_avg real, p_l3_min real, p_l3_max real,
    n_flagged integer, n_power_mismatch integer, n_stuck integer, n_duplicate integer, n_rejected integer,
    rules_version text, computed_at timestamptz DEFAULT now(),
    PRIMARY KEY (machine_id, bucket_start)
);

-- 6. Day summaries (local Asia/Dubai days) = sums of the day's 10-minute rows + price and carbon.
CREATE TABLE IF NOT EXISTS agg_day (LIKE agg_10m INCLUDING DEFAULTS);
ALTER TABLE agg_day DROP COLUMN IF EXISTS bucket_start;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS day date NOT NULL;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS period_start timestamptz NOT NULL;   -- local midnight as UTC instant
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS cost_aed double precision;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS idle_cost_aed double precision;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS co2_kg double precision;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS rate_avg double precision;          -- AED per kWh this day (cost / energy)
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS marginal_rate double precision;     -- AED per kWh of the next kWh (idle cost)
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS ef_kg_per_kwh double precision;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS tariff_id text;
ALTER TABLE agg_day ADD COLUMN IF NOT EXISTS ef_id text;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'agg_day_pkey') THEN
        ALTER TABLE agg_day ADD CONSTRAINT agg_day_pkey PRIMARY KEY (machine_id, day);
    END IF;
END $$;

-- 7. Live status: one row per machine, updated only by the newest reading.
CREATE TABLE IF NOT EXISTS machine_status (
    machine_id text PRIMARY KEY,
    last_ts    timestamptz NOT NULL,
    state      text,
    v_l1 real, v_l2 real, v_l3 real, i_l1 real, i_l2 real, i_l3 real, p_l1 real, p_l2 real, p_l3 real,
    qflags     smallint,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 8. Alerts: electrical (cause supply or machine) and sensor (cause sensor).
CREATE TABLE IF NOT EXISTS alerts (
    alert_id    bigserial PRIMARY KEY,
    rule        text        NOT NULL,
    kind        text        NOT NULL,            -- electrical | sensor
    machine_id  text        NOT NULL,
    severity    text        NOT NULL,            -- info | warning | critical
    cause       text        NOT NULL,            -- supply | machine | sensor | operation
    started_at  timestamptz NOT NULL,
    ended_at    timestamptz NOT NULL,
    is_open     boolean     NOT NULL,
    peak_value  double precision,
    threshold   double precision,
    unit        text,
    standard    text, clause text, source_url text,
    facts       jsonb       NOT NULL DEFAULT '{}'::jsonb,
    explanation text,
    explained_by text,                           -- llm | template
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS alerts_machine_time ON alerts (machine_id, rule, started_at);
-- Acknowledge: who saw the alert, when, and what they did (the only columns the copilot_ack role may change)
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS acked_at timestamptz;
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS acked_by text;
ALTER TABLE alerts ADD COLUMN IF NOT EXISTS ack_note text;

-- 8b. Morning digests: one row per reported day (claimed before sending, so a restart never sends twice)
CREATE TABLE IF NOT EXISTS digests (
    day         date PRIMARY KEY,
    body        text        NOT NULL,
    channels    text        NOT NULL,            -- file,email,webhook (the ones that worked)
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- 9. Config fingerprints: start-up warns when rules changed but totals were not rebuilt.
CREATE TABLE IF NOT EXISTS config_state (
    section     text PRIMARY KEY,
    fingerprint text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- 10. Safe views for the sql_readonly tool (PRD 4.4). Times are shown in local time.
CREATE OR REPLACE VIEW v_readings AS
    SELECT machine_id, ts, (ts AT TIME ZONE 'Asia/Dubai') AS local_ts,
           v_l1, v_l2, v_l3, i_l1, i_l2, i_l3, p_l1, p_l2, p_l3,
           (p_l1 + p_l2 + p_l3) AS p_total, qflags
    FROM readings
    WHERE ts > (SELECT coalesce(max(last_ts), now()) FROM machine_status) - INTERVAL '30 days';
CREATE OR REPLACE VIEW v_agg_10m AS
    SELECT *, (bucket_start AT TIME ZONE 'Asia/Dubai') AS local_start FROM agg_10m;
CREATE OR REPLACE VIEW v_agg_day AS SELECT * FROM agg_day;
CREATE OR REPLACE VIEW v_alerts AS
    SELECT alert_id, rule, kind, machine_id, severity, cause, started_at, ended_at, is_open,
           peak_value, threshold, unit, standard, explanation FROM alerts;
CREATE OR REPLACE VIEW v_quality AS
    SELECT a.machine_id, a.bucket_start, a.n_samples, a.observed_s, a.n_flagged, a.n_power_mismatch,
           a.n_stuck, a.n_duplicate, a.n_rejected
    FROM agg_10m a;

-- 11. Chunk sizes, compression and retention (PRD 4.6) come from config/settings.yaml retention: migrate() in
--     services/ingest/store.py applies them on every start (apply_storage). They are jobs inside TimescaleDB.
-- Plant-wide day questions ("all machines, last month") read by day; the primary key starts with machine_id.
CREATE INDEX IF NOT EXISTS agg_day_day ON agg_day (day);
