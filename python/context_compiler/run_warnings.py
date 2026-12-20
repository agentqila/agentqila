"""Warnings & guard drill-down of a run family: the same numbers as the Runs list, grouped.

Pure: the dashboard reads the rows (server._DashboardDB.query_run_warnings) and this builds the payload of
GET /api/runs/{run_id}/warnings.

- Headline `totals.warnings` = requests with warnings: the cc_runs warned + blocked counters over the family,
  the very number of the Runs list row.
- `warnings` groups are per trace component (every component that warned or blocked, guard components
  included): each counts DISTINCT requests, computed in SQL over all rows. A request can appear in more than one
  group, so groups may add up to more than the headline. Each group lists its newest requests; the rest are
  fetched page by page (GET /api/runs/{run_id}/warnings/{component}).
- `ungrouped.warnings` = requests the counters saw that have no trace rows ("no trace rows recorded").
- Guard groups / counts come from the same view as the list's Guard column, counted in SQL; `ungrouped` guard
  counts are whatever the totals hold beyond the groups.
Content-free: component names, rule ids and versions, actions, ids, times, dollars.
"""
from __future__ import annotations

from typing import Any, Optional

#: Requests listed per group in the first payload, and per page afterwards.
ITEMS_PER_GROUP = 50
MAX_PAGE = 200


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)


def warning_items(rows: list) -> list:
    """rows: (request_id, turn_seq, run_id, created_at, actions) -> items."""
    return [{"request_id": str(q) if q else None, "turn_seq": int(t) if t is not None else None,
             "run_id": str(r) if r else None, "time": _iso(at), "action": "/".join(sorted(a or []))}
            for q, t, r, at, a in rows or ()]


def build_warnings(run_id: str, totals: dict, warning_groups: list, trace_matched: int, guard_groups: list,
                   guard_events: list, truncated: bool = False) -> dict:
    """warning_groups: (component, requests, warned_requests, blocked_requests, item rows) per component;
    trace_matched: distinct (request, action) pairs the trace holds for the non-guard components (what the
    counters count); guard_groups: (rule_id, rule_version, action, count, usd); guard_events: newest guard rows
    (rule_id, rule_version, action, request_id, turn_seq, run_id, created_at, usd) for the item lists."""
    t = {k: int(totals.get(k) or 0) for k in ("warnings", "guard_warnings", "guard_blocks")}
    warnings = [{"component": str(c), "requests": int(n), "warned": int(w), "blocked": int(b), "items": warning_items(items)}
                for c, n, w, b, items in sorted(warning_groups or (), key=lambda g: -g[1])]
    events: dict = {}
    for rule, ver, action, req, turn, rid, at, usd in guard_events or ():
        events.setdefault((str(rule), int(ver or 0), str(action)), []).append(
            {"time": _iso(at), "turn_seq": int(turn) if turn is not None else None, "request_id": str(req) if req else None,
             "run_id": str(rid) if rid else None, "action": str(action), "rule_version": int(ver or 0),
             "usd": round(float(usd or 0.0), 6)})
    guard = []
    for rule, ver, action, n, usd in sorted(guard_groups or (), key=lambda g: -g[3]):
        key = (str(rule), int(ver or 0), str(action))
        guard.append({"rule_id": key[0], "rule_version": key[1], "action": key[2], "count": int(n),
                      "usd": round(float(usd or 0.0), 6), "items": events.get(key, [])[:ITEMS_PER_GROUP]})
    seen_gw = sum(g["count"] for g in guard if g["action"] == "warn")
    seen_gb = sum(g["count"] for g in guard if g["action"] == "block")
    return {"run_id": run_id, "totals": t, "warnings": warnings, "guard": guard,
            "ungrouped": {"warnings": max(t["warnings"] - int(trace_matched), 0),
                          "guard_warnings": max(t["guard_warnings"] - seen_gw, 0),
                          "guard_blocks": max(t["guard_blocks"] - seen_gb, 0)},
            "truncated": bool(truncated)}
