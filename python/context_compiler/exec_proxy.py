"""A PARTIAL execution view for a run that came in through the proxy and has no embedded `exec` records.

The proxy cannot see in-app teams, approvals, retries or tool outcomes, but it records facts: the run and its
sub-runs (`cc_runs.parent_run_id`, set from recorded headers and session metadata), one `cc_llm_usage` row per model
call, tool spans (`cc_spans` kind 'tool', with a recorded result only when the proxy saw one) and the tool-access
decisions (`cc_tool_access_decisions`). This module turns exactly those rows into `exec`-shaped event dicts IN MEMORY
(basis `proxy`, computed server-side, never stored and never accepted by the ingest spec) and `exec_tree.tree` feeds
them to the same Rust reducer, so tree, coverage and rollup shapes are identical to the embedded view.

Rules (docs/handoff/embedded-auto-instrumentation-requirements.md): a relationship is a recorded one (a run's
`parent_run_id`, a usage row's or span's `run_id`), never inferred from names, timing or matching prompts; nothing the
proxy did not record is invented (no team, approval, retry or tool outcome; a run's end is NOT recorded, so run nodes
stay `incomplete` and the view can never read as complete); content-free (ids, enums, counts, costs, times, tool
names); a model call is one node per request id so cost rolls up once."""
from __future__ import annotations

from typing import Any, Optional

#: The basis of every event this module builds. Not in the ingest enum on purpose (uploads cannot claim it).
BASIS = "proxy"
SOURCE = "proxy"
RUNS_MAX = 500
USAGE_MAX = 5000
TOOLS_MAX = 2000
DEPTH_MAX = 64
#: What the proxy cannot see, as fixed words the dashboard shows. Always the same list.
NOT_OBSERVED = ["teams", "approvals", "retries", "tool_outcomes", "application_steps"]
NOT_OBSERVED_NOTE = ("the proxy sees requests, sub-runs and recorded tool calls only: it does not see in-app teams, "
                     "approvals, retries, the outcome of a tool call it did not record, or any step that makes no "
                     "request")
PARTIAL_REASON = ("Partial view from the proxy: it sees model requests, sub-runs and recorded tool calls, not teams, "
                  "approvals or retries. A run's end is not recorded, so runs show no end; tool calls without a "
                  "recorded result show no end either.")
#: A run served by the proxy: the label is `proxy`, or absent on a run written before the label existed.
PROXY_PATHS = (None, "proxy")

_MS = "(extract(epoch FROM {c}) * 1000)::bigint"
_FAMILY_SQL = f"""WITH RECURSIVE fam(run_id, depth) AS (
    SELECT run_id, 0 FROM cc_runs WHERE run_id = %(root)s::uuid
    UNION
    SELECT k.run_id, f.depth + 1 FROM cc_runs k JOIN fam f ON k.parent_run_id = f.run_id
    LEFT JOIN cc_run_workspaces kw ON kw.run_id = k.run_id
    WHERE f.depth < {DEPTH_MAX} AND k.run_id <> %(root)s::uuid
      AND (kw.workspace_id IS NULL OR kw.workspace_id = %(ws)s))
SELECT r.run_id::text, r.parent_run_id::text, r.agent_name, r.agent_type, r.client, {_MS.format(c="r.started_at")},
       r.errors, r.path
FROM cc_runs r WHERE r.run_id IN (SELECT run_id FROM fam GROUP BY run_id ORDER BY MIN(depth), run_id LIMIT %(cap)s)
ORDER BY r.started_at, r.run_id"""
_RUNS_SQL = f"""SELECT r.run_id::text, r.parent_run_id::text, r.agent_name, r.agent_type, r.client,
       {_MS.format(c="r.started_at")}, r.errors, r.path FROM cc_runs r WHERE r.run_id = ANY(%(ids)s::uuid[])
ORDER BY r.started_at, r.run_id"""
_USAGE_SQL = f"""SELECT id, run_id::text, request_id::text, {_MS.format(c="created_at")}, latency_ms, completion,
       termination FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) ORDER BY created_at, id LIMIT %(cap)s"""
_TOOLS_SQL = f"""SELECT span_id::text, run_id::text, name, {_MS.format(c="start_time")}, {_MS.format(c="end_time")},
       task_completed, COALESCE(cardinality(error_patterns), 0), (metadata->>'error_tracked') = 'true'
FROM cc_spans WHERE kind = 'tool' AND run_id = ANY(%(ids)s::uuid[]) ORDER BY start_time, id LIMIT %(cap)s"""
_DECISIONS_SQL = f"""SELECT id, run_id::text, request_id::text, tool, outcome, {_MS.format(c="created_at")}
FROM cc_tool_access_decisions WHERE workspace_id = %(ws)s AND run_id = ANY(%(ids)s::uuid[])
ORDER BY created_at, id LIMIT %(cap)s"""


def _label(client: str, name: str, typ: str, root: bool) -> str:
    return typ or name or (client if root and client else ("main" if root else "(unnamed)"))


def _usage_costs(conn: Any, ids: list) -> dict:
    """{usage row id: Spend} of the runs' usage rows, priced as the run pages price them (spend.spend, per row)."""
    from context_compiler import spend as sp
    return sp.spend(conn, sp.FAMILY_PRE, "m.id::text", {"ids": ids})


def build(conn: Any, workspace: str, run: str, family: Optional[list] = None) -> Optional[dict]:
    """The proxy view of root run `run` of `workspace`: `{"input": {events, usage, decisions}, "truncated", "meta"}` for
    the reducer, or None when this is not a proxy-served run or the proxy recorded nothing for it (the caller then
    answers exactly as before). The run itself must be in `workspace`'s scope (the route checked it). `family`: the
    run ids (root included) the dashboard's own delegation walk found in the caller's scope (it also drops other
    workspaces' runs that the tenant role hides from this connection); without it the walk is done here, which is
    right for a local, single-workspace install only."""
    if family is None:
        runs = conn.execute(_FAMILY_SQL, {"root": run, "ws": workspace, "cap": RUNS_MAX + 1}).fetchall()
    else:
        runs = conn.execute(_RUNS_SQL, {"ids": [str(x) for x in family][:RUNS_MAX + 1]}).fetchall()
    root = next((r for r in runs if r[0] == run), None)
    if root is None:
        return None
    if root[7] not in PROXY_PATHS:  # embedded / hybrid / gateway runs keep their own records, nothing is added
        return None
    truncated = len(runs) > RUNS_MAX
    runs = runs[:RUNS_MAX]
    ids = [r[0] for r in runs]
    usage = conn.execute(_USAGE_SQL, {"ids": ids, "cap": USAGE_MAX + 1}).fetchall()
    tools = conn.execute(_TOOLS_SQL, {"ids": ids, "cap": TOOLS_MAX + 1}).fetchall()
    decisions = conn.execute(_DECISIONS_SQL, {"ids": ids, "ws": workspace, "cap": TOOLS_MAX + 1}).fetchall()
    truncated = truncated or len(usage) > USAGE_MAX or len(tools) > TOOLS_MAX or len(decisions) > TOOLS_MAX
    usage, tools, decisions = usage[:USAGE_MAX], tools[:TOOLS_MAX], decisions[:TOOLS_MAX]
    if len(runs) == 1 and not (usage or tools or decisions):
        return None  # the proxy recorded no fact for this run: say "nothing recorded", not an empty tree
    priced = _usage_costs(conn, ids) if usage else {}
    known = set(ids)
    events: list = []
    n = [0]

    def ev(exec_id: str, ty: str, phase: str, ts: int, parent: Optional[str], **fact: Any) -> None:
        n[0] += 1
        e = {"event_id": f"px{n[0]}", "ts": int(ts or 0), "exec_id": exec_id, "type": ty, "phase": phase,
             "basis": BASIS, **{k: v for k, v in fact.items() if v is not None}}
        if parent is not None:
            e["parent_exec_id"] = parent
        events.append(e)

    failed_facts = 0
    for rid, parent, name, typ, client, started, _errors, _path in runs:
        root_run = rid == run
        pid = f"run:{parent}" if (not root_run and parent in known) else None
        ev(f"run:{rid}", "workflow" if root_run else "agent", "started", started, pid,
           label=_label(client or "", name or "", typ or "", root_run))
    rows: list = []
    seen: set = set()
    for uid, rid, req, ts, latency, completion, termination in usage:
        key = req or f"row-{uid}"
        if key in seen:  # a replayed row names the same physical call: one node, one cost
            continue
        seen.add(key)
        xid, parent = f"req:{key}", f"run:{rid}"
        start = ts - int(latency) if latency is not None else ts
        ev(xid, "model_call", "started", start, parent, request_id=key)
        if completion in (None, "", "complete"):
            ev(xid, "model_call", "succeeded", ts, parent, request_id=key, duration_ms=latency)
        elif completion == "failed":
            failed_facts += 1
            ev(xid, "model_call", "failed", ts, parent, request_id=key, duration_ms=latency,
               error_class=termination or "recorded_failure")
        elif completion == "blocked":
            ev(xid, "model_call", "denied", ts, parent, request_id=key)
        # incomplete / client_gone: the proxy recorded that the reply did not finish, not how it ended: no end event
        s = priced.get(str(uid))
        row = {"request_id": key, "exec_id": xid, "input_tokens": int((s or {}).get("total_input_tokens", 0)),
               "output_tokens": int((s or {}).get("output_tokens", 0))}
        if s and not s.get("unpriced_requests") and s.get("billed_requests", 0):
            row.update(cost_usd=float(s["cost_usd"]), cost_basis="inferred" if s.get("approximate") else "measured")
        else:
            row["cost_basis"] = "unknown"
        rows.append(row)
    for span, rid, name, start, end, completed, errs, tracked in tools:
        xid, parent = f"tool:{span}", f"run:{rid}"
        ev(xid, "tool", "started", start, parent, tool=name or None, label=name or None)
        if end is None:
            continue  # still open (or never closed): no end recorded
        dur = max(0, int(end) - int(start))
        if completed is False or (errs or 0) > 0:
            failed_facts += 1
            ev(xid, "tool", "failed", end, parent, duration_ms=dur, error_class="recorded_failure")
        elif completed is True or tracked:
            ev(xid, "tool", "succeeded", end, parent, duration_ms=dur)
        # ended with no recorded result: the proxy does not know how it ended, so no end event
    outcomes = []
    for did, rid, req, tool, outcome, ts in decisions:
        xid = f"decision:{did}"
        ev(xid, "tool", "denied", ts, f"run:{rid}", tool=tool, label=tool, policy_request_id=req)
        outcomes.append({"request_id": req, "outcome": outcome})
    errors = sum(int(r[6] or 0) for r in runs)
    return {"input": {"events": events, "usage": rows, "decisions": outcomes}, "truncated": truncated,
            "meta": {"source": SOURCE, "not_observed": list(NOT_OBSERVED), "not_observed_note": NOT_OBSERVED_NOTE,
                     "partial_reason": PARTIAL_REASON + (" Some rows were left out (size cap)." if truncated else ""),
                     "recorded_failures": failed_facts, "run_errors_recorded": errors}}
