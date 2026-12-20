"""Automatic identity: the tables and their reads and writes (spec docs/superpowers/specs/2026-11-23-automatic-identity.md).

Tables (org shape, `org_id` on every row; RLS as the siblings): `cc_identity_sync_config` (one row per org: provider,
tenant, app, secret REFERENCE, scope, ceiling, caps, schedule flags), `cc_identity_group_mappings` (provider group ->
role + level + target), `cc_identity_sync_runs` (history), `cc_identity_sync_state` (last run and the reserved delta
token), `cc_identity_sync_owned` (the principals sync made or adopted: the only ones it ever changes) and
`cc_identity_sync_grants` (the grants sync gave: the only ones it ever changes or removes). The decisions are Rust's
(`cc-identity::dirsync` through `idp.dirsync_plan`); this module reads and writes rows. The caller commits. Secrets are
never stored: `client_secret_ref` is an `env:CC_ENTRA_...` name or a `file:` path under CC_IDENTITY_SECRETS_DIR."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from context_compiler import catalog, idp_store
from context_compiler.workspace_store import WorkspaceWriteError

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_identity_sync_config (
    org_id VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    provider VARCHAR(16) NOT NULL DEFAULT 'entra',
    tenant_id VARCHAR(255) NOT NULL DEFAULT '',
    client_id VARCHAR(255) NOT NULL DEFAULT '',
    client_secret_ref VARCHAR(512) NOT NULL DEFAULT '',
    scope VARCHAR(8) NOT NULL DEFAULT 'mapped' CHECK (scope IN ('mapped', 'all')),
    ceiling VARCHAR(8) NOT NULL DEFAULT 'operator' CHECK (ceiling IN ('viewer', 'operator', 'admin')),
    allow_org_admin BOOLEAN NOT NULL DEFAULT FALSE,
    adopt_existing BOOLEAN NOT NULL DEFAULT FALSE,
    max_remove_pct INTEGER NOT NULL DEFAULT 20 CHECK (max_remove_pct BETWEEN 0 AND 100),
    max_remove_count INTEGER NOT NULL DEFAULT 25 CHECK (max_remove_count BETWEEN 0 AND 100000),
    schedule_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    interval_s INTEGER NOT NULL DEFAULT 3600 CHECK (interval_s BETWEEN 300 AND 604800),
    jit_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_identity_group_mappings (
    mapping_id VARCHAR(32) PRIMARY KEY,
    org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    provider_group_id VARCHAR(255) NOT NULL,
    provider_group_name VARCHAR(255) NOT NULL DEFAULT '',
    level VARCHAR(12) NOT NULL CHECK (level IN ('org', 'department', 'workspace')),
    target_id VARCHAR(64) NOT NULL DEFAULT '',
    role VARCHAR(8) NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
    created_by VARCHAR(255) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (org_id, provider_group_id, level, target_id),
    CHECK ((level = 'org') = (target_id = ''))
);
CREATE TABLE IF NOT EXISTS cc_identity_sync_runs (
    run_id BIGSERIAL PRIMARY KEY,
    org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    mode VARCHAR(8) NOT NULL CHECK (mode IN ('preview', 'apply', 'jit', 'test')),
    trigger_kind VARCHAR(10) NOT NULL DEFAULT 'manual',
    outcome VARCHAR(8) NOT NULL CHECK (outcome IN ('ok', 'error', 'refused', 'busy')),
    error_code VARCHAR(64),
    counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    actor VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE INDEX IF NOT EXISTS idx_identity_sync_runs_org ON cc_identity_sync_runs(org_id, run_id DESC);
CREATE TABLE IF NOT EXISTS cc_identity_sync_state (
    org_id VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    delta_token TEXT,
    last_run_at TIMESTAMPTZ,
    last_applied_at TIMESTAMPTZ,
    last_outcome VARCHAR(8),
    last_error VARCHAR(64),
    last_counts JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS cc_identity_sync_owned (
    principal_id VARCHAR(255) PRIMARY KEY REFERENCES cc_principals(principal_id) ON DELETE CASCADE,
    org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    adopted BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_identity_sync_grants (
    org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id) ON DELETE CASCADE,
    level VARCHAR(12) NOT NULL CHECK (level IN ('org', 'department', 'workspace')),
    target_id VARCHAR(64) NOT NULL DEFAULT '',
    role VARCHAR(8) NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
    via_group VARCHAR(255) NOT NULL DEFAULT '',
    delegation_id VARCHAR(48),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (principal_id, level, target_id)
);
"""

PROVIDERS = ("entra",)
COMING = ("okta", "google")
SCOPES = ("mapped", "all")
ROLES = ("viewer", "operator", "admin")
LEVELS = ("org", "department", "workspace")
SECRET_ENV_PREFIX = "CC_ENTRA_"
SECRETS_DIR_ENV = "CC_IDENTITY_SECRETS_DIR"
CONFIG_FIELDS = ("provider", "tenant_id", "client_id", "client_secret_ref", "scope", "ceiling", "allow_org_admin",
                 "adopt_existing", "max_remove_pct", "max_remove_count", "schedule_enabled", "interval_s", "jit_enabled")
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,254}$")
_CLIENT = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,255}$")
_TARGET = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class SyncError(WorkspaceWriteError):
    """A rejected input; the message is fixed text."""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


def _config_row(row: Any) -> dict:
    out = dict(zip(CONFIG_FIELDS, row[:len(CONFIG_FIELDS)]))
    out["updated_at"], out["updated_by"] = row[-2].isoformat(), row[-1]
    return out


def default_config() -> dict:
    return {"provider": "entra", "tenant_id": "", "client_id": "", "client_secret_ref": "", "scope": "mapped",
            "ceiling": "operator", "allow_org_admin": False, "adopt_existing": False, "max_remove_pct": 20,
            "max_remove_count": 25, "schedule_enabled": False, "interval_s": 3600, "jit_enabled": False,
            "updated_at": None, "updated_by": None}


def get_config(conn: Any, org: str = catalog.ORG_DEFAULT) -> dict:
    row = conn.execute(f"SELECT {', '.join(CONFIG_FIELDS)}, updated_at, updated_by FROM cc_identity_sync_config "
                       "WHERE org_id = %s", (org,)).fetchone()
    return _config_row(row) if row is not None else default_config()


def configured(cfg: dict) -> bool:
    return bool(cfg.get("tenant_id") and cfg.get("client_id") and cfg.get("client_secret_ref"))


def validate_changes(changes: Any) -> dict:
    """The checked changes (unknown keys and bad values raise SyncError with a fixed message)."""
    if not isinstance(changes, dict) or not changes:
        raise SyncError("body must be an object with at least one setting")
    out: dict = {}
    for k, v in changes.items():
        if k not in CONFIG_FIELDS:
            raise SyncError(f"unknown setting {k}")
        if k == "provider":
            if v in COMING:
                raise SyncError(f"{v} is coming; only entra is available")
            if v not in PROVIDERS:
                raise SyncError("provider must be entra")
        elif k == "tenant_id":
            if not isinstance(v, str) or (v != "" and not _TENANT.match(v)):
                raise SyncError("tenant_id must be a directory id or domain")
        elif k == "client_id":
            if not isinstance(v, str) or (v != "" and not _CLIENT.match(v)):
                raise SyncError("client_id must be the application (client) id")
        elif k == "client_secret_ref":
            if not isinstance(v, str) or (v != "" and not idp_store.secret_ref_valid(v, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)):
                raise SyncError(f"client_secret_ref must be env:{SECRET_ENV_PREFIX}NAME or file:PATH inside "
                                f"{SECRETS_DIR_ENV}; never the secret itself")
        elif k == "scope":
            if v not in SCOPES:
                raise SyncError("scope must be mapped or all")
        elif k == "ceiling":
            if v not in ROLES:
                raise SyncError("ceiling must be viewer, operator or admin")
        elif k in ("allow_org_admin", "adopt_existing", "schedule_enabled", "jit_enabled"):
            if not isinstance(v, bool):
                raise SyncError(f"{k} must be true or false")
        elif k == "max_remove_pct":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100:
                raise SyncError("max_remove_pct must be 0 to 100")
        elif k == "max_remove_count":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100000:
                raise SyncError("max_remove_count must be 0 to 100000")
        elif k == "interval_s":
            if not isinstance(v, int) or isinstance(v, bool) or not 300 <= v <= 604800:
                raise SyncError("interval_s must be 300 to 604800")
        out[k] = v
    return out


def put_config(conn: Any, changes: Any, actor: str, org: str = catalog.ORG_DEFAULT) -> dict:
    """Merge `changes` into the org's row (creating it). Returns the stored config."""
    checked = validate_changes(changes)
    cur = get_config(conn, org)
    cur.update(checked)
    if cur["schedule_enabled"] and not configured(cur):
        raise SyncError("fill in tenant, application and secret reference before turning the schedule on")
    cols = list(CONFIG_FIELDS)
    conn.execute(
        f"INSERT INTO cc_identity_sync_config (org_id, {', '.join(cols)}, updated_by) VALUES (%s, "
        f"{', '.join(['%s'] * len(cols))}, %s) ON CONFLICT (org_id) DO UPDATE SET "
        + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols) + ", updated_at = NOW(), updated_by = EXCLUDED.updated_by",
        (org, *[cur[c] for c in cols], actor))
    return get_config(conn, org)


def feature_on(conn: Any, org: str = catalog.ORG_DEFAULT) -> bool:
    """Whether anything of this feature is switched on for the org (sign-in reads this first: off = no change)."""
    row = conn.execute("SELECT schedule_enabled, jit_enabled FROM cc_identity_sync_config WHERE org_id = %s",
                       (org,)).fetchone()
    return bool(row and (row[0] or row[1]))


# --- mappings --------------------------------------------------------------------------------------------------------

def _mapping(r: tuple) -> dict:
    return {"mapping_id": r[0], "group_id": r[1], "group_name": r[2], "level": r[3], "target_id": r[4], "role": r[5],
            "created_by": r[6], "created_at": r[7].isoformat()}


_MAPPING_COLS = ("mapping_id, provider_group_id, provider_group_name, level, target_id, role, created_by, created_at")


def list_mappings(conn: Any, org: str = catalog.ORG_DEFAULT) -> list:
    return [_mapping(r) for r in conn.execute(
        f"SELECT {_MAPPING_COLS} FROM cc_identity_group_mappings WHERE org_id = %s "
        "ORDER BY provider_group_id, level, target_id", (org,)).fetchall()]


def get_mapping(conn: Any, mapping_id: str, org: str = catalog.ORG_DEFAULT) -> Optional[dict]:
    r = conn.execute(f"SELECT {_MAPPING_COLS} FROM cc_identity_group_mappings WHERE org_id = %s AND mapping_id = %s",
                     (org, mapping_id)).fetchone()
    return _mapping(r) if r else None


def check_mapping(body: Any) -> dict:
    """The checked fields of a mapping body: `group_id`, `group_name?`, `level`, `target_id`, `role`."""
    if not isinstance(body, dict) or set(body) - {"group_id", "group_name", "level", "target_id", "role"}:
        raise SyncError("a mapping has group_id, group_name, level, target_id and role")
    gid, level, role = body.get("group_id"), body.get("level"), body.get("role")
    target = body.get("target_id", "") or ""
    name = body.get("group_name", "") or ""
    if not isinstance(gid, str) or not _ID.match(gid):
        raise SyncError("group_id must be the provider's group id")
    if level not in LEVELS:
        raise SyncError("level must be org, department or workspace")
    if role not in ROLES:
        raise SyncError("role must be viewer, operator or admin")
    if not isinstance(name, str) or len(name) > 255:
        raise SyncError("group_name is too long")
    if not isinstance(target, str):
        raise SyncError("target_id must be text")
    if level == "org":
        target = ""
    elif not _TARGET.match(target):
        raise SyncError("a department or workspace mapping needs its target_id")
    if level == "department" and role not in ("viewer", "admin"):
        raise SyncError("a department has admin (department admin) and viewer (auditor) only")
    return {"group_id": gid, "group_name": name, "level": level, "target_id": target, "role": role}


def target_department(conn: Any, level: str, target: str, org: str = catalog.ORG_DEFAULT) -> Optional[str]:
    """The department a mapping target sits in (None when the target does not exist; '' for org level)."""
    if level == "org":
        return ""
    if level == "department":
        r = conn.execute("SELECT department_id FROM cc_departments WHERE org_id = %s AND department_id = %s",
                         (org, target)).fetchone()
        return r[0] if r else None
    r = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE org_id = %s AND workspace_id = %s",
                     (org, target)).fetchone()
    if r:
        return r[0]
    ok = conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (target,)).fetchone()
    return "" if ok else None


def put_mapping(conn: Any, body: Any, actor: str, org: str = catalog.ORG_DEFAULT) -> dict:
    import secrets
    m = check_mapping(body)
    if target_department(conn, m["level"], m["target_id"], org) is None:
        raise SyncError("unknown department or workspace")
    row = conn.execute(
        """INSERT INTO cc_identity_group_mappings (mapping_id, org_id, provider_group_id, provider_group_name, level,
           target_id, role, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (org_id, provider_group_id, level, target_id) DO UPDATE SET role = EXCLUDED.role,
           provider_group_name = CASE WHEN EXCLUDED.provider_group_name = '' THEN
               cc_identity_group_mappings.provider_group_name ELSE EXCLUDED.provider_group_name END
           RETURNING mapping_id""",
        ("idm_" + secrets.token_hex(10), org, m["group_id"], m["group_name"], m["level"], m["target_id"], m["role"],
         actor)).fetchone()
    return get_mapping(conn, row[0], org)  # type: ignore[return-value]


def delete_mapping(conn: Any, mapping_id: str, org: str = catalog.ORG_DEFAULT) -> bool:
    return bool(conn.execute("DELETE FROM cc_identity_group_mappings WHERE org_id = %s AND mapping_id = %s",
                             (org, mapping_id)).rowcount)


def engine_mappings(conn: Any, org: str = catalog.ORG_DEFAULT) -> list:
    return [{"group": m["group_id"], "level": m["level"], "target": m["target_id"], "role": m["role"]}
            for m in list_mappings(conn, org)]


# --- runs and state --------------------------------------------------------------------------------------------------

def record_run(conn: Any, org: str, *, mode: str, trigger: str, outcome: str, error_code: Optional[str],
               counts: dict, actor: str, started_at: Any = None) -> int:
    run_id = conn.execute(
        """INSERT INTO cc_identity_sync_runs (org_id, started_at, finished_at, mode, trigger_kind, outcome, error_code,
           counts, actor) VALUES (%s, COALESCE(%s, NOW()), NOW(), %s, %s, %s, %s, %s::jsonb, %s) RETURNING run_id""",
        (org, started_at, mode, trigger, outcome, error_code, json.dumps(counts), actor)).fetchone()[0]
    applied = mode == "apply" and outcome == "ok"
    conn.execute(
        """INSERT INTO cc_identity_sync_state (org_id, last_run_at, last_applied_at, last_outcome, last_error, last_counts)
           VALUES (%s, NOW(), CASE WHEN %s THEN NOW() END, %s, %s, %s::jsonb)
           ON CONFLICT (org_id) DO UPDATE SET last_run_at = NOW(), last_outcome = EXCLUDED.last_outcome,
           last_error = EXCLUDED.last_error, last_counts = EXCLUDED.last_counts,
           last_applied_at = CASE WHEN %s THEN NOW() ELSE cc_identity_sync_state.last_applied_at END""",
        (org, applied, outcome, error_code, json.dumps(counts), applied))
    return int(run_id)


def list_runs(conn: Any, org: str = catalog.ORG_DEFAULT, limit: int = 30) -> list:
    rows = conn.execute(
        """SELECT run_id, started_at, finished_at, mode, trigger_kind, outcome, error_code, counts, actor
           FROM cc_identity_sync_runs WHERE org_id = %s AND mode <> 'test' ORDER BY run_id DESC LIMIT %s""",
        (org, max(1, min(int(limit), 200)))).fetchall()
    return [{"run_id": r[0], "started_at": r[1].isoformat(), "finished_at": r[2].isoformat() if r[2] else None,
             "mode": r[3], "trigger": r[4], "outcome": r[5], "error_code": r[6], "counts": r[7], "actor": r[8]}
            for r in rows]


def get_state(conn: Any, org: str = catalog.ORG_DEFAULT) -> dict:
    r = conn.execute("SELECT last_run_at, last_applied_at, last_outcome, last_error, last_counts "
                     "FROM cc_identity_sync_state WHERE org_id = %s", (org,)).fetchone()
    if r is None:
        return {"last_run_at": None, "last_applied_at": None, "last_outcome": None, "last_error": None,
                "last_counts": {}}
    return {"last_run_at": r[0].isoformat() if r[0] else None, "last_applied_at": r[1].isoformat() if r[1] else None,
            "last_outcome": r[2], "last_error": r[3], "last_counts": r[4]}


def due(conn: Any, now_epoch: float, org: str = catalog.ORG_DEFAULT) -> bool:
    """Whether the schedule is on and the interval has passed since the last run of any kind."""
    r = conn.execute(
        """SELECT c.schedule_enabled, c.interval_s, EXTRACT(EPOCH FROM s.last_run_at)
           FROM cc_identity_sync_config c LEFT JOIN cc_identity_sync_state s ON s.org_id = c.org_id
           WHERE c.org_id = %s""", (org,)).fetchone()
    if not r or not r[0] or not configured(get_config(conn, org)):
        return False
    return r[2] is None or now_epoch - float(r[2]) >= int(r[1])


# --- what sync owns, and what it gave -------------------------------------------------------------------------------

def sync_org_role(conn: Any, principal_id: str, org: str = catalog.ORG_DEFAULT) -> Optional[str]:
    """The dashboard role sync gave this principal at org level (None when none)."""
    r = conn.execute("SELECT role FROM cc_identity_sync_grants WHERE org_id = %s AND principal_id = %s "
                     "AND level = 'org'", (org, principal_id)).fetchone()
    return r[0] if r else None


def owned(conn: Any, principal_id: str) -> bool:
    return conn.execute("SELECT 1 FROM cc_identity_sync_owned WHERE principal_id = %s",
                        (principal_id,)).fetchone() is not None
