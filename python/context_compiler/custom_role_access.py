"""The one loader of a person's custom-role assignments for the live gates (access plan C, enforcement).

Nothing here decides. It fetches FACTS (the rows of `cc_role_assignments` for the person and their active groups, joined
to the role definitions) in the shape the Rust deciders take (`Scopes.custom` of `delegated::decide`, `Subject.custom`
of `decide`); whether an assignment opens anything, under which ceiling, and that content is never included are the
core's answers.

Fail closed: any failure to load (no table, a database error, an odd row) answers `[]`, so the request is decided
without assignments (built-in grants only), never with a guess, and never raises into the request.

Caching: per request (`state.cc_custom_assignments`, when the caller passes the request's state object) and a short
process-wide TTL cache keyed by the principal id (`TTL_SECONDS`). `invalidate()` (called by custom_roles_api after an
assignment is created or removed and after a role is created, edited or deleted) empties it at once in this process;
another process sees a change within the TTL."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from context_compiler import catalog, custom_role_store

logger = logging.getLogger("context_compiler.custom_role_access")

#: How long a loaded answer is reused (seconds). Bounds the lag of a removal seen by ANOTHER process, and of a group
#: membership change in this one; an assignment or role change made in this process takes effect on the next request.
TTL_SECONDS = 3.0
_MAX_ENTRIES = 4096
STATE_ATTR = "cc_custom_assignments"

_lock = threading.Lock()
_cache: dict = {}
_view_cache: dict = {}
_generation = 0


def invalidate() -> None:
    """Forget every cached answer now (an assignment or a role changed)."""
    global _generation
    with _lock:
        _generation += 1
        _cache.clear()
        _view_cache.clear()


def _now() -> float:
    return time.monotonic()


def _fetch(conn: Any, sub: str) -> list:
    from context_compiler import workspace_store
    groups = {g[0]: g[0] for g in conn.execute(workspace_store._GROUPS_OF.format(who="%s"), (sub,)).fetchall()}
    return custom_role_store.facts_for(conn, catalog.ORG_DEFAULT, sub, groups)


def _from_db(conn: Any, sub: str) -> list:
    """The rows in the core's shape; [] on any failure (the failed statement runs in a savepoint so the caller's
    transaction stays usable)."""
    try:
        tx = getattr(conn, "transaction", None)
        if callable(tx):
            with tx():
                rows = _fetch(conn, sub)
        else:
            rows = _fetch(conn, sub)
        return [{"role": r["role"], "name": r["name"], "level": r["level"], "node": r["node"],
                 "actions": list(r["actions"])} for r in rows]
    except Exception as e:  # noqa: BLE001 - fail closed: no assignments, built-in grants only
        logger.warning("custom role assignments unreadable: %s", type(e).__name__)
        return []


def assignments_for(conn: Any, principal: dict, state: Optional[Any] = None) -> list:
    """`[{role, name, level, node, actions}]` (the core's `RoleAssignment`) of the signed-in `principal`; [] for a
    principal with none, one that is not a plain name, or when they cannot be loaded. Never raises."""
    sub = str((principal or {}).get("sub") or "")
    if not sub:
        return []
    try:
        if state is not None:
            got = getattr(state, STATE_ATTR, None)
            if isinstance(got, dict) and sub in got:
                return list(got[sub])
        with _lock:
            hit = _cache.get(sub)
            gen = _generation
        if hit is not None and _now() - hit[0] < TTL_SECONDS:
            out = hit[1]
        else:
            out = _from_db(conn, sub)
            with _lock:
                if gen == _generation:  # nothing changed while we read
                    if len(_cache) >= _MAX_ENTRIES:
                        _cache.clear()
                    _cache[sub] = (_now(), out)
        if state is not None:
            try:
                setattr(state, STATE_ATTR, {**(getattr(state, STATE_ATTR, None) or {}), sub: out})
            except Exception:  # noqa: BLE001 - a state object that refuses attributes just does not cache
                pass
        return list(out)
    except Exception as e:  # noqa: BLE001
        logger.warning("custom role assignments failed: %s", type(e).__name__)
        return []


def _view_fetch(conn: Any, sub: str) -> list:
    from context_compiler import workspace_store
    groups = {g[0]: g[0] for g in conn.execute(workspace_store._GROUPS_OF.format(who="%s"), (sub,)).fetchall()}
    return custom_role_store.view_facts_for(conn, catalog.ORG_DEFAULT, sub, groups)


def view_assignments_for(conn: Any, principal: dict) -> list:
    """`[{role, name, level, node, capabilities, legacy_actions, profile}]` of the signed-in `principal` for the role
    view (`view_resolve`), cached like `assignments_for` and emptied by `invalidate()`. [] when none or unreadable (the
    view then stays the org role's preset: fail closed to today's behaviour, never to a guess). Never raises."""
    sub = str((principal or {}).get("sub") or "")
    if not sub:
        return []
    try:
        with _lock:
            hit = _view_cache.get(sub)
            gen = _generation
        if hit is not None and _now() - hit[0] < TTL_SECONDS:
            return [dict(r) for r in hit[1]]
        try:
            tx = getattr(conn, "transaction", None)
            if callable(tx):
                with tx():
                    out = _view_fetch(conn, sub)
            else:
                out = _view_fetch(conn, sub)
        except Exception as e:  # noqa: BLE001 - a failed statement runs in a savepoint; no assignments
            logger.warning("role view assignments unreadable: %s", type(e).__name__)
            return []
        with _lock:
            if gen == _generation:
                if len(_view_cache) >= _MAX_ENTRIES:
                    _view_cache.clear()
                _view_cache[sub] = (_now(), out)
        return [dict(r) for r in out]
    except Exception as e:  # noqa: BLE001
        logger.warning("role view assignments failed: %s", type(e).__name__)
        return []
