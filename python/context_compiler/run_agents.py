"""Agent map: the agent tree of a run (the main agent and its subagent runs) with per-agent stats and status.

Pure: the dashboard reads the rows (dashboard/server.py: _DashboardDB.query_run_agents) and this module builds
the payload of GET /api/runs/{run_id}/agents.

Tree: every child run hangs under the run whose Task (agent) span spawned it (run_timeline._link_agents), so
a subagent spawned by another subagent is a sub-branch; otherwise under the root. Children that no Task call
spawned (tool_use_id empty: side calls, other conversations of the main agent) are kind 'side'.

Name: the spawning Task call's description (cc_runs.agent_name), else the run title.

Status is run_health's (failed / ok / unknown; one rule for the Health tab and the map). The dot adds what is
happening now: running (last activity within RUNNING_WINDOW_S, or an open tool call started within
OPEN_CALL_WINDOW_S; a parent of a running agent is running too) > failed > warn (retries or cache misses) >
done. Tool errors are honest: error_data says whether the agent's tool error status was recorded ('tracked'),
for some calls ('partial'), not at all ('not_recorded'), or there were no tool calls ('none').
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from context_compiler.llm_usage import total_input
from context_compiler.run_health import agent_outcomes, span_events, tool_summary
from context_compiler.run_timeline import _link_agents, _ts

#: An agent whose last activity is this recent is running.
RUNNING_WINDOW_S = 120
#: An open tool call started this recently keeps its agent running (a long Bash call sends no requests).
OPEN_CALL_WINDOW_S = 1800
#: The LLM token kinds passed through per agent (never summed into one figure: total_input_tokens is the
#: labelled input total, llm_usage.total_input; output stays separate).
_TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens")


def _error_data(calls: int, tracked: int) -> str:
    if not calls:
        return "none"
    return "not_recorded" if not tracked else ("tracked" if tracked >= calls else "partial")


def build_agent_map(run: dict, children: list, spans: list, now: Optional[datetime] = None,
                    truncated: bool = False, tools: Optional[dict] = None) -> dict:
    """Agent map payload. run/children: run dicts (server._run_dict); spans: run_timeline span rows plus
    error_tracked at index 14. tools: per run id {calls, tracked, errors, last_status, last_at, open_start}
    (run_health.tool_summary shape, aggregated in SQL by the dashboard); then `spans` need only be the agent
    (Task) spans. Without it the tool spans in `spans` are summarised here."""
    now = now or datetime.now(timezone.utc)
    root = run["run_id"]
    runs = [run] + list(children)
    by_id = {r["run_id"]: r for r in runs}
    events = span_events(spans)
    if tools is None:
        tools = tool_summary(events)
    events = [(e, tr) for e, tr in events if e["kind"] == "agent"]
    outcomes = {a["run_id"]: a for a in agent_outcomes(run, children, events, tools)}

    # ── tree: the run that issued the Task call is the parent ──
    linked = _link_agents([e for e, _ in events if e["kind"] == "agent"], children)
    spawner = {c["run_id"]: e["run_id"] for e, _ in events if e["kind"] == "agent"
               for c in [linked.get(e["span_id"])] if c}
    parent: dict = {}
    for c in children:
        p = spawner.get(c["run_id"])
        parent[c["run_id"]] = p if p in by_id and p != c["run_id"] else root

    def depth_of(rid: str) -> int:
        seen, d, x = {rid}, 0, rid
        while x != root:
            x = parent.get(x, root)
            d += 1
            if x in seen:  # a cycle (bad links): hang it under the root
                parent[rid] = root
                return 1
            seen.add(x)
        return d

    depth = {root: 0}
    for c in children:
        depth[c["run_id"]] = depth_of(c["run_id"])
    for c in children:  # a cycle broken above may have changed an ancestor: recompute once
        depth[c["run_id"]] = depth_of(c["run_id"])
    kids: dict = {rid: [] for rid in by_id}
    for c in sorted(children, key=lambda c: (c.get("started_at") or "", c["run_id"]), reverse=True):  # newest sibling first
        kids[parent[c["run_id"]]].append(c["run_id"])

    # ── live: last activity per agent ──
    last: dict = {rid: _ts(r.get("ended_at")) for rid, r in by_id.items()}
    open_recent: set = set()
    open_window = timedelta(seconds=OPEN_CALL_WINDOW_S)

    def seen(rid, t, open_start=None):
        if t is not None and (last[rid] is None or t > last[rid]):
            last[rid] = t
        if open_start is not None and now - open_start <= open_window:
            open_recent.add(rid)
    for rid, x in tools.items():
        if rid in by_id:
            seen(rid, _ts(x.get("last_at")), _ts(x.get("open_start")))
    for e, _ in events:  # Task calls count as activity of the run that issued them
        if e["run_id"] in by_id:
            seen(e["run_id"], _ts(e["end_time"]) or e["_t"], e["_t"] if e["status"] == "open" else None)
    window = timedelta(seconds=RUNNING_WINDOW_S)
    running = {rid for rid, t in last.items() if t is not None and now - t <= window} | open_recent
    for rid in list(running):  # a parent waits on its running subagent
        x, hops = rid, 0
        while x != root and hops <= len(by_id):
            x = parent.get(x, root)
            running.add(x)
            hops += 1

    agents = []
    counts = {"agents": 0, "running": 0, "failed": 0, "warn": 0, "done": 0}
    order = []

    def walk(rid: str) -> None:  # depth first, so a parent precedes its sub-branches
        stack = [rid]
        while stack:
            x = stack.pop()
            order.append(x)
            stack.extend(reversed(kids.get(x, ())))
    walk(root)
    for rid in order:
        r, o = by_id[rid], outcomes[rid]
        is_running = rid in running
        warn = o["retries"] > 0 or o["cache_misses"] > 0
        dot = ("running" if is_running else "failed" if o["status"] == "failed" else "warn" if warn else "done")
        counts["agents"] += 1
        counts[dot] += 1
        name = str(r.get("agent_name") or "")
        tokens = {k: int(r.get(k) or 0) for k in _TOKEN_KEYS}
        agents.append({
            **{k: o[k] for k in ("run_id", "started_at", "duration_s", "requests", "cost_usd", "tool_calls",
                                 "tracked_tool_calls", "tool_errors", "cache_misses", "warned", "blocked",
                                 "cc_errors", "retries", "agent_span_id", "status")},
            "name": name or str(r.get("title") or ""), "named": bool(name), "title": str(r.get("title") or ""),
            "agent_type": str(r.get("agent_type") or ""), "model": str(r.get("model") or ""),
            "kind": "main" if rid == root else ("subagent" if r.get("tool_use_id") else "side"),
            "parent_id": None if rid == root else parent[rid], "depth": depth[rid], "children": kids[rid],
            "ended_at": r.get("ended_at"), "last_activity": last[rid].isoformat() if last[rid] else None,
            **tokens, "total_input_tokens": total_input(tokens["input_tokens"], tokens["cache_read_tokens"],
                                                         tokens["cache_write_tokens"]),
            "error_data": _error_data(o["tool_calls"], o["tracked_tool_calls"]),
            "running": is_running, "dot": dot})
    return {"run_id": root, "now": now.isoformat(), "running_window_s": RUNNING_WINDOW_S, "agents": agents,
            "counts": counts, "truncated": bool(truncated)}
