"""Runs operations queue (ops slice O3): read the rows the run-state reducer needs and hand them to the core.

Thin: SQL and row shaping only; facts, states, thresholds, views and sort order are Rust (`cc_runstate`, bound as
`_core.runstate_ops`). Thresholds are the stuck-alert settings of the workspace, so a run shown as possibly stalled is one
the stuck alerts would raise. No schema change; no content (no title, prompt or command): ids, kinds, validated tool
names and times only.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

#: The candidates: roots whose family (the root and its direct children) has a span opened in this window and still open.
OPEN_WINDOW_H = 24
ROOTS_LIMIT = 500
SPANS_LIMIT = 20_000
A2A_LIMIT = 5_000
VIEWS = ("needs-me", "waiting", "stalled", "all")
NOTE = ("states come from proxy rows (inferred) and explicit A2A task states (observed); the proxy sees requests, not "
        "process exits, so 'possibly stalled' is a quiet signal with its threshold shown, not a verdict")
UNAVAILABLE = "run states need a newer core build (context_compiler._core.runstate_ops is missing)"


def _ms(ts) -> Optional[int]:
    return None if ts is None else int(round(ts.timestamp() * 1000))


def empty(view: str, note: str = NOTE) -> dict:
    """The honest empty answer (nothing visible, or the core cannot assess)."""
    return {"view": view, "counts": {v: 0 for v in VIEWS}, "rows": [], "truncated": False, "note": note}


def _guard(alias: str, shared: bool) -> str:
    """Shared mode: leave out a run attributed to a workspace outside the run set (ops_wss: one workspace, or the
    workspaces of a department or org level; the guard of /api/runs/running)."""
    return (f" AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = {alias}.run_id "
            "AND w.workspace_id <> ALL(%(ops_wss)s::text[]))") if shared else ""


def candidates_sql(shared: bool, pick: str, vis: str, events: bool = False) -> str:
    """Roots with an open span opened in the window, or (with `events`, cc_run_events present) a host-reported fact
    received in the window."""
    ev = (f"""
    UNION SELECT COALESCE(f.parent_run_id, f.run_id) FROM cc_run_events e JOIN cc_runs f ON f.run_id = e.run_id
    WHERE e.received_at >= %(ops_since)s{' AND e.workspace_id = ANY(%(ops_wss)s::text[])' if shared else ''}{_guard('f', shared)}"""
          if events else "")
    return f"""SELECT r.run_id, r.client FROM cc_runs r
WHERE r.parent_run_id IS NULL AND r.run_id IN (
    SELECT COALESCE(f.parent_run_id, f.run_id) FROM cc_spans s JOIN cc_runs f ON f.run_id = s.run_id
    WHERE s.end_time IS NULL AND s.run_id IS NOT NULL AND s.start_time >= %(ops_since)s{_guard('f', shared)}{ev})
{pick}{vis} ORDER BY r.started_at DESC, r.run_id LIMIT {ROOTS_LIMIT + 1}"""


#: Host facts read per family (newest first; the reducer orders them).
EVENTS_LIMIT = 20_000


def events_sql(shared: bool) -> str:
    """Host/SDK facts (cc_run_events) of the root runs themselves, in the window (a child's facts describe the child)."""
    ws = " AND e.workspace_id = ANY(%(ops_wss)s::text[])" if shared else ""
    return f"""SELECT e.run_id, e.fact FROM cc_run_events e
WHERE e.run_id = ANY(%(ids)s::uuid[]) AND e.ts >= %(ops_since)s{ws}
ORDER BY e.ts DESC LIMIT {EVENTS_LIMIT}"""


def spans_sql(shared: bool) -> str:
    """Open spans of the families, and each family's newest closed span (enough for the reducer: an open turn, the
    tools in flight, the last tool result). Turns are `run` spans with a turn number; tool spans by kind."""
    return f"""WITH fam AS (SELECT x.run_id, COALESCE(x.parent_run_id, x.run_id) AS root FROM cc_runs x
                 WHERE (x.run_id = ANY(%(ids)s::uuid[]) OR x.parent_run_id = ANY(%(ids)s::uuid[])){_guard('x', shared)}),
sp AS (SELECT fam.root, s.span_id, s.kind, s.name, s.start_time, s.end_time FROM cc_spans s JOIN fam ON fam.run_id = s.run_id
       WHERE (s.kind = 'tool' OR (s.kind = 'run' AND s.turn_seq IS NOT NULL)) AND s.start_time >= %(ops_since)s)
(SELECT root, span_id, kind, name, start_time, end_time FROM sp WHERE end_time IS NULL LIMIT {SPANS_LIMIT})
UNION ALL
(SELECT DISTINCT ON (root) root, span_id, kind, name, start_time, end_time FROM sp WHERE end_time IS NOT NULL
 ORDER BY root, end_time DESC)"""


def usage_sql(shared: bool) -> str:
    """The newest usage row (a reply landed) per family."""
    return f"""SELECT COALESCE(x.parent_run_id, x.run_id), MAX(u.created_at) FROM cc_llm_usage u JOIN cc_runs x ON x.run_id = u.run_id
WHERE (x.run_id = ANY(%(ids)s::uuid[]) OR x.parent_run_id = ANY(%(ids)s::uuid[])) AND u.created_at >= %(ops_since)s{_guard('x', shared)}
GROUP BY 1"""


def a2a_sql(shared: bool) -> str:
    ws = " AND t.workspace_id = ANY(%(ops_wss)s::text[])" if shared else ""
    return f"""SELECT t.task_id, t.state, t.caller_run_id, t.task_run_id, t.created_at, t.updated_at FROM cc_a2a_tasks t
WHERE (t.caller_run_id = ANY(%(ids)s::uuid[]) OR t.task_run_id = ANY(%(ids)s::uuid[])){ws}
ORDER BY t.updated_at DESC LIMIT {A2A_LIMIT}"""


#: The keys every `cc/run-state-event/v1` fact carries (the core's required fields). One stored row without them would
#: make the core refuse the whole queue (the answer for every caller whose run set holds that run would be a 503).
_FACT_KEYS = frozenset({"kind", "source", "seq", "ts", "basis"})


def shape(ids: list, spans: list, usage: list, a2a: list, name_ok, events: Optional[list] = None) -> list:
    """Rows -> the core's RunRows per root (input order kept). `events`: (run_id, fact) of cc_run_events."""
    runs = {rid: {"run_id": rid, "spans": [], "usage": [], "a2a": [], "facts": []} for rid in ids}
    for rid, fact in events or []:
        r = runs.get(str(rid))
        if r is not None and isinstance(fact, dict) and _FACT_KEYS <= fact.keys():  # a row the ingest never wrote is not a fact
            if fact.get("tool") and not name_ok(str(fact["tool"])):
                fact = {k: v for k, v in fact.items() if k != "tool"}
            r["facts"].append({**fact, "run_id": str(rid)})
    for root, span_id, kind, name, start, end in spans:
        r = runs.get(str(root))
        if r is not None and start is not None:
            r["spans"].append({"span_id": str(span_id), "kind": "tool" if kind == "tool" else "turn",
                               "name": str(name) if name and name_ok(str(name)) else "",
                               "started_ms": _ms(start), "ended_ms": _ms(end)})
    for root, last in usage:
        r = runs.get(str(root))
        if r is not None and last is not None:
            r["usage"].append({"ts_ms": _ms(last)})
    for task_id, state, caller, task_run, created, updated in a2a:
        for rid, role in ((caller, "caller"), (task_run, "task")):
            r = runs.get(str(rid)) if rid else None
            if r is not None:
                r["a2a"].append({"task_id": str(task_id), "state": str(state or ""), "role": role,
                                 "created_ms": _ms(created), "updated_ms": _ms(updated or created)})
    return [runs[i] for i in ids]


def assess(core, runs: list, settings: Optional[dict], view: str, now: Optional[datetime] = None) -> dict:
    """The core's queue for `view` (rows of the view, counts of every view)."""
    now = now or datetime.now(timezone.utc)
    if not hasattr(core, "runstate_ops"):
        return empty(view, UNAVAILABLE)
    return json.loads(core.runstate_ops(json.dumps({"now_ms": _ms(now), "settings": settings, "runs": runs,
                                                    "view": view})))


def since(now: datetime) -> datetime:
    return now - timedelta(hours=OPEN_WINDOW_H)
