# Speed: streamed answers (words as they come, checked before 'done'), parallel tools, and the storage settings
import json
from types import SimpleNamespace

import pytest

from services.shared import llm
from services.tools_api import chat
from tests.test_chat_loop import pools, reply, tool_call  # noqa: F401 (pools is a fixture)


def chunk(text=None, calls=None, usage=None):
    """Purpose: one streamed piece, shaped like Groq's OpenAI-compatible stream."""
    delta = SimpleNamespace(content=text, tool_calls=calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)] if usage is None else [], usage=usage)


def call_piece(index, call_id=None, name=None, arguments=None):
    return SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


class StreamClient:
    """Purpose: replays scripted streams (lists of chunks) and keeps every request it received."""

    def __init__(self, streams):
        self.streams = list(streams)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **request):
        assert request.get('stream') is True
        self.requests.append(json.loads(json.dumps(request['messages'], default=str)))
        return iter(self.streams.pop(0))


def stream_answer(cfg, pools, monkeypatch, streams):  # noqa: F811
    client = StreamClient(streams)
    monkeypatch.setattr(llm, 'get_client', lambda cfg, max_retries=None: (client, 'fake-model'))
    events = []
    result = chat.answer(cfg, pools[0], pools[1], 'How many alerts are there?', on_event=events.append)
    return result, events, client


def test_tool_call_arriving_in_pieces_is_put_together(cfg, pools, monkeypatch):  # noqa: F811
    first = [chunk(calls=[call_piece(0, 'c1', 'get_al', '{"per')]),
             chunk(calls=[call_piece(0, None, 'erts', 'iod": "last_7_days"}')]),
             chunk(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))]
    second = [chunk('Here are '), chunk('the alerts.')]
    result, events, _ = stream_answer(cfg, pools, monkeypatch, [first, second])
    assert result['tools'][0]['tool'] == 'get_alerts' and result['tools'][0]['input'] == {'period': 'last_7_days'}
    assert [e['type'] for e in events] == ['tool', 'delta', 'delta']
    assert result['answer'] == 'Here are the alerts.' and result['usage']['input_tokens'] == 10


def test_streamed_text_that_fails_the_check_is_reset_and_rewritten(cfg, pools, monkeypatch):  # noqa: F811
    streams = [[chunk('There were 98765 alerts.')], [chunk('I could not count them.')]]
    result, events, _ = stream_answer(cfg, pools, monkeypatch, streams)
    assert [e['type'] for e in events] == ['delta', 'reset', 'delta']
    assert result['answer'] == 'I could not count them.' and result['number_check'] == 'retried'


def test_tools_of_one_turn_run_in_parallel_and_keep_their_order(cfg, pools, monkeypatch):  # noqa: F811
    from tests.test_chat_loop import run
    calls = [tool_call('c1', 'get_alerts', {}), tool_call('c2', 'get_plant_status', {}),
             tool_call('c3', 'get_energy_cost', {'period': 'last_7_days'})]
    result, client = run(cfg, pools, monkeypatch, [reply(tool_calls=calls), reply('Done.')])
    assert [t['tool'] for t in result['tools']] == ['get_alerts', 'get_plant_status', 'get_energy_cost']
    assert [m['tool_call_id'] for m in client.requests[1] if m['role'] == 'tool'] == ['c1', 'c2', 'c3']


def test_stream_endpoint_sends_events_then_the_checked_answer(monkeypatch):
    main = pytest.importorskip('services.tools_api.main')
    testclient = pytest.importorskip('fastapi.testclient')

    def fake_answer(cfg, reader, sandbox, question, history, allow_sql, on_event=None):
        on_event({'type': 'tool', 'tool': 'get_alerts', 'ok': True})
        on_event({'type': 'delta', 'text': 'Two alerts.'})
        return {'answer': 'Two alerts.', 'tools': [], 'number_check': 'pass', 'unsupported_numbers': [],
                'route': 'tools', 'model': 'fake', 'usage': {'input_tokens': 1, 'output_tokens': 1},
                'duration_ms': 1.0}

    monkeypatch.setattr(main, 'check_agent', lambda key, client=None: ('web', False))
    monkeypatch.setattr(main.db, 'get_pool', lambda *args, **kwargs: None)
    monkeypatch.setattr(main.chat, 'answer', fake_answer)
    client = testclient.TestClient(main.app)
    response = client.post('/chat/stream', json={'question': 'Alerts?'})
    lines = [json.loads(line) for line in response.text.splitlines()]
    assert [line['type'] for line in lines] == ['tool', 'delta', 'done'] and lines[-1]['answer'] == 'Two alerts.'
    assert response.headers['x-accel-buffering'] == 'no'


def test_stream_endpoint_reports_a_provider_error_as_a_line(monkeypatch):
    main = pytest.importorskip('services.tools_api.main')
    testclient = pytest.importorskip('fastapi.testclient')

    def no_key(*args, **kwargs):
        raise RuntimeError('no LLM key configured (GROQ_API_KEY); the tools and alerts still work')

    monkeypatch.setattr(main, 'check_agent', lambda key, client=None: ('web', False))
    monkeypatch.setattr(main.db, 'get_pool', lambda *args, **kwargs: None)
    monkeypatch.setattr(main.chat, 'answer', no_key)
    lines = testclient.TestClient(main.app).post('/chat/stream', json={'question': 'Alerts?'}).text.splitlines()
    assert json.loads(lines[-1]) == {'type': 'error', 'status': 503,
                                     'detail': 'no LLM key configured (GROQ_API_KEY); the tools and alerts still work'}


def test_storage_follows_the_config(cfg, test_db):
    keep = cfg.settings['retention']
    rows = test_db.execute("SELECT hypertable_name FROM timescaledb_information.hypertables").fetchall()
    assert {row['hypertable_name'] for row in rows} == {'readings', 'agg_10m'}
    jobs = {(row['hypertable_name'], row['proc_name']): row['config'] for row in test_db.execute(
        "SELECT hypertable_name, proc_name, config FROM timescaledb_information.jobs "
        "WHERE hypertable_name IS NOT NULL").fetchall()}
    assert jobs[('readings', 'policy_compression')]['compress_after'] == str(keep['compress_after_days']) + ' days'
    assert jobs[('readings', 'policy_retention')]['drop_after'] == str(keep['drop_raw_after_days']) + ' days'
    assert jobs[('agg_10m', 'policy_compression')]['compress_after'] == \
        str(keep['agg_10m_compress_after_days']) + ' days'


def test_dashboard_settings_come_from_config(monkeypatch, cfg):
    # The web app reads refresh, period buttons and the series cap from config: none is fixed in the frontend
    main = pytest.importorskip('services.tools_api.main')
    testclient = pytest.importorskip('fastapi.testclient')
    monkeypatch.setattr(main, 'check_agent', lambda key, client=None: ('web', False))
    body = testclient.TestClient(main.app).get('/dashboard').json()
    assert body['refresh_s'] == cfg.settings['dashboard']['refresh_s']
    assert body['max_series_points'] == cfg.settings['router']['max_series_points']
    ids = [p['id'] for p in body['periods']]
    assert body['default_period'] in ids and len(ids) == len(set(ids))
    assert all(p['grain'] in ('10min', 'hour') and p['days'] > 0 for p in body['periods'])


def test_rate_limit_counts_per_client_not_per_shared_key(monkeypatch, cfg):
    # All browsers share the gateway's web key: one busy browser must not make the others wait
    main = pytest.importorskip('services.tools_api.main')
    fastapi = pytest.importorskip('fastapi')
    monkeypatch.setattr(main, 'agent_keys', lambda: {'k': ('web', False)})
    monkeypatch.setattr(main, '_calls', main.collections.defaultdict(main.collections.deque))
    limit = cfg.settings['api']['rate_limit_per_s']
    for _ in range(limit):
        main.check_agent('k', '10.0.0.1')
    with pytest.raises(fastapi.HTTPException) as error:
        main.check_agent('k', '10.0.0.1')
    assert error.value.status_code == 429
    assert main.check_agent('k', '10.0.0.2') == ('web', False)   # another browser still gets in
