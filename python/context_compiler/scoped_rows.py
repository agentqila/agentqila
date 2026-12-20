"""Workspace, department and owner scope of the rows of an admin list (Reconciliation, org Agents, org Tools, the CapMesh
registry, the audit logs).

Which workspaces and departments a row belongs to, the chips, the filter predicate, the dropdown options and the department
roll-up are Rust's answer (`cc-policy` `view_scopes.row_scopes`). This module only gathers the facts (the active workspaces and
departments, what the viewer may see) and carries the answer back. Nothing here decides who sees what.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.scoped_rows")

_MAX_IDS = 50


def ids_of(raw: Any) -> list:
    """The ids of a comma separated query value (at most 50, each at most 64 characters)."""
    return [x for x in (p.strip()[:64] for p in str(raw or "")[:2000].split(",")) if x][:_MAX_IDS]


def filter_of(workspace: str = "", department: str = "", owner: str = "") -> Optional[dict]:
    """`{"workspaces", "departments", "owners"}` from the query values, or None when nothing is chosen."""
    flt = {"workspaces": ids_of(workspace), "departments": ids_of(department), "owners": ids_of(owner)}
    return flt if any(flt.values()) else None


def viewer_scope(request: Any, get_db: Callable[[], Any], page: str) -> dict:
    """`{"org_wide": bool, "workspaces": [id], "departments": [id]}`: what the signed-in viewer may see on `page`
    (the view-scope resolver: an organization admin everything, a department admin their department's workspaces, a
    workspace admin their own). When the facts cannot be read the answer is as narrow as it can be: an organization admin
    keeps the whole organization (the route is theirs anyway), anyone else sees nothing."""
    from context_compiler import view_level, view_scopes_api
    from context_compiler.dashboard import permissions, scope
    principal = getattr(request.state, "user", None) or {}
    admin = permissions.org_admin(str(principal.get("role") or ""))
    guard = getattr(request.state, "cc_scope_guard", None)
    if guard is None and not principal:
        return {"org_wide": admin, "workspaces": [], "departments": []}
    try:
        facts = view_scopes_api._facts(guard, principal, get_db, getattr(request.state, "cc_view_as", None))
        out = view_level.resolve(page, facts, workspace=scope.request_workspace(request.headers))
        if not out.get("ok"):
            raise RuntimeError("unresolved")
    except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
        logger.warning("scoped_rows viewer failed: %s", type(e).__name__)
        return {"org_wide": admin, "workspaces": [], "departments": []}
    return {"org_wide": bool(facts.get("org_admin") or facts.get("local")),
            "workspaces": [w["id"] for w in out.get("workspaces") or []],
            "departments": [d["id"] for d in out.get("departments") or []]}


def catalog_of(conn: Any) -> dict:
    """`{"workspaces": [{id, name, department_id}], "departments": [{id, name}]}` of the active ones (empty on an older
    database without the hierarchy tables)."""
    from context_compiler import catalog
    try:
        names = conn.execute("SELECT workspace_id, name FROM cc_workspaces WHERE org_id = %s AND status = 'active'",
                             (catalog.ORG_DEFAULT,)).fetchall()
        dept = dict(conn.execute("SELECT workspace_id, department_id FROM cc_workspace_departments").fetchall())
        deps = conn.execute("SELECT department_id, name FROM cc_departments WHERE org_id = %s AND status = 'active'",
                            (catalog.ORG_DEFAULT,)).fetchall()
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"workspaces": [], "departments": []}
    return {"workspaces": [{"id": w, "name": n, "department_id": dept.get(w) or ""} for w, n in names],
            "departments": [{"id": d, "name": n} for d, n in deps]}


def row_scopes(conn: Any, rows: list, viewer: dict, flt: Optional[dict] = None) -> dict:
    """Rust's `row_scopes` for `rows` ([{id, workspaces: [id], departments?: [id], owner?, sums?: {k: n}}]) as `viewer`
    (from `viewer_scope`) sees them, narrowed by `flt` (from `filter_of`)."""
    request = {"rows": rows, "catalog": catalog_of(conn), "org_wide": bool(viewer.get("org_wide")),
               "visible": {"workspaces": list(viewer.get("workspaces") or []), "departments": list(viewer.get("departments") or [])}}
    if flt:
        request["filter"] = flt
    out = json.loads(_core.view_scopes_row_scopes_json(json.dumps(request)))
    if not out.get("ok"):
        raise RuntimeError("row scopes unavailable")
    return out


def audit_rows(conn: Any, rows: list, viewer: dict, flt: Optional[dict], limit: int) -> list:
    """Audit rows (`{id, resource_id, actor, ...}`) with the workspace and department each is about, narrowed by `flt`. A row
    is about a workspace when its `resource_id` is the workspace's id or the id of one of its applications, and about a
    department when it is the department's id; a row about anything else (a user, a setting) has neither and is found under
    "no workspace". Which rows a scoped viewer may see and the filter are Rust's answer (`view_scopes.row_scopes`)."""
    apps = dict(conn.execute("SELECT application_id, workspace_id FROM cc_applications").fetchall()) if rows else {}
    cat = catalog_of(conn)
    ws_ids = {w["id"] for w in cat["workspaces"]}
    dep_ids = {d["id"] for d in cat["departments"]}
    keyed = [{**r, "_k": str(r["id"])} for r in rows]
    request = []
    for r in keyed:
        res = r.get("resource_id") or ""
        request.append({"id": r["_k"], "workspaces": [res] if res in ws_ids else ([apps[res]] if res in apps else []),
                        "departments": [res] if res in dep_ids else []})
    out = row_scopes(conn, request, viewer, flt)
    return [{k: v for k, v in r.items() if k != "_k"} for r in narrow(keyed, out, "_k")][:limit]


def narrow(items: list, out: dict, key: str) -> list:
    """`items` without the rows Rust hid from this viewer and (when a filter is active) without the ones it did not match,
    each given its `scope` (`{workspaces, departments, workspace_chips, department_chips, owner}`)."""
    keep = set(out["rows"])
    if out.get("matches") is not None:
        keep &= set(out["matches"])
    return [{**it, "scope": out["rows"][it[key]]} for it in items if it[key] in keep]
