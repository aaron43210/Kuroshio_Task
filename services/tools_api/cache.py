# Tool Result Cache (the dashboard and the chat ask the same questions many times a minute)
#
# A result is kept for api.tool_cache_s seconds (shorter than the 40-second meter interval, so a cached answer
# is never more than one reading behind). sql_readonly is never cached: it is ad hoc by nature; get_plant_status
# is never cached: it is the live view and costs under 1 ms.

import json
import threading
import time
from collections import OrderedDict

NEVER_CACHED = {'sql_readonly', 'get_plant_status'}   # status is the live view: always the newest saved batch
MAX_ENTRIES = 256                       # about 256 recent (tool, arguments) pairs; the oldest is dropped first

entries = OrderedDict()                 # key -> (stored_at, result)
lock = threading.Lock()                 # FastAPI runs sync endpoints in a thread pool


def cache_key(name, arguments):
    """Purpose: one text per (tool, arguments); argument order does not matter."""
    return name + ' ' + json.dumps(arguments, sort_keys=True, default=str)


def get(cfg, name, arguments):
    """Purpose: the stored result, or None when missing, expired, or the tool is never cached."""
    if name in NEVER_CACHED or not isinstance(arguments, dict):
        return None
    key = cache_key(name, arguments)
    with lock:
        found = entries.get(key)
        if found is None:
            return None
        if time.monotonic() - found[0] > cfg.settings['api']['tool_cache_s']:
            del entries[key]
            return None
        entries.move_to_end(key)        # recently used stays longest
        return found[1]


def put(cfg, name, arguments, result):
    """Purpose: store a result (callers must not change it afterwards)."""
    if name in NEVER_CACHED or not isinstance(arguments, dict) or cfg.settings['api']['tool_cache_s'] <= 0:
        return
    with lock:
        entries[cache_key(name, arguments)] = (time.monotonic(), result)
        entries.move_to_end(cache_key(name, arguments))
        while len(entries) > MAX_ENTRIES:
            entries.popitem(last=False)


def clear():
    """Purpose: forget every stored result (after a change to the data, such as an acknowledged alert)."""
    with lock:
        entries.clear()
