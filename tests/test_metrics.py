# Metrics: counters add up per label set; timings show percentiles; output is Prometheus text
from services.shared import metrics


def test_counters_and_timings_render_as_prometheus_text():
    metrics.counters.clear()
    metrics.timings.clear()
    metrics.count('tool_calls_total', tool='get_alerts', cache='hit')
    metrics.count('tool_calls_total', tool='get_alerts', cache='hit')
    metrics.count('llm_tokens_total', 6482, direction='input')
    for seconds in (0.1, 0.2, 0.3, 0.4, 2.0):
        metrics.observe('chat_seconds', seconds)
    text = metrics.render()
    assert 'tool_calls_total{cache="hit",tool="get_alerts"} 2' in text
    assert 'llm_tokens_total{direction="input"} 6482' in text
    assert 'chat_seconds{quantile="0.5"} 0.3000' in text
    assert 'chat_seconds{quantile="0.95"} 2.0000' in text
    assert 'chat_seconds_count 5' in text
