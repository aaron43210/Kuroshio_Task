# The calculate tool: safe arithmetic, and only on numbers this question already fetched
import pytest

from services.tools_api import calc, chat
from services.tools_api.query import QueryError
from tests.test_chat_loop import pools, reply, run, tool_call  # noqa: F401 (pools is a fixture)

KNOWN = [(5964.4708, 'money'), (168.5, 'hours'), (12.8634, 'pct')]


def checked(cfg, expression):
    """The chat's calculate: literals checked against KNOWN and the configured unit constants."""
    return chat.run_calculate(cfg, {'expression': expression}, KNOWN)


@pytest.mark.parametrize('expression, expected', [
    ('5964.4708 / 168.5', 35.3975),
    ('(5964.4708 - 168.5) * 60', 347758.248),
    ('round(5964.4708 / 168.5, 1)', 35.4),
    ('max(5964.4708, 168.5) - min(5964.4708, 168.5)', 5795.9708),
    ('-abs(-168.5)', -168.5),
    ('12.86 / 100', 0.1286),                 # 12.86 is 12.8634 as shown; 100 is a unit constant
])
def test_arithmetic_on_known_numbers(cfg, expression, expected):
    entry = checked(cfg, expression)
    assert entry['ok'] and entry['result']['result'] == expected


@pytest.mark.parametrize('expression', [
    '__import__("os").system("ls")',         # names and calls other than round/min/max/abs
    '(1).__class__',                         # attribute access
    '168.5 ** 2',                            # power: not needed, and can explode
    '"abc"',                                 # text
    '168.5 / 0',                             # division by zero
    'round(168.5, 99)',                      # digits out of range
    '1e-05 * 168.5',                         # e-notation hides the real digits
    'x' * 400,                               # too long
])
def test_anything_else_is_refused(expression):
    with pytest.raises(QueryError):
        calc.calculate(expression)


def test_an_invented_number_is_refused(cfg):
    entry = checked(cfg, '5964.4708 / 150')
    assert not entry['ok'] and 'not in any tool result' in entry['error']


def test_constants_alone_cannot_make_a_number(cfg):
    entry = checked(cfg, '(1000 + 1000) * 100')
    assert not entry['ok'] and 'at least one number' in entry['error']


def test_no_scaling_a_period_up_to_a_year(cfg):
    assert not checked(cfg, '5964.4708 * 365')['ok']          # 365 is not a unit constant


def test_direct_api_callers_bring_their_own_numbers():
    assert calc.calculate('10 / 4')['result'] == 2.5


def test_chat_divides_tool_numbers_and_the_answer_passes(cfg, pools, monkeypatch):  # noqa: F811
    # The LLM reads alerts (count = n), then divides n by 60 (per minute): the result is a checked number
    first = reply(tool_calls=[tool_call('c1', 'get_alerts', {'period': 'last_7_days'})])
    result, _ = run(cfg, pools, monkeypatch, [first, reply('placeholder')])
    count = result['tools'][0]['result']['count']
    second = reply(tool_calls=[tool_call('c2', 'calculate', {'expression': str(count) + ' / 60'})])
    result, _ = run(cfg, pools, monkeypatch, [first, second, reply('About ' + format(round(count / 60, 4), 'g') +
                                                                         ' alerts a minute.')])
    assert [t['tool'] for t in result['tools']] == ['get_alerts', 'calculate'] and result['tools'][1]['ok']
    assert result['number_check'] == 'pass'


def test_chat_refuses_a_number_no_tool_gave(cfg, pools, monkeypatch):  # noqa: F811
    first = reply(tool_calls=[tool_call('c1', 'calculate', {'expression': '98765 / 7'})])
    result, _ = run(cfg, pools, monkeypatch, [first, reply('I could not calculate that.')])
    assert not result['tools'][0]['ok'] and 'not in any tool result' in result['tools'][0]['error']
