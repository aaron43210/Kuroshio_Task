# Tool result cache: repeat calls are served from memory, until the time limit; sql_readonly never
from services.tools_api import cache


class FakeConfig:
    def __init__(self, seconds):
        self.settings = {'api': {'tool_cache_s': seconds}}


def test_repeat_call_is_cached_regardless_of_argument_order():
    cache.entries.clear()
    cfg = FakeConfig(30)
    cache.put(cfg, 'get_alerts', {'open_only': True, 'machines': ['chiller']}, {'count': 2})
    assert cache.get(cfg, 'get_alerts', {'machines': ['chiller'], 'open_only': True}) == {'count': 2}
    assert cache.get(cfg, 'get_alerts', {'open_only': False}) is None


def test_expired_and_sql_results_are_not_served():
    cache.entries.clear()
    cache.put(FakeConfig(30), 'get_alerts', {}, {'count': 1})
    assert cache.get(FakeConfig(-1), 'get_alerts', {}) is None          # older than the limit
    cache.put(FakeConfig(30), 'sql_readonly', {'sql': 'select 1'}, {'rows': []})
    assert cache.get(FakeConfig(30), 'sql_readonly', {'sql': 'select 1'}) is None
