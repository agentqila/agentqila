"""Scope enforcement of the admin feature switches (plan 2026-11-22, E3 follow-up).

Rust decides everything (`cc-policy::feature_control`: `scope_gate`, `scope_hidden`, `narrowing_resolve`). This module only
reads the narrowing rows for the caller's workspace (and its org) and keeps them in a short-lived cache:

- TTL `TTL_S` seconds per workspace, so a switch made in another process takes effect within seconds;
- `invalidate()` after a switch or kill in THIS process makes it take effect on the next request (a kill is immediate here);
- FAIL-SAFE: when the rows cannot be read the answer is "nothing narrowed" (the feature stays as the install says, as before
  E3 follow-up) and the failure is cached for `FAIL_TTL_S` only, so a down database is not hammered and admins are never locked
  out: `/api/features` rows are core (not switchable) and the Rust gate never refuses them.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import _core

TTL_S = 5.0
FAIL_TTL_S = 2.0

_lock = threading.Lock()
_cache: dict = {}
_generation = 0


def invalidate() -> None:
    """Forget every cached narrowing (called after a switch or kill)."""
    global _generation
    with _lock:
        _generation += 1
        _cache.clear()


def narrowings(db: Any, workspace: str, shared: bool, now: Optional[Callable[[], float]] = None) -> dict:
    """The `scope_off` map for a caller in `workspace`; `{}` when it cannot be read."""
    clock = now or time.monotonic
    key = (workspace or "", bool(shared))
    with _lock:
        hit = _cache.get(key)
        gen = _generation
        if hit is not None and hit[0] > clock():
            return hit[1]
    off: dict = {}
    ttl = TTL_S
    try:
        if db is None or not hasattr(db, "feature_state_connection"):
            raise RuntimeError("no database")
        from context_compiler import catalog, feature_control as fc
        with db.feature_state_connection() as conn:
            off = fc.narrowings_for_workspace(conn, workspace or "", catalog.ORG_DEFAULT)
            conn.rollback()
    except Exception:
        off, ttl = {}, FAIL_TTL_S
    with _lock:
        if gen == _generation:  # a switch landed while we read: do not cache the stale answer
            _cache[key] = (clock() + ttl, off)
    return off


def owned(path: str) -> bool:
    """True when a switchable feature owns `path` (so the narrowings are worth reading)."""
    r = json.loads(_core.feature_scope_gate_json(json.dumps({"path": path})))
    return bool(r.get("owned") and r.get("switchable"))


def gate(path: str, scope_off: dict) -> dict:
    """The Rust decision: `{owned, refuse, status, code, feature_id, level, reason, why, see, ...}`."""
    return json.loads(_core.feature_scope_gate_json(json.dumps({"path": path, "scope_off": scope_off})))


def hidden(scope_off: dict) -> dict:
    """`{"features": [{id, level, why, nav}], "nav_hidden": [key]}` for the UI."""
    return json.loads(_core.feature_scope_hidden_json(json.dumps({"scope_off": scope_off})))
