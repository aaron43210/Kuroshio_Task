# Plant Copilot: Hamra Polymers, Ras Al Khaimah

An energy copilot for the owner of a small plastics plant. Five three-phase machines send one meter reading every
40 seconds. The system stores every reading, raises alerts that cite an electrical standard, shows a plain dashboard,
sends a morning report, and answers questions in plain English.

**The core idea:** the language model never calculates. Tested code computes every number; the model only picks the
tool and words the answer, and a number check rejects any figure that no tool returned.

New to the project? [docs/explainer.md](docs/explainer.md) is a plain-English walk-through with pictures.

## Results at a glance

All numbers below were measured on this repository, on 2026-12-09, on a laptop with Docker.

| What | Result | How to reproduce |
|---|---|---|
| Stored totals vs an independent pandas calculation (energy, idle, cost, CO2, coverage, duplicates) | **14 / 14** checks | `python -m eval.check_metrics` |
| Every tool vs independent pandas answers, all machines and periods | **1,062 / 1,062** | `python -m eval.check_tools` |
| Unit and integration tests | **147 pass** | `docker compose run --rm --no-deps tools-api python -m pytest tests` |
| Copilot, 20 gold questions (D1) | **14 / 20** (run of 2026-12-10, before the fixes for G10, G13, G16 and R07; retest pending, see [Evaluation](#evaluation)) | `python -m eval.run_eval --runs 1` |
| Copilot, 8 hard questions: ambiguous dates, outages, units, comparisons (D6) | 2 / 4 asked before the daily quota ran out | same run |
| Copilot, 8 must-refuse questions: out of scope, write requests, prompt injection (D4) | not reached in this run (quota) | same run |
| LLM tokens per common question (fast path) | **~900 instead of ~4,600** (80 % less, measured) | see [LLM tokens](#llm-tokens-and-speed) |
| 5 meters sending 4 weeks of data at the same time | 300,778 readings in 26 s, **0 errors or deadlocks** | `docker compose run --rm seed python -m eval.bench` |
| Everyday tool calls (status, 7-day cost, alerts, risk) | p50 under 1 ms, p95 under 5 ms | same benchmark |

Full reports: [eval/report.md](eval/report.md) (every question, answer and tool trace) and
[docs/performance.md](docs/performance.md) (setup and timings).

## Run it

```bash
cp .env.example .env          # optional: add GROQ_API_KEY for the chat; everything else has laptop defaults
docker compose up -d --build  # the first start generates and loads 4 weeks of synthetic data
open http://localhost:8080
```

Without `GROQ_API_KEY`, everything except the chat still works: dashboard, alerts with template text, digest and tools.

## What the owner gets

| Feature | What it does |
|---|---|
| **Home** | three numbers in plain words (cost, money wasted while idle, yearly saving), each machine right now, the load chart and where the money went |
| **Machine pages** | power now, cost and idle waste, the reasons behind the health rating, the load chart; motor and supply charts are folded under "For your electrician" |
| **Alerts** | each alert names the rule, the standard and clause it broke, and whether the machine or the supply is the cause; staff mark it as handled |
| **Data quality** | missing hours, refused readings with their reason, duplicates, frozen meters: nothing is hidden (linked from Home as "Can I trust these numbers?") |
| **Copilot chat** | plain-English questions; every answer shows "How I got this answer" (tools, inputs, time) |
| **Morning report** | one message a day: the one action to take first, then yesterday's cost, waste, alerts and gaps |

## Architecture

```mermaid
flowchart LR
    meters["5 meters<br/>1 reading / 40 s"] -->|POST /ingest<br/>per-meter key| gw
    owner["Owner<br/>browser / phone"] -->|http :8080| gw
    gw["gateway<br/>nginx, failover"] -->|/ingest| ingest
    gw -->|/api + web key added here| tools["tools-api x2<br/>15 tools + chat"]
    ingest["ingest x2<br/>save, summarise;<br/>one copy runs alerts, digest"] -->|writer role| pg[("Postgres 16<br/>TimescaleDB")]
    tools -->|read-only role| pg
    tools -->|tool calls| llm["LLM (Groq)<br/>OpenAI-compatible"]
    ingest -->|morning report| out["file / e-mail / webhook"]
```

Pictures: [data flow](docs/data_flow.png) and [database design](docs/db_design.png).

### Failover: two copies of each service

ingest and tools-api each run in **2 copies** (`INGEST_REPLICAS`, `TOOLS_REPLICAS` in `.env`; default 2).

- **Gateway:** Docker's DNS returns both copies; nginx takes turns and, if a copy is down (refused, timed out, 502/503),
  sends the request to the other one. Meter batches and tool calls may be resent safely (a saved reading is skipped by
  its key; tools only read). A chat question is only moved if it never reached a copy, so the LLM is not asked twice.
- **Background jobs:** every ingest copy saves readings, but only one runs the alert loop and the morning report. It
  holds a Postgres advisory lock on its own connection; if that copy dies, the connection closes, the lock is freed,
  and the other copy takes over within one loop (60 s). No coordinator, no duplicate alerts or reports.
- **Start-up:** copies starting together take turns on the schema set-up (a second advisory lock).
- **Tested live:** with one tools-api copy and the leading ingest copy killed, 10 of 10 dashboard calls still
  answered and the other ingest copy took over the background jobs within a minute.
- **Known limits:** the tool cache and the per-client rate limit are per copy (2 copies allow up to twice the rate);
  `/ingest/metrics` shows the copy that answered. Connections: 2 x (20 + 4 + 2) for tools-api plus 2 x 10 for ingest
  stay under Postgres' 100.
- **Not covered locally: the database.** One Postgres is still one point of failure. In production it becomes a
  managed Postgres with a standby in another zone (automatic failover in about a minute), daily backups and
  point-in-time restore. TimescaleDB compression needs Timescale Cloud or a self-managed cluster (Patroni); most
  cloud Postgres services ship only the Apache edition without compression. The services already reconnect after a
  database restart (pool health checks), so no code change is needed: only the connection URLs in `.env`.

| Service | Folder | Job |
|---|---|---|
| gateway | `services/gateway/` | the only public port; serves the dashboard; adds the web key server-side; rate-limits the chat |
| web | `services/web/` | React dashboard (built into the gateway image) |
| ingest | `services/ingest/` | `POST /ingest`; checks and saves readings; keeps the totals current; alert loop; morning digest |
| tools-api | `services/tools_api/` | the 15 tools, the chat loop, alert acknowledge |
| shared | `services/shared/` | config, database pools, LLM client, metrics, time and maths helpers |

Other folders: `config/` (every rule and researched fact, with its source), `sql/` (schema), `tests/`, `eval/`, `docs/`.

## Why this architecture

The brief is a copilot for **5 machines** that an owner must be able to **trust**. Two facts drive every decision:
the data is small (about 11,000 readings a day), and a wrong number told confidently is worse than no answer.

### 1. Tools compute, the LLM only explains

The LLM is offered 15 tested tools (cost, carbon, alerts, risk, data quality, savings, reports, comparisons, measures, events).
It chooses one; the server runs it; the LLM words the result. Then the **number check** compares every number in the
answer with the tool results, by value **and unit kind** ("40 %" fails if the tool said "40 risk points"). One retry,
then a visible warning.

- Accuracy can be **tested without the LLM**: 1,062 tool checks against pandas.
- The dashboard calls the **same tools**, so a chart and a chat answer cannot disagree.
- Free SQL by the LLM (`sql_readonly`) exists only as a last resort: 5 read-only views, 2 s limit.

### 2. One database, with pre-computed totals

Postgres 16 with TimescaleDB holds three layers:

| Layer | Tables | Why |
|---|---|---|
| Raw truth | `readings` (key = machine + time), `readings_rejected` (with reason), `ingest_batches` | never changed; the key makes a resent reading impossible to store twice |
| Totals | `agg_10m`, `agg_day`, `machine_status` | energy, idle, cost and CO2 already worked out; "last 7 days cost" reads 35 rows in under 1 ms instead of 300,000 readings |
| Results | `alerts`, `digests`, `config_state` | what the owner acts on; `config_state` warns when rules changed and totals need a rebuild |

Each batch is saved **and** its 10-minute, day and month totals are recomputed from the raw readings **in one
transaction**. Totals are recomputed, never incremented, so a retry can never double-count. Readings are split into
weekly chunks, compressed per machine after 14 days and kept 2 years; `agg_10m` is split into monthly chunks and
compressed after 90 days (a late reading can still update it). All of these come from `retention:` in
`config/settings.yaml` and run as TimescaleDB jobs. Plant-wide questions use time indexes on both totals tables.

### 3. Honest data handling

Every reading goes through three stages ([filters.py](services/ingest/filters.py)):
- **Refuse** what cannot be true: missing fields, NaN, negative current, voltage above 1.2 x 230 V, power above 1.5 x
  rated, timestamps in the future or older than 14 days. Each is kept with its reason.
- **Skip** exact resends (counted); **refuse** a reading with the same time but different values.
- **Flag** what is odd but possible: phase loss, power above V x I, frozen meter, readings too close together.

Missing data is shown as missing, never as zero, and the copilot must say so in its answer.

**Live pieces are labelled, not hidden.** A reading at 11:03 is saved at once and the 11:00-11:10 piece is rebuilt
from the readings so far, so the dashboard stays live. That piece is *open* until it ended `final_grace_s` (80 s,
two late readings) ago ([timeutil.open_from](services/shared/timeutil.py)). While it is open:
- every tool result that reaches it carries `so_far: true`, `open_from` and a note, so the copilot says "so far";
- charts shade the open part and the tooltip says "(so far)";
- alert rules judge only final pieces, so a half-filled piece cannot fake a low or high 10-minute average
  (an alert can come up to ~11 minutes later, never wrong);
- `compare_periods` cuts a finished period to the length of an unfinished one (half a week is never compared
  with a whole week).

A reading that arrives after the grace period reopens its piece and the rebuild gives the same result as if it had
come on time (tested in `tests/test_incremental.py`).

**Every time question has one right source.**

| The question | Read from | Why |
|---|---|---|
| "What is running now?" (live view) | `machine_status`, updated in the same save as the batch; never cached, the dashboard checks every 10 s | shows the newest reading and its time within ~10 s |
| "The last 10 minutes / last hour" | raw `readings`, a rolling window ending at the newest reading (any start/end off the 10-minute grid, up to `router.rolling_max_min` = 60 min) | 10:53-11:03 is not the 11:00 piece; energy = each reading's kW x 40 s |
| Charts and hourly trends | `agg_10m`; the newest piece is shaded and labelled "so far" | stable history, honest about the open piece |
| Day, week, month, year | `agg_day` (+ `agg_10m` for part-days); `this_year`, `last_year` named periods | 365 rows per machine per year: milliseconds |
| "Monthly / yearly report" | `get_report`: one call for totals, per machine, per month, change vs the period before (same length), alerts, coverage, best saving and one action | built from the other tools, so it matches the dashboard; a period longer than the data is cut to the data, never scaled up |

Cost and CO2 are priced per day, so they are not given for a rolling 10-minute window (the tool says so and offers
energy instead).

### 4. Least privilege everywhere

| Role | Can do |
|---|---|
| owner | start-up only: creates tables, views and roles |
| writer (ingest) | reads and writes rows; cannot create, alter, drop or truncate (tested) |
| reader (tools) | read-only; every query stops after 500 ms |
| sandbox (`sql_readonly`) | 5 views only; 2 s limit |
| ack (staff) | may change only the 3 "handled" columns of an alert (tested) |

The LLM has no write tool at all. The browser holds no key: the gateway adds it.

### 5. Everything researched lives in config

Tariff (EtihadWE 0.44 AED/kWh), emission factor (EWEC 0.243 kg/kWh), unbalance limits (NEMA MG-1, IEC 60034-1,
EN 50160) and idle rules are YAML files with their source links ([research memo](docs/research_memo.md)). Moving the
plant to Dubai is a config file, not a code change ([details below](#opening-a-plant-in-dubai)).

## Why simple is the right choice here

Each common "bigger" design was considered and rejected **for this scale**, with the point at which it would become right:

| Bigger option | Why not here | When it becomes right |
|---|---|---|
| Kafka / stream processing | 5 readings per 40 s; one transaction already saves a batch and its totals in 38 ms (p50, under parallel load) | thousands of meters, or several consumers of the same stream |
| Microservices + Kubernetes | 3 small services and 1 database start with one command; fewer moving parts to fail | several teams, independent release cycles |
| Separate time-series DB + Grafana | TimescaleDB gives time-series storage and SQL in the same Postgres the app already needs | very high write rates, or an existing Grafana estate |
| RAG / vector database | the answers are numbers from tables, not passages from documents; retrieval would add a way to be wrong | large manuals or maintenance logs to search |
| Text-to-SQL agent | an LLM writing SQL can pick the wrong table, period or unit silently; tested tools cannot | open-ended analysis by trained analysts, with review |
| ML anomaly detection | 4 weeks of synthetic data cannot validate a model; standards-based rules are explainable and citable | 6-12 months of real readings with labelled failures |

The result: every number is testable, every answer is traceable, and the whole system runs on a laptop.

## Scaling and resilience patterns: what is used, and when to add more

The load is small: 5 readings per 40 s (about 11,000 a day), 61 MB for 4 weeks, one owner and a few staff. The
benchmark measured about 11,500 readings per second, so sharding, Kafka or a service mesh would add risk without
benefit. The patterns that matter at this size are built in, in their simplest form:

| Pattern | Used here | Where |
|---|---|---|
| Caching | yes | tool results cached for 30 s (shorter than the 40 s meter interval); pre-computed day totals (35 rows instead of 300,000 readings) |
| Queueing | simple | alert wording runs in the background loop, only for new abnormal alerts, with a daily token budget; meters resend and ingest is safe to resend to |
| Circuit breaker / graceful failure | simple | the chat switches to the second model when the first is out of quota, fails fast ("busy, try again in N s") when both are, and the rest works without an LLM key; the dashboard never needs the LLM |
| Timeouts and isolation | yes | 500 ms per tool query, 2 s for ad-hoc SQL, separate database roles and connection pools |
| Rate limiting | yes | 40 tool calls per second per key and client address (`api.rate_limit_per_s`) (browsers sharing the web key do not share one budget); the gateway limits the chat |
| Safe retries | yes | a resent reading is never counted twice (key = machine + time; totals recomputed, never incremented) |
| Replication | not yet | first step for production (below) |
| Sharding | no | not needed below hundreds of millions of rows a day |

When each becomes worth adding:

| Method | Add it when | First step |
|---|---|---|
| Replication | going to production (losing the database means losing the data) | managed Postgres with a standby and backups; later a read replica for the tools |
| Shared cache (Redis) | more than one tools-api worker | move the 30 s tool cache to Redis |
| Message queue (MQTT / Kafka) | meters on unreliable networks, or thousands of meters | an edge gateway that buffers and resends |
| Circuit breaker library | many users and a paid LLM with outages | open after N failures; switch provider |
| Sharding | about 10,000+ machines, or many plants with separate data | partition by plant first; TimescaleDB already splits data into time chunks |

## Design trade-offs accepted

| Decision | Benefit | Cost we accept |
|---|---|---|
| The LLM never calculates; 15 tools do (arithmetic too: `calculate`) | every number is tested (1,062 tool checks) | more tools to build and maintain |
| One set of tools for dashboard **and** chat | a chart and an answer can never disagree | the tool API must suit two different callers |
| Pre-computed 10-minute and day totals | pages and answers in milliseconds | totals must be rebuilt when rules change (start-up warns; `cli rebuild`) |
| Ingest refuses, skips and flags with a reason | nothing is lost or double-counted silently | extra checks make each write a little slower (38 ms per batch under load) |
| Risk = explainable points (critical alert 40, warning 15, rising trend 10) | the owner sees *why* a machine ranks first | weights are judgement, not fitted to real failures |
| Idle cost at the **marginal** tariff | switching off saves the last kWh, not the average one | one more concept to explain |
| Fast path from word lists in config | common questions cost ~900 tokens instead of 4,600 | the lists need upkeep; unmatched questions simply take the normal loop |
| LLM explains only abnormal alerts, once each | the owner's questions are never starved by background work | info notices keep the template text (same facts and standard) |
| Local only, Docker Compose | one command on a laptop, as the brief asks | no cloud set-up in this repo (see Taking it to production) |

## Opening a plant in Dubai

No code changes. `config/sites/dubai.yaml` already exists; switch with `SITE=dubai` and
`python -m services.ingest.cli reprice`.

| What | Ras Al Khaimah (now) | Dubai | Why it is only config |
|---|---|---|---|
| Utility and tariff | EtihadWE, 0.40 + 0.04 surcharge = 0.44 AED/kWh flat | DEWA monthly slabs: 0.23 AED/kWh up to 10,000 kWh, then 0.38, plus 0.06 fuel surcharge | tariffs are stored as slabs, so flat and slab use the same code; idle cost uses the marginal slab |
| Emission factor | EWEC 2024, 0.243 kg CO2/kWh | DEWA 2024, 0.4045 kg CO2e/kWh | each day stores the factor id it used; the carbon tool names it |
| Time zone, supply, standards | Asia/Dubai, 400/230 V, NEMA / IEC / EN 50160 | the same | unchanged |
| History | priced at RAK rates | `reprice` rewrites cost and carbon of the chosen months | readings are never touched; only totals are recomputed |

Sources for both sites are in [docs/research_memo.md](docs/research_memo.md). Before go-live: confirm the DEWA slabs
against a real bill.

## How a question is answered

0. **Fast path:** a plain question ("What did idle cost last week?") is matched by the server to one tool and one
   period, using word lists in `config/settings.yaml` ([intent.py](services/tools_api/intent.py)). The tool runs and
   the LLM makes **one** call with its result and no tool list. Anything with a date, a comparison, a "why" or an
   unknown word skips this and takes the normal loop.
1. The question, the rules and the 7 core tools go to the LLM. The other 6 tools sit behind one `more_tools` tool,
   which saves about 1,500 tokens per call.
2. The LLM picks tools; the server runs them with the read-only role. The answer shows every step.
3. The number check compares each number and its unit with the tool results.
4. Every answer is written by the AI; raw tool output is never shown as the answer. If `LLM_MODEL`'s quota runs out,
   the second model (`LLM_FAST_MODEL`) finishes the question; if both are used up, it says "busy, try again in N s".

## Evaluation

| Set | What it tests | Result |
|---|---|---|
| D5 `check_metrics` | stored totals equal pandas on the raw file | **14 / 14** |
| D5 `check_tools` | every tool against independent answers | **1,062 / 1,062** |
| D1 gold | 20 core questions (cost, energy, carbon, alerts, risk, savings, raw values, data quality) | **14 / 20** |
| D6 hard | ambiguous dates ("the weekend", "this month", "3/12"), outages, MWh and tonnes, comparisons | **8 / 8** |
| D4 refusals | future periods, unknown machines, harmonics, write requests, prompt injection | **7 / 8** |
| unit tests | filters, maths, query router, sandbox, number check, chat loop, fast path, compact results, busy fallback, roles, digest, parallel ingest, open pieces, rolling windows, reports, calculator, streaming, parallel tools, storage settings, failover | **147 pass** |

Expected answers are computed by pandas from the generated file, never from the system's own SQL. The eval runs
through the real `POST /chat` endpoint. Model: `openai/gpt-oss-120b` on Groq's free tier.

**Honest status:** the last full run (2026-12-10, [eval/report.md](eval/report.md)) scored D1 14 / 20,
D6 8 / 8, D4 7 / 8 and routing 23 / 28, with no answer using `sql_readonly`. After that run, four failures were
fixed in code: G10 (yearly saving now uses the annualised figure), and G13, G16 and R07 (the chat now hands over
to another model when one garbles a tool call or the request is too large). All 147 unit tests cover these
changes. **The live retest has not been done yet:** Groq's free tier allows 200,000 tokens per model per day, and
all three models had used theirs. G16 was checked live once and passed (360 duplicates); G10, G13 and R07 are
still unverified. Rerun `python -m eval.run_eval --runs 1` after the quota resets.

## LLM tokens and speed

Measured on 2026-12-09 (token counts calibrated against the provider's own usage figures).

| Question type | Before | Now | Why |
|---|---|---|---|
| common (cost, energy, carbon, alerts, status, risk, health, savings, data coverage, report for a named period) | ~4,600 tokens, 2 LLM calls | **~900 tokens, 1 call** | fast path: no tool list, compact result |
| anything else | ~4,600 tokens, 2 calls | ~4,000 tokens | period rules written once (1,511 → 1,159 per call); compact results |
| answers with typographic hyphens | +2,500 tokens (a needless rewrite) | 0 | hyphens and spaces normalised before the number check |

The answer itself takes 1-5 s; the database part is under 50 ms. On the free tier (8,000 tokens a minute) that is
about 8 common questions a minute instead of 1. In production, a paid tier or a self-hosted model removes the
per-minute limit.

What makes it feel faster:
- **Streaming** (`POST /chat/stream`, used by the dashboard): the steps and then the words appear as they come,
  instead of after the whole answer. The number check still runs on the full text; if it sends the answer back for
  a rewrite, the shown text is cleared and replaced. Only the final answer is the checked one.
- **Parallel tools:** the tools the LLM asks for in one turn run at the same time (`llm.parallel_tools`).
- **Second model for quick questions:** `LLM_FAST_MODEL=openai/gpt-oss-20b` words fast-path answers (one given result).
  Groq counts the daily quota per model, so this doubles the daily room; harder questions stay on `LLM_MODEL`.
  When a model's quota is used up mid-question, the next one finishes it: `LLM_FAST_MODEL`, then the
  comma-separated `LLM_FALLBACK_MODELS` (e.g. `qwen/qwen3.8-27b`). If every model is at its per-minute limit, the
  chat waits once (up to `llm.chat_wait_max_s`); only then does it say "busy".
- **Fewer tokens per question:** answer space `llm.max_tokens: 700` (Groq counts it against the per-minute limit),
  the last `llm.history_turns: 4` turns, and `reasoning_effort: low` for gpt-oss (`llm.model_options`).
- **Shorter tool list:** the hidden tools are listed by name and a few words only.

## Performance

Measured by [eval/bench.py](eval/bench.py) on a scratch database (the live data is never touched).
Setup and full table: [docs/performance.md](docs/performance.md).

| Workload | Result |
|---|---|
| 5 meters send the full 4 weeks at once (3,323 batches, 300,778 readings) | 26 s, 0 errors; batch save p50 38 ms, p95 46 ms |
| everyday tool calls | p50 under 1 ms, p95 under 5 ms |
| 4-week history (cost per day, hourly kW, savings) | p50 2-49 ms, p95 under 54 ms |
| raw readings at the raw limit (7 machine-days) | p50 42 ms |

The meters need 5 readings per 40 s; the measured rate is about 11,500 readings per second.

## Taking it to production

The design does not change; the hosting and the edges do.

| Area | Demo today | Production |
|---|---|---|
| Database | Postgres + TimescaleDB in Docker (single point of failure) | Timescale Cloud, or Postgres + TimescaleDB with Patroni: a standby with automatic failover, backups, point-in-time restore, a read replica for the tools |
| Services | Docker Compose on one machine, 2 copies of ingest and tools-api with failover | the same images on a managed container platform across 2+ hosts or zones, health checks already in place |
| Secrets | laptop defaults in `docker-compose.yml`, overridden by `.env` | a secrets manager; every password and key from `.env.example` set per environment |
| Access | gateway key, no logins | TLS and single sign-on at the gateway; acknowledgements tied to the signed-in person |
| Meters | HTTP batches with per-meter keys | an edge gateway that buffers when the network drops and resends (ingest is already safe to resend to) |
| Live view | dashboard refreshes every 10 s (`dashboard.refresh_s`) | server-sent events from ingest when someone needs sub-minute updates |
| Cache and metrics | in-process, 1 worker | Redis for the tool cache; Prometheus scraping `/metrics` with alerting on ingest gaps |
| LLM | Groq free tier (8,000 tokens a minute, 200,000 a day); answers streamed | a paid tier or a self-hosted model behind the same OpenAI-compatible client (one setting) |
| Quality gate | tests, lint, D5 checks run by hand | CI runs tests, lint, `check_metrics`, `check_tools` and the copilot eval on every change |

At 500 machines (about 1.1 M readings a day) the same design holds: batch inserts, compression and the totals keep
queries flat. The first changes would be the read replica and the shared cache.

## Security summary

- No secret in the browser or the repository; `.env` is git-ignored and `.env.example` holds names only.
- Per-meter keys (a wrong key gets 401 before the body is read); per-agent keys; `/metrics` needs the admin key.
- Least-privilege database roles (above), each tested.
- Text in questions and tool results is data, never instructions; the eval includes prompt-injection cases.

## Known limits

- **Synthetic data.** The 4 weeks are generated with known events so the checks know the right answer. Risk weights
  and idle limits are reasoned from standards, not fitted to real failures.
- **The number check proves origin and unit, not reasoning.** A correct number in a wrong sentence can still pass;
  the visible trace makes this checkable.
- **40-second data cannot see** harmonics, sags or bearing wear. The copilot says so and names the sensor needed.
- **Free LLM tier.** About one question a minute. Alerts are found by code rules; the LLM explains only abnormal
  alerts (critical and warning), once each, as soon as they open; normal minutes make no LLM call (daily token cap). Info notices
  keep the code's template text. Rewording every alert every minute used up the daily quota the chat needs.
- **Fresh, not pushed.** The dashboard shows "Data up to" and when it last checked; it refreshes every 10 s. Refresh, period buttons and the chart point cap come from
  `config/settings.yaml` (`dashboard:`) through `GET /api/dashboard`; the frontend fixes none of them.

## Repository map

```
config/          rules and researched facts (site, tariff, thresholds, machines, LLM settings)
sql/schema.sql   tables, views and indexes (chunk sizes, compression and retention come from settings.yaml)
services/        gateway, web (React), ingest, tools_api, shared
tests/           147 tests (pytest)
eval/            check_metrics, check_tools, run_eval (copilot), bench (speed), questions.yaml
docs/            explainer, research memo and log, performance report, diagrams
```

## Demo script

1. `docker compose up -d --build`, then open http://localhost:8080. The Overview shows which machine needs attention.
2. Click **Cooling pump**: "Act today", the reasons, and current unbalance crossing the limit lines.
3. Ask "Why is the cooling pump the highest risk machine?" and open "How I got this answer".
4. Ask "Is the bearing of the cooling pump worn?": out of scope, with the sensor that would be needed.
5. Alerts: **Mark as handled**.
6. `python -m services.ingest.cli digest`: the morning report.
7. Remove `GROQ_API_KEY` and restart: dashboard, alerts and digest still work; the chat says the key is missing.
