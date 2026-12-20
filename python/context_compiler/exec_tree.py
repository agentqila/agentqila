"""Thin wrapper over the Rust execution-tree reducer (`cc_analytics::exec_tree`, through `_core.exec_tree`): load the
stored `exec` lifecycle events of one run (plus the usage and policy rows they link to), hand them over as JSON, return
the reduced tree. Python only loads, filters and pages; folding, statuses, coverage and rollups are Rust. The figures
are structure only (ids, enums, counts, costs, times), never content. An old core without the symbol makes every caller
answer `UNAVAILABLE` (never an exception)."""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

SCHEMA = "cc/exec-tree/v1"
UNAVAILABLE = {"available": False,
               "reason": "execution analytics need a newer core build (context_compiler._core.exec_tree is missing)"}
#: Most events one read loads; a longer run is reduced from its first EVENTS_MAX and says so (`truncated`).
EVENTS_MAX = 100_000
PAGE_DEFAULT = 200
PAGE_MAX = 1000
#: What a response states about its cost figures (usage is joined from the run's own model_call events).
COST_NOTE = ("cost is counted once per physical model call (request_id) from the workspace's own charge rows; a call "
             "without a priced charge is unknown, never zero")


def _fn():
    try:
        from context_compiler import _core
    except Exception:
        return None
    return getattr(_core, "exec_tree", None)


def available() -> bool:
    return _fn() is not None


def run_key(workspace: str, run_id: str) -> str:
    """The cc_runs UUID of `run_id`, which may already be that UUID or the embedded record's own run id."""
    try:
        return str(uuid.UUID(run_id))
    except (ValueError, AttributeError, TypeError):
        from context_compiler.runtime_api import run_uuid
        return run_uuid(workspace, run_id)


def _events(conn: Any, workspace: str, run: str) -> tuple:
    rows = conn.execute(
        """SELECT event_id, (extract(epoch FROM ts) * 1000)::bigint, exec_id, type, phase, parent_exec_id, links, label,
                  op_id, attempt, fact
           FROM cc_exec_events WHERE workspace_id = %s AND run_id = %s::uuid ORDER BY ts, event_id LIMIT %s""",
        (workspace, run, EVENTS_MAX + 1)).fetchall()
    out = []
    for eid, ts, xid, ty, phase, parent, links, label, op, attempt, fact in rows[:EVENTS_MAX]:
        ev = {**(fact or {}), "event_id": eid, "ts": int(ts), "exec_id": xid, "type": ty, "phase": phase}
        for k, v in (("parent_exec_id", parent), ("label", label), ("op_id", op), ("attempt", attempt)):
            if v is not None:
                ev[k] = v
        if links:
            ev["links"] = list(links)
        out.append(ev)
    return out, len(rows) > EVENTS_MAX


def _usage(conn: Any, workspace: str, events: list) -> list:
    """One usage row per distinct physical call named by a model_call event, from this workspace's charge rows."""
    calls: dict = {}
    for e in events:
        if e["type"] == "model_call" and e.get("request_id") and e["request_id"] not in calls:
            calls[e["request_id"]] = e["exec_id"]
    if not calls:
        return []
    charged = {r[0]: r for r in conn.execute(
        """SELECT request_id, micros, input_tokens, output_tokens FROM cc_runtime_charges
           WHERE workspace_id = %s AND request_id = ANY(%s)""", (workspace, list(calls))).fetchall()}
    rows = []
    for rid, xid in calls.items():
        c = charged.get(rid)
        rows.append({"request_id": rid, "exec_id": xid, "cost_usd": c[1] / 1_000_000, "input_tokens": int(c[2]),
                     "output_tokens": int(c[3]), "cost_basis": "measured"} if c else
                    {"request_id": rid, "exec_id": xid, "cost_basis": "unknown"})
    return rows


def _decisions(conn: Any, workspace: str, events: list) -> list:
    """The stored outcome (withheld or refused) of each tool_decision an execution names; an allowed call stores none."""
    from context_compiler.runtime_api import request_uuid
    by_uuid = {request_uuid(workspace, e["policy_request_id"]): e["policy_request_id"]
               for e in events if e.get("policy_request_id")}
    if not by_uuid:
        return []
    rows = conn.execute(
        "SELECT request_id::text, outcome FROM cc_tool_access_decisions WHERE workspace_id = %s "
        "AND request_id = ANY(%s::uuid[])", (workspace, list(by_uuid))).fetchall()
    return [{"request_id": by_uuid[r[0]], "outcome": r[1]} for r in rows if r[0] in by_uuid]


def _reduce(fn: Any, conn: Any, workspace: str, run: str) -> tuple:
    events, truncated = _events(conn, workspace, run)
    return json.loads(fn(json.dumps({"events": events, "usage": _usage(conn, workspace, events),
                                     "decisions": _decisions(conn, workspace, events)}))), truncated


def fn_json(fn: Any, payload: dict) -> dict:
    return json.loads(fn(json.dumps(payload)))


def summary(conn: Any, workspace: str, run_id: str) -> dict:
    """The five figures the run detail and delegation answers carry as `execution_summary`. A run with no execution
    events (or a core without the reducer) says so: zero nodes and no coverage ratio, never an invented 1.0."""
    empty = {"nodes": 0, "failed": 0, "recovered_failures": 0, "approvals_pending": 0, "coverage_ratio": None}
    fn = _fn()
    if fn is None:
        return {**empty, "available": False}
    run = run_key(workspace, run_id)
    if not conn.execute("SELECT 1 FROM cc_exec_events WHERE workspace_id = %s AND run_id = %s::uuid LIMIT 1",
                        (workspace, run)).fetchone():
        return {**empty, "available": True}
    reduced, _ = _reduce(fn, conn, workspace, run)
    nodes = reduced["nodes"]
    return {"available": True, "nodes": reduced["coverage"]["nodes"],
            "failed": sum(1 for n in nodes if n["status"] in ("failed", "timed_out")),
            "recovered_failures": reduced["rollup"]["recovered_failures"],
            "approvals_pending": sum(1 for n in nodes if n["type"] == "approval" and not n["terminal"]),
            "coverage_ratio": reduced["coverage"]["ratio"]}


def _approval_matches(node: dict, want: str) -> bool:
    """An approval filter matches the node's DECISION (requested|approved|rejected|expired), not any phase in its history:
    a rejected approval that was later resumed is `rejected`, not `resumed`. `waiting` is the paused status; `resumed`
    the flag that a resumption was seen. `waiting` also matches the workflow / agent segment that is still paused (its
    own status is `waiting`: nothing recorded answers its approval); a segment whose approvals were resumed is
    `paused_resumed` and no longer matches."""
    if want == "waiting" and node["status"] == "waiting" and not node.get("terminal"):
        return True
    if node["type"] != "approval":
        return False
    if want == "waiting":
        return False
    if want == "resumed":
        return bool(node.get("resumed"))
    return node.get("decision") == want


def _keep(node: dict, status: Optional[str], type: Optional[str], tool: Optional[str],
          approval: Optional[str], retries: Optional[str] = None) -> bool:
    if type and node["type"] != type:
        return False
    if tool and node.get("tool") != tool:
        return False
    # A recovered tool failure still matches status=failed: some attempt of the node failed (D2).
    if status and status != node["status"] and not any(a["status"] == status for a in node.get("attempts") or []):
        return False
    if approval and not _approval_matches(node, approval):
        return False
    # retries=yes: more than one attempt, or a failure that was recovered; retries=recovered: only the latter.
    if retries == "yes" and not (len(node.get("attempts") or []) > 1 or node.get("recovered_failure")):
        return False
    if retries == "recovered" and not node.get("recovered_failure"):
        return False
    return True


def tree(conn: Any, workspace: str, run_id: str, *, status: Optional[str] = None, type: Optional[str] = None,
         tool: Optional[str] = None, approval: Optional[str] = None, retries: Optional[str] = None,
         limit: int = PAGE_DEFAULT, cursor: Optional[str] = None, family: Optional[list] = None) -> dict:
    """The execution tree of one run in `workspace`, `cc/exec-tree/v1`. Filters narrow `nodes` (and the `edges` into
    them); `coverage`, `rollup` and `cost_basis` always describe the whole run. `cursor` is the `page.next` of the
    previous page; every matching node appears on exactly one page. `family`: the run ids of the run's scope (or a
    callable returning them) for the proxy partial view of a run with no embedded events (see exec_proxy.build)."""
    fn = _fn()
    if fn is None:
        return dict(UNAVAILABLE)
    run = run_key(workspace, run_id)
    reduced, truncated = _reduce(fn, conn, workspace, run)
    source, extra = ("embedded" if reduced["coverage"]["nodes"] else "none"), {}
    if source == "none":  # no embedded records: a proxy-served run gets the partial view built from proxy facts
        from context_compiler import exec_proxy
        px = exec_proxy.build(conn, workspace, run, family() if callable(family) else family)
        if px:
            reduced, truncated, source, extra = fn_json(fn, px["input"]), px["truncated"], exec_proxy.SOURCE, px["meta"]
            reduced["coverage"]["partial_reason"] = extra["partial_reason"]
    nodes = [n for n in reduced["nodes"] if _keep(n, status, type, tool, approval, retries)]
    try:
        start = max(0, int(cursor)) if cursor else 0
    except ValueError:
        start = 0
    size = max(1, min(int(limit), PAGE_MAX))
    page = nodes[start:start + size]
    for n in page:  # the dashboard words a node's figures by `cost_basis` (the basis of its rollup)
        n.setdefault("cost_basis", n["rollup_usage"]["cost_basis"])
    ids = {n["exec_id"] for n in page}
    nxt = str(start + size) if start + size < len(nodes) else None
    return {"schema": SCHEMA, "available": True, "run_id": run, "root": reduced.get("root"), "nodes": page,
            "edges": [e for e in reduced["edges"] if e["to"] in ids], "coverage": reduced["coverage"],
            "rollup": reduced["rollup"], "cost_basis": reduced["rollup"]["usage"]["cost_basis"],
            "cost_note": COST_NOTE, "matched": len(nodes), "truncated": truncated, "page": {"next": nxt},
            "source": source, **({"not_observed": extra["not_observed"],
                                  "not_observed_note": extra["not_observed_note"],
                                  "recorded_failures": extra["recorded_failures"],
                                  "run_errors_recorded": extra["run_errors_recorded"]} if extra else {})}
