"""Who may see which monitoring roll-ups (enterprise model section 3, D-E2): the caller's scope, resolved server-side.

`scope_for(conn, principal_id, role, workspace_header=None)` answers
`{"kind": "org"|"department"|"workspace"|"application"|"none", "department_ids", "workspace_ids", "application_ids"}`:
the entities the caller may see. Every monitoring query filters by these ids in SQL (the scope predicate); nothing is
hidden in the UI.

When the delegated-roles module (`context_compiler.delegation`, E1) is installed its `effective_scope_for` is the
authority. Without it (or when it answers `none`) the existing roles apply: the dashboard admin role is the
organization; anyone else sees the workspaces they are a member of (directly or through a group); everyone else
nothing. Workspace and department lists are always completed from the database so a department scope carries its
workspaces and a workspace scope carries its applications.
"""
from __future__ import annotations

from typing import Any, Optional

KINDS = ("org", "department", "workspace", "application", "none")
MAX_IDS = 5000


def _none() -> dict:
    return {"kind": "none", "department_ids": [], "workspace_ids": [], "application_ids": []}


def _ids(value: Any) -> list:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return sorted({v for v in value if isinstance(v, str) and 0 < len(v) <= 64})[:MAX_IDS]


def _delegated(conn: Any, principal_id: str, role: str) -> Optional[dict]:
    try:
        import importlib
        delegation = importlib.import_module("context_compiler.delegation")  # E1; honours the module registry (tests swap it)
    except ImportError:
        return None
    fn = getattr(delegation, "effective_scope_for", None)
    if fn is None:
        return None
    # The dashboard role of a delegated administrator is not its delegated role (a department admin signs in as a
    # viewer): ask the authority for the caller's role and for each delegated role, and keep the widest answer
    # (org > department, department ids united). Each answer is the authority's own; nothing is widened here.
    answers = []
    for r in dict.fromkeys((role, "auditor", "department_admin", "application_owner")):
        out = fn(conn, principal_id, r)
        if not isinstance(out, dict) or out.get("kind") not in KINDS:
            return _none()  # a malformed answer from the authority is a denial, never a widening
        if out["kind"] != "none":
            answers.append({"kind": out["kind"], "department_ids": _ids(out.get("department_ids")),
                            "workspace_ids": _ids(out.get("workspace_ids")), "application_ids": _ids(out.get("application_ids"))})
    if not answers:
        return _none()
    for a in answers:
        if a["kind"] == "org":
            return a
    deps = [a for a in answers if a["kind"] == "department"]
    if deps:
        return {"kind": "department", "department_ids": _ids({i for a in deps for i in a["department_ids"]}),
                "workspace_ids": _ids({i for a in deps for i in a["workspace_ids"]}), "application_ids": []}
    return answers[0]


def _member_workspaces(conn: Any, principal_id: str) -> list:
    rows = conn.execute(
        """SELECT m.workspace_id FROM cc_workspace_members m JOIN cc_workspaces w ON w.workspace_id = m.workspace_id
           WHERE m.principal_id = %s AND w.status = 'active'
           UNION
           SELECT m.workspace_id FROM cc_group_members g JOIN cc_workspace_members m ON m.principal_id = g.group_id
           JOIN cc_workspaces w ON w.workspace_id = m.workspace_id
           WHERE g.member_id = %s AND w.status = 'active'
           LIMIT %s""", (principal_id, principal_id, MAX_IDS)).fetchall()
    return sorted(r[0] for r in rows)


def _fallback(conn: Any, principal_id: str, role: str) -> dict:
    from context_compiler.dashboard import permissions
    if permissions.org_admin(role):
        return {**_none(), "kind": "org"}
    if not principal_id:
        return _none()
    ws = _member_workspaces(conn, principal_id)
    return {**_none(), "kind": "workspace", "workspace_ids": ws} if ws else _none()


def complete(conn: Any, scope: dict, org_id: str) -> dict:
    """Fill the id lists down the hierarchy: org -> every workspace and department of the org; department -> its
    workspaces; workspace / department -> their applications. Ids outside `org_id` are dropped."""
    kind = scope["kind"]
    if kind == "none":
        return _none()
    deps, wss, apps = set(scope["department_ids"]), set(scope["workspace_ids"]), set(scope["application_ids"])
    if kind == "org":
        deps = {r[0] for r in conn.execute("SELECT department_id FROM cc_departments WHERE org_id = %s LIMIT %s",
                                            (org_id, MAX_IDS)).fetchall()} if _has(conn, "cc_departments") else set()
        wss = {r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspaces WHERE org_id = %s AND status = 'active' LIMIT %s",
                                           (org_id, MAX_IDS)).fetchall()}
    else:
        if deps and _has(conn, "cc_workspace_departments"):
            wss |= {r[0] for r in conn.execute(
                "SELECT workspace_id FROM cc_workspace_departments WHERE department_id = ANY(%s) AND org_id = %s LIMIT %s",
                (sorted(deps), org_id, MAX_IDS)).fetchall()}
        wss = {r[0] for r in conn.execute(
            "SELECT workspace_id FROM cc_workspaces WHERE workspace_id = ANY(%s) AND org_id = %s AND status = 'active'",
            (sorted(wss), org_id)).fetchall()} if wss else set()
    if _has(conn, "cc_applications"):
        if wss:
            apps |= {r[0] for r in conn.execute(
                "SELECT application_id FROM cc_applications WHERE workspace_id = ANY(%s) LIMIT %s",
                (sorted(wss), MAX_IDS)).fetchall()}
        if apps:  # an application owner's applications stay inside the org
            apps = {r[0] for r in conn.execute(
                """SELECT a.application_id FROM cc_applications a JOIN cc_workspaces w ON w.workspace_id = a.workspace_id
                   WHERE a.application_id = ANY(%s) AND w.org_id = %s""", (sorted(apps), org_id)).fetchall()}
    return {"kind": kind, "department_ids": sorted(deps)[:MAX_IDS], "workspace_ids": sorted(wss)[:MAX_IDS],
            "application_ids": sorted(apps)[:MAX_IDS]}


_TABLES: dict = {}


def _has(conn: Any, table: str) -> bool:
    if table not in _TABLES:
        _TABLES[table] = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0]
    return bool(_TABLES[table])


def scope_for(conn: Any, principal_id: str, role: str, workspace_header: Optional[str] = None,
              org_id: str = "org_default", local: bool = False) -> dict:
    """The caller's monitoring scope. `local` (single-user install): the org view collapses to the one workspace
    (`workspace_header`, default ws_default) and no department appears. Any failure is the `none` scope."""
    if local:
        ws = workspace_header or "ws_default"
        return {"kind": "org", "department_ids": [], "workspace_ids": [ws], "application_ids": _local_apps(conn, ws),
                "local": True}
    scope = _delegated(conn, principal_id, role)
    if scope is None or scope["kind"] == "none":
        fb = _fallback(conn, principal_id, role)
        if scope is None or fb["kind"] != "none":
            scope = fb
    out = complete(conn, scope, org_id)
    if workspace_header and workspace_header in out["workspace_ids"]:
        out["selected_workspace"] = workspace_header
    return out


def _local_apps(conn: Any, ws: str) -> list:
    if not _has(conn, "cc_applications"):
        return []
    return sorted(r[0] for r in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = %s LIMIT %s",
                                             (ws, MAX_IDS)).fetchall())


def cache_key(scope: dict) -> str:
    """A stable key of the scope for cache keys: two callers share a cached roll-up only when they see the same ids."""
    import hashlib
    text = "|".join([scope.get("kind", "none"), ",".join(scope.get("department_ids") or ()),
                     ",".join(scope.get("workspace_ids") or ()), ",".join(scope.get("application_ids") or ())])
    return hashlib.sha256(text.encode()).hexdigest()[:24]
