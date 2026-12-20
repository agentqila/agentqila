"""Custom roles and their assignments (access plan, phase C): the tables, the row functions and the carrier to the Rust
rules (`cc_catalog::custom_roles`, through `_core.catalog_effective_access`). No rule lives here: names, actions, levels,
what a role may hold, which node a role goes on and whether a role may be deleted are the core's answers; a failed
answer raises RuntimeError and the caller refuses (a failed decision is never an allow).

Tables (additive, `IF NOT EXISTS`, applied by `catalog_store.ensure_schema`; both carry `org_id`, so RLS classifies
them like the other org tables):

- `cc_custom_roles(role_id, org_id, name, slug, description, level, actions, version, ...)`: the role definition;
  `actions` is the JSON list of registry action ids Rust validated.
- `cc_role_assignments(assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by, assigned_at)`:
  a role on a node for a person or a group (`principal_id` is any `cc_principals` row; a group is one with kind `group`).
  `role_id` is a custom role's id or the built-in template `namespace_admin` (no foreign key for that reason).

Role-based views (custom roles v2, `SCHEMA_V2`, additive and safe on every start): `cc_custom_roles` gains `capabilities`
(the capability ids; `actions` stays the derived expansion plus `legacy_actions`, so `decide` is untouched),
`legacy_actions` (the hidden pass-through of what no capability covers), `owner_node_kind/owner_node_id` (where the role
is defined: the org, or one department/workspace), `profile` (the experience profile) and `status` (`active` /
`archived`); the level checks accept `application` and `agent`; `cc_role_versions(role_id, org_id, version, ...)` is
the append-only history (RLS shape `org`). Every rule is Rust's (`role_rules`); this module only carries rows."""
from __future__ import annotations

import json
import logging
import secrets
from typing import Any, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.custom_role_store")

NAMESPACE_ADMIN = "namespace_admin"
MAX_ROWS = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_custom_roles (
    role_id     VARCHAR(32) PRIMARY KEY,
    org_id      VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    name        VARCHAR(64) NOT NULL,
    slug        VARCHAR(64) NOT NULL,
    description VARCHAR(500) NOT NULL DEFAULT '',
    level       VARCHAR(16) NOT NULL CHECK (level IN ('org', 'department', 'workspace', 'namespace')),
    actions     JSONB NOT NULL DEFAULT '[]',
    version     INTEGER NOT NULL DEFAULT 1,
    created_by  VARCHAR(255) NOT NULL DEFAULT 'system',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(255) NOT NULL DEFAULT 'system',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (org_id, slug)
);
CREATE TABLE IF NOT EXISTS cc_role_assignments (
    assignment_id VARCHAR(32) PRIMARY KEY,
    org_id        VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    role_id       VARCHAR(32) NOT NULL,
    principal_id  VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    node_kind     VARCHAR(16) NOT NULL CHECK (node_kind IN ('org', 'department', 'workspace', 'namespace')),
    node_id       VARCHAR(64) NOT NULL,
    assigned_by   VARCHAR(255) NOT NULL,
    assigned_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (org_id, role_id, principal_id, node_kind, node_id)
);
CREATE INDEX IF NOT EXISTS idx_role_assignments_role ON cc_role_assignments(role_id);
CREATE INDEX IF NOT EXISTS idx_role_assignments_principal ON cc_role_assignments(principal_id);
"""


SCHEMA_V2 = """
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS capabilities JSONB NOT NULL DEFAULT '[]';
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS legacy_actions JSONB NOT NULL DEFAULT '[]';
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS owner_node_kind VARCHAR(16) NOT NULL DEFAULT 'org';
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS owner_node_id VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS profile JSONB NOT NULL DEFAULT '{}';
ALTER TABLE cc_custom_roles ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'active';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_custom_roles'::regclass
                   AND conname = 'cc_custom_roles_level_check' AND pg_get_constraintdef(oid) LIKE '%agent%') THEN
        ALTER TABLE cc_custom_roles DROP CONSTRAINT IF EXISTS cc_custom_roles_level_check;
        ALTER TABLE cc_custom_roles ADD CONSTRAINT cc_custom_roles_level_check
            CHECK (level IN ('org', 'department', 'workspace', 'application', 'agent', 'namespace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_role_assignments'::regclass
                   AND conname = 'cc_role_assignments_node_kind_check' AND pg_get_constraintdef(oid) LIKE '%agent%') THEN
        ALTER TABLE cc_role_assignments DROP CONSTRAINT IF EXISTS cc_role_assignments_node_kind_check;
        ALTER TABLE cc_role_assignments ADD CONSTRAINT cc_role_assignments_node_kind_check
            CHECK (node_kind IN ('org', 'department', 'workspace', 'application', 'agent', 'namespace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_custom_roles'::regclass
                   AND conname = 'cc_custom_roles_status_check') THEN
        ALTER TABLE cc_custom_roles ADD CONSTRAINT cc_custom_roles_status_check CHECK (status IN ('active', 'archived'));
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS cc_role_versions (
    role_id        VARCHAR(32) NOT NULL,
    org_id         VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    version        INTEGER NOT NULL,
    capabilities   JSONB NOT NULL DEFAULT '[]',
    legacy_actions JSONB NOT NULL DEFAULT '[]',
    actions        JSONB NOT NULL DEFAULT '[]',
    profile        JSONB NOT NULL DEFAULT '{}',
    saved_by       VARCHAR(255) NOT NULL,
    saved_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note           VARCHAR(200) NOT NULL DEFAULT '',
    PRIMARY KEY (role_id, version)
);
CREATE INDEX IF NOT EXISTS idx_role_versions_org ON cc_role_versions(org_id);
"""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)
    conn.execute(SCHEMA_V2)
    try:
        migrate_roles(conn)
    except Exception as e:  # noqa: BLE001 - a role that cannot be migrated keeps working as before (legacy_actions only)
        logger.warning("custom role migration skipped: %s", type(e).__name__)


class RoleWriteError(Exception):
    """A row refused for a reason the caller shows (a fixed message)."""


# --- the Rust rules ---------------------------------------------------------------------------------------------------

def _call(request: dict) -> dict:
    try:
        out = json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("the access core could not answer") from e
    if out.get("ok") is not True:
        raise RuntimeError("the access core refused the request: " + str(out.get("error")))
    return out


def catalog() -> dict:
    """`{builtin: [...], actions: [{id, summary, level, eligible, reason}], levels}`: what the role builder offers."""
    out = _call({"op": "role_catalog"})
    out.pop("ok", None)
    return out


def validate(role: dict, existing: list) -> dict:
    """`{allowed, role?: {id, name, slug, description, level, actions}, reason?, action?}`."""
    return _call({"op": "role_validate", "role": role, "existing": existing})


def assign_check(role: str, level: str, node_kind: str, principal_kind: str, **v2: Any) -> dict:
    """`{allowed, reason?}`: may `role` (a custom role of `level`, or the namespace-admin template) go on a node of
    `node_kind` for this kind of principal. Role-based views add `capabilities` (the role's), `assigner`
    (`{org_admin, capabilities}`), `self_assign`, `archived` and `node_in_owner`; without them the older checks only."""
    return _call({"op": "role_assign_check", "role": role, "level": level, "node_kind": node_kind,
                  "principal_kind": principal_kind, **v2})


def role_schema() -> dict:
    """The capability catalogue, presets, levels, groups and profile options the Roles page renders (static)."""
    out = _call({"op": "role_schema"})
    out.pop("ok", None)
    return out


def save_check(role: dict, owner: dict, existing: list, saver: dict) -> dict:
    """`{allowed, role?: {id, name, slug, description, level, capabilities, legacy_actions, actions, profile, owner},
    reason?, capability?}`: every rule for saving a role (needs, conflicts, level, profile, no escalation)."""
    return _call({"op": "role_save_check", "role": role, "owner": owner, "existing": existing, "saver": saver})


def reverse_map(actions: list, level: Optional[str] = None) -> dict:
    """`{capabilities, legacy_actions}`: the smallest covering capability set for an action list, and the remainder."""
    return _call({"op": "role_reverse_map", "actions": list(actions), **({"level": level} if level else {})})


def expand(capabilities: list, legacy_actions: list) -> list:
    """The effective action ids of a capability set plus its legacy pass-through (registry order)."""
    got = _call({"op": "role_expand", "capabilities": list(capabilities), "legacy_actions": list(legacy_actions)})
    return list(got.get("actions", [])) if got.get("allowed") else []


def diff(before: dict, after: dict) -> dict:
    """What changed between two role versions: capabilities, actions, profile fields."""
    return _call({"op": "role_diff", "before": before, "after": after})


def lockout_check(world: dict) -> dict:
    """`{allowed, reason?: last_org_admin | last_workspace_admin, workspace?}` for the world after a change."""
    return _call({"op": "lockout_check", **world})


def impact(before: dict, after: dict, holders: list, *, include_ids: bool = False, world_after: Optional[dict] = None) -> dict:
    """`{users_affected, gained, lost, landing_changed, holders, lockout, user_ids?}`: what a change does to its holders."""
    req: dict = {"op": "role_impact", "before": before, "after": after, "holders": holders, "include_ids": include_ids}
    if world_after is not None:
        req["world_after"] = world_after
    return _call(req)


def delete_check(role_id: str, assignments: int) -> dict:
    """`{allowed, reason?}`: `builtin_immutable`, or `role_in_use` while it is assigned."""
    return _call({"op": "role_delete_check", "id": role_id, "assignments": int(assignments)})


# --- rows -------------------------------------------------------------------------------------------------------------

def new_role_id() -> str:
    return "crole_" + secrets.token_hex(8)


def new_assignment_id() -> str:
    return "asg_" + secrets.token_hex(12)


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _json(v: Any, default: Any) -> Any:
    if isinstance(v, str):
        v = json.loads(v)
    return v if v is not None else default


def _role_row(r: tuple) -> dict:
    return {"id": r[0], "name": r[1], "slug": r[2], "description": r[3], "level": r[4],
            "actions": list(_json(r[5], [])), "version": r[6], "created_by": r[7], "created_at": _iso(r[8]),
            "updated_by": r[9], "updated_at": _iso(r[10]), "assignments": int(r[11]),
            "capabilities": list(_json(r[12], [])), "legacy_actions": list(_json(r[13], [])),
            "owner": {"kind": r[14], "id": r[15]}, "profile": _json(r[16], {}), "status": r[17]}


_ROLE_COLS = """r.role_id, r.name, r.slug, r.description, r.level, r.actions, r.version, r.created_by, r.created_at,
    r.updated_by, r.updated_at, (SELECT COUNT(*) FROM cc_role_assignments a WHERE a.role_id = r.role_id),
    r.capabilities, r.legacy_actions, r.owner_node_kind, r.owner_node_id, r.profile, r.status"""


def list_roles(conn: Any, org: str) -> list:
    return [_role_row(r) for r in conn.execute(
        f"SELECT {_ROLE_COLS} FROM cc_custom_roles r WHERE r.org_id = %s ORDER BY r.slug LIMIT %s",
        (org, MAX_ROWS)).fetchall()]


def get_role(conn: Any, org: str, role_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {_ROLE_COLS} FROM cc_custom_roles r WHERE r.org_id = %s AND r.role_id = %s",
                     (org, role_id)).fetchone()
    return _role_row(r) if r else None


def role_names(conn: Any, org: str) -> list:
    """`[{id, name}]` of every role: what the core checks a new name against."""
    return [{"id": i, "name": n} for i, n in conn.execute(
        "SELECT role_id, name FROM cc_custom_roles WHERE org_id = %s", (org,)).fetchall()]


def insert_role(conn: Any, org: str, role: dict, actor: str, *, note: str = "") -> None:
    """Insert a role at version 1 and its first `cc_role_versions` row (one transaction: the caller's). A role from the
    v2 save check carries `capabilities`, `legacy_actions`, `profile` and `owner`; an older one has none of them."""
    owner = role.get("owner") or {"kind": "org", "id": org}
    conn.execute(
        """INSERT INTO cc_custom_roles (role_id, org_id, name, slug, description, level, actions, created_by, updated_by,
                                        capabilities, legacy_actions, owner_node_kind, owner_node_id, profile)
           VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s::jsonb)""",
        (role["id"], org, role["name"], role["slug"], role["description"], role["level"],
         json.dumps(role["actions"]), actor, actor, json.dumps(role.get("capabilities", [])),
         json.dumps(role.get("legacy_actions", [])), owner["kind"], owner.get("id", ""),
         json.dumps(role.get("profile", {}))))
    record_version(conn, org, role["id"], 1, role, actor, note)


def update_role(conn: Any, org: str, role: dict, actor: str, *, expected_version: Optional[int] = None,
                note: str = "") -> bool:
    """Rename or change a role: the version counter goes up by one and a `cc_role_versions` row is appended. Its level
    is fixed once assignments exist (they were checked against it). With `expected_version` the write is a
    compare-and-set: False when another save got there first."""
    owner = role.get("owner")
    row = conn.execute(
        """UPDATE cc_custom_roles SET name = %s, slug = %s, description = %s, level = %s, actions = %s::jsonb,
               capabilities = COALESCE(%s::jsonb, capabilities), legacy_actions = COALESCE(%s::jsonb, legacy_actions),
               profile = COALESCE(%s::jsonb, profile),
               owner_node_kind = COALESCE(%s, owner_node_kind), owner_node_id = COALESCE(%s, owner_node_id),
               version = version + 1, updated_by = %s, updated_at = NOW()
           WHERE org_id = %s AND role_id = %s AND (%s::int IS NULL OR version = %s::int)
           RETURNING version""",
        (role["name"], role["slug"], role["description"], role["level"], json.dumps(role["actions"]),
         json.dumps(role["capabilities"]) if "capabilities" in role else None,
         json.dumps(role["legacy_actions"]) if "capabilities" in role else None,
         json.dumps(role["profile"]) if "profile" in role else None,
         owner["kind"] if owner else None, owner.get("id", "") if owner else None,
         actor, org, role["id"], expected_version, expected_version)).fetchone()
    if not row:
        return False
    record_version(conn, org, role["id"], int(row[0]), role, actor, note)
    return True


def record_version(conn: Any, org: str, role_id: str, version: int, role: dict, actor: str, note: str = "") -> None:
    """Append one history row (append-only; revert is a new version)."""
    conn.execute(
        """INSERT INTO cc_role_versions (role_id, org_id, version, capabilities, legacy_actions, actions, profile,
                                         saved_by, note)
           VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s) ON CONFLICT DO NOTHING""",
        (role_id, org, version, json.dumps(role.get("capabilities", [])), json.dumps(role.get("legacy_actions", [])),
         json.dumps(role["actions"]), json.dumps(role.get("profile", {})), actor, note[:200]))


def list_versions(conn: Any, org: str, role_id: str) -> list:
    """`[{version, capabilities, legacy_actions, actions, profile, saved_by, saved_at, note}]`, newest first."""
    return [{"version": v, "capabilities": list(_json(c, [])), "legacy_actions": list(_json(l, [])),
             "actions": list(_json(a, [])), "profile": _json(p, {}), "saved_by": by, "saved_at": _iso(at), "note": note}
            for v, c, l, a, p, by, at, note in conn.execute(
                """SELECT version, capabilities, legacy_actions, actions, profile, saved_by, saved_at, note
                   FROM cc_role_versions WHERE org_id = %s AND role_id = %s ORDER BY version DESC LIMIT %s""",
                (org, role_id, MAX_ROWS)).fetchall()]


def set_status(conn: Any, org: str, role_id: str, status: str, actor: str) -> bool:
    """Archive or restore a role (its assignments are untouched)."""
    return bool(conn.execute(
        "UPDATE cc_custom_roles SET status = %s, updated_by = %s, updated_at = NOW() WHERE org_id = %s AND role_id = %s",
        (status, actor, org, role_id)).rowcount)


def delete_role(conn: Any, org: str, role_id: str) -> bool:
    return bool(conn.execute("DELETE FROM cc_custom_roles WHERE org_id = %s AND role_id = %s", (org, role_id)).rowcount)


def migrate_roles(conn: Any) -> int:
    """Reverse-map every role that has no capabilities yet (the roles made before role-based views): the smallest
    covering capability set plus a hidden `legacy_actions` remainder, so the role's effective actions are identical.
    The core's expansion of the result is compared with the stored actions first; a mismatch skips that role and logs.
    Also seeds the first `cc_role_versions` row. Idempotent; returns how many roles it migrated."""
    n = 0
    for role_id, org, level, actions, version, by in conn.execute(
            """SELECT role_id, org_id, level, actions, version, updated_by FROM cc_custom_roles
               WHERE capabilities = '[]'::jsonb AND legacy_actions = '[]'::jsonb""").fetchall():
        actions = list(_json(actions, []))
        if not actions:
            continue
        got = reverse_map(actions, level)
        caps, legacy = got["capabilities"], got["legacy_actions"]
        if set(expand(caps, legacy)) != set(actions):
            logger.warning("custom role %s not migrated: the expansion differs from its actions", role_id)
            continue
        conn.execute("UPDATE cc_custom_roles SET capabilities = %s::jsonb, legacy_actions = %s::jsonb WHERE role_id = %s",
                     (json.dumps(caps), json.dumps(legacy), role_id))
        record_version(conn, org, role_id, int(version),
                       {"capabilities": caps, "legacy_actions": legacy, "actions": actions, "profile": {}}, by or "system",
                       "migrated to capabilities")
        n += 1
    return n


def org_world(conn: Any, org: str, builtin_admins: list, *, role_caps: Optional[dict] = None,
              skip_assignment: Optional[str] = None) -> dict:
    """The `lockout_check` world for the org after a change: who holds anything at org level. `builtin_admins` are the
    enabled accounts with the built-in admin role; `role_caps` overrides a role's capabilities (`{role_id: [..]}`);
    `skip_assignment` leaves one assignment out. Groups count through their members."""
    people: dict = {a: {"id": a, "enabled": True, "service": False, "org_admin": True, "capabilities": []}
                    for a in builtin_admins}
    rows = conn.execute(
        """SELECT a.assignment_id, a.principal_id, p.kind, p.status, a.role_id, r.capabilities
           FROM cc_role_assignments a JOIN cc_principals p ON p.principal_id = a.principal_id
           LEFT JOIN cc_custom_roles r ON r.role_id = a.role_id
           WHERE a.org_id = %s AND a.node_kind = 'org'""", (org,)).fetchall()
    for aid, who, kind, status, rid, caps in rows:
        if aid == skip_assignment:
            continue
        caps = list((role_caps or {}).get(rid, _json(caps, [])))
        members = [(who, kind, status)]
        if kind == "group":
            members = [(m, k, st) for m, k, st in conn.execute(
                """SELECT m.member_id, p.kind, p.status FROM cc_group_members m JOIN cc_principals p
                   ON p.principal_id = m.member_id WHERE m.group_id = %s""", (who,)).fetchall()]
        for pid, k, st in members:
            row = people.setdefault(pid, {"id": pid, "enabled": st == "active", "service": k != "user",
                                          "org_admin": False, "capabilities": []})
            row["capabilities"] = sorted(set(row["capabilities"]) | set(caps))
    return {"org": list(people.values())}


def holders_of(conn: Any, org: str, role_id: str) -> list:
    """`[{id, other_capabilities}]`: the people who hold the role (groups through their members) and what they hold
    through their other assignments, for `role_impact`."""
    people: dict = {}
    for who, kind in conn.execute(
            """SELECT a.principal_id, p.kind FROM cc_role_assignments a JOIN cc_principals p ON p.principal_id = a.principal_id
               WHERE a.org_id = %s AND a.role_id = %s""", (org, role_id)).fetchall():
        ids = [who] if kind != "group" else [m for (m,) in conn.execute(
            "SELECT member_id FROM cc_group_members WHERE group_id = %s", (who,)).fetchall()]
        for i in ids:
            people.setdefault(i, set())
    out = []
    for pid in sorted(people):
        other: set = set()
        for (caps,) in conn.execute(
                """SELECT r.capabilities FROM cc_role_assignments a JOIN cc_custom_roles r ON r.role_id = a.role_id
                   WHERE a.org_id = %s AND a.role_id <> %s AND (a.principal_id = %s OR a.principal_id IN
                     (SELECT group_id FROM cc_group_members WHERE member_id = %s))""", (org, role_id, pid, pid)).fetchall():
            other |= set(_json(caps, []))
        out.append({"id": pid, "other_capabilities": sorted(other)})
    return out


def assignment_count(conn: Any, org: str, role_id: str) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM cc_role_assignments WHERE org_id = %s AND role_id = %s",
                            (org, role_id)).fetchone()[0])


def principal_kind(conn: Any, principal_id: str) -> Optional[str]:
    r = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s AND status = 'active'",
                     (principal_id,)).fetchone()
    return r[0] if r else None


def node_exists(conn: Any, org: str, node_kind: str, node_id: str) -> bool:
    """Whether the node exists in the organization (org: the id is the org's own)."""
    if node_kind == "org":
        return conn.execute("SELECT 1 FROM cc_organizations WHERE org_id = %s AND org_id = %s",
                            (org, node_id)).fetchone() is not None
    table, col = {"department": ("cc_departments", "department_id"), "workspace": ("cc_workspaces", "workspace_id")}.get(
        node_kind, (None, None))
    if table:
        return conn.execute(f"SELECT 1 FROM {table} WHERE org_id = %s AND {col} = %s", (org, node_id)).fetchone() is not None
    if node_kind == "application":  # an application belongs to a workspace of the org
        return conn.execute("""SELECT 1 FROM cc_applications a JOIN cc_workspaces w ON w.workspace_id = a.workspace_id
                               WHERE w.org_id = %s AND a.application_id = %s""", (org, node_id)).fetchone() is not None
    if node_kind == "agent":  # an agent is named inside its workspace: `<workspace_id>/<name>`
        ws, _, name = node_id.partition("/")
        return bool(name) and conn.execute("""SELECT 1 FROM cc_agents g JOIN cc_workspaces w ON w.workspace_id = g.workspace_id
                                              WHERE w.org_id = %s AND g.workspace_id = %s AND g.name = %s""",
                                           (org, ws, name)).fetchone() is not None
    if node_kind == "namespace":
        return conn.execute("SELECT 1 FROM cc_namespaces WHERE namespace_id = %s", (node_id,)).fetchone() is not None
    return False


def node_in_owner(conn: Any, org: str, owner_kind: str, owner_id: str, node_kind: str, node_id: str) -> bool:
    """Whether the node an assignment goes on lies inside the node that owns the role: an org-owned role goes anywhere;
    a department's or workspace's role only in that subtree (the node itself, its workspaces, applications and agents).
    A fact for the core's `outside_owner_scope` rule; a node that cannot be placed is outside."""
    if owner_kind == "org":
        return True
    ws = None  # the workspace the node is in
    if node_kind == "workspace":
        ws = node_id
    elif node_kind == "application":
        r = conn.execute("SELECT workspace_id FROM cc_applications WHERE application_id = %s", (node_id,)).fetchone()
        ws = r[0] if r else None
    elif node_kind == "agent":
        ws = node_id.partition("/")[0] or None
    elif node_kind == "department":
        return owner_kind == "department" and node_id == owner_id
    if ws is None:
        return False
    if owner_kind == "workspace":
        return ws == owner_id
    r = conn.execute("SELECT 1 FROM cc_workspaces WHERE org_id = %s AND workspace_id = %s AND department_id = %s",
                     (org, ws, owner_id)).fetchone()
    return r is not None


def add_assignment(conn: Any, org: str, role_id: str, principal_id: str, node_kind: str, node_id: str,
                   actor: str) -> Optional[str]:
    """The new assignment id, or None when the same assignment already exists."""
    aid = new_assignment_id()
    n = conn.execute(
        """INSERT INTO cc_role_assignments (assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (aid, org, role_id, principal_id, node_kind, node_id, actor)).rowcount
    return aid if n else None


def get_assignment(conn: Any, org: str, assignment_id: str) -> Optional[dict]:
    rows = list_assignments(conn, org, assignment_id=assignment_id)
    return rows[0] if rows else None


def remove_assignment(conn: Any, org: str, assignment_id: str) -> bool:
    return bool(conn.execute("DELETE FROM cc_role_assignments WHERE org_id = %s AND assignment_id = %s",
                             (org, assignment_id)).rowcount)


def list_assignments(conn: Any, org: str, *, role_id: Optional[str] = None, principal_id: Optional[str] = None,
                     assignment_id: Optional[str] = None) -> list:
    """`[{id, role_id, role_name, level, principal_id, principal_name, principal_kind, node_kind, node_id, node_name,
    assigned_by, assigned_at}]`."""
    where, args = ["a.org_id = %s"], [org]
    for col, val in (("a.role_id", role_id), ("a.principal_id", principal_id), ("a.assignment_id", assignment_id)):
        if val is not None:
            where.append(f"{col} = %s")
            args.append(val)
    rows = conn.execute(
        f"""SELECT a.assignment_id, a.role_id, r.name, r.level, a.principal_id, p.display_name, p.kind, a.node_kind,
                   a.node_id, a.assigned_by, a.assigned_at
            FROM cc_role_assignments a
            LEFT JOIN cc_custom_roles r ON r.role_id = a.role_id
            LEFT JOIN cc_principals p ON p.principal_id = a.principal_id
            WHERE {' AND '.join(where)} ORDER BY a.assigned_at DESC, a.assignment_id LIMIT %s""",
        (*args, MAX_ROWS)).fetchall()
    names = node_names(conn, org, rows)
    out = []
    for aid, rid, rname, level, pid, pname, pkind, nk, nid, by, at in rows:
        builtin = rid == NAMESPACE_ADMIN
        out.append({"id": aid, "role_id": rid, "role_name": "Namespace admin" if builtin else (rname or rid),
                    "level": "namespace" if builtin else level, "principal_id": pid, "principal_name": pname or pid,
                    "principal_kind": pkind, "node_kind": nk, "node_id": nid, "node_name": names.get((nk, nid), nid),
                    "assigned_by": by, "assigned_at": _iso(at)})
    return out


def node_names(conn: Any, org: str, rows: list) -> dict:
    """`{(node_kind, node_id): display name}` for the nodes the rows name (rows' columns 7 and 8)."""
    out: dict = {}
    for kind, table, idc, namec in (("department", "cc_departments", "department_id", "name"),
                                    ("workspace", "cc_workspaces", "workspace_id", "name"),
                                    ("namespace", "cc_namespaces", "namespace_id", "name")):
        ids = sorted({r[8] for r in rows if r[7] == kind})
        if ids:
            for i, n in conn.execute(f"SELECT {idc}, {namec} FROM {table} WHERE {idc} = ANY(%s)", (ids,)).fetchall():
                out[(kind, i)] = n
    return out


def facts_for(conn: Any, org: str, user: str, groups: dict) -> list:
    """The assignments of a person, directly or through a group (`groups` maps group id to name), in the shape the core's
    `effective_access` takes: `[{role, name, level, node, actions, via}]`. Namespace-admin carries no stored actions."""
    ids = [user, *groups]
    out = []
    for rid, who, nk, nid, name, level, actions in conn.execute(
            """SELECT a.role_id, a.principal_id, a.node_kind, a.node_id, r.name, r.level, r.actions
               FROM cc_role_assignments a LEFT JOIN cc_custom_roles r ON r.role_id = a.role_id
               WHERE a.org_id = %s AND a.principal_id = ANY(%s) ORDER BY a.node_id, a.role_id, a.principal_id""",
            (org, ids)).fetchall():
        builtin = rid == NAMESPACE_ADMIN
        if not builtin and name is None:
            continue  # the role is gone
        if isinstance(actions, str):
            actions = json.loads(actions)
        out.append({"role": rid, "name": "Namespace admin" if builtin else name,
                    "level": "namespace" if builtin else level, "node": nid,
                    "actions": [] if builtin else list(actions or []),
                    "via": "manual" if who == user else "group:" + groups.get(who, who)})
    return out


def view_facts_for(conn: Any, org: str, user: str, groups: dict) -> list:
    """The assignments of a person (directly or through a group) with each role's stored definition, in the shape the
    core's `view_resolve` takes: `[{role, name, level, node, capabilities, legacy_actions, profile}]`, oldest assignment
    first (the first is the primary one: there is no stored primary flag yet). The namespace-admin template carries its
    fixed capabilities here."""
    ids = [user, *groups]
    out = []
    for rid, nid, name, level, caps, legacy, profile, actions in conn.execute(
            """SELECT a.role_id, a.node_id, r.name, r.level, r.capabilities, r.legacy_actions, r.profile, r.actions
               FROM cc_role_assignments a LEFT JOIN cc_custom_roles r ON r.role_id = a.role_id
               WHERE a.org_id = %s AND a.principal_id = ANY(%s) ORDER BY a.assigned_at, a.assignment_id""",
            (org, ids)).fetchall():
        if rid == NAMESPACE_ADMIN:
            out.append({"role": rid, "name": "Namespace admin", "level": "namespace", "node": nid,
                        "capabilities": ["debug.inspect", "debug.control"], "legacy_actions": [], "profile": {}})
            continue
        if name is None:
            continue  # the role is gone
        caps, legacy, profile = _json(caps, []), _json(legacy, []), _json(profile, {})
        if not caps and not legacy:  # a role older than capabilities: its stored actions are the legacy pass-through
            legacy = _json(actions, [])
        out.append({"role": rid, "name": name, "level": level, "node": nid, "capabilities": list(caps),
                    "legacy_actions": list(legacy), "profile": profile if isinstance(profile, dict) else {}})
    return out
