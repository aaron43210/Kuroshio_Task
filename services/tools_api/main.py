# Tools API Service (15 read-only tools over HTTP + the chat endpoint) - PRD 9 and 12.6
#
#   GET  /health             liveness + database check
#   GET  /tools              tool list with JSON schemas (for any LLM agent)
#   POST /tools/{name}       run one tool with a JSON body of arguments
#   POST /chat               the copilot: question in, answer + tool trace out
#   POST /chat/stream        the same, streamed as JSON lines: tool steps and words as they come, then 'done'
# Every call needs X-API-Key (one key per agent, with a scope for sql_readonly) and is
# rate-limited to 20 calls per second per agent.

import collections
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Literal

import openai
import psycopg
from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field

from services.shared import db, metrics
from services.shared.config import get_config
from services.shared.timeutil import fmt_local
from services.tools_api import cache, chat
from services.tools_api.query import QueryError
from services.tools_api.tools import ToolContext, run_tool, tool_schemas

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
logger = logging.getLogger('tools-api')

_calls = collections.defaultdict(collections.deque)  # (agent, client address) -> times of recent calls
_calls_lock = threading.Lock()


class ChatTurn(BaseModel):
    """One earlier turn. Only user and assistant: a client may never send its own system rules."""
    role: Literal['user', 'assistant']
    content: str = Field(max_length=20000)


class ChatRequest(BaseModel):
    """Body of POST /chat. The question limit keeps one request under the LLM's token budget."""
    question: str = Field(min_length=1, max_length=2000)
    history: list[ChatTurn] = []


class AckRequest(BaseModel):
    """Body of POST /alerts/{alert_id}/ack: who looked at the alert and what they did."""
    by: str = Field(min_length=1, max_length=80)
    note: str = Field(default='', max_length=500)


def agent_keys():
    """Purpose: key -> (agent name, sql allowed) from AGENT_KEYS='name:key:sql,name:key:nosql'."""
    keys = {}
    for item in os.environ.get('AGENT_KEYS', '').split(','):
        parts = item.strip().split(':')
        if len(parts) == 3:
            keys[parts[1]] = (parts[0], parts[2] == 'sql')
    return keys


def check_agent(api_key, client=None):
    """Purpose: authenticate and rate-limit one call. The limit counts per key and per client address
    (set by the gateway, not by the client), so all browsers sharing the web key do not share one budget.
    Returns: (agent name, sql allowed). Raises 401 or 429."""
    found = None
    for key, agent in agent_keys().items():
        if api_key is not None and hmac.compare_digest(api_key, key):
            found = agent
    if found is None:
        raise HTTPException(status_code=401, detail='invalid agent key')
    now = time.monotonic()
    with _calls_lock:
        recent = _calls[(found[0], client)]
        while recent and now - recent[0] > 1.0:
            recent.popleft()
        limit = get_config().settings['api']['rate_limit_per_s']
        if len(recent) >= limit:
            raise HTTPException(status_code=429, detail='rate limit: ' + str(limit) + ' calls per second')
        recent.append(now)
    return found


@asynccontextmanager
async def lifespan(app):
    """Purpose: open the read-only pools at start-up, close them at shutdown."""
    cfg = get_config()
    db.get_pool('reader', max_size=cfg.settings['database']['pool_max'])
    db.get_pool('sandbox', max_size=cfg.settings['api']['sandbox_pool_max'])
    yield
    db.close_pools()


app = FastAPI(title='Plant Copilot tools-api', lifespan=lifespan)


@app.get('/health')
def health():
    """Purpose: liveness + database check."""
    with db.get_pool('reader').connection() as conn:
        conn.execute('SELECT 1')
    return {'status': 'ok'}


@app.get('/tools')
def list_tools(x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: the tool list for an agent (sql_readonly only if its key allows it)."""
    _, allow_sql = check_agent(x_api_key, x_forwarded_for)
    return {'tools': tool_schemas(allow_sql)}


@app.get('/dashboard')
def dashboard_settings(x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: the web app's display settings from config (refresh, period buttons, series point cap),
    so none of them is fixed in the frontend code."""
    check_agent(x_api_key, x_forwarded_for)
    settings = get_config().settings
    return {**settings['dashboard'], 'max_series_points': settings['router']['max_series_points']}


@app.post('/tools/{name}')
def call_tool(name: str, arguments: dict = Body(default={}), x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: run one tool. Returns its result; 400 with suggestions for a refused request;
    503 when the database is busy; 504 when a query hit its time limit."""
    _, allow_sql = check_agent(x_api_key, x_forwarded_for)
    if name == 'sql_readonly' and not allow_sql:
        raise HTTPException(status_code=403, detail='sql_readonly is not enabled for this agent key')
    cfg = get_config()
    started = time.perf_counter()
    result = cache.get(cfg, name, arguments)
    if result is not None:
        logger.info('tool %s cached %.1f ms', name, (time.perf_counter() - started) * 1000.0)
        metrics.count('tool_calls_total', tool=name, cache='hit')
        return result
    try:
        with db.get_pool('reader').connection(timeout=2.0) as conn:
            ctx = ToolContext(cfg, conn, db.get_pool('sandbox').connection if allow_sql else None)
            result = run_tool(ctx, name, arguments)
        cache.put(cfg, name, arguments, result)
    except QueryError as error:
        metrics.count('tool_errors_total', tool=name, status='400')
        raise HTTPException(status_code=400, detail={'error': error.message, 'suggestions': error.suggestions}) from error
    except PoolTimeout:
        metrics.count('tool_errors_total', tool=name, status='503')
        raise HTTPException(status_code=503, detail='busy, retry in 100 ms') from None
    except psycopg.errors.QueryCanceled:
        metrics.count('tool_errors_total', tool=name, status='504')
        raise HTTPException(status_code=504, detail='query timeout; ask for a smaller range or coarser grain') from None
    except psycopg.OperationalError:          # after QueryCanceled, its subclass
        # The database went away mid-query (restart): the caller retries, like a busy pool
        metrics.count('tool_errors_total', tool=name, status='503')
        raise HTTPException(status_code=503, detail='database unavailable, retry in a few seconds') from None
    seconds = time.perf_counter() - started
    logger.info('tool %s %.1f ms', name, seconds * 1000.0)
    metrics.count('tool_calls_total', tool=name, cache='miss')
    metrics.observe('tool_seconds', seconds, tool=name)
    return result


@app.post('/alerts/{alert_id}/ack')
def acknowledge_alert(alert_id: int, request: AckRequest, x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: mark an alert as seen and handled (a person's action, never an LLM tool: the LLM changes no data).
    Returns: the alert id with the stored acknowledgement; 404 when the alert does not exist.
    Assumption: the 'ack' role may change only acked_at, acked_by and ack_note."""
    check_agent(x_api_key, x_forwarded_for)
    try:
        with db.get_pool('ack', max_size=2).connection(timeout=2.0) as conn:
            row = conn.execute('UPDATE alerts SET acked_at = now(), acked_by = %s, ack_note = %s '
                               'WHERE alert_id = %s RETURNING alert_id, acked_at, acked_by, ack_note',
                               (request.by.strip(), request.note.strip(), alert_id)).fetchone()
    except PoolTimeout:
        raise HTTPException(status_code=503, detail='busy, retry in 100 ms') from None
    if row is None:
        raise HTTPException(status_code=404, detail='no alert with id ' + str(alert_id))
    cache.clear()                                   # alert lists in the cache are now out of date
    logger.info('alert %s acknowledged by %s', alert_id, request.by.strip())
    return {'id': row['alert_id'], 'acked_by': row['acked_by'], 'ack_note': row['ack_note'],
            'acked_at': fmt_local(row['acked_at'], get_config().tz)}


def chat_error(error):
    """Purpose: the HTTP status and plain message for a chat failure (shared by /chat and /chat/stream)."""
    if isinstance(error, RuntimeError):
        return 503, str(error)
    if isinstance(error, openai.RateLimitError):
        # Provider quota used up (Groq counts tokens per organisation per model): pass on its wait time
        wait = re.search(r'try again in ([0-9hms.]+)', str(error))
        logger.warning('LLM rate limit: %s', error)
        metrics.count('llm_errors_total', kind='rate_limited')
        llm_cfg = get_config().settings['llm']
        models = [os.environ.get(llm_cfg['model_env'], ''), *chat.fallback_models(get_config())]
        return 429, ('The AI provider\'s usage limit is reached for ' + ', '.join(m for m in models if m) +
                     ('. Try again in ' + wait.group(1).rstrip('.') if wait else '') +
                     '. The dashboard still works.')
    if isinstance(error, openai.BadRequestError) and 'tool_use_failed' in str(error):
        metrics.count('llm_errors_total', kind='tool_call_refused')
        logger.warning('LLM tool call refused after retries: %s', error)
        return 502, 'The AI could not finish this question this time. Please ask again, or ask one thing at a time.'
    # The LLM provider failed after the SDK's retries (bad key, outage): say so plainly
    logger.warning('LLM provider error: %s', error)
    metrics.count('llm_errors_total', kind=type(error).__name__)
    return 502, 'LLM provider error: ' + type(error).__name__


def chat_metrics(result):
    """Purpose: count one finished chat answer (check result, time, tokens)."""
    metrics.count('chat_total', number_check=result['number_check'])
    metrics.observe('chat_seconds', result['duration_ms'] / 1000.0)
    metrics.count('llm_tokens_total', result['usage']['input_tokens'], direction='input')
    metrics.count('llm_tokens_total', result['usage']['output_tokens'], direction='output')


@app.post('/chat')
def post_chat(request: ChatRequest, x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: answer one owner question with the tool loop (services/tools_api/chat.py)."""
    _, allow_sql = check_agent(x_api_key, x_forwarded_for)
    try:
        result = chat.answer(get_config(), db.get_pool('reader'), db.get_pool('sandbox'), request.question,
                             [turn.model_dump() for turn in request.history], allow_sql)
    except (RuntimeError, openai.APIError) as error:
        status, detail = chat_error(error)
        raise HTTPException(status_code=status, detail=detail) from error
    chat_metrics(result)
    return result


@app.post('/chat/stream')
def post_chat_stream(request: ChatRequest, x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: the same answer, streamed as JSON lines so the first words show while the rest is written.
    Lines: {"type": "tool", "tool", "ok"} per tool step, {"type": "delta", "text"} per piece of text,
    {"type": "reset"} when the text so far is replaced (number check rewrite), then one
    {"type": "done", ...the /chat result} or {"type": "error", "status", "detail"}.
    The text shown before 'done' is not yet checked; the 'done' answer is the checked one."""
    _, allow_sql = check_agent(x_api_key, x_forwarded_for)            # a wrong key fails here, as a plain 401 before streaming
    events = queue.Queue()
    history = [turn.model_dump() for turn in request.history]

    def work():
        try:
            result = chat.answer(get_config(), db.get_pool('reader'), db.get_pool('sandbox'), request.question,
                                 history, allow_sql, on_event=events.put)
            chat_metrics(result)
            events.put({'type': 'done', **result})
        except (RuntimeError, openai.APIError) as error:
            status, detail = chat_error(error)
            events.put({'type': 'error', 'status': status, 'detail': detail})
        except Exception:                                # never leave the browser waiting on a dead stream
            logger.exception('chat stream failed')
            events.put({'type': 'error', 'status': 500, 'detail': 'The answer failed on the server.'})

    threading.Thread(target=work, daemon=True).start()

    def lines():
        while True:
            event = events.get()
            yield json.dumps(event, default=str) + '\n'
            if event['type'] in ('done', 'error'):
                return

    # X-Accel-Buffering: nginx passes each line on at once instead of holding the whole answer
    return StreamingResponse(lines(), media_type='application/x-ndjson',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.get('/metrics', response_class=PlainTextResponse)
def get_metrics(x_api_key: str | None = Header(default=None),
        x_forwarded_for: str | None = Header(default=None)):
    """Purpose: Prometheus metrics (tool calls, cache hits, chat latency, LLM tokens and errors); admin key only."""
    admin_key = os.environ.get('ADMIN_KEY', '')
    if not admin_key or x_api_key is None or not hmac.compare_digest(x_api_key, admin_key):
        raise HTTPException(status_code=401, detail='metrics need the admin key')
    return metrics.render()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run('services.tools_api.main:app', host='0.0.0.0', port=int(os.environ.get('PORT', '8002')))
