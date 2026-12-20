"""Effective access of one person, and the role-to-permission matrix (access plan, phase A). Account console routes,
org admins only, 404 outside shared mode:

- `GET /api/account/users/{id}/access`: what the person can do, where, and why. The rows (principal, groups, org role
  mappings, workspace memberships, delegations, catalog grants, the hierarchy) are read here; the answer per node
  (org, department, workspace, namespace: role, source, allowed actions) is Rust's (`cc_catalog::effective_access`
  through `_core.catalog_effective_access`), which asks the same deciders as every route. `credentials` lists the
  keys the person holds or owns (service principals, workspace tokens, device logins, API keys): owner, scope, expiry,
  last use. Never a secret, hash or token prefix.
- `GET /api/account/roles`: the role-to-permission matrix of the Rust action registry (read-only).

No policy lives in this module: it loads rows and carries JSON across the binding."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool

from context_compiler import _core, catalog, catalog_store, custom_role_store, idp
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.access_view")

ID_SEG = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
MAX_ROWS = 1000
MAPPING_PREFIX = "mapping:"
#: the token name the device-code login mints (oauth_api)
DEVICE_LOGIN_NAME = "cc login"

ROUTES = (("GET", "/api/account/users/{user_id}/access"), ("GET", "/api/account/roles"))


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _call(request: dict) -> Optional[dict]:
    """The core's answer, or None when it fails (a failure is never an empty grant)."""
    try:
        out = json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception:  # noqa: BLE001
        return None
    return out if out.get("ok") is True else None


def role_matrix() -> Optional[dict]:
    """The role-to-permission matrix from the Rust registry: `{roles: [{role, ceiling, permissions}], actions,
    delegated_roles, delegated_actions}`; None when the core fails."""
    out = _call({"op": "role_matrix"})
    if out is None:
        return None
    out.pop("ok", None)
    return out


def role_managed(account: Optional[dict], has_group_role: bool) -> bool:
    """Whether the org role comes from group mappings: an SSO-made account (or no account) with a mapped group."""
    return bool(account is None or account.get("sso")) and has_group_role


def org_roles(conn: Any, ids: list, accounts: dict) -> dict:
    """`{id: {role, managed}}` for many users in two reads: the same decision as the access view (`role_managed`; the
    managed role is the core's `org_role` over the person's active groups). `accounts` maps a username to its
    dashboard account `{role}` (absent: no account). `sso` is read here per user."""
    ids = [i for i in ids if isinstance(i, str)]
    if not ids:
        return {}
    sso = {r[0] for r in conn.execute(
        "SELECT username FROM cc_sso_accounts WHERE username = ANY(%s) AND principal_id = username", (ids,)).fetchall()}
    by_user: dict = {}
    for member, gid, role in conn.execute(
            """SELECT gm.member_id, gm.group_id, m.role FROM cc_group_members gm
               JOIN cc_org_role_mappings m ON m.group_id = gm.group_id
               JOIN cc_principals gp ON gp.principal_id = gm.group_id AND gp.kind = 'group' AND gp.status = 'active'
               WHERE gm.member_id = ANY(%s) ORDER BY gm.group_id""", (ids,)).fetchall():
        by_user.setdefault(member, []).append({"group": gid, "role": role})
    out = {}
    for i in ids:
        acc = accounts.get(i)
        account = None if acc is None else {"role": str(acc.get("role") or ""), "sso": i in sso}
        maps = by_user.get(i, [])
        if role_managed(account, bool(maps)):
            out[i] = {"role": idp.org_role([m["group"] for m in maps], maps), "managed": True}
        else:
            out[i] = {"role": str((account or {}).get("role") or ""), "managed": False}
    return out


def _facts(conn: Any, user: str, org: str, account: Optional[dict], mode: str) -> Optional[dict]:
    """The stored facts for `user` as the core takes them; None when the principal is unknown."""
    p = conn.execute("SELECT kind, status, display_name FROM cc_principals WHERE principal_id = %s", (user,)).fetchone()
    if p is None:
        return None
    groups = {gid: (name or gid) for gid, name in conn.execute(
        """SELECT gp.principal_id, gp.display_name FROM cc_group_members gm
           JOIN cc_principals gp ON gp.principal_id = gm.group_id
           WHERE gm.member_id = %s AND gp.kind = 'group' AND gp.status = 'active' ORDER BY gp.principal_id""",
        (user,)).fetchall()}
    gids = list(groups)
    group_roles = [{"group": groups.get(g, g), "role": r} for g, r in conn.execute(
        "SELECT group_id, role FROM cc_org_role_mappings WHERE group_id = ANY(%s) ORDER BY group_id",
        (gids,)).fetchall()] if gids else []

    def name_of(gid: str) -> str:
        return groups.get(gid, gid)

    memberships = []
    for wid, role, who, by in conn.execute(
            """SELECT workspace_id, ws_role, principal_id, added_by FROM cc_workspace_members
               WHERE principal_id = %s OR principal_id = ANY(%s) ORDER BY workspace_id, principal_id""",
            (user, gids)).fetchall():
        if who != user:
            via = "group:" + name_of(who)
        elif isinstance(by, str) and by.startswith(MAPPING_PREFIX):
            via = "group:" + name_of(by[len(MAPPING_PREFIX):])
        else:
            via = "manual"
        memberships.append({"workspace": wid, "ws_role": role, "via": via})
    grants = [{"scope": s, "privilege": pr, "via": "manual" if who == user else "group:" + name_of(who)}
              for s, pr, who in conn.execute(
                  """SELECT scope_id, privilege, principal FROM cc_catalog_grants
                     WHERE principal = %s OR principal = ANY(%s) ORDER BY scope_id, principal""",
                  (user, gids)).fetchall()]
    row = conn.execute("SELECT name FROM cc_organizations WHERE org_id = %s", (org,)).fetchone()
    _version, nodes = catalog_store.read_nodes(conn)
    workspaces = [{"id": w, "name": n, "department_id": d or ""} for w, n, d in conn.execute(
        """SELECT w.workspace_id, w.name, COALESCE(m.department_id, '') FROM cc_workspaces w
           LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id
           WHERE w.org_id = %s AND w.status = 'active' ORDER BY w.workspace_id""", (org,)).fetchall()]
    departments = [{"id": d, "name": n} for d, n in conn.execute(
        "SELECT department_id, name FROM cc_departments WHERE org_id = %s AND status = 'active' ORDER BY name",
        (org,)).fetchall()]
    delegations = [{"role": r, "scope_kind": k, "scope_id": s} for r, k, s in conn.execute(
        """SELECT role, scope_kind, scope_id FROM cc_delegations
           WHERE org_id = %s AND principal_id = %s AND revoked_at IS NULL ORDER BY created_at, delegation_id""",
        (org, user)).fetchall()]

    # the org role: a hand-made account's own; an SSO-made account (or no account) follows the group mappings
    managed = role_managed(account, bool(group_roles))
    if managed:
        role = idp.org_role(gids, [{"group": g, "role": r} for g, r in conn.execute(
            "SELECT group_id, role FROM cc_org_role_mappings WHERE group_id = ANY(%s)", (gids,)).fetchall()])
    else:
        role = str((account or {}).get("role") or "")
    return {"op": "effective_access", "mode": mode, "sub": user, "org": {"id": org, "name": row[0] if row else org},
            "org_role": role, "org_role_managed": managed, "principal_kind": p[0], "group_roles": group_roles, "nodes": nodes,
            "grants": grants, "departments": departments, "workspaces": workspaces, "memberships": memberships,
            "delegations": delegations, "custom_roles": custom_role_store.facts_for(conn, org, user, groups),
            "_principal": {"kind": p[0], "status": p[1], "name": p[2]},
            "_groups": [{"id": g, "name": n} for g, n in groups.items()]}


def credentials(conn: Any, user: str) -> list:
    """The keys `user` holds or owns, as `[{kind, id, label, owner, scope, expires_at, last_used_at, status}]`:
    service principals the person created (or is), workspace tokens, device logins and API keys held by the person or
    by those service principals. `kind` is service_principal | workspace_token | device_login | api_key. Never a
    secret, a hash or a token prefix."""
    out: list = []
    sps = conn.execute(
        """SELECT c.client_id, c.principal_id, p.display_name, c.created_by, c.created_at FROM cc_service_credentials c
           JOIN cc_principals p ON p.principal_id = c.principal_id
           WHERE c.revoked_at IS NULL AND (c.principal_id = %s OR c.created_by = %s) ORDER BY c.created_at DESC""",
        (user, user)).fetchall()
    sp_ids = sorted({r[1] for r in sps})
    scopes: dict = {}
    last: dict = {}
    if sp_ids:
        for pid, wid in conn.execute(
                "SELECT principal_id, workspace_id FROM cc_workspace_members WHERE principal_id = ANY(%s) "
                "ORDER BY workspace_id", (sp_ids,)).fetchall():
            scopes.setdefault(pid, []).append(wid)
        last = {pid: ts for pid, ts in conn.execute(
            "SELECT principal_id, MAX(last_used_at) FROM cc_workspace_tokens WHERE principal_id = ANY(%s) "
            "GROUP BY principal_id", (sp_ids,)).fetchall()}
    for client_id, pid, name, created_by, _created in sps:
        out.append({"kind": "service_principal", "id": client_id, "label": name or pid, "owner": created_by,
                    "scope": "workspaces: " + (", ".join(scopes.get(pid, ())) or "none"), "expires_at": None,
                    "last_used_at": _iso(last.get(pid)), "status": "active"})
    holders = sorted({user, *sp_ids})
    for tid, kind, name, pid, wid, exp, used in conn.execute(
            """SELECT token_id, kind, name, principal_id, workspace_id, expires_at, last_used_at
               FROM cc_workspace_tokens WHERE principal_id = ANY(%s) AND revoked_at IS NULL AND kind <> 'sp_access'
               ORDER BY created_at DESC, token_id""", (holders,)).fetchall():
        k = "api_key" if kind == "gateway_key" else "device_login" if name == DEVICE_LOGIN_NAME else "workspace_token"
        expired = exp is not None and exp.timestamp() <= _now()
        out.append({"kind": k, "id": tid, "label": name, "owner": pid, "scope": "workspace: " + wid,
                    "expires_at": _iso(exp), "last_used_at": _iso(used), "status": "expired" if expired else "active"})
    return out


def _now() -> float:
    import time
    return time.time()


def view(conn: Any, user: str, *, org: str = catalog.ORG_DEFAULT, account: Optional[dict] = None,
         mode: str = "shared") -> Optional[dict]:
    """The access view of `user`: `{user, kind, status, org_role, mode, nodes, groups, credentials}`; None when the
    principal is unknown. Raises RuntimeError when the core cannot answer (the caller says so; no empty grant)."""
    facts = _facts(conn, user, org, account, mode)
    if facts is None:
        return None
    meta, groups = facts.pop("_principal"), facts.pop("_groups")
    out = _call(facts)
    if out is None:
        raise RuntimeError("the access core could not answer")
    return {"user": user, "name": meta["name"], "kind": meta["kind"], "status": meta["status"],
            "org_role": out["org_role"], "mode": out["mode"], "nodes": out["nodes"], "groups": groups,
            "credentials": credentials(conn, user)[:MAX_ROWS]}


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    """Both routes: ROUTE_PERMISSIONS `users`, ROUTE_SCOPES `account` (org admins only), 404 outside shared mode."""
    def shared() -> bool:
        """Whether the workspace hierarchy is on: a shared install, or a local one with CC_LOCAL_WORKSPACES not off."""
        return workspace_mode.workspace_features(app)

    def account_of(conn: Any, user: str) -> Optional[dict]:
        from context_compiler import idp_store
        users = getattr(app.state, "users", None)
        acc = users.get_user(user) if users is not None else None
        if acc is None:
            return None
        return {"role": str(acc.role), "sso": idp_store.is_sso_account(conn, user, user)}

    def read(user: str):
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                try:
                    return view(conn, user, account=account_of(conn, user)), None
                finally:
                    conn.rollback()
        except ws_store.WorkspaceWriteError as e:
            return None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("access view failed: %s", type(e).__name__)
            return None, _bad(503, "access view failed")

    @app.get("/api/account/users/{user_id}/access")
    async def user_access(user_id: str):
        if not shared():
            return _bad(404, "not found")
        if not ID_SEG.match(user_id):
            return _bad(404, "no such user")
        out, err = await run_in_threadpool(read, user_id)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "no such user")
        return out

    @app.get("/api/account/roles")
    async def roles():
        if not shared():
            return _bad(404, "not found")
        out = await run_in_threadpool(role_matrix)
        return out if out is not None else _bad(503, "role matrix unavailable")
