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


def test_alert_wording_never_calls_the_llm_when_switched_off(cfg, monkeypatch):
    # Default: alert text stays the code's template, so the chat keeps the whole LLM quota
    from services.ingest import alerts

    def no_llm(*args, **kwargs):
        raise AssertionError('the LLM must not be called')

    monkeypatch.setitem(cfg.settings['alerts'], 'llm_explanations', False)
    monkeypatch.setattr(alerts, 'llm_explanation', no_llm)
    monkeypatch.setattr(alerts.llm, 'has_key', lambda cfg: True)
    assert alerts.explain_pending(None, cfg, 5) == 0


def test_only_abnormal_alerts_are_explained_once(cfg, test_db, monkeypatch):
    # Critical and warning alerts get LLM text once; info notices keep the template
    import datetime

    from services.ingest import alerts
    t0 = datetime.datetime(2026, 11, 20, 8, 0, tzinfo=datetime.UTC)
    for severity in ('critical', 'warning', 'info'):
        test_db.execute("INSERT INTO alerts (rule, kind, machine_id, severity, cause, started_at, ended_at, "
                        "is_open, explanation, explained_by) VALUES ('current_unbalance', 'electrical', "
                        "'cooling_pump', %s, 'machine', %s, %s, true, 'template text', 'template')",
                        (severity, t0, t0 + datetime.timedelta(hours=1)))
    calls = []
    monkeypatch.setitem(cfg.settings['alerts'], 'llm_explanations', True)
    monkeypatch.setitem(alerts.llm_pause, 'until', 0.0)
    monkeypatch.setattr(alerts.llm, 'has_key', lambda cfg: True)
    monkeypatch.setattr(alerts, 'llm_explanation', lambda cfg, alert: calls.append(alert['severity']) or 'plain words')
    assert alerts.explain_pending(test_db, cfg, 10) == 2
    assert sorted(calls) == ['critical', 'warning']
    assert alerts.explain_pending(test_db, cfg, 10) == 0       # nothing new: no LLM call
    assert len(calls) == 2
    rows = test_db.execute('SELECT severity, explained_by FROM alerts ORDER BY severity').fetchall()
    assert {r['severity']: r['explained_by'] for r in rows} == {'critical': 'llm', 'info': 'template', 'warning': 'llm'}
