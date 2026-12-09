# Service Metrics (Prometheus text format, no extra library)
#
# Counters only go up (requests, rows, tokens); timings keep the last 500 values per series and are shown as
# p50 / p95 / max when GET /metrics is read. One process per service (uvicorn --workers 1), so in-memory is enough;
# the numbers start at 0 after a restart, which Prometheus' rate() already handles.

import threading
from collections import defaultdict, deque

KEEP_TIMINGS = 500                      # recent timings per series used for the percentiles

counters = defaultdict(float)           # (name, labels) -> value
timings = defaultdict(lambda: deque(maxlen=KEEP_TIMINGS))
lock = threading.Lock()                 # FastAPI runs sync endpoints in a thread pool


def series(name, labels):
    """Purpose: a hashable key for one series: name plus sorted (label, value) pairs."""
    return name, tuple(sorted((key, str(value)) for key, value in labels.items()))


def count(name, amount=1, **labels):
    """Purpose: add amount to a counter, e.g. count('tool_calls_total', tool='get_alerts', cache='hit')."""
    with lock:
        counters[series(name, labels)] += amount


def observe(name, seconds, **labels):
    """Purpose: record one duration in seconds, e.g. observe('chat_seconds', 1.8)."""
    with lock:
        timings[series(name, labels)].append(seconds)


def label_text(labels, extra=()):
    """Purpose: '{tool="get_alerts",cache="hit"}' (empty text when there are no labels)."""
    pairs = list(labels) + list(extra)
    if not pairs:
        return ''
    return '{' + ','.join(key + '="' + value.replace('"', "'") + '"' for key, value in pairs) + '}'


def percentile(sorted_values, share):
    """Purpose: the value below which `share` of the values fall (nearest rank)."""
    index = min(len(sorted_values) - 1, int(share * len(sorted_values)))
    return sorted_values[index]


def render():
    """Purpose: every metric in the Prometheus text exposition format."""
    lines = []
    with lock:
        counter_items = sorted(counters.items())
        timing_items = sorted((key, sorted(values)) for key, values in timings.items())
    for (name, labels), value in counter_items:
        lines.append(name + label_text(labels) + ' ' + format(value, 'g'))
    for (name, labels), values in timing_items:
        if not values:
            continue
        for share in (0.5, 0.95):
            lines.append(name + label_text(labels, [('quantile', str(share))]) + ' ' +
                         format(percentile(values, share), '.4f'))
        lines.append(name + '_max' + label_text(labels) + ' ' + format(values[-1], '.4f'))
        lines.append(name + '_count' + label_text(labels) + ' ' + str(len(values)))
    return '\n'.join(lines) + '\n'


if __name__ == "__main__":
    # Demo
    for delay in (0.1, 0.2, 0.3, 2.0):
        observe('chat_seconds', delay)
    count('tool_calls_total', tool='get_alerts', cache='miss')
    print(render())
