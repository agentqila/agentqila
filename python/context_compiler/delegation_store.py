"""Delegated administration rows (enterprise model D-E1): who holds department admin, application owner or auditor,
over which scope. Persistence only: every decision (may this caller appoint, revoke, list) is the Rust core's
(`cc_catalog::delegated`, through `_core.catalog_decide` op `delegated_decide`); this module reads and writes rows.

Schema (additive, idempotent): `cc_delegations`, one row per grant; a revoke stamps `revoked_at` (rows are never
deleted, so the history stays). Same-organization foreign keys tie a department scope to a department of the row's
organization and an application scope to an application of a workspace of that organization. At most one active row
per (principal, role, scope). Delegations are configuration: a workspace data erase keeps them (like members)."""
from __future__ import annotations

import json
import logging
import secrets
from typing import Any, Optional

from context_compiler import catalog_store
from context_compiler import workspace_store as ws

logger = logging.getLogger("context_compiler.delegation_store")

ROLES = ("department_admin", "application_owner", "auditor")
#: role -> the scope kinds it can be granted at
ROLE_SCOPES = {"department_admin": ("department",), "application_owner": ("application",), "auditor": ("org", "department")}

SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS cc_application_workspace_identity ON cc_applications(application_id, workspace_id);
CREATE TABLE IF NOT EXISTS cc_delegations (
 delegation_id VARCHAR(48) PRIMARY KEY,
 org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
 principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
 role VARCHAR(32) NOT NULL CHECK (role IN ('department_admin','application_owner','auditor')),
 scope_kind VARCHAR(16) NOT NULL CHECK (scope_kind IN ('org','department','application')),
 scope_id VARCHAR(64) NOT NULL,
 department_id VARCHAR(48),
 workspace_id VARCHAR(48),
 application_id VARCHAR(48),
 version BIGINT NOT NULL DEFAULT 1,
 created_by VARCHAR(255) NOT NULL,
 created_by_role VARCHAR(32) NOT NULL DEFAULT '',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 revoked_at TIMESTAMPTZ,
 revoked_by VARCHAR(255),
 FOREIGN KEY (department_id, org_id) REFERENCES cc_departments(department_id, org_id),
 FOREIGN KEY (workspace_id, org_id) REFERENCES cc_workspaces(workspace_id, org_id),
 FOREIGN KEY (application_id, workspace_id) REFERENCES cc_applications(application_id, workspace_id),
 CHECK ((role = 'department_admin' AND scope_kind = 'department')
     OR (role = 'application_owner' AND scope_kind = 'application')
     OR (role = 'auditor' AND scope_kind IN ('org','department'))),
 CHECK ((scope_kind = 'org' AND scope_id = org_id AND department_id IS NULL AND application_id IS NULL)
     OR (scope_kind = 'department' AND department_id = scope_id AND application_id IS NULL)
     OR (scope_kind = 'application' AND application_id = scope_id AND workspace_id IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS cc_delegation_active ON cc_delegations(principal_id, role, scope_kind, scope_id)
 WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS cc_delegation_principal ON cc_delegations(principal_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS cc_delegation_department ON cc_delegations(department_id) WHERE revoked_at IS NULL;
"""

_COLS = ("delegation_id", "org_id", "principal_id", "role", "scope_kind", "scope_id", "department_id", "workspace_id",
         "application_id", "version", "created_by", "created_by_role", "created_at", "revoked_at", "revoked_by")


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


def _row(r) -> dict:
    d = dict(zip(_COLS, r))
    for k in ("created_at", "revoked_at"):
        if d[k] is not None:
            d[k] = d[k].isoformat()
    return d


def listing(conn: Any, org: str, *, department_id: Optional[str] = None, application_id: Optional[str] = None,
            scope_kind: Optional[str] = None, include_revoked: bool = False) -> list:
    """Active delegations of `org` (optionally one department's, including its applications', or one application's)."""
    where, args = ["org_id = %s"], [org]
    if department_id is not None:
        where.append("(department_id = %s OR workspace_id IN (SELECT workspace_id FROM cc_workspace_departments "
                     "WHERE department_id = %s))")
        args += [department_id, department_id]
    if application_id is not None:
        where.append("application_id = %s")
        args.append(application_id)
    if scope_kind is not None:
        where.append("scope_kind = %s")
        args.append(scope_kind)
    if not include_revoked:
        where.append("revoked_at IS NULL")
    sql = f"SELECT {', '.join(_COLS)} FROM cc_delegations WHERE {' AND '.join(where)} ORDER BY created_at, delegation_id"
    return [_row(r) for r in conn.execute(sql, args).fetchall()]


def lineage(conn: Any, org: str, scope_kind: str, scope_id: str) -> Optional[dict]:
    """The resource ancestry of a scope (`org_id`, `department_id`, `workspace_id`, `application_id`), or None when
    the scope is not in `org`."""
    if scope_kind == "org":
        return {"org_id": org, "department_id": "", "workspace_id": "", "application_id": ""} if scope_id == org else None
    if scope_kind == "department":
        r = conn.execute("SELECT org_id FROM cc_departments WHERE department_id = %s", (scope_id,)).fetchone()
        return {"org_id": r[0], "department_id": scope_id, "workspace_id": "", "application_id": ""} if r else None
    if scope_kind == "application":
        r = conn.execute("SELECT w.org_id, COALESCE(m.department_id, ''), a.workspace_id FROM cc_applications a "
                         "JOIN cc_workspaces w ON w.workspace_id = a.workspace_id "
                         "LEFT JOIN cc_workspace_departments m ON m.workspace_id = a.workspace_id "
                         "WHERE a.application_id = %s", (scope_id,)).fetchone()
        return {"org_id": r[0], "department_id": r[1], "workspace_id": r[2], "application_id": scope_id} if r else None
    return None


def create(conn: Any, org: str, body: Any, actor: str, actor_role: str) -> dict:
    """Insert one delegation (the caller has had the Rust decision). Raises WorkspaceWriteError on a bad body or an
    unknown principal / scope, `_Conflict('delegation_exists')` on a duplicate active grant."""
    from context_compiler.workspace_api import _Conflict
    if not isinstance(body, dict) or set(body) - {"principal_id", "role", "scope_kind", "scope_id"}:
        raise ws.WorkspaceWriteError("invalid_delegation_fields")
    principal, role, kind, sid = (body.get(k) for k in ("principal_id", "role", "scope_kind", "scope_id"))
    if role not in ROLES or kind not in ROLE_SCOPES[role] or not isinstance(sid, str) or not isinstance(principal, str):
        raise ws.WorkspaceWriteError("invalid_delegation_role_or_scope")
    p = conn.execute("SELECT kind, status FROM cc_principals WHERE principal_id = %s", (principal,)).fetchone()
    if not p or p[0] != "user" or p[1] != "active":
        raise ws.WorkspaceWriteError("principal_not_found")
    lin = lineage(conn, org, kind, sid)
    if lin is None or lin["org_id"] != org:
        raise ws.WorkspaceWriteError("scope_not_found")
    if conn.execute("SELECT 1 FROM cc_delegations WHERE principal_id=%s AND role=%s AND scope_kind=%s AND scope_id=%s "
                    "AND revoked_at IS NULL", (principal, role, kind, sid)).fetchone():
        raise _Conflict("delegation_exists")
    did = "dlg_" + secrets.token_hex(12)
    conn.execute(
        "INSERT INTO cc_delegations (delegation_id, org_id, principal_id, role, scope_kind, scope_id, department_id, "
        "workspace_id, application_id, created_by, created_by_role) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (did, org, principal, role, kind, sid, (lin["department_id"] or None) if kind == "department" else None,
         lin["workspace_id"] or None, lin["application_id"] or None, actor, actor_role))
    catalog_store._bump(conn)
    return get(conn, org, did)


def get(conn: Any, org: str, delegation_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(_COLS)} FROM cc_delegations WHERE org_id = %s AND delegation_id = %s",
                     (org, delegation_id)).fetchone()
    return _row(r) if r else None


def revoke(conn: Any, org: str, delegation_id: str, actor: str) -> Optional[dict]:
    """Stamp `revoked_at` on an active delegation; None when there is none."""
    r = conn.execute("UPDATE cc_delegations SET revoked_at = NOW(), revoked_by = %s, version = version + 1 "
                     "WHERE org_id = %s AND delegation_id = %s AND revoked_at IS NULL RETURNING delegation_id",
                     (actor, org, delegation_id)).fetchone()
    if not r:
        return None
    catalog_store._bump(conn)
    return get(conn, org, delegation_id)


def scopes_of(conn: Any, principal_id: str) -> dict:
    """The active delegated scopes of a principal (raises on a database error; see delegation.delegated_scopes)."""
    out = {"department_admin": [], "application_owner": [], "auditor": {"org": False, "departments": []}}
    rows = conn.execute("SELECT role, scope_kind, scope_id FROM cc_delegations WHERE principal_id = %s "
                        "AND revoked_at IS NULL ORDER BY scope_id", (principal_id,)).fetchall()
    for role, kind, sid in rows:
        if role == "auditor":
            if kind == "org":
                out["auditor"]["org"] = True
            else:
                out["auditor"]["departments"].append(sid)
        elif role in out:
            out[role].append(sid)
    return out


def candidates(conn: Any, *, department_id: Optional[str] = None, application_id: Optional[str] = None) -> list:
    """Active users who may be appointed, for the dashboard select: in a department, the members of its workspaces; for
    an application, the members of its workspace; otherwise every active user. Ids and display names only."""
    base = "SELECT DISTINCT p.principal_id, p.display_name FROM cc_principals p"
    where = " WHERE p.kind = 'user' AND p.status = 'active'"
    if department_id is not None:
        sql = (base + " JOIN cc_workspace_members m ON m.principal_id = p.principal_id JOIN cc_workspace_departments d "
               "ON d.workspace_id = m.workspace_id" + where + " AND d.department_id = %s")
        args: tuple = (department_id,)
    elif application_id is not None:
        sql = (base + " JOIN cc_workspace_members m ON m.principal_id = p.principal_id JOIN cc_applications a "
               "ON a.workspace_id = m.workspace_id" + where + " AND a.application_id = %s")
        args = (application_id,)
    else:
        sql, args = base + where, ()
    return [{"id": r[0], "name": r[1] or r[0]} for r in conn.execute(sql + " ORDER BY 1 LIMIT 1000", args).fetchall()]


def department_names(conn: Any, ids: list) -> list:
    """`[{"id", "name"}]` of these departments (for the caller's own scopes)."""
    if not ids:
        return []
    return [{"id": r[0], "name": r[1]} for r in conn.execute(
        "SELECT department_id, name FROM cc_departments WHERE department_id = ANY(%s) ORDER BY name", (list(ids),)).fetchall()]


def detail(d: dict, held_as: str) -> str:
    """The audit detail of a grant or revoke: role, scope and the actor's role (never a secret)."""
    return json.dumps({"principal": d["principal_id"], "role": d["role"], "scope": f"{d['scope_kind']}:{d['scope_id']}",
                       "actor_role": held_as}, sort_keys=True)[:1000]
