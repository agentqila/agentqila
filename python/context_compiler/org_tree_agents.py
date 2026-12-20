"""The agent and workflow level of the organization tree (the thin, fact-gathering side of `cc-policy` `org_tree`).

An agent appears under its workspace AUTOMATICALLY: the leaves are the union of the workspace's agent registry (`cc_agents`) and
the agents its runs were seen with (`cc_run_agents`, written when a run lands, embedded or proxied), so a brand-new agent shows
up as soon as its first run is recorded, with no registration step. How an agent gets its workspace: the identity is
(workspace, name); a run is attributed to the workspace of the token or credential that made it, so an agent used from two
workspaces is two leaves. Rows whose workspace is empty or no longer exists are the pseudo-workspace `_unassigned`, shown only to
organization admins until someone resolves them. Workflows are `cc_workflows` of the workspace (captured automatically from
runs, release 22).

Everything here READS rows; Rust decides who may see which node, the status words and the New chip. One statement per group, only
for the parent or the one leaf the request asks for (never one per node)."""
from __future__ import annotations

from typing import Any

UNASSIGNED = "_unassigned"
PAGE = 50

_WS_REAL = "workspace_id = %(ws)s"
_WS_NONE = "(workspace_id = '' OR workspace_id NOT IN (SELECT workspace_id FROM cc_workspaces))"

_AGENTS_SQL = """
WITH seen AS (SELECT agent_name AS name, MIN(recorded_at) AS first_at, MAX(recorded_at) AS last_at,
                     COUNT(*) FILTER (WHERE recorded_at > NOW() - INTERVAL '7 days') AS runs7,
                     COALESCE(SUM(cost_usd) FILTER (WHERE recorded_at > NOW() - INTERVAL '7 days'), 0) AS cost7
              FROM cc_run_agents WHERE {seen_where} GROUP BY 1 {seen_having}),
     reg AS (SELECT name, created_at, owner, model, tools FROM cc_agents WHERE {reg_where})
SELECT COALESCE(r.name, s.name), LEAST(r.created_at, s.first_at), s.last_at, COALESCE(s.runs7, 0), COALESCE(s.cost7, 0), (r.name IS NOT NULL),
       EXTRACT(EPOCH FROM NOW() - COALESCE(s.last_at, r.created_at))::float8, EXTRACT(EPOCH FROM NOW() - LEAST(r.created_at, s.first_at))::float8,
       r.owner, r.model, r.tools
FROM reg r FULL JOIN seen s ON s.name = r.name {outer_where} ORDER BY 1 {limit}"""


def _agent_sql(ws: str, *, one: bool, page: bool) -> tuple:
    real = ws != UNASSIGNED
    sql = _AGENTS_SQL.format(seen_where=_WS_REAL if real else _WS_NONE, reg_where=_WS_REAL if real else "FALSE",
                             seen_having="HAVING agent_name = %(name)s" if one else "",
                             outer_where="WHERE COALESCE(r.name, s.name) = %(name)s" if one else "",
                             limit="LIMIT %(n)s OFFSET %(after)s" if page else "")
    return sql


def _agent_item(ws: str, row: tuple, sig: Any = None) -> dict:
    name, first_at, last_at, runs7, cost7, registered, age, first_age, owner, model, tools = row
    return {"id": f"agent:{ws}:{name}", "name": name, "kind": "agent", "child_count": 0, "runs_7d": int(runs7 or 0), "cost_7d": float(cost7 or 0),
            "age_s": float(age) if age is not None else -1.0, "first_age_s": float(first_age) if first_age is not None else -1.0,
            "registered": bool(registered), "detail": f"/w/{ws}/agents" if ws != UNASSIGNED else "/account/agents",
            "first_seen": first_at.isoformat() if first_at else None, "last_seen": last_at.isoformat() if last_at else None,
            "owner": owner, "model": model, "tools": [t for t in (tools or []) if isinstance(t, str)], **_signal(sig, name)}


def _signal(sig: Any, key: str) -> dict:
    """The per-leaf incident and guard figures of one page (`signals`' answer), zero when the leaf has none."""
    inc, crit, blocks = (sig or {}).get(key, (0, 0, 0))
    return {"incidents": inc, "critical": crit, "blocks_7d": blocks}


_AGENT_INCIDENTS = """SELECT a.agent_name, COUNT(DISTINCT i.id), COUNT(DISTINCT i.id) FILTER (WHERE i.severity = 'critical')
    FROM cc_incidents i JOIN cc_incident_links l ON l.incident_id = i.id AND l.workspace_id = i.workspace_id
    JOIN cc_run_agents a ON a.run_id = l.run_id AND a.workspace_id = i.workspace_id
    WHERE i.status <> 'resolved' AND i.workspace_id = %(ws)s AND a.agent_name = ANY(%(keys)s) GROUP BY 1"""
_AGENT_BLOCKS = """SELECT a.agent_name, COUNT(*) FROM cc_guard_events e JOIN cc_run_agents a ON a.run_id = e.run_id
    WHERE {where} AND a.agent_name = ANY(%(keys)s) AND e.action = 'block' AND e.created_at > NOW() - INTERVAL '7 days' GROUP BY 1"""
_WORKFLOW_INCIDENTS = """SELECT w.workflow_id::text, COUNT(DISTINCT i.id), COUNT(DISTINCT i.id) FILTER (WHERE i.severity = 'critical')
    FROM cc_incidents i JOIN cc_incident_links l ON l.incident_id = i.id AND l.workspace_id = i.workspace_id
    JOIN cc_workflow_run_links w ON w.workspace_id = i.workspace_id AND w.run_id = l.run_id::text
    WHERE i.status <> 'resolved' AND i.workspace_id = %(ws)s AND w.workflow_id::text = ANY(%(keys)s) GROUP BY 1"""
_WORKFLOW_BLOCKS = """SELECT w.workflow_id::text, COUNT(DISTINCT e.id) FROM cc_guard_events e
    JOIN cc_workflow_run_links w ON w.workspace_id = %(ws)s AND w.run_id = e.run_id::text
    WHERE w.workflow_id::text = ANY(%(keys)s) AND e.action = 'block' AND e.created_at > NOW() - INTERVAL '7 days' GROUP BY 1"""


def signals(conn: Any, ws: str, keys: list, workflows: bool = False) -> dict:
    """`{key: (open incidents, critical, guard blocks in 7 days)}` for the agents (or workflows) of one page: TWO statements for the
    whole page, never one per leaf. Incidents and blocks are attributed through the runs the leaf took part in (`cc_run_agents`,
    `cc_workflow_run_links`). Unassigned leaves have no workspace, so no incident rows. A database without these tables answers {}."""
    import psycopg
    if not keys:
        return {}
    out: dict = {}
    try:
        if ws != UNASSIGNED:
            for k, n, c in conn.execute(_WORKFLOW_INCIDENTS if workflows else _AGENT_INCIDENTS, {"ws": ws, "keys": list(keys)}).fetchall():
                out[str(k)] = (int(n), int(c), 0)
        blocks_sql = _WORKFLOW_BLOCKS if workflows else _AGENT_BLOCKS.format(
            where="a.workspace_id = %(ws)s" if ws != UNASSIGNED else "(a.workspace_id = '' OR a.workspace_id NOT IN (SELECT workspace_id FROM cc_workspaces))")
        for k, n in conn.execute(blocks_sql, {"ws": ws, "keys": list(keys)}).fetchall():
            i, c, _b = out.get(str(k), (0, 0, 0))
            out[str(k)] = (i, c, int(n))
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return {}
    return out


def agent_children(conn: Any, ws: str, after: int) -> list:
    rows = conn.execute(_agent_sql(ws, one=False, page=True), {"ws": ws, "n": PAGE, "after": max(0, after)}).fetchall()
    sig = signals(conn, ws, [r[0] for r in rows])
    return [_agent_item(ws, r, sig) for r in rows]


def workflow_children(conn: Any, ws: str, after: int, only: str = "") -> list:
    where = "f.workspace_id = %(ws)s" if ws != UNASSIGNED else "(f.workspace_id = '' OR f.workspace_id NOT IN (SELECT workspace_id FROM cc_workspaces))"
    rows = conn.execute(f"""SELECT f.workflow_id::text, f.created_at, (SELECT COUNT(*) FROM cc_workflow_versions v WHERE v.workspace_id = f.workspace_id AND v.workflow_id = f.workflow_id),
                                   (SELECT MAX(v.created_at) FROM cc_workflow_versions v WHERE v.workspace_id = f.workspace_id AND v.workflow_id = f.workflow_id),
                                   (SELECT COUNT(*) FROM cc_workflow_run_links l WHERE l.workspace_id = f.workspace_id AND l.workflow_id = f.workflow_id
                                       AND l.captured_at > NOW() - INTERVAL '7 days'),
                                   EXTRACT(EPOCH FROM NOW() - COALESCE((SELECT MAX(v.created_at) FROM cc_workflow_versions v
                                       WHERE v.workspace_id = f.workspace_id AND v.workflow_id = f.workflow_id), f.created_at))::float8,
                                   EXTRACT(EPOCH FROM NOW() - f.created_at)::float8
                            FROM cc_workflows f WHERE {where}{" AND f.workflow_id = %(only)s::uuid" if only else ""}
                            ORDER BY f.created_at DESC, 1 LIMIT %(n)s OFFSET %(after)s""",
                        {"ws": ws, "n": PAGE, "after": max(0, after), "only": only}).fetchall()
    sig = signals(conn, ws, [r[0] for r in rows], workflows=True)
    return [{"id": f"wf:{ws}:{wid}", "name": f"Workflow {wid[:8]}", "kind": "workflow", "child_count": 0, "runs_7d": int(links7 or 0), "cost_7d": 0.0,
             **_signal(sig, wid),
             "age_s": float(age), "first_age_s": float(first_age), "versions": int(versions or 0), "linked_runs": int(links7 or 0),
             "first_seen": created.isoformat(), "last_seen": last.isoformat() if last else created.isoformat(),
             "detail": f"/w/{ws}/runs" if ws != UNASSIGNED else "/account/agents"}
            for wid, created, versions, last, links7, age, first_age in rows]


def _count_of(conn: Any, parent: str, slug: str, ws: str) -> int:
    if slug == "agents":
        where = "workspace_id = %(ws)s" if ws != UNASSIGNED else _WS_NONE
        return int(conn.execute(f"""SELECT COUNT(*) FROM (SELECT name FROM cc_agents WHERE {'workspace_id = %(ws)s' if ws != UNASSIGNED else 'FALSE'}
                                    UNION SELECT agent_name FROM cc_run_agents WHERE {where}) a""", {"ws": ws}).fetchone()[0])
    where = "workspace_id = %(ws)s" if ws != UNASSIGNED else _WS_NONE
    return int(conn.execute(f"SELECT COUNT(*) FROM cc_workflows WHERE {where}", {"ws": ws}).fetchone()[0])


def children(conn: Any, parent: str, after: int) -> tuple:
    """`(items, total)` for a `grp:<ws>:agents|workflows` parent, else None."""
    import psycopg
    parts = parent.split(":")
    if len(parts) != 3 or parts[0] != "grp" or parts[2] not in ("agents", "workflows"):
        return None
    ws, slug = parts[1], parts[2]
    try:
        items = agent_children(conn, ws, after) if slug == "agents" else workflow_children(conn, ws, after)
        total = _count_of(conn, parent, slug, ws)
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return [], 0
    return items, max(total, after + len(items))


def leaf(conn: Any, select: str, workspace_name: str) -> dict:
    """The one fact Rust needs to draw a selected agent or workflow (`facts["leaf"]`), or {} when it does not exist."""
    import psycopg
    prefix, _, rest = select.partition(":")
    ws, _, name = rest.partition(":")
    try:
        if prefix == "agent":
            row = conn.execute(_agent_sql(ws, one=True, page=False), {"ws": ws, "name": name}).fetchone()
            if not row:
                return {}
            item = _agent_item(ws, row, signals(conn, ws, [name]))
        else:
            wid = name
            if not (len(wid) == 36 and wid.count("-") == 4):
                return {}
            got = workflow_children(conn, ws, 0, only=wid)
            if not got:
                return {}
            item = got[0]
            item["pending_approvals"] = int(conn.execute(
                """SELECT COUNT(*) FROM cc_workflow_versions v WHERE v.workspace_id = %s AND v.workflow_id = %s::uuid AND NOT EXISTS (
                       SELECT 1 FROM cc_workflow_approvals a WHERE a.workspace_id = v.workspace_id AND a.version_id = v.version_id)""",
                (ws, wid)).fetchone()[0])
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return {}
    item["workspace_name"] = workspace_name
    page_links = [{"label": "Open incidents", "to": f"/w/{ws}/incidents"}, {"label": "Open Safety", "to": f"/w/{ws}/guard"}, {"label": "Open Approvals", "to": f"/w/{ws}/guard/approvals"}] if ws != UNASSIGNED else []
    item["links"] = ([{"label": "Open Agents", "to": item["detail"]}, {"label": "Open its runs", "to": f"/w/{ws}/runs"}] if prefix == "agent" and ws != UNASSIGNED
                     else [{"label": "Open Agents", "to": item["detail"]}] if prefix == "agent" else [{"label": "Open runs", "to": item["detail"]}]) + page_links
    return item
