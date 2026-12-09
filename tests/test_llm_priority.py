# The chat has priority on the LLM quota: background work pauses while fewer tokens than the reserve remain
from services.shared import llm
from services.shared.config import get_config


def test_seconds_in_reads_groq_durations():
    assert llm.seconds_in('7.66s') == 7.66
    assert llm.seconds_in('1m2.5s') == 62.5
    assert llm.seconds_in('120ms') == 0.12
    assert llm.seconds_in('30') == 30.0
    assert llm.seconds_in(None) is None


def test_background_pauses_only_when_quota_is_below_the_chat_reserve():
    cfg = get_config()
    reserve = cfg.settings['llm']['chat_reserve_tokens']
    plenty = {'x-ratelimit-remaining-tokens': str(reserve + 1), 'x-ratelimit-reset-tokens': '20s'}
    low = {'x-ratelimit-remaining-tokens': str(reserve - 1), 'x-ratelimit-reset-tokens': '20s'}
    assert llm.background_pause_s(cfg, plenty) == 0
    assert llm.background_pause_s(cfg, low) == 20.0
    assert llm.background_pause_s(cfg, {}) == 0                  # provider without headers: no pause
