"""Rule preview ("would have fired"): the last 7 days of recorded requests, usage and tool events replayed through a
separate rule engine on the dashboard server (guard_replay.replay over guard_replay.load_recorded), with only the
draft rule enabled — every built-in is switched off, so the count is the draft's alone.

Bounded: at most MAX_RUNS sessions, BUDGET_S of wall time per preview including the data load (every load
statement is cut off at the budget's end; a replay that runs out reports `truncated`), at most MAX_PARALLEL replays
at once. A request never queues: no free slot, or another request's flight on the same key not finished within
WAIT_S, is PreviewBusy at once (the dashboard answers 503 with Retry-After), so previews never pile up in the
server's threadpool. Results are cached TTL_S per rule (keyed by a hash of its canonical JSON) unless the time
budget cut them short; the loaded data is cached TTL_S as well. Read-only: nothing is written and no action runs
(blocks, waits, notifications and tags are only counted)."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import Counter, OrderedDict
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler import guard_replay

WINDOW_DAYS = 7
MAX_RUNS = 200
BUDGET_S = 30.0
TTL_S = 600.0
SAMPLES = 5
MAX_PARALLEL = 2
CACHE_MAX = 64
TICK_S = 30.0
#: How long a request waits for a free replay slot or for another request's flight on the same key.
WAIT_S = 1.0
#: The retry hint of a busy answer.
RETRY_AFTER_S = 5


class PreviewBusy(RuntimeError):
    """No replay slot was free (or the same key's flight did not finish) within WAIT_S."""


class PreviewTimeout(RuntimeError):
    """The recorded data did not load within the preview's time budget (nothing is cached)."""


def preview_rules(rule: dict) -> list:
    """The rule set a preview runs: every built-in disabled, then the draft enabled (a built-in draft replaces its
    own built-in)."""
    out = [{**b, "enabled": False} for b in json.loads(_core.rules_from_settings("{}")) if b["id"] != rule["id"]]
    return out + [{**rule, "enabled": True}]


def rule_key(rule: dict) -> str:
    return hashlib.sha256(json.dumps(rule, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def preview(rule: dict, data: dict, budget_s: float = BUDGET_S, clock: Callable[[], float] = time.monotonic) -> dict:
    """Replay `data` (guard_replay.load_recorded) with the draft `rule`: how often it would have fired (enforced or
    shadow; a deferred block taking effect is not counted twice), in how many sessions, up to SAMPLES sample
    sessions (most firings first) and whether the window was cut short (`truncated`)."""
    end = clock() + max(0.0, budget_s)
    if budget_s <= 0:  # the load used the whole budget: nothing replayed (never cached: budget_cut)
        return {"would_fire_count": 0, "sessions": 0, "samples": [], "truncated": True, "budget_cut": True,
                "runs_replayed": int(data.get("runs") or 0), "events_replayed": 0, "window_days": WINDOW_DAYS,
                "limits": list(guard_replay.LIMITS) + list(guard_replay.RECORDED_LIMITS)}
    res = guard_replay.replay(data["calls"], data["tool_events"], rules=preview_rules(rule),
                              deadline=lambda: clock() > end,
                              tick_every=TICK_S if rule.get("on") == "tick" else None)
    fired = [f for f in res["firings"] if f.get("rule_id") == rule["id"] and f.get("outcome") != "applied"]
    titles = data.get("titles") or {}
    per: Counter = Counter()
    first: dict = {}
    for f in fired:
        key = f.get("root_run_id") or _session_of(f, rule) or ""
        per[key] += 1
        first.setdefault(key, f["time"])
    sessions = [k for k in per if k]
    samples = sorted(sessions, key=lambda k: (-per[k], first[k]))[:SAMPLES]
    return {"would_fire_count": len(fired), "sessions": len(sessions),
            "samples": [{"root_run_id": k, "title": titles.get(k, ""), "count": per[k], "first_at": first[k]}
                        for k in samples],
            "truncated": bool(data.get("truncated") or res["truncated"]), "budget_cut": bool(res["truncated"]),
            "runs_replayed": int(data.get("runs") or 0),
            "events_replayed": res["events_replayed"], "window_days": WINDOW_DAYS,
            "limits": list(guard_replay.LIMITS) + list(guard_replay.RECORDED_LIMITS)}


def _session_of(firing: dict, rule: dict) -> Optional[str]:
    """A tick firing has no run: a session-scoped rule names the session in its scope key."""
    key = str(firing.get("scope_key") or "")
    return key if rule.get("scope") == "session" and len(key) == 36 else None


class FlightCache:
    """A small TTL + LRU cache where concurrent misses on a key compute it once (the others wait for that result).
    A failed computation is not cached (the waiters retry it themselves), nor a value `keep` rejects."""

    def __init__(self, ttl: float = TTL_S, max_entries: int = CACHE_MAX, clock: Callable[[], float] = time.monotonic):
        self.ttl, self.max, self.clock = ttl, max_entries, clock
        self._lock = threading.Lock()
        self._data: OrderedDict = OrderedDict()  # key -> (stored_at, value)
        self._flights: dict = {}  # key -> Event set when its computation ends

    def get(self, key: str, compute: Callable[[], Any], wait_s: float = WAIT_S,
            keep: Callable[[Any], bool] = lambda v: True) -> tuple:
        """(value, cached)."""
        deadline = time.monotonic() + wait_s
        while True:
            with self._lock:
                hit = self._data.get(key)
                if hit is not None and self.clock() - hit[0] < self.ttl:
                    self._data.move_to_end(key)
                    return hit[1], True
                ev = self._flights.get(key)
                if ev is None:
                    ev = self._flights[key] = threading.Event()
                    break
            if not ev.wait(max(0.0, deadline - time.monotonic())):
                raise PreviewBusy("preview in flight")
        try:
            value = compute()
            if keep(value):
                with self._lock:
                    self._data[key] = (self.clock(), value)
                    self._data.move_to_end(key)
                    while len(self._data) > self.max:
                        self._data.popitem(last=False)
            return value, False
        finally:
            with self._lock:
                self._flights.pop(key, None)
            ev.set()


class PreviewService:
    """Previews for the dashboard. `load(since, max_runs, deadline)` returns guard_replay.load_recorded's dict and
    must give up by `deadline` (time.monotonic)."""

    def __init__(self, load: Callable[[float, int, float], dict], clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self._load, self._clock, self._wall = load, clock, wall
        self.results = FlightCache(clock=clock)
        self.data = FlightCache(clock=clock, max_entries=1)
        self._slots = threading.BoundedSemaphore(MAX_PARALLEL)

    def run(self, rule: dict) -> dict:
        """The preview of a validated rule: preview()'s dict plus `cached` (without `budget_cut`). PreviewBusy when
        no replay slot frees up within WAIT_S; PreviewTimeout when the data did not load within the budget."""
        def compute() -> dict:
            if not self._slots.acquire(timeout=WAIT_S):
                raise PreviewBusy("every preview slot is busy")
            try:
                start = self._clock()
                deadline = start + BUDGET_S

                def load() -> dict:
                    try:
                        return self._load(self._wall() - WINDOW_DAYS * 86400, MAX_RUNS, deadline)
                    except Exception as e:
                        timed_out = (isinstance(e, TimeoutError) or self._clock() >= deadline - 0.1
                                     or type(e).__name__ in ("QueryCanceled", "PoolTimeout"))
                        if timed_out:
                            raise PreviewTimeout("data load ran out of time") from None
                        raise
                data, _ = self.data.get("recorded", load)
                return preview(rule, data, deadline - self._clock(), self._clock)
            finally:
                self._slots.release()
        out, cached = self.results.get(rule_key(rule), compute, keep=lambda v: not v.get("budget_cut"))
        return {**{k: v for k, v in out.items() if k != "budget_cut"}, "cached": cached}
