"""The dashboard's read cache: single flight, stale-while-revalidate, a size bound, invalidation on writes.

The rules (key, freshness class, `as_of`) are Rust (`cc-analytics` readcache, through `_core`); this module only stores
values, runs the computation once per key at a time and calls them. A read whose key cannot be built BYPASSES the
cache (tenant isolation is never weakened): `parts_for` returns None and `ReadCache.get` computes directly.

Errors are never cached as success: a failure is remembered for a few seconds as a failure (callers fail fast, or get
the last good value if it is still young enough), never as a value.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.dashboard.read_cache")

#: Entries kept (least recently used leave first).
MAX_ENTRIES = 256
#: A value older than this is never served, stale or not (plan: stale cap 10 min).
STALE_MAX_S = 600.0
#: How long a failure is remembered as a failure (plan R3 allows up to 5 s). Default 0: an error is never cached, the
#: next call tries again (single flight still makes concurrent callers share one attempt). The entry keeps the last
#: good value, which is served (stale) while the read fails.
FAIL_TTL_S = 0.0
#: How long a caller waits for the computation another caller is running.
FLIGHT_WAIT_S = 120.0


def _core():
    from context_compiler import _core
    return _core


class _Entry:
    __slots__ = ("at", "value", "exc", "good", "good_at", "ttl", "swr")

    def __init__(self, at, value, exc, good, good_at, ttl, swr):
        self.at, self.value, self.exc, self.good, self.good_at, self.ttl, self.swr = at, value, exc, good, good_at, ttl, swr


class _Flight:
    def __init__(self):
        self.event = threading.Event()
        self.value: Any = None
        self.exc: Optional[BaseException] = None
        self.stale = False


class ReadCache:
    def __init__(self, max_entries: int = MAX_ENTRIES, clock: Callable[[], float] = time.monotonic):
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, _Entry]" = OrderedDict()
        self._flights: dict = {}
        self._gen = 0
        self.stats = {"hit": 0, "stale": 0, "miss": 0, "bypass": 0, "shared": 0, "failed": 0}

    # ── public ──────────────────────────────────────────────────────────────
    def get(self, parts: Optional[dict], ttl_s: float, compute: Callable[[], Any], *, swr_s: float = 0.0,
            stale_max_s: float = STALE_MAX_S, fail_ttl_s: float = FAIL_TTL_S):
        """The value of `compute()` for the key of `parts`, from the cache when fresh. `parts` None, or a key the core
        cannot build, bypasses the cache (compute runs, nothing is stored)."""
        key = None if parts is None else _core().readcache_key(json.dumps(parts))
        if key is None:
            self.stats["bypass"] += 1
            return compute()
        rules = (int(ttl_s * 1000), int(swr_s * 1000), int(stale_max_s * 1000), int(fail_ttl_s * 1000))
        refresh, fl, value = False, None, None
        with self._lock:
            e = self._entries.get(key)
            if e is not None:
                now = self._clock()
                cls = _core().readcache_classify(int((now - e.at) * 1000), e.exc is not None, *rules)
                if cls == "fresh":
                    self._entries.move_to_end(key)
                    self.stats["hit"] += 1
                    return e.value
                if cls == "stale":
                    self._entries.move_to_end(key)
                    self.stats["stale"] += 1
                    refresh = key not in self._flights
                    if refresh:
                        self._flights[key] = _Flight()
                        fl = self._flights[key]
                    value = e.value
                elif cls == "failed":
                    self.stats["failed"] += 1
                    good = self._good(e, now, rules)
                    if good is not _NONE:
                        return good
                    raise e.exc  # type: ignore[misc]
        if refresh:
            threading.Thread(target=self._lead, args=(key, fl, compute, rules, True), daemon=True,
                             name="read-cache-refresh").start()
            return value
        return self._single_flight(key, compute, rules)

    def invalidate(self, route: Optional[str] = None) -> int:
        """Drop every entry (or those of `route`, any query and scope) and keep results of reads that started before
        from being stored. Returns the entries dropped."""
        with self._lock:
            self._gen += 1
            if route is None:
                n = len(self._entries)
                self._entries.clear()
                return n
            prefix = _core().readcache_route_prefix(route)
            drop = [k for k in self._entries if k.startswith(prefix)]
            for k in drop:
                del self._entries[k]
            return len(drop)

    def __len__(self) -> int:
        return len(self._entries)

    # ── internals ───────────────────────────────────────────────────────────
    def _good(self, e: _Entry, now: float, rules) -> Any:
        """The last good value if still young enough, else _NONE."""
        if e.good_at is None:
            return _NONE
        if _core().readcache_may_serve_last_good(int((now - e.good_at) * 1000), rules[2]):
            return e.good
        return _NONE

    def _single_flight(self, key: str, compute, rules):
        with self._lock:
            fl = self._flights.get(key)
            leader = fl is None
            if leader:
                fl = self._flights[key] = _Flight()
                self.stats["miss"] += 1
            else:
                self.stats["shared"] += 1
        if leader:
            return self._lead(key, fl, compute, rules, False)
        if not fl.event.wait(FLIGHT_WAIT_S):
            raise TimeoutError("the same read is still running")
        if fl.exc is not None:
            raise fl.exc
        return fl.value

    def _lead(self, key: str, fl: _Flight, compute, rules, background: bool):
        with self._lock:
            gen = self._gen
        try:
            try:
                value = compute()
            except BaseException as exc:  # noqa: BLE001 - recorded, then re-raised to every waiter
                if background:
                    logger.warning("background refresh failed: %s", type(exc).__name__)
                with self._lock:
                    old = self._entries.get(key)
                    good, good_at = (old.good, old.good_at) if old and old.exc is not None else (
                        (old.value, old.at) if old else (None, None))
                    if gen == self._gen:
                        self._store(key, _Entry(self._clock(), None, exc, good, good_at, rules[0] / 1000, rules[1] / 1000))
                    served = _NONE
                    if old is not None and good_at is not None and not background:
                        served = self._good(_Entry(0, None, None, good, good_at, 0, 0), self._clock(), rules)
                if served is not _NONE:
                    fl.value = served
                    return served
                fl.exc = exc
                if background:
                    return None
                raise
            with self._lock:
                if gen == self._gen:
                    now = self._clock()
                    self._store(key, _Entry(now, value, None, value, now, rules[0] / 1000, rules[1] / 1000))
            fl.value = value
            return value
        finally:
            with self._lock:
                self._flights.pop(key, None)
            fl.event.set()

    def _store(self, key: str, e: _Entry) -> None:
        """Insert under the lock; drop entries whose last good value is past the stale cap (it is kept that long to serve while a read fails), then the oldest ones."""
        self._entries[key] = e
        self._entries.move_to_end(key)
        now = self._clock()
        for k in [k for k, v in self._entries.items()
                  if k != key and (now - (v.good_at if v.good_at is not None else v.at)) >= STALE_MAX_S]:
            del self._entries[k]
            return len(drop)

    def __len__(self) -> int:
        return len(self._entries)

    # ── internals ───────────────────────────────────────────────────────────
    def _good(self, e: _Entry, now: float, rules) -> Any:
        """The last good value if still young enough, else _NONE."""
        if e.good_at is None:
            return _NONE
        if _core().readcache_may_serve_last_good(int((now - e.good_at) * 1000), rules[2]):
            return e.good
        return _NONE

    def _single_flight(self, key: str, compute, rules):
        with self._lock:
            fl = self._flights.get(key)
            leader = fl is None
            if leader:
                fl = self._flights[key] = _Flight()
                self.stats["miss"] += 1
            else:
                self.stats["shared"] += 1
        if leader:
            return self._lead(key, fl, compute, rules, False)
        if not fl.event.wait(FLIGHT_WAIT_S):
            raise TimeoutError("the same read is still running")
        if fl.exc is not None:
            raise fl.exc
        return fl.value

    def _lead(self, key: str, fl: _Flight, compute, rules, background: bool):
        with self._lock:
            gen = self._gen
        try:
            try:
                value = compute()
            except BaseException as exc:  # noqa: BLE001 - recorded, then re-raised to every waiter
                if background:
                    logger.warning("background refresh failed: %s", type(exc).__name__)
                with self._lock:
                    old = self._entries.get(key)
                    good, good_at = (old.good, old.good_at) if old and old.exc is not None else (
                        (old.value, old.at) if old else (None, None))
                    if gen == self._gen:
                        self._store(key, _Entry(self._clock(), None, exc, good, good_at, rules[0] / 1000, rules[1] / 1000))
                    served = _NONE
                    if old is not None and good_at is not None and not background:
                        served = self._good(_Entry(0, None, None, good, good_at, 0, 0), self._clock(), rules)
                if served is not _NONE:
                    fl.value = served
                    return served
                fl.exc = exc
                if background:
                    return None
                raise
            with self._lock:
                if gen == self._gen:
                    now = self._clock()
                    self._store(key, _Entry(now, value, None, value, now, rules[0] / 1000, rules[1] / 1000))
            fl.value = value
            return value
        finally:
            with self._lock:
                self._flights.pop(key, None)
            fl.event.set()

    def _store(self, key: str, e: _Entry) -> None:
        """Insert under the lock; drop entries whose last good value is past the stale cap (it is kept that long to serve while a read fails), then the oldest ones."""
        self._entries[key] = e
        self._entries.move_to_end(key)
        now = self._clock()
        for k in [k for k, v in self._entries.items()
                  if k != key and (now - v.at) >= (0 if v.exc is not None and not v.good_at else v.ttl + v.swr if v.exc is None else v.ttl + v.swr)
                  ]:
            del self._entries[k]
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)


_NONE = object()


def run_set_digest(f: Optional[dict]) -> str:
    """Digest naming the run set a workspace filter selects (workspace, namespaces, org-wide flag, run ids)."""
    if f is None:
        return ""
    ns = ",".join(sorted(f.get("namespaces") or ()))
    ids = ",".join(sorted(f.get("run_ids") or ()))
    sets = ",".join(sorted(f.get("workspaces") or ())) if f.get("workspaces") is not None else "-"  # a level's set
    raw = "|".join((str(f.get("workspace", "")), ns, str(int(bool(f.get("org_wide")))), ids, sets, str(f.get("owner") or "")))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def parts_for(mode: str, route: str, query: dict, f: Optional[dict] = None, *, org_only: bool = False,
              scope: Optional[dict] = None, org: Optional[str] = None) -> Optional[dict]:
    """Key parts of the current request, or None (bypass) when any part cannot be built.

    `f` is the run-set filter of a workspace-scoped read (None for an org-wide read). `org_only` marks a route that
    must be org-admin-only in shared mode (safety, lineage, compliance, data handled): in shared mode it is cached
    only for an org-wide principal, and bypasses otherwise, so its unfiltered key can never serve a workspace member.
    """
    from context_compiler import catalog
    from context_compiler.dashboard import scope as scope_mod
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    perm = ROUTE_PERMISSIONS.get(("GET", route))
    s = scope if scope is not None else scope_mod.current_scope()
    org = org or catalog.ORG_DEFAULT
    base = {"route": route, "query": sorted((str(k), str(v)) for k, v in query.items() if v not in (None, "")),
            "mode": mode, "permission": perm, "org": org}
    if mode == "local":
        # no guard scope, or the local one (all): the single user sees everything, the workspace is ws_default
        if s is not None and not s.get("all"):
            return None
        # a read narrowed to some runs (a run or a session was named) is its own entry: its answer must never be served to
        # the unscoped read of the same route and range, or the other way round
        narrowed = {"run_set": run_set_digest(f)} if f and f.get("run_ids") else {}
        return {**base, "scope": "all", "workspace": scope_mod.WS_DEFAULT, **narrowed}
    if mode != "shared" or s is None or s.get("all"):
        return None
    ws = (s.get("workspace") or (f or {}).get("workspace") or "")
    if f is None:
        if s.get("org_wide") is not True:
            return None
        return {**base, "scope": "org", "workspace": ws or scope_mod.WS_DEFAULT}
    if org_only:
        return None
    return {**base, "scope": "workspace", "workspace": ws, "run_set": run_set_digest(f)}


class InvalidateOnWrite:
    """ASGI middleware: a successful write (anything but GET/HEAD/OPTIONS) to /api drops the cached reads, except the
    ingest and sign-in paths, which change no page. Cheap and conservative: a write that matters never leaves a stale
    page behind."""
    SKIP = ("/api/push", "/api/auth/", "/api/events", "/v1/", "/oauth/", "/scim/", "/api/runtime/")

    def __init__(self, app, cache_of: Callable[[], Optional[ReadCache]]):
        self.app = app
        self._cache_of = cache_of

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS") \
                or not scope["path"].startswith("/api") or scope["path"].startswith(self.SKIP):
            return await self.app(scope, receive, send)

        async def wrapped(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                c = self._cache_of()
                if c is not None:
                    c.invalidate()
            await send(message)
        return await self.app(scope, receive, wrapped)
