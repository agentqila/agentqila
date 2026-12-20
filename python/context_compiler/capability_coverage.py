"""Capability coverage gateway: which of the nine angles each agent and registered tool is covered on.

Rust decides (`_core.coverage_op("capability_matrix", ...)`): every cell state, reason and per-angle percentage. This module
only gathers the subject roster with the existing queries (the agent registry and its application links, the tool registry
behind Account > Tools; no new tables), validates the closed vocabularies the Rust op does not (`kind`, `mode`) and calls it.
It never reads or stores content.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

import psycopg

from context_compiler import _core
from context_compiler.enforcement_coverage import MAX_DAYS, read_daily, today

KINDS = ("agent", "tool")
MODES = ("proxy", "embedded", "hybrid", "observe_only")
#: Providers whose request body the compressor cannot read. No provider today; Bedrock InvokeModel would go here if it
#: is governed without compression.
UNSUPPORTED_COMPRESSION: set = set()
#: The application's stored integration mode -> the matrix mode (`both` is the hybrid).
_MODE_OF = {"proxy": "proxy", "embedded": "embedded", "both": "hybrid", "hybrid": "hybrid", "observe_only": "observe_only"}


def op(name: str, payload: dict) -> dict:
    return json.loads(_core.coverage_op(name, json.dumps(payload, default=str)))


def _norm(s: dict) -> dict:
    if s.get("kind") not in KINDS:
        raise ValueError("invalid_kind")
    mode = _MODE_OF.get(s.get("mode"))
    if mode is None:
        raise ValueError("invalid_mode")
    return {**s, "mode": mode}


def matrix(subjects: list) -> dict:
    """The capability matrix of the subjects (each `{id, kind, application_id, mode, department?, facts}`), computed by Rust."""
    return op("capability_matrix", {"subjects": [_norm(s) for s in subjects]})


def effective_mode(row: dict, facts: dict) -> str:
    """The row's mode, or `observe_only` for an agent whose gathered facts say every run in the window was observed."""
    if row["kind"] == "agent" and (facts.get("observability") or {}).get("observe_only") is True:
        return "observe_only"
    return row["mode"]


def window(days: int, now_ms: int) -> tuple:
    """(first day, last day) of the last `days` UTC days (1..MAX_DAYS), both inclusive; the clock is passed in."""
    days = max(1, min(int(days), MAX_DAYS))
    d_to = today(now_ms)
    return d_to - dt.timedelta(days=days - 1), d_to


_AGENTS_SQL = """
SELECT g.name, COALESCE(a.application_id, ''), COALESCE(a.name, ''), COALESCE(a.environment, ''),
       COALESCE(a.integration_mode, 'proxy'), count(*) OVER (PARTITION BY g.name)
FROM cc_agents g
LEFT JOIN cc_agent_applications l ON l.workspace_id = g.workspace_id AND l.agent_name = g.name
LEFT JOIN cc_applications a ON a.application_id = l.application_id AND a.workspace_id = g.workspace_id
WHERE g.workspace_id = %s ORDER BY g.name, a.name, a.environment, a.application_id"""


def roster(conn: Any, workspace: str) -> list:
    """Every agent (one row per application it is linked to; an unlinked agent is a proxied client: no application, mode
    proxy) and every registered tool of the workspace's org, as `[{id, kind, application_id, application_name, mode,
    department, environment}]`. Agents first, then tools. `department` is empty: the stores hold none per subject."""
    from context_compiler import catalog, tool_access_store
    from context_compiler.enforcement_coverage import _org_of
    out = []
    for name, app_id, app_name, env, mode, links in conn.execute(_AGENTS_SQL, (workspace,)).fetchall():
        out.append({"id": name if links <= 1 else f"{name}@{app_id}", "kind": "agent", "application_id": app_id,
                    "application_name": app_name, "mode": _MODE_OF.get(mode, "proxy"), "department": "", "environment": env})
    try:
        registry, _, _ = tool_access_store.read_registry(conn, _org_of(conn, workspace) or catalog.ORG_DEFAULT)
    except tool_access_store.ToolAccessWriteError:  # the store's own "not ready" (no policy row yet): a fresh org has no tools
        registry = []  # raised without a SQL error, so the caller's transaction is left alone; anything else propagates
    for t in sorted(registry, key=lambda r: (r["kind"], r["name"])):
        out.append({"id": t["name"], "kind": "tool", "application_id": "", "application_name": "", "mode": "proxy",
                    "department": "", "environment": ""})
    return out


# ------------------------------------------------------------------------------------------------ activity evidence
# Attribution: per-agent facts (runs, requests) come from `cc_run_agents`. Compression (`cc_runs.compression_tokens_saved`)
# and acting identity (`cc_run_workspaces.chain`) exist only per run, with no per-agent link, so they are credited to an
# agent only for runs where it is the sole agent row; in a multi-agent run they are left out (no_evidence), never credited
# to a sibling. Tool events do have a link (the exec tree: an agent node and its descendants), so they are attributed by
# it, plus every tool event of a run the agent ran alone.
_RUNS_SQL = """
WITH solo AS (SELECT run_id FROM cc_run_agents WHERE workspace_id = %s GROUP BY run_id HAVING count(*) = 1)
SELECT g.agent_name, g.application_id, count(DISTINCT g.run_id), COALESCE(sum(g.requests), 0),
       count(DISTINCT g.run_id) FILTER (WHERE g.run_id IN (SELECT run_id FROM solo)),
       COALESCE(sum(g.requests) FILTER (WHERE g.run_id IN (SELECT run_id FROM solo)), 0),
       COALESCE(sum(g.requests) FILTER (WHERE r.compression_tokens_saved > 0 AND g.run_id IN (SELECT run_id FROM solo)), 0),
       COALESCE(sum(g.requests) FILTER (WHERE w.principal_id IS NOT NULL AND jsonb_array_length(w.chain) > 1
                                         AND g.run_id IN (SELECT run_id FROM solo)), 0),
       COALESCE(array_agg(DISTINCT lower(r.provider)) FILTER (WHERE r.provider <> ''), ARRAY[]::text[])
FROM cc_run_agents g JOIN cc_runs r ON r.run_id = g.run_id
LEFT JOIN cc_run_workspaces w ON w.run_id = g.run_id AND w.workspace_id = g.workspace_id
WHERE g.workspace_id = %s AND r.started_at >= %s AND r.started_at < %s GROUP BY 1, 2"""
_AGENT_TOOLS_SQL = """
WITH RECURSIVE tree AS (
  SELECT g.agent_name, g.application_id, e.run_id, e.exec_id
  FROM cc_run_agents g JOIN cc_exec_events e ON e.run_id = g.run_id AND e.workspace_id = g.workspace_id
  WHERE g.workspace_id = %s AND e.type = 'agent' AND e.label = g.agent_name
  UNION
  SELECT t.agent_name, t.application_id, e.run_id, e.exec_id
  FROM tree t JOIN cc_exec_events e ON e.workspace_id = %s AND e.run_id = t.run_id AND e.parent_exec_id = t.exec_id),
solo AS (SELECT run_id FROM cc_run_agents WHERE workspace_id = %s GROUP BY run_id HAVING count(*) = 1)
SELECT agent_name, application_id, count(DISTINCT (run_id, exec_id)) FROM (
  SELECT t.agent_name, t.application_id, t.run_id, t.exec_id FROM tree t
  JOIN cc_exec_events e ON e.workspace_id = %s AND e.run_id = t.run_id AND e.exec_id = t.exec_id AND e.type = 'tool'
                       AND e.ts >= %s AND e.ts < %s
  UNION ALL
  SELECT g.agent_name, g.application_id, e.run_id, e.exec_id FROM cc_run_agents g
  JOIN cc_exec_events e ON e.run_id = g.run_id AND e.workspace_id = g.workspace_id AND e.type = 'tool'
                       AND e.ts >= %s AND e.ts < %s
  WHERE g.workspace_id = %s AND g.run_id IN (SELECT run_id FROM solo)) x GROUP BY 1, 2"""
_TOOL_EVENTS_SQL = """
SELECT COALESCE(NULLIF(e.fact->>'tool', ''), e.label), count(DISTINCT (e.run_id, e.exec_id))
FROM cc_exec_events e WHERE e.workspace_id = %s AND e.type = 'tool' AND e.ts >= %s AND e.ts < %s GROUP BY 1"""
# Observe-only sources (OTLP, Bedrock trace import): a run carries one `observe_only` source step (cc_trace_steps), so an
# agent is observe-only when every run it has in the window carries it. Scoped by the agent rows' workspace; the table is
# read through `_optional` (a savepoint).
_OBSERVED_SQL = """
SELECT g.agent_name, g.application_id, count(DISTINCT g.run_id),
       count(DISTINCT g.run_id) FILTER (WHERE EXISTS (SELECT 1 FROM cc_trace_steps s WHERE s.run_id = g.run_id AND s.component = 'observe_only'))
FROM cc_run_agents g JOIN cc_runs r ON r.run_id = g.run_id
WHERE g.workspace_id = %s AND r.started_at >= %s AND r.started_at < %s GROUP BY 1, 2"""
# Each Bedrock tool check is one `managed_tool_check` count in cc_auth_events, keyed by the credential that made it; the
# credential's principal is the application's. The count is per application, never per agent.
_MANAGED_SQL = """
SELECT a.application_id, COALESCE(sum(e.count), 0) FROM cc_auth_events e
JOIN cc_workspace_tokens t ON t.token_id = e.token_id
JOIN cc_applications a ON a.principal_id = t.principal_id AND a.workspace_id = e.workspace_id
WHERE e.workspace_id = %s AND e.outcome = 'managed_tool_check' AND e.minute >= %s AND e.minute < %s GROUP BY 1"""
# The same checks per agent name (the caller names its agent; '' when it did not): credited to that agent only.
_MANAGED_AGENT_SQL = """
SELECT a.application_id, m.agent, COALESCE(sum(m.count), 0) FROM cc_managed_checks m
JOIN cc_applications a ON a.principal_id = m.principal_id AND a.workspace_id = m.workspace_id
WHERE m.workspace_id = %s AND m.agent <> '' AND m.minute >= %s AND m.minute < %s GROUP BY 1, 2"""
_HEARTBEAT_SQL = "SELECT DISTINCT application_id, agent_id FROM cc_agent_instances WHERE workspace_id = %s AND last_seen >= %s"
_ROLE_SQL = ("SELECT a.application_id FROM cc_applications a JOIN cc_role_assignments ra ON ra.principal_id = a.principal_id "
             "AND ra.node_kind = 'workspace' AND ra.node_id = a.workspace_id WHERE a.workspace_id = %s")


def _agent_name(s: dict) -> str:
    """The agent's own name: a subject linked to several applications has the id `name@application`."""
    suffix = "@" + s["application_id"]
    return s["id"][: -len(suffix)] if s["application_id"] and s["id"].endswith(suffix) else s["id"]


def facts_activity(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date) -> dict:
    """Evidence facts of the activity angles for each roster row, `{subject id: {angle: {fact: value}}}`, over the UTC days
    d_from..d_to (both inclusive). Plain counts and booleans; Rust decides every state. Every query is scoped by the workspace.

    Attribution: runs and requests are per agent. Compression and acting identity are run-level facts, credited only for
    runs where the agent is the sole agent row; an agent whose runs are all multi-agent gets those facts omitted
    (no_evidence), never a sibling's. Tool events follow the exec tree (agent node and descendants) and all tool events
    of solo runs. An unlinked agent is matched by name across applications.

    Data guard: the caller (the coverage route) must run `enforcement_coverage.refresh` (or `rollup`) first. Guard counts
    are per application, shared by its agents, and emitted only when the application has roll-up rows (otherwise
    no_evidence). An unlinked agent never gets guard facts: the roll-up's application '' bucket is the workspace's
    unattributed calls, not that agent's.

    Identity: `role_policy` is true when the application's principal holds an explicit role assignment at the workspace
    (`cc_role_assignments`); the plain workspace membership every application gets is not counted. Limitation: an access
    policy attached some other way (tool policy, per-agent roles) is not seen."""
    t0 = dt.datetime.combine(d_from, dt.time.min, tzinfo=dt.timezone.utc)
    t1 = dt.datetime.combine(d_to + dt.timedelta(days=1), dt.time.min, tzinfo=dt.timezone.utc)
    runs: dict = {}
    for name, app, n, calls, solo_n, solo_calls, compressed, acting, providers in conn.execute(
            _RUNS_SQL, (workspace, workspace, t0, t1)).fetchall():
        runs[(name, app)] = {"runs": int(n), "calls": int(calls), "solo_runs": int(solo_n), "solo_calls": int(solo_calls),
                             "compressed": int(compressed), "acting": int(acting), "providers": set(providers or [])}
    agent_tools = {(n, a): int(c) for n, a, c in
                   conn.execute(_AGENT_TOOLS_SQL, (workspace, workspace, workspace, workspace, t0, t1, t0, t1, workspace)).fetchall()}
    tool_events = {n: int(c) for n, c in conn.execute(_TOOL_EVENTS_SQL, (workspace, t0, t1)).fetchall() if n}
    beating = {(a, g) for a, g in conn.execute(_HEARTBEAT_SQL, (workspace, t0)).fetchall()}
    try:
        with conn.transaction():  # a savepoint: a store without the role tables has no assignments, the caller's transaction lives
            with_role = {r[0] for r in conn.execute(_ROLE_SQL, (workspace,)).fetchall()}
    except psycopg.errors.UndefinedTable:
        with_role = set()
    guard: dict = {}
    for r in read_daily(conn, workspace, d_from, d_to):
        g = guard.setdefault(r["application_id"], [0, 0])
        g[0] += r["governed"]
        g[1] += r["bypass"]

    observed_rows = _optional(conn, _OBSERVED_SQL, (workspace, t0, t1))
    observed = None if observed_rows is None else {(n, a): (int(total), int(obs)) for n, a, total, obs in observed_rows}
    managed = {a: int(c) for a, c in _optional(conn, _MANAGED_SQL, (workspace, t0, t1)) or []}
    per_agent: dict = {}  # application -> {agent name: checks}
    for a, ag, c in _optional(conn, _MANAGED_AGENT_SQL, (workspace, t0, t1)) or []:
        per_agent.setdefault(a, {})[ag] = int(c)
    observing: dict = {}  # application -> the agents all of whose runs are observed
    for (n, a), (total, obs) in (observed or {}).items():
        if a and obs and obs == total:
            observing.setdefault(a, set()).add(n)

    def observe_only(name: str, app: str):
        """True when every run of the agent in the window is observed, False when one is not, None with no run or no table."""
        if observed is None:
            return None
        parts = [v for k, v in observed.items() if k[0] == name and (not app or k[1] == app)]
        total, obs = sum(p[0] for p in parts), sum(p[1] for p in parts)
        return None if total == 0 else obs == total

    def pick(name: str, app: str, table: dict, zero):
        if app:
            return table.get((name, app), zero)
        return zero if not any(k[0] == name for k in table) else _merge([v for k, v in table.items() if k[0] == name])

    out: dict = {}
    for s in subjects:
        if s["kind"] == "tool":
            out[s["id"]] = {"observability": {"tool_events": tool_events.get(s["id"], 0)}}
            continue
        name, app = _agent_name(s), s["application_id"]
        a = pick(name, app, runs, {"runs": 0, "calls": 0, "solo_runs": 0, "solo_calls": 0, "compressed": 0, "acting": 0,
                                   "providers": set()})
        obs = {"runs": a["runs"], "tool_events": (agent_tools.get((name, app), 0) if app else
                                                   sum(v for k, v in agent_tools.items() if k[0] == name))}
        if s["mode"] in ("embedded", "hybrid"):
            obs["heartbeat"] = (app, name) in beating
        oo = observe_only(name, app)
        if oo is not None:
            obs["observe_only"] = oo
        facts: dict = {"observability": obs}
        if oo and app and per_agent.get(app):
            # checks that name their agent are credited to that agent
            if per_agent[app].get(name):
                facts["tool_governance"] = {"managed_tool_check": per_agent[app][name]}
        elif oo and app and managed.get(app) and observing.get(app) == {name}:
            # checks that name no agent: credited only where the application has exactly one observed agent
            facts["tool_governance"] = {"managed_tool_check": managed[app]}
        if app and app in guard:
            facts["data_guard"] = {"guarded_calls": guard[app][0], "bypass_calls": guard[app][1], "guard_visible": True}
        attributable = a["runs"] == 0 or a["solo_runs"] > 0  # no run at all is real "no activity", not a missing link
        if attributable:
            comp = {"eligible_calls": a["solo_calls"], "compressed_calls": a["compressed"]}
            facts["identity"] = {"acting_calls": a["acting"], "calls": a["solo_calls"], "role_policy": app in with_role}
        else:
            comp = {}
        if a["providers"]:
            comp["provider_supported"] = not a["providers"] <= UNSUPPORTED_COMPRESSION
        if comp:
            facts["compression"] = comp
        out[s["id"]] = facts
    return out


def _merge(parts: list) -> dict:
    """Sum the run facts of one agent seen under several applications."""
    m = {"runs": 0, "calls": 0, "solo_runs": 0, "solo_calls": 0, "compressed": 0, "acting": 0, "providers": set()}
    for p in parts:
        for k in ("runs", "calls", "solo_runs", "solo_calls", "compressed", "acting"):
            m[k] += p[k]
        m["providers"] |= p["providers"]
    return m


# ------------------------------------------------------------------------------------------------ configuration evidence
# One small function per angle (tool governance, evaluation, FinOps, audit, reliability). Each takes the caller's connection,
# scopes every query by the workspace, reads optional tables through `_optional` (a savepoint: a deployment without the table
# leaves the caller's transaction alone and the fact is omitted, so Rust returns no_evidence) and only gathers facts.
def _optional(conn: Any, sql: str, params: tuple = ()) -> Any:
    """All rows of `sql`, or None when a table it reads does not exist (read inside a savepoint)."""
    try:
        with conn.transaction():
            return conn.execute(sql, params).fetchall()
    except psycopg.errors.UndefinedTable:
        return None


def _window(d_from: dt.date, d_to: dt.date) -> tuple:
    return (dt.datetime.combine(d_from, dt.time.min, tzinfo=dt.timezone.utc),
            dt.datetime.combine(d_to + dt.timedelta(days=1), dt.time.min, tzinfo=dt.timezone.utc))


def _covers(names: set, kinds: dict, tool: str) -> bool:
    """A tool name is covered by a registry/use-list name set: exact, or an MCP server (`mcp__<server>__*`)."""
    return tool in names or any(kinds.get(n) == "mcp_server" and tool.startswith(f"mcp__{n}__") for n in names)


_DECISIONS_SQL = """
SELECT d.agent_id, COALESCE(g.application_id, ''), d.tool, count(*)
FROM cc_tool_decisions d JOIN cc_run_workspaces rw ON rw.run_id = d.run_id AND rw.workspace_id = %s
LEFT JOIN cc_run_agents g ON g.run_id = d.run_id AND g.agent_name = d.agent_id AND g.workspace_id = %s
WHERE d.created_at >= %s AND d.created_at < %s GROUP BY 1, 2, 3"""
_APP_PRINCIPALS_SQL = "SELECT application_id, principal_id FROM cc_applications WHERE workspace_id = %s"
_AGENT_DEFS_SQL = ("SELECT name, COALESCE(owner, '') <> '' OR owner_principal_id IS NOT NULL, tools "
                   "FROM cc_agents WHERE workspace_id = %s")


def facts_tool_governance(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date,
                          agent_defs: dict) -> dict:
    """`{subject id: {fact: value}}` for the tool governance angle. A registered tool: registered, on the explicit use list
    of some application of the workspace (`use_list_store.granted`), decisions (cc_tool_decisions, joined to the workspace
    through the run, never a run-less row) in the window by tool name. An agent: its declared tools (cc_agents.tools) all
    registered / all on its application's use list (omitted when it declares none, or is unlinked for the use list),
    decisions of its own (by agent id, placed in its application through the run's agent row). `loop_visible` is false
    only for a managed agent subject (mode `managed`, not wired today). `unregistered_seen` has no reliable source
    (the decision log also holds a client's built-in tools) and is omitted."""
    from context_compiler import catalog, tool_access_store, use_list_store
    from context_compiler.enforcement_coverage import _org_of
    t0, t1 = _window(d_from, d_to)
    try:
        registry, _, _ = tool_access_store.read_registry(conn, _org_of(conn, workspace) or catalog.ORG_DEFAULT)
    except tool_access_store.ToolAccessWriteError:  # a fresh org has no tool tables yet: nothing is known to be registered
        registry = None
    kinds = {r["name"]: r["kind"] for r in registry or []}
    grants: dict = {}
    for app_id, principal in conn.execute(_APP_PRINCIPALS_SQL, (workspace,)).fetchall():
        grants[app_id] = {g["name"] for g in use_list_store.granted(conn, workspace, principal)
                          if g["bound"] and g["privilege"] in use_list_store.USE_PRIVILEGES}
    rows = _optional(conn, _DECISIONS_SQL, (workspace, workspace, t0, t1))
    by_tool: dict = {}
    by_agent: dict = {}
    for agent, app, tool, n in rows or []:
        by_tool[tool] = by_tool.get(tool, 0) + int(n)
        if agent:
            by_agent[(agent, app)] = by_agent.get((agent, app), 0) + int(n)
    all_listed = set().union(*grants.values()) if grants else set()
    out: dict = {}
    for s in subjects:
        f: dict = {}
        if s["kind"] == "tool":
            if registry is not None:
                f["tools_registered"] = True
            f["on_use_list"] = s["id"] in all_listed
            if rows is not None:
                f["decisions"] = by_tool.get(s["id"], 0)
        else:
            name, app = _agent_name(s), s["application_id"]
            declared = [t for t in (agent_defs.get(name, (False, []))[1] or []) if isinstance(t, str)]
            if declared and registry is not None:
                f["tools_registered"] = all(_covers(set(kinds), kinds, t) for t in declared)
            if declared and app and app in grants:  # an unlinked agent has no application, hence no use list
                f["on_use_list"] = all(_covers(grants[app], {n: kinds.get(n, "tool") for n in grants[app]}, t) for t in declared)
            if rows is not None:
                f["decisions"] = by_agent.get((name, app), 0)
            if s.get("mode") == "managed":
                f["loop_visible"] = False
        out[s["id"]] = f
    return out


_EVAL_RESULTS_SQL = """
SELECT r.application_id, count(*) FROM cc_eval_runs v JOIN cc_run_applications r
  ON r.run_id::text = v.target_config->'recorded_evaluation'->>'source_run_id' AND r.workspace_id = v.workspace_id
WHERE v.workspace_id = %s AND v.created_at >= %s AND v.created_at < %s GROUP BY 1"""


def facts_evaluation(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date) -> dict:
    """`{subject id: {enabled, results}}` for linked agents. `enabled` is the effective evaluation setting (the workspace
    defaults, the application and the agent's own layer, resolved in Rust); `results` the recorded evaluations (the
    onboarding evidence) of the application's runs created in the window. Both are per application: an unlinked
    agent gets nothing (no_evidence)."""
    from context_compiler import application_store as apps
    t0, t1 = _window(d_from, d_to)
    counts = dict(_optional(conn, _EVAL_RESULTS_SQL, (workspace, t0, t1)) or [])
    out: dict = {}
    for s in subjects:
        app = s["application_id"]
        if s["kind"] != "agent" or not app:
            continue
        application = apps.get(conn, workspace, app)
        if application is None:
            continue
        name = _agent_name(s)
        try:
            with conn.transaction():  # the department tables may be absent in a deployment
                cfg = apps.effective_configuration(conn, workspace, application, name if name in application["agents"] else None)
        except psycopg.errors.UndefinedTable:
            continue
        enabled = (cfg["effective_config"].get("evaluation") or {}).get("enabled") is True
        out[s["id"]] = {"enabled": enabled, "results": int(counts.get(app, 0))}
    return out


_COST_SQL = """
SELECT g.agent_name, g.application_id, count(DISTINCT g.run_id) FROM cc_run_agents g JOIN cc_runs r ON r.run_id = g.run_id
WHERE g.workspace_id = %s AND g.cost_usd > 0 AND r.started_at >= %s AND r.started_at < %s GROUP BY 1, 2"""
_BUDGET_SQL = "SELECT 1 FROM cc_workspace_budgets WHERE workspace_id = %s"
_DEPT_BUDGET_SQL = ("SELECT 1 FROM cc_department_budgets b JOIN cc_workspace_departments d ON d.department_id = b.department_id "
                    "WHERE d.workspace_id = %s")


def facts_finops(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date, agent_defs: dict) -> dict:
    """`{agent subject id: {cost_rows, owner, budget}}`. `cost_rows` counts the agent's runs with a cost in the window
    (per agent and application; an unlinked agent only its application-less rows). `owner` is the registry owner (free text or principal).
    `budget` is a workspace budget or its department's budget; the workspace-wide budget applies to every agent, and the
    fact is omitted when neither budget table exists."""
    t0, t1 = _window(d_from, d_to)
    cost: dict = {}
    for name, app, n in conn.execute(_COST_SQL, (workspace, t0, t1)).fetchall():
        cost[(name, app)] = int(n)
    ws_b, dept_b = _optional(conn, _BUDGET_SQL, (workspace,)), _optional(conn, _DEPT_BUDGET_SQL, (workspace,))
    budget = None if ws_b is None and dept_b is None else bool(ws_b or dept_b)
    out: dict = {}
    for s in subjects:
        if s["kind"] != "agent":
            continue
        name, app = _agent_name(s), s["application_id"]
        f = {"cost_rows": cost.get((name, app), 0),
             "owner": bool(agent_defs.get(name, (False, []))[0])}
        if budget is not None:
            f["budget"] = budget
        out[s["id"]] = f
    return out


_AUDIT_SQL = ("SELECT resource_id, count(*) FROM cc_audit_log WHERE resource_id = ANY(%s) "
              "AND timestamp >= %s AND timestamp < %s GROUP BY 1")
_AUDIT_TOOLS_SQL = ("SELECT resource_id, count(*) FROM cc_audit_log WHERE resource_id = ANY(%s) AND org_id = %s "
                    "AND timestamp >= %s AND timestamp < %s GROUP BY 1")
_RETENTION_SQL = ("SELECT settings -> 'telemetry_schema' ->> 'retention_days' FROM cc_workspace_settings WHERE workspace_id = %s")


def facts_audit(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date) -> dict:
    """`{subject id: {audit_events, retention_set}}`. The audit log carries no workspace column, so an event is placed by
    what it names: an agent counts rows naming its application or the workspace (an unlinked agent only the workspace); a
    tool counts rows naming it within the workspace's organization. `retention_set` is an explicit
    `telemetry_schema.retention_days` in the workspace settings (the built-in default is not a setting); omitted when the
    settings table is missing. `audit_events` is omitted when the audit table (or a tool's org column) is."""
    from context_compiler.enforcement_coverage import _org_of
    t0, t1 = _window(d_from, d_to)
    apps = [a for (a,) in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = %s", (workspace,)).fetchall()]
    rows = _optional(conn, _AUDIT_SQL, ([workspace, *apps], t0, t1))
    named = dict(rows) if rows is not None else None
    tools = [s["id"] for s in subjects if s["kind"] == "tool"]
    tool_rows = None
    org = _org_of(conn, workspace)
    if tools and org:
        try:
            with conn.transaction():  # org_id exists only where the audit log was migrated for shared mode
                tool_rows = dict(conn.execute(_AUDIT_TOOLS_SQL, (tools, org, t0, t1)).fetchall())
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            tool_rows = None
    ret = _optional(conn, _RETENTION_SQL, (workspace,))
    retention = None if ret is None else bool(ret and ret[0][0] and re.fullmatch(r"[1-9][0-9]{0,8}", str(ret[0][0])) is not None)
    out: dict = {}
    for s in subjects:
        f: dict = {}
        if s["kind"] == "tool":
            if tool_rows is not None:
                f["audit_events"] = int(tool_rows.get(s["id"], 0))
        elif named is not None:
            f["audit_events"] = int(named.get(workspace, 0)) + (int(named.get(s["application_id"], 0)) if s["application_id"] else 0)
        if retention is not None:
            f["retention_set"] = retention
        out[s["id"]] = f
    return out


def _org_count(conn: Any) -> int:
    """Organizations in the install (a missing table counts as many: nothing can be placed)."""
    rows = _optional(conn, "SELECT count(*) FROM cc_organizations")
    return int(rows[0][0]) if rows else 2


_CHANNELS_SQL = "SELECT COALESCE(scope_kind, 'org'), scope_id FROM cc_rule_channels"


def facts_reliability(conn: Any, workspace: str, subjects: list) -> dict:
    """`{subject id: {detection_on, alert_route}}`, both per installation/workspace (shared by every subject).
    `detection_on` is the incident detector's effective setting (`anomaly_tick.enabled`, the admin setting).
    `alert_route` is an alert channel (cc_rule_channels) that reaches the workspace: an org-wide one, or one scoped to the
    workspace or its department. `cc_rule_channels` has no org column and an org-scope channel has no scope id, so with more than
    one organization in the install an org-scope channel cannot be placed: `alert_route` is then omitted (never covered)
    unless a workspace or department channel reaches this workspace (True). Omitted when the channel table is missing."""
    from context_compiler import anomaly_tick, scope_ladders
    channels = _optional(conn, _CHANNELS_SQL)
    route = None
    if channels is not None:
        _, dept = scope_ladders.viewer_of(conn, workspace)
        single_org = _org_count(conn) <= 1
        route = any((k == "org" and single_org) or (k == "workspace" and i == workspace) or (k == "department" and dept and i == dept)
                    for k, i in channels)
        if not route and not single_org and any(k == "org" for k, _ in channels):
            route = None  # an org-scope channel that may belong to another org: unknown, not False
    facts = {"detection_on": bool(anomaly_tick.enabled())}
    if route is not None:
        facts["alert_route"] = route
    return {s["id"]: dict(facts) for s in subjects}


def facts_config(conn: Any, workspace: str, subjects: list, d_from: dt.date, d_to: dt.date) -> dict:
    """Evidence facts of tool governance, evaluation, FinOps, audit and reliability for each roster row,
    `{subject id: {angle: {fact: value}}}`, over the UTC days d_from..d_to. Rust decides every state; unattributable facts
    are omitted (see each angle's function). Every query is scoped by the workspace; optional tables never abort the
    caller's transaction."""
    agent_defs = {n: (bool(o), t if isinstance(t, list) else []) for n, o, t in conn.execute(_AGENT_DEFS_SQL, (workspace,)).fetchall()}
    parts = {"tool_governance": facts_tool_governance(conn, workspace, subjects, d_from, d_to, agent_defs),
             "evaluation": facts_evaluation(conn, workspace, subjects, d_from, d_to),
             "finops": facts_finops(conn, workspace, subjects, d_from, d_to, agent_defs),
             "audit": facts_audit(conn, workspace, subjects, d_from, d_to),
             "reliability": facts_reliability(conn, workspace, subjects)}
    out: dict = {s["id"]: {} for s in subjects}
    for angle, per in parts.items():
        for sid, facts in per.items():
            if facts:
                out[sid][angle] = facts
    return out


# ------------------------------------------------------------------------------------------------------ gathering
def gather_facts(conn: Any, workspace: str, rows: list, d_from: dt.date, d_to: dt.date) -> dict:
    """`{(kind, id): {angle: {fact: value}}}`; the fact gatherers key by id, so they run once per kind (an agent and a tool
    with the same id never overwrite each other's evidence)."""
    out: dict = {}
    for kind in KINDS:
        part = [r for r in rows if r["kind"] == kind]
        if not part:
            continue
        for per in (facts_activity(conn, workspace, part, d_from, d_to), facts_config(conn, workspace, part, d_from, d_to)):
            for sid, angles in per.items():
                slot = out.setdefault((kind, sid), {})
                for angle, facts in angles.items():
                    slot.setdefault(angle, {}).update(facts)
    return out


# ------------------------------------------------------------------------------------------------------ daily trend
#: The window of the facts a snapshot is computed over (the route's default window).
SNAPSHOT_DAYS = 30


def snapshot(conn: Any, workspace: str, now_ms: int) -> int:
    """Store the UTC day's per-angle totals of the workspace's matrix in `cc_capability_coverage_daily` (upsert: running it
    twice in a day leaves one row per angle). The counts and the percentage are the ones Rust's `capability_matrix` returns;
    nothing is decided here. The caller refreshes the enforcement roll-up first, commits, and does not call this on a
    read-only database. Returns the rows written (0 when the table does not exist: a savepoint keeps the caller's transaction)."""
    d_from, d_to = window(SNAPSHOT_DAYS, now_ms)
    rows = roster(conn, workspace)
    facts = gather_facts(conn, workspace, rows, d_from, d_to)
    totals = matrix([{**r, "facts": facts.get((r["kind"], r["id"]), {})} for r in rows])["totals"]
    try:
        with conn.transaction():
            for angle, t in totals.items():
                conn.execute(
                    """INSERT INTO cc_capability_coverage_daily (workspace_id, day, angle, covered, gap, not_supported, pct)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (workspace_id, day, angle) DO UPDATE SET covered = EXCLUDED.covered, gap = EXCLUDED.gap,
                           not_supported = EXCLUDED.not_supported, pct = EXCLUDED.pct, updated_at = NOW()""",
                    (workspace, d_to, angle, int(t["covered"]), int(t["gap"]), int(t["not_supported"]), t["pct"]))
    except psycopg.errors.UndefinedTable:
        return 0
    return len(totals)


def read_trend(conn: Any, workspace: str, days: int, now_ms: int | None = None) -> list:
    """The stored daily totals of the last `days` UTC days (1..MAX_DAYS; the window ends today when `now_ms` is given, the
    database's today otherwise), oldest first, as `[{day, angle, covered, gap, not_supported, pct}]`. `pct` is the
    percentage Rust computed when the day was stored: null when the day had no covered or gap cell. [] when the table does not exist."""
    days = max(1, min(int(days), MAX_DAYS))
    last = today(now_ms) if now_ms is not None else dt.datetime.now(dt.timezone.utc).date()
    try:
        with conn.transaction():
            rows = conn.execute(
                "SELECT day, angle, covered, gap, not_supported, pct FROM cc_capability_coverage_daily "
                "WHERE workspace_id = %s AND day >= %s AND day <= %s ORDER BY day, angle",
                (workspace, last - dt.timedelta(days=days - 1), last)).fetchall()
    except psycopg.errors.UndefinedTable:
        return []
    return [{"day": d.isoformat(), "angle": a, "covered": int(c), "gap": int(g), "not_supported": int(n),
             "pct": None if p is None else float(p)} for d, a, c, g, n, p in rows]
