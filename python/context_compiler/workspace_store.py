"""C3 R2 slice 1 storage: principals, groups, workspaces, bindings, memberships, workspace access tokens and org
settings (the `-- R2 slice 1` tables of catalog_store.CATALOG_SCHEMA_SQL). Postgres I/O only; every decision is
cc-catalog's (context_compiler.catalog).

Each function takes the caller's connection and runs inside the caller's transaction; the caller commits. Every
write that can withdraw access calls `withdraw()`, which bumps `cc_auth_meta.epoch` and queues
`NOTIFY cc_auth, '<epoch>'` in the same transaction, so the notification is delivered exactly when (and only if)
the write commits (spec 6.4). Workspace, binding, membership and group writes also bump `cc_catalog_meta.version` so
snapshots rebuild. Refused writes raise WorkspaceWriteError with a fixed message that never echoes input. Token
secrets are returned once by create_token and stored only as their SHA-256 hash."""
from __future__ import annotations

import json
import time
import re
import secrets
from typing import Any, Iterable, Optional

from context_compiler import catalog
from context_compiler.dashboard import permissions
from context_compiler.catalog_store import NAME_RE, _bump, scope_refused

WS_DEFAULT = "ws_default"
#: `assigned_by` of the namespace row an unattributed run gets with its workspace row (attribution.WRITE_ASSIGNED_BY).
WRITE_ASSIGNED_BY = "attribution:default"
#: Prefixes reserved for non-user principal ids and credentials (spec 4.2); new usernames may not start with them.
RESERVED_PREFIXES = ("grp_", "sp_", "asset_", "ws_", "ccwt_", "ccsp_", "scim_")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
MAX_ACTIVE_TOKENS = 20
ACCESS = ("read_write", "read_only")
WS_ROLES = ("admin", "operator", "viewer")
#: The stored value of earlier versions: read and accepted as input, mapped to `operator` (the Rust role set does the same).
LEGACY_WS_ROLE = "user"
_WS_RANK = {"viewer": 0, "operator": 1, LEGACY_WS_ROLE: 1, "admin": 2}


def norm_ws_role(role: Any) -> Optional[str]:
    """`role` as stored: `user` is `operator`; None when it is not a workspace role."""
    if role == LEGACY_WS_ROLE:
        return "operator"
    return role if isinstance(role, str) and role in WS_ROLES else None


def is_demotion(before: Optional[str], after: str) -> bool:
    """Whether a role change takes power away (it withdraws access, so the replicas must acknowledge)."""
    return before is not None and _WS_RANK.get(before, 0) > _WS_RANK.get(after, 0)
PRINCIPAL_KINDS = ("user", "group", "service_principal", "agent")
_UNSET: Any = object()

#: The principal's groups (active groups only), shared by the fact reads.
_GROUPS_OF = """SELECT gm.group_id FROM cc_group_members gm JOIN cc_principals gp ON gp.principal_id = gm.group_id
                WHERE gm.member_id = {who} AND gp.kind = 'group' AND gp.status = 'active'"""

PRINCIPAL_FACTS_SQL = f"""WITH g AS ({_GROUPS_OF.format(who="%(s)s")})
SELECT p.kind, p.status,
  COALESCE((SELECT json_agg(group_id ORDER BY group_id) FROM g), '[]'::json),
  COALESCE((SELECT json_agg(json_build_object('scope', cg.scope_id, 'privilege', cg.privilege,
                    'via', CASE WHEN cg.principal = %(s)s THEN NULL ELSE cg.principal END)
                    ORDER BY cg.scope_id, cg.principal)
            FROM cc_catalog_grants cg WHERE cg.principal = %(s)s OR cg.principal IN (SELECT group_id FROM g)),
           '[]'::json),
  COALESCE((SELECT json_agg(json_build_object('workspace', m.workspace_id, 'ws_role', m.ws_role,
                    'via', CASE WHEN m.principal_id = %(s)s THEN NULL ELSE m.principal_id END)
                    ORDER BY m.workspace_id, m.principal_id)
            FROM cc_workspace_members m WHERE m.principal_id = %(s)s OR m.principal_id IN (SELECT group_id FROM g)),
           '[]'::json)
FROM cc_principals p WHERE p.principal_id = %(s)s"""

TOKEN_FACTS_SQL = f"""SELECT t.principal_id, t.token_hash, t.workspace_id,
  FLOOR(EXTRACT(EPOCH FROM t.expires_at))::bigint,
  t.revoked_at IS NOT NULL, p.status, w.status,
  COALESCE((SELECT json_agg(json_build_object('workspace', m.workspace_id, 'ws_role', m.ws_role,
                    'via', CASE WHEN m.principal_id = t.principal_id THEN NULL ELSE m.principal_id END)
                    ORDER BY m.principal_id)
            FROM cc_workspace_members m WHERE m.workspace_id = t.workspace_id
              AND (m.principal_id = t.principal_id
                   OR m.principal_id IN ({_GROUPS_OF.format(who="t.principal_id")}))), '[]'::json),
  p.kind, t.kind, gk.gateway_id
FROM cc_workspace_tokens t
JOIN cc_principals p ON p.principal_id = t.principal_id
JOIN cc_workspaces w ON w.workspace_id = t.workspace_id
LEFT JOIN cc_gateway_keys gk ON gk.token_id = t.token_id
WHERE t.token_id = %s"""


#: `gateway_key` (C3 R3 gateways, G9): a gateway service principal's inbound key, minted only with its gateway
#: (`create_token(..., gateway_id=)`, which gateway_store.issue_gateway_key calls), linked in cc_gateway_keys.
TOKEN_KINDS = ("workspace_token", "sp_access", "gateway_key")
#: A gateway key lives at most this many days (default GATEWAY_KEY_DEFAULT_DAYS), and a gateway holds at most
#: GATEWAY_KEY_MAX_LIVE live keys (rotation with overlap).
GATEWAY_KEY_MAX_DAYS = 90
GATEWAY_KEY_DEFAULT_DAYS = 30
GATEWAY_KEY_MAX_LIVE = 2


class WorkspaceWriteError(ValueError):
    """A write the store refuses; the message is a fixed string, safe to show, never echoing input."""


class TokenCapError(WorkspaceWriteError):
    """The principal already holds the most live tokens it may hold in the workspace."""


# --- helpers ---------------------------------------------------------------------------------------------------------

def withdraw_if_ready(conn: Any) -> Optional[int]:
    """`withdraw` when the workspace tables exist; None (nothing done) on a database without them (a local-mode
    guard store). For writes that change what an embedded bundle holds (rules, budgets, settings): the bumped epoch
    is what every host's epoch poll compares (C3 R3 embedded SDK, EM11)."""
    if conn.execute("SELECT to_regclass('cc_auth_meta')").fetchone()[0] is None:
        return None
    return withdraw(conn)


def reserved_name(name: Any) -> bool:
    """Whether a new username is refused because it starts with a reserved id prefix (case-insensitive). An existing
    user with such a name keeps working: the principal's kind decides, not the prefix."""
    return isinstance(name, str) and name.lower().startswith(RESERVED_PREFIXES)


def withdraw(conn: Any) -> int:
    """Bump `cc_auth_meta.epoch` and queue `NOTIFY cc_auth, '<epoch>'` in the caller's transaction; returns the new
    epoch. Every replica clears its credential cache when the transaction commits."""
    row = conn.execute("SELECT cc_bump_epoch()").fetchone()  # catalog_store.BUMP_FUNCTIONS: also under cc_tenant
    if row is None or row[0] is None:
        raise WorkspaceWriteError("the workspace tables are not ready")
    epoch = int(row[0])
    conn.execute("SELECT pg_notify('cc_auth', %s)", (str(epoch),))
    return epoch


def _name(name: Any) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name) or not name.strip():
        raise WorkspaceWriteError("name must be 1-128 printable characters")
    return name.strip()


def _description(text: Any) -> str:
    if text is None:
        return ""
    if not isinstance(text, str) or len(text) > 500 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise WorkspaceWriteError("description must be at most 500 printable characters")
    return text


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(8)


def _kind(conn: Any, principal_id: Any) -> Optional[str]:
    if not isinstance(principal_id, str):
        return None
    row = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s", (principal_id,)).fetchone()
    return row[0] if row else None


def _check_runs_schema(conn: Any, runs_schema_id: Optional[str], bindings: dict) -> None:
    """`runs_schema_id` (None allowed) must be a schema of a catalog in `bindings` ({catalog: access}) bound
    read_write."""
    if runs_schema_id is None:
        return
    row = conn.execute("SELECT catalog_id FROM cc_namespaces WHERE namespace_id = %s",
                       (runs_schema_id if isinstance(runs_schema_id, str) else "",)).fetchone()
    if row is None or bindings.get(row[0]) != "read_write":
        raise WorkspaceWriteError("the runs schema must be in a catalog bound read_write")


def _bindings_of(conn: Any, workspace_id: str) -> dict:
    return dict(conn.execute("SELECT catalog_id, access FROM cc_workspace_bindings WHERE workspace_id = %s",
                             (workspace_id,)).fetchall())


def _runs_schema_catalog(conn: Any, workspace_id: str) -> Optional[str]:
    row = conn.execute("""SELECT n.catalog_id FROM cc_workspaces w JOIN cc_namespaces n
                          ON n.namespace_id = w.runs_schema_id WHERE w.workspace_id = %s""", (workspace_id,)).fetchone()
    return row[0] if row else None


def _workspace_exists(conn: Any, workspace_id: Any) -> bool:
    return isinstance(workspace_id, str) and conn.execute(
        "SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone() is not None


# --- users ---------------------------------------------------------------------------------------------------------

def revoke_principal_tokens(conn: Any, principal_ids: Iterable, actor: str, reason: str = "disabled") -> int:
    """Revoke every live workspace token the principals hold (`revoked_at`, `revoke_reason`); the count. Used by every
    disable (idp_store.set_principal_active, mirror_users), so a later re-enable never revives an old token. The
    caller withdraws access."""
    ids = [p for p in principal_ids if isinstance(p, str)]
    if not ids:
        return 0
    return conn.execute("""UPDATE cc_workspace_tokens SET revoked_at = NOW(), revoked_by = %s, revoke_reason = %s
                           WHERE principal_id = ANY(%s) AND revoked_at IS NULL""", (actor, reason, ids)).rowcount


def mirror_users(conn: Any, users: Iterable, complete: bool = True, actor: str = "dashboard") -> list:
    """Mirror dashboard users `[(username, role, active)]` into cc_principals (kind `user`, status from `active`).
    With `complete` (the whole user store, as at startup) every other local user principal is disabled (a deleted
    user). A disable reaches a principal of any source (the dashboard disabling or deleting an SSO user keeps it
    out); an enable, and the `complete` sweep, change only `source = 'local'` principals: an IdP principal is
    enabled by its provider (SCIM), so a restart never re-enables one SCIM disabled. A user going from active to
    disabled loses its workspace tokens (`revoke_principal_tokens`, reason `disabled`, as a SCIM disable) and withdraws
    access. Returns the mirrored usernames. A name that is not
    a valid username, or that is already a non-user principal, is skipped."""
    names, disabled = [], False
    for username, _role, active in users:
        if not isinstance(username, str) or not USERNAME_RE.match(username):
            continue
        status = "active" if active else "disabled"
        row = conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, status, created_by)
                              VALUES (%s, 'user', %s, %s, 'system')
                              ON CONFLICT (principal_id) DO UPDATE SET status = EXCLUDED.status
                              WHERE cc_principals.kind = 'user'
                              AND (cc_principals.source = 'local' OR EXCLUDED.status = 'disabled')
                              AND cc_principals.status <> EXCLUDED.status
                              RETURNING (xmax <> 0)""", (username, username, status)).fetchone()
        if row is not None and row[0] and status == "disabled":
            disabled = True
            revoke_principal_tokens(conn, [username], actor)
        if _kind(conn, username) == "user":
            names.append(username)
    if complete:
        gone = [r[0] for r in conn.execute(
            """UPDATE cc_principals SET status = 'disabled' WHERE kind = 'user' AND source = 'local'
               AND status = 'active' AND NOT (principal_id = ANY(%s)) RETURNING principal_id""", (names,)).fetchall()]
        revoke_principal_tokens(conn, gone, actor)
        disabled = disabled or bool(gone)
    if disabled:
        withdraw(conn)
    return names


def set_principal_status(conn: Any, principal_id: str, status: str, actor: str) -> bool:
    """Enable or disable a principal; disabling withdraws access. False when unknown or unchanged."""
    if status not in ("active", "disabled"):
        raise WorkspaceWriteError("status must be active or disabled")
    n = conn.execute("UPDATE cc_principals SET status = %s WHERE principal_id = %s AND status <> %s",
                     (status, principal_id, status)).rowcount
    if n and status == "disabled":
        withdraw(conn)
    return bool(n)


# --- workspaces and bindings ---------------------------------------------------------------------------------------

def create_workspace(conn: Any, name: str, description: str, bindings: list, runs_schema_id: Optional[str],
                     members: list, admins: list, grant_runs_read: bool, actor: str, department_id: Optional[str] = None) -> str:
    """Create a workspace with its bindings `[{catalog, access}]` and members (`members` as `user`, `admins` as
    `admin`); with `grant_runs_read`, grant `read` on the runs schema to each of them. Every workspace belongs to one
    department: `department_id` (an active department of the org) or, when omitted, the org's default department.
    Returns the new id."""
    import psycopg
    name, description = _name(name), _description(description)
    if department_id is not None and (not isinstance(department_id, str) or not conn.execute(
            "SELECT 1 FROM cc_departments WHERE department_id = %s AND org_id = %s AND status = 'active'",
            (department_id, catalog.ORG_DEFAULT)).fetchone()):
        raise WorkspaceWriteError("department_not_found")
    bound: dict = {}
    for b in bindings or ():
        access = (b.get("access") or "read_write") if isinstance(b, dict) else None
        if access not in ACCESS or not isinstance(b.get("catalog"), str):
            raise WorkspaceWriteError("each binding needs a catalog and access read_write or read_only")
        bound[b["catalog"]] = access
    _check_runs_schema(conn, runs_schema_id, bound)
    wid = _new_id("ws_")
    try:
        conn.execute("""INSERT INTO cc_workspaces (workspace_id, org_id, name, description, runs_schema_id, created_by)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (wid, catalog.ORG_DEFAULT, name, description, runs_schema_id, actor))
    except psycopg.errors.UniqueViolation:
        raise WorkspaceWriteError("a workspace with this name exists") from None
    try:
        for cid, access in bound.items():
            conn.execute("""INSERT INTO cc_workspace_bindings (workspace_id, catalog_id, access, bound_by)
                            VALUES (%s, %s, %s, %s)""", (wid, cid, access, actor))
    except psycopg.errors.ForeignKeyViolation:
        raise WorkspaceWriteError("unknown catalog") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's scope
        if not scope_refused(e):
            raise
        raise WorkspaceWriteError("unknown catalog") from None
    roles = {p: "operator" for p in members or ()}
    roles.update({p: "admin" for p in admins or ()})
    for pid, role in roles.items():
        _insert_member(conn, wid, pid, role, actor)
    if grant_runs_read and runs_schema_id is not None:
        from context_compiler import catalog_store
        for pid in roles:
            catalog_store.set_grant(conn, pid, runs_schema_id, "read", actor)
    from context_compiler import department_store
    department_store.assign(conn, catalog.ORG_DEFAULT, wid,
                            department_id or department_store.default_department(conn, catalog.ORG_DEFAULT), actor)
    _bump(conn)
    return wid


def update_workspace(conn: Any, workspace_id: str, actor: str, *, name: Any = None, description: Any = None,
                     runs_schema_id: Any = _UNSET, status: Any = None) -> bool:
    """Rename, describe, change the runs schema (None clears it), archive (withdraws access) or restore a
    workspace. False when unknown."""
    import psycopg
    if not _workspace_exists(conn, workspace_id):
        return False
    sets, args = [], []
    if name is not None:
        sets.append("name = %s")
        args.append(_name(name))
    if description is not None:
        sets.append("description = %s")
        args.append(_description(description))
    if runs_schema_id is not _UNSET:
        _check_runs_schema(conn, runs_schema_id, _bindings_of(conn, workspace_id))
        sets.append("runs_schema_id = %s")
        args.append(runs_schema_id)
    archiving = False
    if status is not None:
        if status not in ("active", "archived"):
            raise WorkspaceWriteError("status must be active or archived")
        if workspace_id == WS_DEFAULT and status == "archived":
            raise WorkspaceWriteError("the default workspace cannot be archived")
        row = conn.execute("SELECT status FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone()
        archiving = status == "archived" and row[0] != "archived"
        sets.append("status = %s")
        args.append(status)
    if not sets:
        return True
    try:
        conn.execute(f"UPDATE cc_workspaces SET {', '.join(sets)} WHERE workspace_id = %s", (*args, workspace_id))
    except psycopg.errors.UniqueViolation:
        raise WorkspaceWriteError("a workspace with this name exists") from None
    _bump(conn)
    if archiving:
        withdraw(conn)
    return True


def set_binding(conn: Any, workspace_id: str, catalog_id: str, access: str, actor: str) -> None:
    """Bind a catalog (or change its access). Narrowing to read_only withdraws access; the runs schema's catalog
    stays read_write."""
    import psycopg
    if access not in ACCESS:
        raise WorkspaceWriteError("access must be read_write or read_only")
    before = _bindings_of(conn, workspace_id).get(catalog_id)
    if access != "read_write" and _runs_schema_catalog(conn, workspace_id) == catalog_id:
        raise WorkspaceWriteError("the runs schema must be in a catalog bound read_write")
    try:
        conn.execute("""INSERT INTO cc_workspace_bindings (workspace_id, catalog_id, access, bound_by)
                        VALUES (%s, %s, %s, %s) ON CONFLICT (workspace_id, catalog_id) DO UPDATE
                        SET access = EXCLUDED.access, bound_by = EXCLUDED.bound_by, bound_at = NOW()""",
                     (workspace_id, catalog_id, access, actor))
    except psycopg.errors.ForeignKeyViolation:
        raise WorkspaceWriteError("unknown workspace or catalog") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's scope
        if not scope_refused(e):
            raise
        raise WorkspaceWriteError("unknown workspace or catalog") from None
    _bump(conn)
    if before == "read_write" and access == "read_only":
        withdraw(conn)


def remove_binding(conn: Any, workspace_id: str, catalog_id: str, actor: str) -> bool:
    """Unbind a catalog (withdraws access). The runs schema's catalog cannot be unbound. False when not bound."""
    if _runs_schema_catalog(conn, workspace_id) == catalog_id:
        raise WorkspaceWriteError("the runs schema must be in a catalog bound read_write")
    n = conn.execute("DELETE FROM cc_workspace_bindings WHERE workspace_id = %s AND catalog_id = %s",
                     (workspace_id, catalog_id)).rowcount
    if n:
        from context_compiler import project_store  # in the function: project_store imports catalog_store
        project_store.unbind_catalog_everywhere(conn, workspace_id, catalog_id)
        _bump(conn)
        withdraw(conn)
    return bool(n)


# --- memberships -----------------------------------------------------------------------------------------------------

def _insert_member(conn: Any, workspace_id: str, principal_id: Any, ws_role: str, actor: str) -> Optional[str]:
    """Upsert a member; returns the previous role (None when new)."""
    ws_role = norm_ws_role(ws_role)
    if ws_role is None:
        raise WorkspaceWriteError("ws_role must be admin, operator or viewer")
    kind = _kind(conn, principal_id)
    if kind is None:
        raise WorkspaceWriteError("unknown principal")
    if kind == "agent":
        raise WorkspaceWriteError("an agent cannot be a workspace member")
    if not _workspace_exists(conn, workspace_id):
        raise WorkspaceWriteError("unknown workspace")
    row = conn.execute("SELECT ws_role FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
                       (workspace_id, principal_id)).fetchone()
    conn.execute("""INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
                    VALUES (%s, %s, %s, %s) ON CONFLICT (workspace_id, principal_id) DO UPDATE
                    SET ws_role = EXCLUDED.ws_role""", (workspace_id, principal_id, ws_role, actor))
    return row[0] if row else None


def set_member(conn: Any, workspace_id: str, principal_id: str, ws_role: str, actor: str) -> None:
    """Add a member or change its role; a role lowered (admin to operator, operator to viewer) withdraws access."""
    before = _insert_member(conn, workspace_id, principal_id, ws_role, actor)
    _bump(conn)
    if is_demotion(before, norm_ws_role(ws_role) or ws_role):
        withdraw(conn)


#: The workspace role a local account gets in ws_default by its dashboard role (never above what the org role caps).
_LOCAL_WS_ROLE = {"admin": "operator", "operator": "operator", "viewer": "viewer", "custodian": "viewer"}


def add_local_member(conn: Any, principal_id: str, org_role: str, actor: str) -> bool:
    """Make an active local account a member of ws_default with the role its dashboard role allows; an existing
    membership is left exactly as it is. True when a row was added."""
    row = conn.execute(
        """INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
           SELECT %s, p.principal_id, %s, %s FROM cc_principals p
           WHERE p.principal_id = %s AND p.kind = 'user' AND p.status = 'active'
             AND EXISTS (SELECT 1 FROM cc_workspaces w WHERE w.workspace_id = %s)
           ON CONFLICT (workspace_id, principal_id) DO NOTHING RETURNING principal_id""",
        (WS_DEFAULT, _LOCAL_WS_ROLE.get(org_role, "viewer"), actor, principal_id, WS_DEFAULT)).fetchone()
    if row is not None:
        _bump(conn)
    return row is not None


LOCAL_WORKSPACES_MARKER = "local_workspaces_v1"


def local_workspaces_upgrade(conn: Any, accounts: Iterable, actor: str = "system") -> dict:
    """The idempotent step that turns a local install into one with workspaces, in the caller's transaction (the
    caller commits). `accounts` is `[(username, role, active, created_at)]` of the dashboard user store.

    The first run on an install (the `local_workspaces_v1` marker in cc_schema_migrations is new) makes every active
    account that is an active user principal a member of ws_default, role by its dashboard role. Later runs (every
    start) add only an account that is a member of no workspace at all (made outside the dashboard, or while the
    hierarchy was off), so a membership an admin removed on purpose stays removed. A membership that exists is never
    changed. On every run, when ws_default has no workspace admin the oldest active admin account that is a principal
    becomes one (its row is created or promoted; it stays an org admin). Tokens, bindings and every other row are
    untouched. Returns `{"added": [usernames], "admin": username | None, "first": bool}`; nothing added and no admin
    means nothing changed (a second run). Nothing happens without ws_default."""
    out: dict = {"added": [], "admin": None, "first": False}
    if not _workspace_exists(conn, WS_DEFAULT):
        return out
    out["first"] = conn.execute("INSERT INTO cc_schema_migrations (name) VALUES (%s) ON CONFLICT (name) DO NOTHING "
                                "RETURNING name", (LOCAL_WORKSPACES_MARKER,)).fetchone() is not None
    rows = sorted(((str(u), str(r), float(c or 0.0)) for u, r, a, c in accounts if a), key=lambda x: (x[2], x[0]))
    for username, role, _created in rows:
        if not out["first"] and conn.execute("SELECT 1 FROM cc_workspace_members WHERE principal_id = %s LIMIT 1",
                                             (username,)).fetchone() is not None:
            continue
        if add_local_member(conn, username, role, actor):
            out["added"].append(username)
    if not admin_ids(conn, WS_DEFAULT):
        for username, role, _created in rows:
            if not permissions.org_admin(role):
                continue
            got = conn.execute(
                """INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
                   SELECT %s, p.principal_id, 'admin', %s FROM cc_principals p
                   WHERE p.principal_id = %s AND p.kind = 'user' AND p.status = 'active'
                   ON CONFLICT (workspace_id, principal_id) DO UPDATE SET ws_role = 'admin'
                   RETURNING principal_id""", (WS_DEFAULT, actor, username)).fetchone()
            if got is not None:
                out["admin"] = username
                _bump(conn)
                break
    return out


def remove_member(conn: Any, workspace_id: str, principal_id: str, actor: str) -> bool:
    """Remove a direct member (withdraws access). False when not a direct member."""
    n = conn.execute("DELETE FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
                     (workspace_id, principal_id)).rowcount
    if n:
        _bump(conn)
        withdraw(conn)
    return bool(n)

def admin_ids(conn: Any, workspace_id: str) -> list:
    """The ids that hold an admin row of the workspace now (users, service principals and groups; active principals
    only): the fact Rust's last-admin rule counts."""
    return [r[0] for r in conn.execute(
        """SELECT m.principal_id FROM cc_workspace_members m JOIN cc_principals p ON p.principal_id = m.principal_id
           WHERE m.workspace_id = %s AND m.ws_role = 'admin' AND p.status = 'active' ORDER BY m.principal_id""",
        (workspace_id,)).fetchall()]


def member_role(conn: Any, workspace_id: str, principal_id: str) -> Optional[str]:
    """The stored role of a direct member (`user` read as `operator`); None when not a direct member."""
    row = conn.execute("SELECT ws_role FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s",
                       (workspace_id, principal_id)).fetchone()
    return None if row is None else norm_ws_role(row[0])


def delete_blockers(conn: Any, workspace_id: str) -> dict:
    """`{"applications", "delegations"}`: rows that keep a workspace from being deleted (counts)."""
    apps = conn.execute("SELECT COUNT(*) FROM cc_applications WHERE workspace_id = %s", (workspace_id,)).fetchone()[0]
    dels = conn.execute("SELECT COUNT(*) FROM cc_delegations WHERE workspace_id = %s", (workspace_id,)).fetchone()[0]
    return {"applications": int(apps), "delegations": int(dels)}


_SAFE_TABLE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_WS_FK_SQL = """SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c
    CROSS JOIN LATERAL unnest(c.conkey, c.confkey) AS k(src, dst)
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.src
    JOIN pg_attribute r ON r.attrelid = c.confrelid AND r.attnum = k.dst
    WHERE c.contype = 'f' AND c.confrelid = 'cc_workspaces'::regclass AND r.attname = 'workspace_id'
    ORDER BY 1, 2"""


def delete_workspace(conn: Any, workspace_id: str, actor: str) -> dict:
    """Remove an archived workspace for good, in the caller's transaction: its recorded activity (the data erase, ledger
    included), then every row that references it (members, bindings, tokens, budgets, mappings, quotas, ... found from
    the foreign keys, so a table added later is covered), then the workspace row. Withdraws access. The caller has
    asked Rust's `ws_delete_check` first (archived, not the default, typed name, no applications or delegations).
    Returns `{"erased": rows deleted by the data erase, "removed": {table: rows}}`.

    A hard delete crosses every table that hangs on the workspace, including append-only trails (cc_finding_audit) the shared-mode tenant
    role may only read and append to, so it runs as the login role (`rls.unscoped`), inside the caller's transaction; the caller has
    already been authorised and audited (BYPASS_SITES)."""
    from context_compiler import rls
    with rls.unscoped(conn):
        return _delete_workspace(conn, workspace_id, actor)


def _delete_workspace(conn: Any, workspace_id: str, actor: str) -> dict:
    from context_compiler import workspace_erase
    erased = workspace_erase.erase_workspace_data(conn, workspace_id, include_ledger=True, actor=actor, commit=False)
    removed: dict = {}
    pending = [(t, c) for t, c in conn.execute(_WS_FK_SQL).fetchall() if _SAFE_TABLE.match(str(t))]
    for _ in range(len(pending) + 1):  # a table another one points at goes after it: retry what a foreign key refused
        left = []
        for table, col in pending:
            conn.execute("SAVEPOINT cc_ws_delete")
            try:
                n = conn.execute(f"DELETE FROM {table} WHERE {col} = %s", (workspace_id,)).rowcount  # noqa: S608 - identifiers from pg_catalog, checked
                conn.execute("RELEASE SAVEPOINT cc_ws_delete")
                removed[table] = removed.get(table, 0) + int(n or 0)
            except Exception:  # noqa: BLE001 - a foreign key from a table not yet emptied
                conn.execute("ROLLBACK TO SAVEPOINT cc_ws_delete")
                left.append((table, col))
        pending = left
        if not pending:
            break
    if pending:
        raise WorkspaceWriteError("the workspace is still referenced")
    conn.execute("DELETE FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,))
    _bump(conn)
    withdraw(conn)
    return {"erased": sum(v or 0 for v in erased.values()), "removed": removed}


# --- groups ----------------------------------------------------------------------------------------------------------

def _group_name_taken(conn: Any, name: str, except_id: Optional[str] = None) -> bool:
    return conn.execute("""SELECT 1 FROM cc_principals WHERE kind = 'group' AND display_name = %s
                           AND principal_id IS DISTINCT FROM %s""", (name, except_id)).fetchone() is not None


def create_group(conn: Any, name: str, actor: str) -> str:
    """A new flat group `grp_<16 hex>`; group names are unique."""
    name = _name(name)
    if _group_name_taken(conn, name):
        raise WorkspaceWriteError("a group with this name exists")
    gid = _new_id("grp_")
    conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, created_by)
                    VALUES (%s, 'group', %s, %s)""", (gid, name, actor))
    _bump(conn)
    return gid


def rename_group(conn: Any, group_id: str, name: str, actor: str) -> bool:
    name = _name(name)
    if _group_name_taken(conn, name, group_id):
        raise WorkspaceWriteError("a group with this name exists")
    n = conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s AND kind = 'group'",
                     (name, group_id)).rowcount
    if n:
        _bump(conn)
    return bool(n)


def delete_group(conn: Any, group_id: str, actor: str) -> bool:
    """Delete a group with its members, workspace memberships and grants (withdraws access). False when unknown."""
    if _kind(conn, group_id) != "group":
        return False
    conn.execute("DELETE FROM cc_group_members WHERE group_id = %s", (group_id,))
    conn.execute("DELETE FROM cc_workspace_members WHERE principal_id = %s", (group_id,))
    conn.execute("DELETE FROM cc_catalog_grants WHERE principal = %s", (group_id,))
    conn.execute("DELETE FROM cc_principals WHERE principal_id = %s AND kind = 'group'", (group_id,))
    _bump(conn)
    withdraw(conn)
    return True


def add_group_member(conn: Any, group_id: str, principal_id: str, actor: str) -> None:
    """Add a principal to a group. Groups are flat: a group is never a member."""
    if _kind(conn, group_id) != "group":
        raise WorkspaceWriteError("unknown group")
    kind = _kind(conn, principal_id)
    if kind is None:
        raise WorkspaceWriteError("unknown principal")
    if kind == "group":
        raise WorkspaceWriteError("a group cannot contain a group")
    conn.execute("""INSERT INTO cc_group_members (group_id, member_id, added_by) VALUES (%s, %s, %s)
                    ON CONFLICT (group_id, member_id) DO NOTHING""", (group_id, principal_id, actor))
    _bump(conn)


def remove_group_member(conn: Any, group_id: str, principal_id: str, actor: str) -> bool:
    """Remove a principal from a group (withdraws access). False when not a member."""
    n = conn.execute("DELETE FROM cc_group_members WHERE group_id = %s AND member_id = %s",
                     (group_id, principal_id)).rowcount
    if n:
        _bump(conn)
        withdraw(conn)
    return bool(n)


# --- tokens ----------------------------------------------------------------------------------------------------------

def create_token(conn: Any, workspace: str, principal: str, name: str, expires_days: Optional[int],
                 settings: Optional[dict] = None, *, actor: Optional[str] = None, kind: str = "workspace_token",
                 expires_minutes: Optional[int] = None, gateway_id: Optional[str] = None) -> dict:
    """Mint a workspace access token for `principal` in `workspace`: `{"token", "token_id", "prefix",
    "expires_at"}`. The token is returned only here; only its hash is stored. `expires_days` None takes
    `token_default_days`; at most `token_max_days`; at most 20 active tokens per principal per workspace. Whether
    the principal may hold one (membership, role) is the caller's decision (Rust). `kind` labels the token
    (`sp_access` for a service principal's short-lived access token); `expires_minutes`, when set, is the lifetime
    instead of days (the caller's own bound, 1 minute to 1 day). A `gateway_key` needs `gateway_id` (and nothing
    else takes one): the principal must be that gateway's service principal, the lifetime at most 90 days (and the
    organization's maximum), and the gateway holds at most 2 live keys; the key is linked in cc_gateway_keys."""
    name = _name(name)
    if kind not in TOKEN_KINDS:
        raise WorkspaceWriteError("unknown token kind")
    if (kind == "gateway_key") != (gateway_id is not None):
        raise WorkspaceWriteError("a gateway key is issued only with its gateway")
    if kind == "gateway_key":
        if expires_minutes is not None:
            raise WorkspaceWriteError("a gateway key lifetime is in days")
        expires_days = GATEWAY_KEY_DEFAULT_DAYS if expires_days is None else expires_days
        if (isinstance(expires_days, bool) or not isinstance(expires_days, int)
                or not 1 <= expires_days <= GATEWAY_KEY_MAX_DAYS):
            raise WorkspaceWriteError("a gateway key lives 1-90 days")
    if expires_minutes is not None:
        if isinstance(expires_minutes, bool) or not isinstance(expires_minutes, int) or not 1 <= expires_minutes <= 1440:
            raise WorkspaceWriteError("expires_minutes must be between 1 and 1440")
        days = None
    else:
        settings = settings if settings is not None else get_settings(conn)
        days = settings["token_default_days"] if expires_days is None else expires_days
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= int(settings["token_max_days"]):
            raise WorkspaceWriteError("expires_days must be between 1 and the organization's maximum")
    if not _workspace_exists(conn, workspace):
        raise WorkspaceWriteError("unknown workspace")
    if kind == "gateway_key":
        # Lock the gateway row (concurrent issues for one gateway cannot pass the 2-key cap together) BEFORE the
        # principal row below: gateway_store.issue_gateway_key and update_gateway / delete_gateway (which revoke a
        # gateway's keys) take the gateway row first too, so every path locks gateway -> principal and none can
        # deadlock against another. Re-locking a row this transaction already holds is a no-op.
        gw = conn.execute("SELECT principal_id FROM cc_gateways WHERE gateway_id = %s FOR UPDATE",
                          (gateway_id if isinstance(gateway_id, str) else "",)).fetchone()
        if gw is None or gw[0] != principal:
            raise WorkspaceWriteError("a gateway key belongs to its gateway's service principal")
    # Lock the principal row: concurrent creates for one principal cannot pass the cap together.
    row = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s FOR UPDATE",
                       (principal if isinstance(principal, str) else "",)).fetchone()
    if row is None:
        raise WorkspaceWriteError("unknown principal")
    # C3 R4 AG5: an agent enabled as a caller holds only the client-credentials access token (`sp_access`)
    if row[0] not in ("user", "service_principal") and not (row[0] == "agent" and kind == "sp_access"):
        raise WorkspaceWriteError("only a user or service principal can hold a token")
    active = conn.execute("""SELECT COUNT(*) FROM cc_workspace_tokens WHERE workspace_id = %s AND principal_id = %s
                             AND revoked_at IS NULL AND expires_at > NOW()""", (workspace, principal)).fetchone()[0]
    if active >= MAX_ACTIVE_TOKENS:
        raise TokenCapError("at most 20 active tokens per person per workspace")
    if kind == "gateway_key":
        live = conn.execute("""SELECT COUNT(*) FROM cc_gateway_keys gk
                               JOIN cc_workspace_tokens t ON t.token_id = gk.token_id
                               WHERE gk.gateway_id = %s AND t.revoked_at IS NULL AND t.expires_at > NOW()""",
                            (gateway_id,)).fetchone()[0]
        if live >= GATEWAY_KEY_MAX_LIVE:
            raise TokenCapError("at most 2 live keys per gateway")
    try:
        minted = catalog.token_mint()
    except catalog.CatalogError:
        raise WorkspaceWriteError("a token could not be created") from None
    row = conn.execute("""INSERT INTO cc_workspace_tokens (token_id, principal_id, workspace_id, name, prefix,
                          token_hash, created_by, expires_at, kind) VALUES (%s, %s, %s, %s, %s, %s, %s,
                          NOW() + make_interval(days => %s, mins => %s), %s) RETURNING expires_at""",
                       (minted["token_id"], principal, workspace, name, minted["prefix"], minted["hash"],
                        actor or principal, days or 0, expires_minutes or 0, kind)).fetchone()
    if kind == "gateway_key":
        conn.execute("INSERT INTO cc_gateway_keys (token_id, gateway_id) VALUES (%s, %s)",
                     (minted["token_id"], gateway_id))
    return {"token": minted["token"], "token_id": minted["token_id"], "prefix": minted["prefix"],
            "expires_at": row[0].isoformat()}


def revoke_token(conn: Any, token_id: str, actor: str, reason: Any = None) -> bool:
    """Revoke a token (withdraws access). False when unknown or already revoked."""
    reason = reason if isinstance(reason, str) and re.fullmatch(r"[^\x00-\x1f\x7f]{0,64}", reason) else None
    n = conn.execute("""UPDATE cc_workspace_tokens SET revoked_at = NOW(), revoked_by = %s, revoke_reason = %s
                        WHERE token_id = %s AND revoked_at IS NULL""",
                     (actor, reason, token_id if isinstance(token_id, str) else "")).rowcount
    if n:
        withdraw(conn)
    return bool(n)


# --- org settings ----------------------------------------------------------------------------------------------------

SETTINGS = ("unattributed_requests", "allow_client_provider_keys", "token_default_days", "token_max_days",
            "proxy_public_url")
#: A change of these withdraws access (cached identities were resolved under the old policy).
#: `proxy_public_url` is in every embedded bundle (EM27), so a change withdraws too (hosts refetch at the next poll).
_WITHDRAWING_SETTINGS = ("unattributed_requests", "allow_client_provider_keys", "proxy_public_url")


def get_settings(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    row = conn.execute(f"SELECT {', '.join(SETTINGS)}, updated_at, updated_by FROM cc_org_settings WHERE org_id = %s",
                       (org_id,)).fetchone()
    if row is None:
        raise WorkspaceWriteError("the workspace tables are not ready")
    out = dict(zip(SETTINGS, row[:len(SETTINGS)]))
    out["updated_at"], out["updated_by"] = row[-2].isoformat(), row[-1]
    return out


def put_settings(conn: Any, changes: dict, actor: str, org_id: str = catalog.ORG_DEFAULT) -> bool:
    """Change org settings (only the keys given). A change of `unattributed_requests` or
    `allow_client_provider_keys` withdraws access. True when something changed."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(SETTINGS):
        raise WorkspaceWriteError("settings may only change: " + ", ".join(SETTINGS))
    # Lock the row first: a concurrent change cannot be overwritten with the stale values read here (which could
    # silently undo a tightening).
    conn.execute("SELECT 1 FROM cc_org_settings WHERE org_id = %s FOR UPDATE", (org_id,))
    current = get_settings(conn, org_id)
    new = {**{k: current[k] for k in SETTINGS}, **changes}
    if new["unattributed_requests"] not in ("refuse", "flag"):
        raise WorkspaceWriteError("unattributed_requests must be refuse or flag")
    if not isinstance(new["allow_client_provider_keys"], bool):
        raise WorkspaceWriteError("allow_client_provider_keys must be true or false")
    for k in ("token_default_days", "token_max_days"):
        if isinstance(new[k], bool) or not isinstance(new[k], int) or not 1 <= new[k] <= 3650:
            raise WorkspaceWriteError("token days must be whole numbers between 1 and 3650")
    if new["token_default_days"] > new["token_max_days"]:
        raise WorkspaceWriteError("token_default_days must not exceed token_max_days")
    url = new["proxy_public_url"]
    if not isinstance(url, str) or not re.fullmatch(r"https?://[A-Za-z0-9.\-\[\]:]+(/[^\s\x00-\x1f\x7f]*)?", url) \
            or len(url) > 255:
        raise WorkspaceWriteError("proxy_public_url must be an http or https URL")
    changed = [k for k in SETTINGS if new[k] != current[k]]
    if not changed:
        return False
    conn.execute(f"""UPDATE cc_org_settings SET {', '.join(f'{k} = %s' for k in SETTINGS)}, updated_at = NOW(),
                     updated_by = %s WHERE org_id = %s""", (*[new[k] for k in SETTINGS], actor, org_id))
    if any(k in _WITHDRAWING_SETTINGS for k in changed):
        withdraw(conn)
    return True


# --- reads -----------------------------------------------------------------------------------------------------------

def read_workspaces(conn: Any) -> tuple[list, list]:
    """(workspaces `[{"id", "name", "status"}]`, bindings `[{"workspace", "catalog", "access"}]`) for the snapshot."""
    wss = [{"id": i, "name": n, "status": s} for i, n, s in conn.execute(
        "SELECT workspace_id, name, status FROM cc_workspaces ORDER BY workspace_id").fetchall()]
    bnd = [{"workspace": w, "catalog": c, "access": a} for w, c, a in conn.execute(
        "SELECT workspace_id, catalog_id, access FROM cc_workspace_bindings ORDER BY 1, 2").fetchall()]
    return wss, bnd


def binding_details(conn: Any, catalog_id: str) -> dict:
    """`{workspace_id: {"bound_by", "bound_at"}}` for the bindings of one catalog (`bound_at` ISO 8601). Who may see
    which binding is Rust's answer (`catalog.catalog_where`); this only adds the audit columns."""
    rows = conn.execute("SELECT workspace_id, bound_by, bound_at FROM cc_workspace_bindings WHERE catalog_id = %s",
                        (catalog_id,)).fetchall()
    return {w: {"bound_by": b, "bound_at": t.isoformat() if t is not None else None} for w, b, t in rows}


def run_workspaces(conn: Any, run_ids: Iterable) -> dict:
    """`{run_id: workspace_id}` for the given runs that have a `cc_run_workspaces` row (one primary-key query)."""
    ids = sorted({str(r) for r in run_ids or () if r})
    if not ids:
        return {}
    rows = conn.execute("SELECT run_id::text, workspace_id FROM cc_run_workspaces WHERE run_id = ANY(%s::uuid[])",
                        (ids,)).fetchall()
    return {r: w for r, w in rows}


#: A root run's attribution (spec 6.5): the cc_run_workspaces row, and for a token's newly attributed run the
#: cc_run_namespaces row of its workspace's runs schema. Both ON CONFLICT DO NOTHING (an admin assignment wins).
RUN_WORKSPACE_SQL = """WITH ins AS (
  INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, credential_id, chain, unattributed, principal_sealed, attributed_at)
  VALUES (%(run_id)s::uuid, %(workspace)s::text, %(principal)s::text, %(credential)s::text, %(chain)s::jsonb, %(unattributed)s::boolean, %(sealed)s::text, to_timestamp(%(at_ms)s::bigint / 1000.0))
  ON CONFLICT (run_id) DO NOTHING RETURNING run_id, workspace_id)
INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by)
SELECT ins.run_id, w.runs_schema_id, %(assigned_by)s::text FROM ins JOIN cc_workspaces w ON w.workspace_id = ins.workspace_id
WHERE w.runs_schema_id IS NOT NULL AND %(assigned_by)s::text IS NOT NULL
ON CONFLICT (run_id) DO NOTHING"""


def attribute_run(conn: Any, row: dict) -> None:
    """Write one root run's attribution (`run_id`, `workspace`, `principal`, `credential` (a token id, never a token),
    `chain` (ids), `unattributed`). The namespace row is written only for a token's run (`token:<id>`)."""
    from context_compiler import application_store, privacy_custody, privacy_stage
    chain = row.get("chain") or []
    ws = str(row["workspace"])
    # The raw principal stays in memory for in-process logic (application resolution); only the stored copy is a
    # pseudonym in the pseudonymous modes (privacy_stage returns it unchanged in Standard; "" when it cannot be made).
    application = application_store.resolve(conn, ws, chain[-1] if chain else row.get("principal"))
    application_store.attribute_run(conn, str(row["run_id"]), application)
    cred = row.get("credential")
    cred = cred if isinstance(cred, str) and re.fullmatch(r"[0-9a-f]{16}", cred) else None
    principal = row.get("principal") or None
    # custody (S5): only in pseudonymised_controlled with a recipient, the raw principal sealed to its public key
    sealed = privacy_custody.seal_principal(conn, ws, principal) if principal is not None else None
    # ONE instant for the pseudonym's epoch and the row's attributed_at: the aggregate floor counts people per UTC day
    # of attributed_at, which then lies inside the epoch the pseudonym was made in (no midnight straddle).
    at_ms = int(time.time() * 1000)
    if principal is not None:
        principal = privacy_stage.person(conn, ws, principal, at_ms)
    if cred is not None:  # the token id is 1:1 with the principal: its own domain-separated pseudonym (or "" -> none)
        cred = privacy_stage.credential(conn, ws, cred, at_ms) or None
    conn.execute(RUN_WORKSPACE_SQL, {
        "at_ms": at_ms,
        "run_id": str(row["run_id"]), "workspace": ws,
        "principal": principal, "credential": cred, "sealed": sealed,
        "chain": json.dumps(privacy_stage.people(conn, ws, row.get("chain") or (), at_ms)),
        "unattributed": bool(row.get("unattributed")),
        # both rows or neither: a token's run is `token:<id>`, an unattributed one the default marker, so the
        # namespace row is never missing next to its workspace row (attribution.backfill_unattributed_roots repairs old ones)
        "assigned_by": f"token:{cred}" if cred and not row.get("unattributed") else WRITE_ASSIGNED_BY})


def principal_facts(conn: Any, sub: str) -> Optional[dict]:
    """`{"kind", "status", "groups", "grants", "memberships"}` for principal2 (grants and memberships: own and its
    active groups', with `via`), in one query; None when the principal is unknown."""
    row = conn.execute(PRINCIPAL_FACTS_SQL, {"s": sub if isinstance(sub, str) else ""}).fetchone()
    if row is None:
        return None
    kind, status, groups, grants, memberships = row
    return {"kind": kind, "status": status, "groups": list(groups), "grants": list(grants),
            "memberships": list(memberships)}


def token_facts(conn: Any, token_id: str) -> Optional[dict]:
    """`{"principal": <id>, "kind": <principal kind>, "token_kind": <token kind>, "gateway_id": <a gateway_key's
    gateway, else None>, "facts": <TokenFacts>}` for a token id, None when unknown: one primary-key query joining
    the token, its principal, its workspace and the principal's membership rows for that workspace (direct and
    through active groups). `facts` has exactly the fields `catalog.token_check` takes. The lookup runs under
    `statement_timeout = 1s` in its own transaction block (a savepoint inside the caller's transaction, where the
    timeout then lasts until that transaction ends), so the timeout also holds on an autocommit pooled connection,
    where a bare SET LOCAL would have no effect."""
    with conn.transaction():
        conn.execute("SET LOCAL statement_timeout = '1s'")
        row = conn.execute(TOKEN_FACTS_SQL, (token_id if isinstance(token_id, str) else "",)).fetchone()
    if row is None:
        return None
    pid, digest, workspace, expires_at, revoked, p_status, w_status, memberships, kind, token_kind, gateway = row
    return {"principal": pid, "kind": kind, "token_kind": token_kind, "gateway_id": gateway,
            "facts": {"hash": digest, "workspace": workspace, "expires_at": int(expires_at), "revoked": bool(revoked),
                      "principal_status": p_status, "workspace_status": w_status,
                      "memberships": list(memberships)}}


def list_members(conn: Any, workspace_id: str) -> list:
    """Direct members (users, groups) with their role."""
    rows = conn.execute("""SELECT m.principal_id, p.kind, p.display_name, p.status, m.ws_role, m.added_at, m.added_by
                           FROM cc_workspace_members m JOIN cc_principals p ON p.principal_id = m.principal_id
                           WHERE m.workspace_id = %s ORDER BY p.kind, m.principal_id""", (workspace_id,)).fetchall()
    return [{"principal": a, "kind": k, "name": n, "status": s, "ws_role": r, "added_at": t.isoformat(),
             "added_by": b} for a, k, n, s, r, t, b in rows]


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def list_tokens(conn: Any, workspace: Optional[str], principal: Optional[str] = None) -> list:
    """Token metadata (never a secret or hash) in `workspace` (None: every workspace), optionally one principal's."""
    rows = conn.execute("""SELECT token_id, prefix, name, principal_id, workspace_id, created_at, created_by,
                                  expires_at, last_used_at, revoked_at, revoked_by, revoke_reason,
                                  CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                                       WHEN expires_at <= NOW() THEN 'expired' ELSE 'active' END
                           FROM cc_workspace_tokens
                           WHERE (%(w)s::text IS NULL OR workspace_id = %(w)s::text)
                             AND (%(p)s::text IS NULL OR principal_id = %(p)s::text)
                           ORDER BY created_at DESC, token_id""", {"w": workspace, "p": principal}).fetchall()
    return [{"token_id": r[0], "prefix": r[1], "name": r[2], "principal": r[3], "workspace": r[4],
             "created_at": _iso(r[5]), "created_by": r[6], "expires_at": _iso(r[7]), "last_used_at": _iso(r[8]),
             "revoked_at": _iso(r[9]), "revoked_by": r[10], "revoke_reason": r[11], "status": r[12]} for r in rows]


def list_principals(conn: Any, kind: Optional[str] = None, q: Optional[str] = None) -> list:
    """Principals, optionally of one kind and matching `q` (id or name, case-insensitive substring)."""
    if kind is not None and kind not in PRINCIPAL_KINDS:
        raise WorkspaceWriteError("kind must be one of: " + ", ".join(PRINCIPAL_KINDS))
    pattern = None
    if q:
        pattern = "%" + str(q)[:128].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = conn.execute("""SELECT p.principal_id, p.kind, p.display_name, p.status, p.created_at,
                                  (SELECT COUNT(*) FROM cc_group_members gm WHERE gm.group_id = p.principal_id)
                           FROM cc_principals p
                           WHERE (%(k)s::text IS NULL OR p.kind = %(k)s::text)
                             AND (%(q)s::text IS NULL OR p.principal_id ILIKE %(q)s::text
                                  OR p.display_name ILIKE %(q)s::text)
                           ORDER BY p.kind, p.display_name, p.principal_id""", {"k": kind, "q": pattern}).fetchall()
    return [{"id": i, "kind": k, "name": n, "status": s, "created_at": c.isoformat(),
             **({"members": int(m)} if k == "group" else {})} for i, k, n, s, c, m in rows]


def workspace_summary(conn: Any, workspace_id: str) -> Optional[dict]:
    """Name, description, status, runs schema, bindings and the proxy URL; None when unknown."""
    row = conn.execute("""SELECT w.workspace_id, w.name, w.description, w.status, w.runs_schema_id, w.created_at,
                                 w.created_by, s.proxy_public_url
                          FROM cc_workspaces w LEFT JOIN cc_org_settings s ON s.org_id = w.org_id
                          WHERE w.workspace_id = %s""", (workspace_id,)).fetchone()
    if row is None:
        return None
    bindings = [{"catalog": c, "name": n, "access": a} for c, n, a in conn.execute(
        """SELECT b.catalog_id, c.name, b.access FROM cc_workspace_bindings b
           JOIN cc_catalogs c ON c.catalog_id = b.catalog_id WHERE b.workspace_id = %s ORDER BY b.catalog_id""",
        (workspace_id,)).fetchall()]
    from context_compiler.department_store import mapping
    return {"id": row[0], "name": row[1], "description": row[2], "status": row[3], "runs_schema_id": row[4],
            "created_at": row[5].isoformat(), "created_by": row[6], "proxy_public_url": row[7], "bindings": bindings,
            **(mapping(conn, workspace_id) or {})}


def current_epoch(conn: Any) -> int:
    """`cc_auth_meta.epoch` as this transaction sees it (after a withdrawing write: the epoch that write made)."""
    row = conn.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()
    if row is None:
        raise WorkspaceWriteError("the workspace tables are not ready")
    return int(row[0])


def group_detail(conn: Any, group_id: str) -> Optional[dict]:
    """A group `{"id", "kind", "name", "status", "created_at", "members": [{"id", "kind", "name", "status",
    "added_at", "added_by"}]}`; None when it is not a group."""
    row = conn.execute("""SELECT principal_id, display_name, status, created_at FROM cc_principals
                          WHERE principal_id = %s AND kind = 'group'""",
                       (group_id if isinstance(group_id, str) else "",)).fetchone()
    if row is None:
        return None
    members = [{"id": i, "kind": k, "name": n, "status": s, "added_at": a.isoformat(), "added_by": b}
               for i, k, n, s, a, b in conn.execute(
                   """SELECT p.principal_id, p.kind, p.display_name, p.status, gm.added_at, gm.added_by
                      FROM cc_group_members gm JOIN cc_principals p ON p.principal_id = gm.member_id
                      WHERE gm.group_id = %s ORDER BY p.display_name, p.principal_id""", (group_id,)).fetchall()]
    return {"id": row[0], "kind": "group", "name": row[1], "status": row[2], "created_at": row[3].isoformat(),
            "members": members}


def group_members_in(conn: Any, workspace_id: str) -> list:
    """`[(member_id, kind, name, status, group_id, ws_role)]`: members of the groups that are members of the
    workspace (the `via` rows of the Members page)."""
    return conn.execute("""SELECT p.principal_id, p.kind, p.display_name, p.status, m.principal_id, m.ws_role
                           FROM cc_workspace_members m
                           JOIN cc_principals g ON g.principal_id = m.principal_id AND g.kind = 'group'
                           JOIN cc_group_members gm ON gm.group_id = m.principal_id
                           JOIN cc_principals p ON p.principal_id = gm.member_id
                           WHERE m.workspace_id = %s ORDER BY p.principal_id, m.principal_id""",
                        (workspace_id,)).fetchall()


def account_workspaces(conn: Any) -> list:
    """Every workspace with its bound catalogs (`{"catalog", "name", "access"}`, as `workspace_summary`), when and by
    whom it was created, its direct member count, active token count and root runs started in the last 30 days (a run
    with no cc_run_workspaces row is in ws_default)."""
    rows = conn.execute("""SELECT w.workspace_id, w.name, w.description, w.status, w.runs_schema_id, w.created_at,
                              w.created_by,
                              (SELECT COUNT(*) FROM cc_workspace_members m WHERE m.workspace_id = w.workspace_id),
                              (SELECT COUNT(*) FROM cc_workspace_tokens t WHERE t.workspace_id = w.workspace_id
                                 AND t.revoked_at IS NULL AND t.expires_at > NOW())
                           FROM cc_workspaces w ORDER BY w.name""").fetchall()
    runs = dict(conn.execute("""SELECT COALESCE(rw.workspace_id, %s), COUNT(*) FROM cc_runs r
                                LEFT JOIN cc_run_workspaces rw ON rw.run_id = r.run_id
                                WHERE r.parent_run_id IS NULL AND r.started_at >= NOW() - INTERVAL '30 days'
                                GROUP BY 1""", (WS_DEFAULT,)).fetchall())
    bindings: dict = {}
    for w, c, n, a in conn.execute("""SELECT b.workspace_id, b.catalog_id, c.name, b.access FROM cc_workspace_bindings b
                                      JOIN cc_catalogs c ON c.catalog_id = b.catalog_id
                                      ORDER BY b.workspace_id, b.catalog_id""").fetchall():
        bindings.setdefault(w, []).append({"catalog": c, "name": n, "access": a})
    departments = {w: {'department_id': did, 'department_name': dn, 'department_version': version}
                   for w, did, dn, version in conn.execute('SELECT m.workspace_id,m.department_id,d.name,m.version FROM cc_workspace_departments m JOIN cc_departments d ON d.department_id=m.department_id').fetchall()}
    return [{"id": i, "name": n, "description": d, "status": s, "runs_schema_id": rs, **departments.get(i, {}),
             "created_at": ca.isoformat() if ca is not None else None, "created_by": cb,
             "bindings": bindings.get(i, []), "members": int(m), "tokens": int(t), "runs_30d": int(runs.get(i, 0))}
            for i, n, d, s, rs, ca, cb, m, t in rows]


def auth_event_totals(conn: Any, days: int = 7) -> list:
    """`cc_auth_events` totals by outcome and workspace over the last `days` days."""
    days = max(1, min(int(days), 90))
    rows = conn.execute("""SELECT outcome, workspace_id, SUM(count) FROM cc_auth_events
                           WHERE minute >= NOW() - make_interval(days => %s)
                           GROUP BY 1, 2 ORDER BY 1, 2""", (days,)).fetchall()
    return [{"outcome": o, "workspace": w, "count": int(n)} for o, w, n in rows]


# --- quotas (C3 R3 SO9) ------------------------------------------------------------------------------------------------
#: A quota (requests per minute, concurrent streams) is a whole number in [0, QUOTA_MAX] or None (no quota).
QUOTA_MAX = 1_000_000
QUOTA_FIELDS = ("rpm", "streams")


def _quota_value(v: Any) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= QUOTA_MAX:
        raise WorkspaceWriteError(f"a quota is a whole number between 0 and {QUOTA_MAX}, or null for none")
    return v


def get_quota(conn: Any, workspace_id: str) -> dict:
    """`{"rpm", "streams", "updated_at", "updated_by"}` of a workspace (all None without a row: no quotas)."""
    row = conn.execute("SELECT rpm, streams, updated_at, updated_by FROM cc_workspace_quotas WHERE workspace_id = %s",
                       (workspace_id,)).fetchone()
    if row is None:
        return {"rpm": None, "streams": None, "updated_at": None, "updated_by": None}
    return {"rpm": row[0], "streams": row[1], "updated_at": _iso(row[2]), "updated_by": row[3]}


def put_quota(conn: Any, workspace_id: str, changes: dict, actor: str) -> bool:
    """Set a workspace's quotas (only the keys given; null removes one; both null deletes the row). Unknown workspace
    -> WorkspaceWriteError("workspace_not_found"). Audited (`quota.set`, old and new values) in the same transaction;
    the write notifies the `quota` snapshot kind (SO12 trigger), so every proxy replica applies it within 2 s. True
    when something changed."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(QUOTA_FIELDS):
        raise WorkspaceWriteError("quotas may only change: " + ", ".join(QUOTA_FIELDS))
    new_vals = {k: _quota_value(v) for k, v in changes.items()}
    if conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s FOR UPDATE",
                    (workspace_id,)).fetchone() is None:
        raise WorkspaceWriteError("workspace_not_found")
    old = get_quota(conn, workspace_id)
    new = {k: new_vals.get(k, old[k]) for k in QUOTA_FIELDS}
    if all(new[k] == old[k] for k in QUOTA_FIELDS):
        return False
    who = (actor or "unknown")[:255]
    if new["rpm"] is None and new["streams"] is None:
        conn.execute("DELETE FROM cc_workspace_quotas WHERE workspace_id = %s", (workspace_id,))
    else:
        conn.execute("""INSERT INTO cc_workspace_quotas (workspace_id, rpm, streams, updated_at, updated_by)
                        VALUES (%s, %s, %s, NOW(), %s)
                        ON CONFLICT (workspace_id) DO UPDATE SET rpm = EXCLUDED.rpm, streams = EXCLUDED.streams,
                            updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
                     (workspace_id, new["rpm"], new["streams"], who))
    from context_compiler import cost_store
    try:
        cost_store._audit(conn, who, "quota.set", workspace_id, {k: old[k] for k in QUOTA_FIELDS}, new)
    except cost_store.CostWriteError as e:
        raise WorkspaceWriteError(str(e)) from None
    return True


def read_quotas(conn: Any) -> dict:
    """`{workspace_id: {"rpm", "streams"}}` of every workspace with a quota (the proxy's quota snapshot)."""
    return {w: {"rpm": r, "streams": s} for w, r, s in conn.execute(
        "SELECT workspace_id, rpm, streams FROM cc_workspace_quotas ORDER BY workspace_id").fetchall()}


class QuotaCache:
    """The proxy's quota snapshot (shared mode only; local mode builds none and reads nothing). Loaded on first use
    and again after the replica's SnapshotHub invalidates the `quota` kind (push, or the 1 s version pull), by the one
    request that finds it moved (others use the last snapshot meanwhile; pool wait and statement 1 s). A failed load
    keeps the last snapshot (a quota is a capacity control: the counters' own store-down rule applies, SO8) and is
    retried after `retry_s`. `get(workspace)` never raises: `{"rpm", "streams"}` or None."""

    def __init__(self, pool: Any, hub: Any = None, retry_s: float = 1.0, clock: Any = None):
        import threading
        import time as _time
        self._pool, self.retry_s = pool, float(retry_s)
        self._clock = clock or _time.monotonic
        self._lock = threading.Lock()
        self._quotas: Optional[dict] = None
        self._dirty = True
        self._loading = False
        self._retry_at = 0.0
        self.loads = self.errors = 0
        if hub is not None:
            hub.register("quota", self.invalidate)

    def invalidate(self) -> None:
        with self._lock:
            self._dirty = True
            self._retry_at = 0.0

    def _read(self, conn: Any) -> dict:
        return read_quotas(conn)

    def _load(self) -> None:
        try:
            with self._pool.connection(timeout=1.0) as conn:
                conn.execute("SET LOCAL statement_timeout = '1s'")
                q = self._read(conn)
                conn.rollback()
        except Exception:  # noqa: BLE001 - the last snapshot stays
            with self._lock:
                self._dirty, self._loading = True, False
                self._retry_at = self._clock() + self.retry_s
                self.errors += 1
            return
        with self._lock:
            self._quotas, self._loading = q, False
            self.loads += 1

    def get(self, workspace: Optional[str]) -> Optional[dict]:
        if not workspace:
            return None
        with self._lock:
            load = self._dirty and not self._loading and self._clock() >= self._retry_at
            if load:
                self._dirty, self._loading = False, True  # a move during the read marks it dirty again
        if load:
            self._load()
        with self._lock:
            return (self._quotas or {}).get(workspace)

    def status(self) -> dict:
        return {"workspaces": len(self._quotas or {}), "loads": self.loads, "errors": self.errors,
                "loaded": self._quotas is not None}


# --- context budgets (C3 R3 CT25) --------------------------------------------------------------------------------------

#: A budget is a whole number of tokens in [CONTEXT_BUDGET_MIN, CONTEXT_BUDGET_MAX], or null for "no budget"; a key left
#: out takes the compiler's default (cc_compiler::budget). The bounds are the compiler's.
CONTEXT_BUDGET_MIN = 200
CONTEXT_BUDGET_MAX = 200_000
CONTEXT_BUDGET_KINDS = ("code", "document", "table")
CONTEXT_BUDGET_TOOL_NAME_MAX = 128
CONTEXT_BUDGET_TOOLS_MAX = 100
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _budget_value(v: Any, what: str) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not CONTEXT_BUDGET_MIN <= v <= CONTEXT_BUDGET_MAX:
        raise WorkspaceWriteError(f"{what} must be a whole number of tokens between {CONTEXT_BUDGET_MIN} and "
                                  f"{CONTEXT_BUDGET_MAX}, or null for no budget")
    return v


def validate_context_budgets(value: Any) -> dict:
    """The normalized budgets `{tool?: {"*" | name: n | null}, code?, document?, table?}` (only the keys given; `{}`
    means every default). Strict: not an object, an unknown key, a non-integer or out-of-range value, a tool name that
    is empty, longer than 128 characters or has a control character -> WorkspaceWriteError (a 400)."""
    if not isinstance(value, dict):
        raise WorkspaceWriteError("context budgets must be an object")
    if set(value) - {"tool", *CONTEXT_BUDGET_KINDS}:
        raise WorkspaceWriteError("context budgets may only name: tool, " + ", ".join(CONTEXT_BUDGET_KINDS))
    out: dict = {}
    if "tool" in value:
        tools = value["tool"]
        if not isinstance(tools, dict) or len(tools) > CONTEXT_BUDGET_TOOLS_MAX:
            raise WorkspaceWriteError(f"tool budgets must be an object of at most {CONTEXT_BUDGET_TOOLS_MAX} tools")
        norm = {}
        for name, v in tools.items():
            if (not isinstance(name, str) or not name or len(name) > CONTEXT_BUDGET_TOOL_NAME_MAX
                    or _CONTROL_RE.search(name)):
                raise WorkspaceWriteError(f"a tool name is 1-{CONTEXT_BUDGET_TOOL_NAME_MAX} characters, "
                                          "without control characters")
            norm[name] = _budget_value(v, "a tool budget")
        out["tool"] = dict(sorted(norm.items()))
    for k in CONTEXT_BUDGET_KINDS:
        if k in value:
            out[k] = _budget_value(value[k], f"the {k} budget")
    return out


def get_context_budgets(conn: Any, workspace_id: str) -> dict:
    """`{"budgets": {...}, "updated_at", "updated_by"}` (budgets `{}` = every default; the stamps None until set)."""
    row = conn.execute("""SELECT context_budgets, updated_at, updated_by FROM cc_workspace_runtime
                          WHERE workspace_id = %s""", (workspace_id,)).fetchone()
    if row is None or row[0] is None:
        return {"budgets": {}, "updated_at": None, "updated_by": None}
    return {"budgets": row[0], "updated_at": _iso(row[1]), "updated_by": row[2]}


def put_context_budgets(conn: Any, workspace_id: str, budgets: Any, actor: str) -> bool:
    """Replace a workspace's context budgets (`{}` clears them to the defaults). Unknown workspace ->
    WorkspaceWriteError("workspace_not_found"). Audited (`context_budgets.set`, old and new) in the same transaction;
    a change moves the `runtime` snapshot kind (every proxy replica applies it within 2 s) and withdraws (epoch bump
    + NOTIFY), so every embedded host refetches its bundle at the next poll. True when something changed."""
    new = validate_context_budgets(budgets)
    if not isinstance(workspace_id, str) or conn.execute(
            "SELECT 1 FROM cc_workspaces WHERE workspace_id = %s FOR UPDATE", (workspace_id,)).fetchone() is None:
        raise WorkspaceWriteError("workspace_not_found")
    conn.execute("SELECT 1 FROM cc_workspace_runtime WHERE workspace_id = %s FOR UPDATE", (workspace_id,))
    old = get_context_budgets(conn, workspace_id)["budgets"]
    if old == new:
        return False
    who = (actor or "unknown")[:255]
    stored = json.dumps(new, sort_keys=True) if new else None
    conn.execute("""INSERT INTO cc_workspace_runtime (workspace_id, context_budgets, updated_by)
                    VALUES (%s, %s::jsonb, %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET context_budgets = EXCLUDED.context_budgets,
                        updated_at = NOW(), updated_by = EXCLUDED.updated_by""", (workspace_id, stored, who))
    from context_compiler import cost_store
    try:
        cost_store._audit(conn, who, "context_budgets.set", workspace_id, old, new)
    except cost_store.CostWriteError as e:
        raise WorkspaceWriteError(str(e)) from None
    withdraw(conn)
    return True


RESPONSES_POLICY_CHOICES = {"server_history": ("allow", "refuse"), "store": ("allow", "no_store")}


def validate_responses_policy(value: Any) -> dict:
    """The normalized Responses API policy `{"server_history": "allow"|"refuse", "store": "allow"|"no_store"}` (C3 R4
    RA12 / RA15; a key not given means allow). Strict: not an object, an unknown key or an unknown value ->
    WorkspaceWriteError (a 400)."""
    if not isinstance(value, dict):
        raise WorkspaceWriteError("responses policy must be an object")
    if set(value) - set(RESPONSES_POLICY_CHOICES):
        raise WorkspaceWriteError("responses policy may only name: " + ", ".join(RESPONSES_POLICY_CHOICES))
    out = {}
    for k, choices in RESPONSES_POLICY_CHOICES.items():
        v = value.get(k, "allow")
        if not isinstance(v, str) or v not in choices:
            raise WorkspaceWriteError(f"{k} must be one of: " + ", ".join(choices))
        out[k] = v
    return out


def _responses_defaults() -> dict:
    return {k: c[0] for k, c in RESPONSES_POLICY_CHOICES.items()}


def get_responses_policy(conn: Any, workspace_id: str) -> dict:
    """`{"policy": {server_history, store}, "updated_at", "updated_by"}` (both `allow` and the stamps None until set)."""
    row = conn.execute("""SELECT responses_policy, updated_at, updated_by FROM cc_workspace_runtime
                          WHERE workspace_id = %s""", (workspace_id,)).fetchone()
    if row is None or not isinstance(row[0], dict):
        return {"policy": _responses_defaults(), "updated_at": None, "updated_by": None}
    return {"policy": {**_responses_defaults(), **row[0]}, "updated_at": _iso(row[1]), "updated_by": row[2]}


def put_responses_policy(conn: Any, workspace_id: str, policy: Any, actor: str) -> bool:
    """Replace a workspace's Responses API policy (both `allow` clears it). Unknown workspace ->
    WorkspaceWriteError("workspace_not_found"). Audited (`responses_policy.set`, old and new: switch values only) in the
    same transaction; a change moves the `runtime` snapshot kind (every proxy replica applies it within 2 s) and
    withdraws (epoch bump + NOTIFY), so every embedded host refetches its bundle at the next poll. True when something
    changed."""
    new = validate_responses_policy(policy)
    if not isinstance(workspace_id, str) or conn.execute(
            "SELECT 1 FROM cc_workspaces WHERE workspace_id = %s FOR UPDATE", (workspace_id,)).fetchone() is None:
        raise WorkspaceWriteError("workspace_not_found")
    conn.execute("SELECT 1 FROM cc_workspace_runtime WHERE workspace_id = %s FOR UPDATE", (workspace_id,))
    old = get_responses_policy(conn, workspace_id)["policy"]
    if old == new:
        return False
    who = (actor or "unknown")[:255]
    stored = None if new == _responses_defaults() else json.dumps(new, sort_keys=True)
    conn.execute("""INSERT INTO cc_workspace_runtime (workspace_id, responses_policy, updated_by)
                    VALUES (%s, %s::jsonb, %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET responses_policy = EXCLUDED.responses_policy,
                        updated_at = NOW(), updated_by = EXCLUDED.updated_by""", (workspace_id, stored, who))
    from context_compiler import cost_store
    try:
        cost_store._audit(conn, who, "responses_policy.set", workspace_id, old, new)
    except cost_store.CostWriteError as e:
        raise WorkspaceWriteError(str(e)) from None
    withdraw(conn)
    return True


def read_responses_policies(conn: Any) -> dict:
    """`{workspace_id: {server_history, store}}` of every workspace with a policy set (the proxy's snapshot)."""
    return {w: {**_responses_defaults(), **p} for w, p in conn.execute(
        """SELECT workspace_id, responses_policy FROM cc_workspace_runtime WHERE responses_policy IS NOT NULL
           ORDER BY workspace_id""").fetchall() if isinstance(p, dict)}


def read_context_budgets(conn: Any) -> dict:
    """`{workspace_id: budgets}` of every workspace with budgets set (the proxy's snapshot)."""
    return {w: b for w, b in conn.execute(
        """SELECT workspace_id, context_budgets FROM cc_workspace_runtime WHERE context_budgets IS NOT NULL
           ORDER BY workspace_id""").fetchall() if isinstance(b, dict)}


class ContextBudgetCache(QuotaCache):
    """The proxy's context-budget snapshot, loaded like the quota snapshot (first use, and again after the SnapshotHub
    invalidates the `runtime` kind). `get(workspace)` never raises: the workspace's budgets, or None (the defaults). A
    failed load keeps the last snapshot (budgets only shape compression; the defaults apply before the first load)."""

    def __init__(self, pool: Any, hub: Any = None, retry_s: float = 1.0, clock: Any = None):
        super().__init__(pool, None, retry_s, clock)
        if hub is not None:
            hub.register("runtime", self.invalidate)

    def _read(self, conn: Any) -> dict:
        return read_context_budgets(conn)


class ResponsesPolicyCache(QuotaCache):
    """The proxy's Responses-policy snapshot (C3 R4 RA12 / RA15), loaded like the context-budget snapshot (the
    `runtime` kind). `get(workspace)` never raises: the workspace's `{server_history, store}`, or None (both allow).
    A failed load keeps the last snapshot, so a policy once seen stays in force until a newer load replaces it."""

    def __init__(self, pool: Any, hub: Any = None, retry_s: float = 1.0, clock: Any = None):
        super().__init__(pool, None, retry_s, clock)
        if hub is not None:
            hub.register("runtime", self.invalidate)

    def _read(self, conn: Any) -> dict:
        return read_responses_policies(conn)


_DATAPLANE_SQL = """SELECT r.replica_id, r.kind, r.started_at, r.heartbeat_at, r.auth_epoch,
        EXTRACT(EPOCH FROM (NOW() - r.heartbeat_at))::float8,
        s.snapshot_versions, s.last_sync_at, EXTRACT(EPOCH FROM (NOW() - s.last_sync_at))::float8, s.sync_lag_ms,
        s.sync_errors, s.key_fps, s.ready
    FROM cc_dataplane_replicas r LEFT JOIN cc_dataplane_replica_state s ON s.replica_id = r.replica_id
    WHERE r.heartbeat_at > NOW() - interval '1 day'
    ORDER BY r.started_at, r.replica_id LIMIT 200"""


def dataplane_replicas(conn) -> dict:
    """The replicas, oldest first. `live`: heartbeat within scale.LIVE_S; `key_mismatch`: the key names whose
    fingerprint differs from the oldest live replica's (the reference), for live replicas only."""
    from context_compiler import scale
    rows = conn.execute(_DATAPLANE_SQL).fetchall()
    reps = []
    for (rid, kind, started, beat, epoch, beat_age, versions, sync_at, sync_age, lag, errors, fps, ready) in rows:
        reps.append({"replica_id": rid, "kind": kind, "started_at": started.isoformat() if started else None,
                     "heartbeat_at": beat.isoformat() if beat else None,
                     "heartbeat_age_s": None if beat_age is None else round(max(0.0, beat_age), 1),
                     "live": beat_age is not None and beat_age <= scale.LIVE_S, "auth_epoch": int(epoch or 0),
                     "ready": bool(ready), "snapshot_versions": versions if isinstance(versions, dict) else {},
                     "last_sync_at": sync_at.isoformat() if sync_at else None,
                     "last_sync_age_s": None if sync_age is None else round(max(0.0, sync_age), 1),
                     "sync_lag_ms": int(lag or 0), "sync_errors": int(errors or 0),
                     "key_fps": fps if isinstance(fps, dict) else {}})
    live = [{"replica": r["replica_id"], "kind": r["kind"], "key_fps": r["key_fps"]} for r in reps if r["live"]]
    for r in reps:
        r["key_mismatch"] = scale.key_mismatch(r["key_fps"], live, r["replica_id"], r["kind"]) if r["live"] else []
    return {"replicas": reps, "live_replicas": len(live), "live_s": scale.LIVE_S}
