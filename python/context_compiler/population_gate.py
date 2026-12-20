"""Population gate (S9): workspace-level aggregate routes in an `aggregate_only` workspace with fewer people than the
minimum group size. Those routes have no person grouping, so the group floor on breakdowns never touches them; a very
small team would read its own totals through them. One rule, applied by `dashboard.scope.ScopeGuard`:

* the people of a workspace are counted as `group_floor_wire` counts them: distinct stored principals (pseudonyms) of
  root runs, only rows attributed inside the current pseudonymous interval (`person_cond`), per (UTC day, workspace)
  bucket, the MAXIMUM over buckets of the last `WINDOW_DAYS` days (a lower bound of the real distinct count);
* whether that population is below the minimum is the Rust group floor's decision (`privacy_stage.floor_rows` with one
  group: `suppressed_all`), not a comparison here;
* any error counts as below the minimum (fail closed);
* below the minimum: a BLANK route answers 200 with its own JSON shape blanked (numbers and strings null, lists empty,
  a `population_floor` marker) so a dashboard still renders; a DENY route answers 403 `aggregate_only_population`;
* custodians are exempt (as the aggregate-only gate); every other mode is untouched (the gate is never consulted).

Limit: the count is the busiest day of the last 30 days. A route read over a narrower window may cover fewer people
than that day; the gate guarantees only that the workspace has at least the minimum distinct people on one day.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from context_compiler import group_floor_wire, privacy_stage

logger = logging.getLogger(__name__)

WINDOW_DAYS = 30
CACHE_TTL_S = 60.0
ERROR = "aggregate_only_population"

#: Dashboard tiles that must render: blanked body (200).
BLANK_ROUTES = ("/api/stats", "/api/safety", "/api/proxy-ops", "/api/guard/stops", "/api/alerts/stuck")
#: Pure analytics: 403 `aggregate_only_population`.
DENY_ROUTES = ("/api/moderation", "/api/context-analytics", "/api/eval/production", "/api/prompt-effectiveness",
               "/api/prompt-scores", "/api/rules/analytics", "/api/rules/firings")
# /api/runs/ops, /api/runs/running, /api/runs/stale and /api/evaluation were on the S9 residual list but are already
# refused by the aggregate-only gate (`/api/runs/*`, `/api/evaluation`): nothing to add.

_cache: dict = {}
_lock = threading.Lock()


def routes() -> tuple:
    return BLANK_ROUTES + DENY_ROUTES


def family(hit: Optional[tuple]) -> Optional[str]:
    """'blank', 'deny' or None for a route_for hit."""
    if not hit or hit[0] != "GET":
        return None
    if hit[1] in BLANK_ROUTES:
        return "blank"
    if hit[1] in DENY_ROUTES:
        return "deny"
    return None


def count_people(conn: Any, workspace: str) -> int:
    """The busiest (day, workspace) bucket's distinct people of `workspace` in the last WINDOW_DAYS days."""
    cond, params = group_floor_wire.person_cond(conn)
    sql = (f"SELECT {group_floor_wire.DAY_SQL} AS day, COUNT(DISTINCT rw.principal_id) FROM cc_run_workspaces rw "
           f"WHERE rw.workspace_id = %(pg_ws)s AND rw.attributed_at >= now() - make_interval(days => %(pg_days)s) "
           f"AND {cond} GROUP BY 1")
    rows = conn.execute(sql, {**params, "pg_ws": workspace, "pg_days": WINDOW_DAYS}).fetchall()
    return max((int(r[1]) for r in rows), default=0)


def below_floor(people: int, min_group_size: int) -> bool:
    """The Rust group floor's answer for one group of `people`: hidden (True) or shown."""
    res = privacy_stage.floor_rows([{"key": "workspace", "people": int(people), "values": {}, "parent": None}],
                                   int(min_group_size))
    return bool(res.get("suppressed_all")) or not res.get("rows")


def is_below(get_db: Any, workspace: str, now: Optional[float] = None) -> bool:
    """Whether `workspace` (known aggregate_only) is below its minimum. Cached CACHE_TTL_S; any error is True."""
    now = time.monotonic() if now is None else now
    with _lock:
        hit = _cache.get(workspace)
        if hit and now - hit[0] < CACHE_TTL_S:
            return hit[1]
    try:
        db = get_db()
        if db is None:
            return True
        with db._pool.connection() as conn:
            minimum = int(privacy_stage.of(conn, workspace).min_group_size)
            people = count_people(conn, workspace)
            conn.rollback()
        out = below_floor(people, minimum)
    except Exception as e:  # noqa: BLE001 - fail closed, not cached
        logger.warning("population gate failed: %s", type(e).__name__)
        return True
    with _lock:
        _cache[workspace] = (now, out)
    return out


def _reset_for_tests() -> None:
    with _lock:
        _cache.clear()


def blank(value: Any) -> Any:
    """`value` with its shape kept and every figure removed: numbers and strings null (a string may name a run or a
    client), lists empty, booleans kept (flags such as read_only)."""
    if isinstance(value, dict):
        return {k: blank(v) for k, v in value.items()}
    if isinstance(value, list):
        return []
    if isinstance(value, bool):
        return value
    return None


def blank_body(payload: Any) -> Any:
    out = blank(payload)
    if isinstance(out, dict):
        out["population_floor"] = {"blanked": True, "reason": ERROR}
    return out
