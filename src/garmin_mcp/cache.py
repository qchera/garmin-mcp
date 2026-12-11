"""In-memory response cache of `auth.call` (D7).

Per process, guarded by one lock (sync tools run on worker threads), at most `MAX_ENTRIES`
entries with least-recently-used eviction. Values are stored and returned as deep copies, so a
caller may mutate what it gets. Empty answers (None, {}, []) are never stored, so an empty
"today" cannot stick. `clear()` bumps a generation counter: a call that began before the clear
passes its generation to `put()`, which then does not store its answer.

The clock is the wall clock (`time.time`): `time.monotonic` is `mach_absolute_time` on macOS and
stops while the Mac sleeps, so an entry stored before the lid closed would outlive its TTL.
Tests replace `_now` (the clock) and patch `dates.today`.
"""

import copy
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Final

from garmin_mcp import dates

MAX_ENTRIES = 512
PAST_TTL_SECONDS = 24 * 60 * 60
RECENT_TTL_SECONDS = 10 * 60
# Days before today from which a date is final: the watch often syncs yesterday's data
# (steps, sleep, late activities, a weigh-in) the next morning.
FINAL_AFTER_DAYS = 2
# Answers that do not change: only the activity type list (activities by id are edited).
STABLE_TTL_SECONDS = PAST_TTL_SECONDS

# The caller's policy for `auth.call(..., cache=STABLE)`.
STABLE: Final = "stable"

_now: Callable[[], float] = time.time
# key -> (expiry on the `_now` clock, value), least recently used first.
_entries: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
_generation = 0
_lock = threading.Lock()


def key(method: str, args: tuple, kwargs: dict[str, Any]) -> tuple | None:
    """The cache key of a call by method name, or None when an argument is unhashable."""
    result = (method, args, tuple(sorted(kwargs.items())))
    try:
        hash(result)
    except TypeError:
        return None
    return result


def ttl_seconds(args: tuple, kwargs: dict[str, Any]) -> float:
    """The default policy: 24 hours when every YYYY-MM-DD argument is at least
    `FINAL_AFTER_DAYS` days before today; 10 minutes when one is yesterday, today or later, or
    when there is none (the answer may still change)."""
    days = []
    for value in (*args, *kwargs.values()):
        try:
            days.append(dates.parse(value))
        except ValueError:
            continue
    if days and max(days) <= dates.today() - timedelta(days=FINAL_AFTER_DAYS):
        return PAST_TTL_SECONDS
    return RECENT_TTL_SECONDS


def get(cache_key: tuple) -> tuple[bool, Any]:
    """(True, a copy of the value) for a live entry; on a miss (False, the current generation),
    to pass to `put()`."""
    with _lock:
        entry = _entries.get(cache_key)
        if entry is not None and _now() >= entry[0]:
            del _entries[cache_key]
            entry = None
        if entry is None:
            return False, _generation
        _entries.move_to_end(cache_key)
        value = entry[1]
    return True, copy.deepcopy(value)


def put(cache_key: tuple, value: Any, ttl: float, generation: int) -> None:
    """Keep a copy of a non-empty value for `ttl` seconds, unless the cache was cleared since
    `generation` was read. Drops expired entries from the front, then the least recently used
    beyond `MAX_ENTRIES`."""
    if value is None or (isinstance(value, dict | list) and not value):
        return
    stored = copy.deepcopy(value)
    with _lock:
        if generation != _generation:
            return
        now = _now()
        while _entries and next(iter(_entries.values()))[0] <= now:
            _entries.popitem(last=False)
        _entries[cache_key] = (now + ttl, stored)
        _entries.move_to_end(cache_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def clear() -> None:
    """Forget every cached answer; calls already running will not store theirs."""
    global _generation
    with _lock:
        _entries.clear()
        _generation += 1
