"""Facts for the organization tree's catalog branch and tabs (the thin side of `cc-policy` `org_tree`).

Every function here only READS rows and puts them in the shape Rust takes; nothing decides who may see or change what.
One statement per fact group, only for the part the request asks for (the children of one parent, or the one tab)."""
from __future__ import annotations

from typing import Any


def catalog_children(conn: Any, parent: str, after: int = 0) -> tuple:
    """`(children, totals)`, each `{parent: ...}`, for a dynamic parent: `grp:<ws>:agents|workflows` (the agents and workflows seen
    in the workspace, auto-discovered), `grp:<ws>:data` (its bound catalogs) or `cat:<ws>:<catalog>` (its namespaces). `({}, {})` for
    any other id. Rust drops the answer when the workspace is not one the viewer may see."""
    import psycopg
    from context_compiler import org_tree_agents, org_tree_setup
    got = org_tree_agents.children(conn, parent, after) or org_tree_setup.children(conn, parent, after)
    if got is not None:
        return {parent: got[0]}, {parent: got[1]}
    try:
        if parent.startswith("cat:"):
            _p, ws, cat = (parent.split(":", 2) + ["", ""])[:3]
            rows = conn.execute("""SELECT n.namespace_id, n.name FROM cc_namespaces n
                                   JOIN cc_workspace_bindings b ON b.catalog_id = n.catalog_id AND b.workspace_id = %s
                                   WHERE n.catalog_id = %s ORDER BY n.name LIMIT 200""", (ws, cat)).fetchall()
            return {parent: [{"id": f"ns:{ws}:{nid}", "name": name, "kind": "namespace", "child_count": 0} for nid, name in rows]}, {parent: len(rows)}
        if parent.startswith("grp:") and parent.endswith(":data"):
            ws = parent.split(":")[1]
            rows = conn.execute("""SELECT c.catalog_id, c.name, (SELECT COUNT(*) FROM cc_namespaces n WHERE n.catalog_id = c.catalog_id)
                                   FROM cc_workspace_bindings b JOIN cc_catalogs c ON c.catalog_id = b.catalog_id
                                   WHERE b.workspace_id = %s ORDER BY c.name LIMIT 200""", (ws,)).fetchall()
            return {parent: [{"id": f"cat:{ws}:{cid}", "name": name, "kind": "catalog", "child_count": int(n)} for cid, name, n in rows]}, {parent: len(rows)}
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    return {}, {}


# ---- Members and roles ------------------------------------------------------------------------------------------------
MEMBER_CAP = 300
# a workspace role (cc_workspace_members.ws_role), not the dashboard role
_WS_ROLE_LABEL = {"admin": "Workspace admin"}


def _ws_member_rows(conn: Any, ws_ids: list, names: dict) -> list:
    rows = conn.execute("""SELECT m.workspace_id, m.principal_id, COALESCE(NULLIF(p.display_name, ''), m.principal_id), m.ws_role
                           FROM cc_workspace_members m JOIN cc_principals p ON p.principal_id = m.principal_id
                           WHERE m.workspace_id = ANY(%s) ORDER BY 3 LIMIT %s""", (ws_ids, MEMBER_CAP + 1)).fetchall()
    return [{"person": pid, "display": disp, "role": role, "role_label": _WS_ROLE_LABEL.get(role, "Member"),
             "source": {"level": "workspace", "node_id": ws, "name": names.get(ws, ws)}} for ws, pid, disp, role in rows]


def _dept_admin_rows(conn: Any, dept_ids: list, names: dict) -> list:
    rows = conn.execute("""SELECT d.department_id, d.principal_id, COALESCE(NULLIF(p.display_name, ''), d.principal_id)
                           FROM cc_delegations d JOIN cc_principals p ON p.principal_id = d.principal_id
                           WHERE d.role = 'department_admin' AND d.revoked_at IS NULL AND d.department_id = ANY(%s)
                           ORDER BY 3 LIMIT %s""", (dept_ids, MEMBER_CAP)).fetchall()
    return [{"person": pid, "display": disp, "role": "department_admin", "role_label": "Department admin",
             "source": {"level": "department", "node_id": dep, "name": names.get(dep, dep)}} for dep, pid, disp in rows]


def members_facts(conn: Any, facts: dict, select: str, users: Any) -> None:
    """`facts["members"]` for the selected node: its own grants, those from above (department admins, organization admins) and,
    above a workspace, the members of the workspaces below. Rust labels each row's provenance and what is editable."""
    import psycopg
    from context_compiler.dashboard import permissions
    org = (facts.get("org") or {}).get("id") or ""
    depts = {d["id"]: d for d in facts.get("departments") or []}
    wss = {w["id"]: w for w in facts.get("workspaces") or []}
    names = {**{i: d.get("name") or i for i, d in depts.items()}, **{i: w.get("name") or i for i, w in wss.items()}}
    org_name = (facts.get("org") or {}).get("name") or "Organization"
    admins = [{"person": u["username"], "display": u["username"], "role": "admin", "role_label": "Organization admin",
               "source": {"level": "org", "node_id": org, "name": org_name}}
              for u in (users or []) if permissions.org_admin(str(u.get("role") or "")) and u.get("active", True)][:MEMBER_CAP]
    rows: list = []
    try:
        if select in wss:
            rows += _ws_member_rows(conn, [select], names)
            dep = wss[select].get("department_id") or ""
            if dep:
                rows += _dept_admin_rows(conn, [dep], names)
            rows += admins
        elif select in depts:
            rows += _dept_admin_rows(conn, [select], names)
            rows += _ws_member_rows(conn, list(depts[select].get("workspaces") or []), names)
            rows += admins
        else:
            rows += admins
            rows += _dept_admin_rows(conn, list(depts), names)
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    facts["members_total"] = len(rows)
    facts["members"] = rows[:MEMBER_CAP]


# ---- Features ---------------------------------------------------------------------------------------------------------
def features_facts(conn: Any, facts: dict, select: str, shared: bool) -> None:
    """`facts["features"]` for the selected node: the active narrowing rows of its chain (install, organization, its department,
    itself) and the Feature Map states those produce. Rust turns them into value, source, `here` and editable."""
    import os
    import psycopg
    from context_compiler import features, feature_control as fc
    org = (facts.get("org") or {}).get("id") or ""
    depts = {d["id"]: d for d in facts.get("departments") or []}
    wss = {w["id"]: w for w in facts.get("workspaces") or []}
    dept = select if select in depts else (wss.get(select, {}).get("department_id") or "")
    ws = select if select in wss else ""
    names = {org: (facts.get("org") or {}).get("name") or "Organization", **{i: d.get("name") or i for i, d in depts.items()},
             **{i: w.get("name") or i for i, w in wss.items()}}
    rows: list = []
    try:
        rows = conn.execute(
            """SELECT feature_id, scope_kind, scope_id, state FROM cc_feature_state
               WHERE state = 'active' AND (scope_kind = 'system' OR (scope_kind = 'org' AND scope_id = %s)
                  OR (scope_kind = 'department' AND scope_id = %s AND %s) OR (scope_kind = 'workspace' AND scope_id = %s))""",
            (org, dept, select in depts or select in wss, ws)).fetchall()
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    narrowings = [{"feature_id": f, "scope_kind": k, "scope_id": i, "state": st} for f, k, i, st in rows if not f.startswith(fc.OVERRIDE_PREFIX)]
    try:
        allowed = fc.override_map(conn, org)  # how far down the organization lets each feature be overridden
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        allowed = {}
    off = fc.resolve([(r["feature_id"], r["scope_kind"], r["state"]) for r in narrowings], allowed)
    states = {s["id"]: {"enabled": s["enabled"], "reason": s["reason"]} for s in features.states(features.state_input_with(shared, os.environ, off, override_at=allowed))}
    facts["features"] = {"states": states, "narrowings": narrowings, "names": names, "department_rung": True}


# ---- Connectors and compliance (organization-level; read-only below the organization) ---------------------------------------
def _subtree_catalogs(conn: Any, ws_ids: list) -> list:
    return [r[0] for r in conn.execute("SELECT DISTINCT catalog_id FROM cc_workspace_bindings WHERE workspace_id = ANY(%s)", (ws_ids,)).fetchall()]


def connectors_facts(conn: Any, facts: dict, select: str) -> None:
    """`facts["connectors"]` (every connector with the catalog it mirrors into) and `facts["subtree_ids"]` (the catalogs bound to
    the workspaces at or below the node). Rust shows what is in force and which mappings fall inside the node."""
    import psycopg
    org = (facts.get("org") or {}).get("id") or ""
    depts = {d["id"]: d for d in facts.get("departments") or []}
    wss = {w["id"]: w for w in facts.get("workspaces") or []}
    ws_ids = list(depts[select].get("workspaces") or []) if select in depts else ([select] if select in wss else list(wss))
    try:
        rows = conn.execute("""SELECT c.connector_id, c.name, c.kind, c.enabled, c.status, c.last_sync_at, c.catalog_id, k.name
                               FROM cc_connectors c JOIN cc_catalogs k ON k.catalog_id = c.catalog_id ORDER BY c.name LIMIT 200""").fetchall()
        facts["connectors"] = [{"id": i, "name": n, "kind": kind, "enabled": bool(en), "status": st, "last_sync_at": at.isoformat() if at else None,
                                "nodes": [{"id": cat, "name": cname}]} for i, n, kind, en, st, at, cat, cname in rows]
        facts["subtree_ids"] = _subtree_catalogs(conn, ws_ids)
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        facts["connectors"], facts["subtree_ids"] = [], []
    facts.setdefault("org", {"id": org})


def compliance_facts(conn: Any, facts: dict) -> None:
    """`facts["frameworks"]`: every framework enabled at the install or the organization with its latest scan readiness."""
    import psycopg
    try:
        rows = conn.execute("""SELECT f.framework_id, f.enabled, s.readiness_pct, s.scanned_at FROM cc_compliance_frameworks f
                               LEFT JOIN LATERAL (SELECT readiness_pct, scanned_at FROM cc_compliance_scans s
                                  WHERE s.framework_id = f.framework_id AND s.scope_kind = f.scope_kind AND s.scope_id = f.scope_id
                                  ORDER BY s.scanned_at DESC LIMIT 1) s ON TRUE
                               WHERE f.scope_kind IN ('system', 'org') ORDER BY f.framework_id""").fetchall()
        facts["frameworks"] = [{"id": i, "name": i.replace("_", " ").upper(), "enabled": bool(en), "readiness_pct": pct,
                                "last_scan": at.isoformat() if at else None, "nodes": []} for i, en, pct, at in rows]
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        facts["frameworks"] = []


def cost_facts(conn: Any, facts: dict) -> None:
    """`facts["cost_models"]` (`{workspace: [{model, requests, cost_usd}]}`, this month) for the Cost tab: ONE statement over every
    workspace; Rust sums it over the node's workspaces. Aggregate-only workspaces are named in `cost_models_withheld`, never listed
    (their model figures are floored on the per-workspace cost page)."""
    import psycopg
    from datetime import datetime, timezone
    from context_compiler import cost_store, privacy_stage, spend
    facts["cost_models"], facts["cost_models_withheld"] = {}, []
    try:
        since = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        withheld = set(privacy_stage.any_aggregate_only_workspaces(conn))
        facts["cost_models_withheld"] = sorted(withheld)
        facts["cost_models"] = {str(ws): spend.models_used(s) for ws, s in cost_store.workspace_spend(conn, since).items()
                                if ws and ws not in withheld}
    except psycopg.errors.UndefinedTable:
        conn.rollback()


def add_facts(conn: Any, facts: dict, req: dict, principal: dict, shared: bool, users: Any = None) -> None:
    """Add the request's extra facts to `facts` in place."""
    if req.get("tab") in ("cost", "budget"):
        cost_facts(conn, facts)
    elif req.get("tab") == "members":
        members_facts(conn, facts, req.get("select") or "", users)
    elif req.get("tab") == "features":
        features_facts(conn, facts, req.get("select") or "", shared)
    elif req.get("tab") == "connectors":
        connectors_facts(conn, facts, req.get("select") or "")
    elif req.get("tab") == "compliance":
        compliance_facts(conn, facts)
    parent, select = req.get("parent") or "", req.get("select") or ""
    try:
        after = int(req.get("after") or 0)
    except (TypeError, ValueError):
        after = 0
    if parent and not select:
        facts["catalog_children"], facts["catalog_totals"] = catalog_children(conn, parent, after)
    elif select.startswith(("agent:", "wf:")):
        from context_compiler import org_tree_agents
        ws = select.split(":")[1]
        wname = next((w.get("name") for w in facts.get("workspaces") or [] if w.get("id") == ws), "") or ws
        facts["leaf"] = org_tree_agents.leaf(conn, select, wname)
        grp = f"grp:{ws}:{'agents' if select.startswith('agent:') else 'workflows'}"
        facts["catalog_children"], facts["catalog_totals"] = catalog_children(conn, grp, 0)
