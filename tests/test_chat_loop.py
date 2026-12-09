# Tests for the Groq tool loop (services/tools_api/chat.py) with a scripted fake client: real tools, no network
import json
import os
from types import SimpleNamespace

import pytest

from services.shared import llm
from services.tools_api import chat


def tool_call(call_id, name, arguments):
    """Purpose: one tool call shaped like Groq's OpenAI-compatible reply."""
    return SimpleNamespace(id=call_id, type='function',
                           function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))


def reply(content=None, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


class FakeClient:
    """Purpose: replays scripted replies and keeps every request it received."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.tool_lists = []                       # tool names offered in each request
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(json.loads(json.dumps(request['messages'], default=str)))
        self.tool_lists.append([schema['function']['name'] for schema in request.get('tools', [])])
        next_reply = self.replies.pop(0)
        if isinstance(next_reply, Exception):
            raise next_reply
        return next_reply


def rate_limit():
    """Purpose: the error Groq's SDK raises when the token quota is used up."""
    import httpx
    import openai
    response = httpx.Response(429, request=httpx.Request('POST', 'https://api.groq.com/openai/v1/chat/completions'))
    return openai.RateLimitError('Rate limit reached. Please try again in 6m59.9s.', response=response, body=None)


@pytest.fixture
def pools():
    if not os.environ.get('READER_URL'):
        pytest.skip('READER_URL not set')
    from services.shared import db
    return db.get_pool('reader'), db.get_pool('sandbox')


def run(cfg, pools, monkeypatch, replies):
    client = FakeClient(replies)
    monkeypatch.setattr(llm, 'get_client', lambda cfg, max_retries=None: (client, 'fake-model'))
    return chat.answer(cfg, pools[0], pools[1], 'How many alerts are there?'), client


def test_tool_call_then_answer_passes_number_check(cfg, pools, monkeypatch):
    first = reply(tool_calls=[tool_call('c1', 'get_alerts', {})])
    result, client = run(cfg, pools, monkeypatch, [first, reply('Here are the alerts.')])
    assert [t['tool'] for t in result['tools']] == ['get_alerts'] and result['tools'][0]['ok']
    second_request = client.requests[1]
    assert second_request[-1]['role'] == 'tool' and second_request[-1]['tool_call_id'] == 'c1'
    assert second_request[-2]['tool_calls'][0]['function']['name'] == 'get_alerts'
    assert result['number_check'] == 'pass'


def test_invented_number_is_retried_then_warned(cfg, pools, monkeypatch):
    replies = [reply('There were 98765 alerts.'), reply('Still 98765 alerts.')]
    result, client = run(cfg, pools, monkeypatch, replies)
    assert 'Number check failed' in client.requests[1][-1]['content']
    assert result['number_check'] == 'warning' and '98765' in result['unsupported_numbers']


def test_empty_answer_is_asked_for_once_more(cfg, pools, monkeypatch):
    result, client = run(cfg, pools, monkeypatch, [reply(''), reply('No alerts need attention.')])
    assert 'Write the final answer' in client.requests[1][-1]['content']
    assert result['answer'] == 'No alerts need attention.'


def test_bad_tool_arguments_go_back_to_the_model(cfg, pools, monkeypatch):
    first = reply(tool_calls=[tool_call('c1', 'get_alerts', {'not_an_argument': 1})])
    result, client = run(cfg, pools, monkeypatch, [first, reply('Sorry, I could not read the alerts.')])
    assert result['tools'][0]['ok'] is False
    assert 'error' in json.loads(client.requests[1][-1]['content'])


def test_no_key_raises_clear_error(cfg, monkeypatch):
    monkeypatch.delenv('GROQ_API_KEY', raising=False)
    with pytest.raises(RuntimeError, match='GROQ_API_KEY'):
        llm.get_client(cfg)


def test_only_core_tools_are_sent_until_more_tools_is_called(cfg, pools, monkeypatch):
    unlock = reply(tool_calls=[tool_call('c1', 'more_tools', {})])
    result, client = run(cfg, pools, monkeypatch, [unlock, reply('Done.')])
    core = cfg.settings['llm']['core_tools']
    assert sorted(client.tool_lists[0]) == sorted([*core, 'more_tools'])
    assert 'query_measures' in client.tool_lists[1] and 'more_tools' not in client.tool_lists[1]
    assert result['tools'][0]['tool'] == 'more_tools'


def test_busy_provider_after_tools_returns_the_tool_results(cfg, pools, monkeypatch):
    first = reply(tool_calls=[tool_call('c1', 'get_alerts', {})])
    monkeypatch.delenv('LLM_FAST_MODEL', raising=False)         # no second model: show the tool results
    result, _ = run(cfg, pools, monkeypatch, [first, rate_limit()])
    assert result['number_check'] == 'tool_results'
    assert 'The AI is busy' in result['answer'] and 'try again in 6m59.9s' in result['answer']
    assert '**get_alerts**' in result['answer'] and result['tools'][0]['ok']


def test_busy_provider_before_any_tool_still_raises(cfg, pools, monkeypatch):
    import openai
    monkeypatch.delenv('LLM_FAST_MODEL', raising=False)
    with pytest.raises(openai.RateLimitError):
        run(cfg, pools, monkeypatch, [rate_limit()])


def test_used_up_model_hands_the_question_to_the_second_model(cfg, pools, monkeypatch):
    # Groq counts the quota per model: the second model (LLM_FAST_MODEL) finishes the same question
    monkeypatch.setenv('LLM_FAST_MODEL', 'second-model')
    client = FakeClient([rate_limit(), reply(tool_calls=[tool_call('c1', 'get_alerts', {})]), reply('Done.')])
    models = []
    original = client.create

    def create(**request):
        models.append(request['model'])
        return original(**request)

    client.chat.completions.create = create
    monkeypatch.setattr(llm, 'get_client', lambda cfg, max_retries=None: (client, 'fake-model'))
    result = chat.answer(cfg, pools[0], pools[1], 'How many alerts are there?')
    assert models == ['fake-model', 'second-model', 'second-model']
    assert result['model'] == 'second-model' and result['answer'] == 'Done.'


def test_both_models_used_up_still_raises(cfg, pools, monkeypatch):
    import openai
    monkeypatch.setenv('LLM_FAST_MODEL', 'second-model')
    with pytest.raises(openai.RateLimitError):
        run(cfg, pools, monkeypatch, [rate_limit(), rate_limit()])


def test_plain_question_takes_the_fast_path_with_one_call_and_no_tool_list(cfg, pools, monkeypatch):
    client = FakeClient([reply('Idle running cost is in the result above.')])
    monkeypatch.setattr(llm, 'get_client', lambda cfg, max_retries=None: (client, 'fake-model'))
    result = chat.answer(cfg, pools[0], pools[1], 'What did idle running cost the plant last week?')
    assert result['route'] == 'fast' and len(client.requests) == 1 and client.tool_lists == [[]]
    assert [t['tool'] for t in result['tools']] == ['get_energy_cost']
    assert result['tools'][0]['input'] == {'period': 'last_week'}
    assert 'already ran get_energy_cost' in client.requests[0][-2]['content']


def test_question_with_a_date_takes_the_tool_loop(cfg, pools, monkeypatch):
    first = reply(tool_calls=[tool_call('c1', 'get_energy_cost', {'start': '2026-11-20', 'end': '2026-11-20'})])
    client = FakeClient([first, reply('Done.')])
    monkeypatch.setattr(llm, 'get_client', lambda cfg, max_retries=None: (client, 'fake-model'))
    result = chat.answer(cfg, pools[0], pools[1], 'What did the chiller cost on 20 November?')
    assert result['route'] == 'tools' and len(client.requests) == 2 and 'get_energy_cost' in client.tool_lists[0]
