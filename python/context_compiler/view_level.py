"""View levels (spec docs/superpowers/specs/2026-11-23-view-granularity-audit.md): the thin Python side.

The matrix (which level each page offers) and the resolver (what a viewer may pick, which workspaces a requested
level covers) are Rust (`cc-policy` `view_scopes`, `_core.view_scopes_*`). This module only gathers the facts the
resolver takes, from the same engines everything else asks:

- org admin: the dashboard role (`permissions.org_admin`);
- workspace membership: the catalog snapshot (`catalog.workspaces`), less other organizations' workspaces;
- department admin: `cc_delegations` (`delegation.delegated_scopes`), each administered department decided by the
  Rust delegated action `delegated.department.read_metrics` (D6: aggregates and run metadata, never stored content).

It decides nothing itself; a failure to read the facts is a denial for the caller.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import catalog

LEVEL_HEADER = "x-cc-level"
DEPARTMENT_HEADER = "x-cc-department"
LEVELS = ("org", "department", "workspace", "user")
METRICS_ACTION = "delegated.department.read_metrics"

#: The routes whose handlers roll a run set across a department's or the org's workspaces, and the page row each one
#: answers for (D4: every read under them goes through RUN_SET_SQL + run_set_params, a list of workspaces). A route
#: not listed answers 403 `level_not_supported` to a department or org request: never a silent one-workspace answer.
LEVELED_ROUTES: dict = {
    ("GET", "/api/runs"): "runs",
    ("GET", "/api/overview"): "overview",
    ("GET", "/api/path-split"): "overview",
    ("GET", "/api/llm-usage"): "cost",
    ("GET", "/api/series"): "cost",
    ("GET", "/api/guard/summary"): "guard",
    ("GET", "/api/guard/events"): "guard",
    ("GET", "/api/evaluation"): "quality",
    # S5: pages that used to be organization-only or one-workspace, whose rows carry a run (hence a workspace)
    ("GET", "/api/scope/summary"): "overview",
    ("GET", "/api/alerts/stuck"): "overview",
    ("GET", "/api/runs/ops"): "runs",
    ("GET", "/api/quality-monitor"): "quality",
    ("GET", "/api/quality-alerts"): "quality",
    ("GET", "/api/safety"): "guard",
    ("GET", "/api/tool-decisions/summary"): "guard",
    ("GET", "/api/attachments/summary"): "guard",
    ("GET", "/api/audit"): "audit",
    # incidents carry a workspace now (the detector runs per workspace)
    ("GET", "/api/actions"): "overview",  # Action Center: the viewer's level list over the level's run set
    ("GET", "/api/incidents"): "incidents",
    ("GET", "/api/incidents/summary"): "incidents",
    ("GET", "/api/anomaly/detections"): "incidents",
}


def current_set() -> Optional[dict]:
    """The request's department or org run set (`scope.workspace_filter()` with a `workspaces` list), or None: no level
    header, or the one-workspace path (today's behaviour). The one test every leveled handler makes."""
    from context_compiler.dashboard.scope import workspace_filter
    f = workspace_filter()
    return f if f is not None and f.get("workspaces") is not None else None


def label(f: Optional[dict]) -> dict:
    """What a leveled answer says about itself (D5, success measure 11): its level, the department and the workspaces it
    rolls up. `{}` for the one-workspace path, so that answer stays byte for byte as before."""
    if f is None or f.get("workspaces") is None:
        return {}
    return {"level": f.get("level") or None, "department": f.get("department") or None,
            "workspaces": [str(w) for w in f["workspaces"]], **({"owner": True} if f.get("owner") else {})}


#: The leveled routes whose rows are root runs under the run set, so the User level can narrow them to the person's own
#: (S8). Every other leveled route answers 403 `level_not_allowed` to `X-CC-Level: user`: its rows are not attributed.
OWN_ROWS_ROUTES = frozenset({("GET", "/api/runs"), ("GET", "/api/overview"), ("GET", "/api/scope/summary"), ("GET", "/api/runs/ops")})


def matrix() -> dict:
    """The page-by-level matrix, from the Rust core (no copy in Python)."""
    from context_compiler import _core
    return json.loads(_core.view_scopes_matrix_json())


def _resolve_raw(page: str, facts: dict, requested: dict) -> dict:
    from context_compiler import _core
    try:
        out = json.loads(_core.view_scopes_resolve_json(json.dumps(
            {"page": page, "facts": facts, "requested": requested})))
    except Exception:  # noqa: BLE001 - an old core or a bad answer is a denial
        return {"ok": False, "denied": "engine_unavailable"}
    return out if isinstance(out, dict) else {"ok": False, "denied": "engine_unavailable"}


def resolve(page: str, facts: dict, level: str = "", department: str = "", workspace: str = "") -> dict:
    """The Rust resolver's answer for `page`: the viewer's levels, departments and workspaces, and (for a requested
    level) the selected set or `denied: "level_not_allowed"`."""
    return _resolve_raw(page, facts, {"level": level, "department": department, "workspace": workspace})


def gather_facts(conn: Any, snap: Any, principal: dict, who2: dict, outside: frozenset = frozenset(), *,
                 local: bool = False, state: Any = None, attribution: bool = False) -> dict:
    """The resolver's facts for a signed-in principal (see `cc_policy::view_scopes::resolve`). Raises when the
    hierarchy cannot be read (the caller denies)."""
    import psycopg
    from context_compiler import delegated_access as da, delegation
    from context_compiler.dashboard import permissions
    sub, role = str(principal.get("sub") or ""), str(principal.get("role") or "")
    org_admin = permissions.org_admin(role)
    member = {w["id"] for w in catalog.workspaces(snap, who2) if isinstance(w, dict) and w.get("id")} - set(outside)
    names: dict = {}
    dept_of: dict = {}
    depts: list = []
    try:
        for wid, name, dep in conn.execute(
                """SELECT w.workspace_id, w.name, COALESCE(m.department_id, '') FROM cc_workspaces w
                   LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id
                   WHERE w.org_id = %s AND w.status = 'active'""", (catalog.ORG_DEFAULT,)).fetchall():
            names[wid], dept_of[wid] = name, dep
        depts = conn.execute("SELECT department_id, name FROM cc_departments WHERE org_id = %s AND status = 'active' "
                             "ORDER BY name", (catalog.ORG_DEFAULT,)).fetchall()
        # the organization's own workspaces are the whole universe: a catalog snapshot that lists another organization's
        # workspace (an org admin's snapshot spans the install) never adds it to this organization's options
        member &= set(names)
    except psycopg.errors.UndefinedTable:  # a database from before the hierarchy: workspaces from the catalog alone
        conn.rollback()
        names = {w["id"]: w.get("name") or w["id"] for w in catalog.workspaces(snap, who2) if isinstance(w, dict)}
    admin_of: set = set()
    if not org_admin and not local:
        admin_of = set(delegation.delegated_scopes(conn, sub).get("department_admin") or [])
    actor = da.actor_facts(conn, principal, ws_admin=lambda _ws: False, state=state) if admin_of else None
    departments = []
    for dep_id, dep_name in depts:
        allowed = org_admin
        if not allowed and dep_id in admin_of:
            lin = da.department_lineage(conn, dep_id)
            allowed = bool(lin) and bool(delegation.decide(actor, METRICS_ACTION, lin).get("allowed"))
        departments.append({"id": dep_id, "name": dep_name, "metrics": bool(allowed),
                            "workspaces": sorted(w for w, d in dept_of.items() if d == dep_id)})
    from context_compiler import privacy_stage
    workspaces = [{"id": w, "name": names.get(w) or w, "department_id": dept_of.get(w, ""), "member": w in member,
                   # the User level needs the person recorded: only a Standard workspace stores the raw principal on a run;
                   # a pseudonymous, aggregate-only or record-nothing one does not, so "my runs" cannot be listed there (S8)
                   "attributed": attribution and w in member and _stores_person(privacy_stage, conn, w)}
                  for w in sorted(set(names) | member)]
    return {"local": bool(local), "org_admin": bool(org_admin), "departments": departments, "workspaces": workspaces}


def _stores_person(privacy_stage: Any, conn: Any, workspace: str) -> bool:
    try:
        return privacy_stage.of(conn, workspace).mode == "standard"
    except Exception:  # noqa: BLE001 - a mode that cannot be read is "not known to store the person"
        return False


def facts_from_monitor_scope(conn: Any, scope: dict) -> dict:
    """The resolver's facts from the Control tower's own scope (`monitoring_scope.scope_for`: org, department or
    workspace ids the caller may see), so the level header and the roll-up routes can never disagree about who sees what.
    A department in the scope is one whose metrics the caller reads (the same delegated authority decided it)."""
    import psycopg
    kind = scope.get("kind")
    ws_ids = list(scope.get("workspace_ids") or [])
    names: dict = {}
    dept_of: dict = {}
    dnames: dict = {}
    try:
        if ws_ids:
            for wid, name, dep in conn.execute(
                    """SELECT w.workspace_id, w.name, COALESCE(m.department_id, '') FROM cc_workspaces w
                       LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id
                       WHERE w.workspace_id = ANY(%s)""", (ws_ids,)).fetchall():
                names[wid], dept_of[wid] = name, dep
        dids = list(scope.get("department_ids") or [])
        if dids:
            dnames = dict(conn.execute("SELECT department_id, name FROM cc_departments WHERE department_id = ANY(%s)", (dids,)).fetchall())
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    departments = [{"id": d, "name": dnames.get(d) or d, "metrics": True,
                    "workspaces": sorted(w for w, x in dept_of.items() if x == d)} for d in sorted(dnames)]
    workspaces = [{"id": w, "name": names.get(w) or w, "department_id": dept_of.get(w, ""), "member": True} for w in sorted(ws_ids)]
    return {"local": bool(scope.get("local")), "org_admin": kind == "org" and not scope.get("local"),
            "departments": departments, "workspaces": workspaces}


def all_namespace_ids(conn: Any) -> list:
    """Every namespace id plus `ns_unassigned`: the namespace list of a department or org run set. D6 reads run
    metadata of every namespace of the covered workspaces, so no per-namespace narrowing applies at those levels."""
    ids = [r[0] for r in conn.execute("SELECT namespace_id FROM cc_namespaces").fetchall()]
    return sorted(set(ids) | {"ns_unassigned"})


def parse_header(headers: Any) -> Optional[dict]:
    """None when the request carries no `X-CC-Level` (today's behaviour exactly), else the requested level and
    department as sent (not yet validated)."""
    raw = headers.get(LEVEL_HEADER)
    if raw is None:
        return None
    return {"level": str(raw).strip().lower()[:16], "department": str(headers.get(DEPARTMENT_HEADER) or "").strip()[:64]}
