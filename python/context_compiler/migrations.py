"""Schema versioning: what an operator needs for an upgrade story on top of the create-if-not-exists start-up path.

- `cc_schema_version` records one row per applied step: `version`, `description`, `applied_at`, `app_version`,
  `checksum`, `applied_by` (`startup` or `migrate`). **Version 1 is the baseline**: the schema the
  `CREATE TABLE IF NOT EXISTS` statements build (schema.sql and the modules in BASELINE_SOURCES), for a fresh install
  and for an install that existed before this table did. The baseline row's checksum is the SHA-256 of those sources.
- MIGRATIONS is the ordered registry of changes AFTER the baseline (version 2, 3, ...). Rule for a schema change once
  a release is tagged: add a `Migration` here (idempotent SQL, a description); never renumber or edit an applied one.
  There are no down-migrations: going back means restoring the backup taken before the upgrade.
- The decision (start, baseline, migrate, or refuse) is `cc_scale::schema::plan` (Rust, `_core.scale_schema_plan`);
  this module reads the facts, executes the SQL and records the rows. Everything runs in the caller's transaction
  after `SCHEMA_LOCK_SQL` (a transaction-level advisory lock), so replicas starting together go one after another.
- A database **newer** than the code is always refused (SchemaVersionError): an older build never writes to a schema
  it does not know.
- `CC_SCHEMA_AUTO_MIGRATE` (default on). On: start-up applies the DDL as before, records the baseline, and applies
  pending migrations. Off (`0`): **no DDL at start-up**; a missing or stale schema refuses the start and names
  MIGRATE_COMMAND, which a privileged role runs as a separate step (`agentqila db migrate --status / --plan /
  --apply`). The application role then needs no DDL rights. Off requires that `migrate --apply` of this exact build
  ran (the baseline checksum matches and was recorded by `migrate`).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger("context_compiler.migrations")

BASELINE_VERSION = 1
BASELINE_DESCRIPTION = "baseline: the schema the create-if-not-exists statements build"
ENV_AUTO = "CC_SCHEMA_AUTO_MIGRATE"
MIGRATE_COMMAND = "agentqila db migrate --apply --dsn <the schema owner's DSN>"

VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS cc_schema_version (
    version      INTEGER PRIMARY KEY CHECK (version >= 1),
    description  TEXT NOT NULL DEFAULT '',
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    app_version  TEXT NOT NULL DEFAULT '',
    checksum     TEXT NOT NULL DEFAULT '',
    applied_by   TEXT NOT NULL DEFAULT 'startup'
)"""


@dataclass(frozen=True)
class Migration:
    """One change after the baseline. `sql` must be idempotent (IF NOT EXISTS / guarded) and additive."""
    version: int
    description: str
    sql: str

    @property
    def checksum(self) -> str:
        return "sha256:" + hashlib.sha256(self.sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


#: Changes after the baseline, in order: versions 2, 3, ... with no gap (asserted by `registry()`). Empty today.
MIGRATIONS: tuple = ()

#: Every source file that holds baseline DDL, relative to this package (python/tests/test_migrations.py asserts that
#: every module with a CREATE TABLE IF NOT EXISTS is listed). Their text is the baseline checksum.
BASELINE_SOURCES = (
    "metrics/schema.sql", "access_review_store.py", "agent_presence.py", "alert_jobs.py", "application_store.py",
    "attachments_store.py", "capmesh_sync.py", "catalog_store.py", "context_units.py", "custom_role_store.py",
    "dashboard_store.py", "delegation_store.py", "department_store.py", "embedded_content.py", "eval_judging.py",
    "eval_quality.py", "identity_sync_store.py", "incident_store.py", "instance_settings.py", "local_attribution.py",
    "page_views.py", "plan_text_capture.py", "policy_store.py", "privacy_mode.py", "prompt_registry.py", "protection_settings.py",
    "provider_keys.py",
    "response_ladder.py", "rls.py", "runs.py", "runs_turn_repair.py", "sample_org.py", "tool_command_capture.py",
    "tool_decisions_store.py", "trace.py", "use_list_store.py", "view_as.py", "workflow_store.py",
)


class SchemaVersionError(RuntimeError):
    """The start is refused: `action` is `refuse_newer`, `refuse_missing`, `refuse_stale`, `bad_registry` or
    `core_stale` (the one an automatic start tolerates: see `_core_fn`)."""

    def __init__(self, action: str, message: str):
        super().__init__(message)
        self.action = action


# ---------------------------------------------------------------- the DDL switch

_force = 0
_force_lock = threading.Lock()


def auto_migrate(env: Optional[dict] = None) -> bool:
    """CC_SCHEMA_AUTO_MIGRATE: on unless it is 0 / false / off / no."""
    v = str((os.environ if env is None else env).get(ENV_AUTO, "")).strip().lower()
    return v not in ("0", "false", "off", "no")


def ddl_enabled() -> bool:
    """May this process run DDL now: auto-migrate is on, or `migrate --apply` is running (`forcing_ddl`). Every
    `ensure_schema` asks this first, so with auto-migrate off no start-up or request path runs DDL."""
    return _force > 0 or auto_migrate()


@contextlib.contextmanager
def forcing_ddl() -> Iterator[None]:
    """`migrate --apply`: DDL is allowed inside, whatever the environment says (process-wide: worker threads too)."""
    global _force
    with _force_lock:
        _force += 1
    try:
        yield
    finally:
        with _force_lock:
            _force -= 1


# ---------------------------------------------------------------- facts

def _core_fn(name: str) -> Any:
    """The native core's function, or SchemaVersionError `core_stale` when this core was built before it existed (an
    automatic start then applies its DDL as before and records no version; a start with auto-migrate off is refused)."""
    from context_compiler import _core
    fn = getattr(_core, name, None)
    if fn is None:
        raise SchemaVersionError("core_stale", f"the native core lacks {name}: rebuild it (python/dev_build_core.py or "
                                               "reinstall); the schema version cannot be decided without it")
    return fn


def registry() -> tuple:
    """MIGRATIONS, checked: versions exactly 2, 3, ... in order (the Rust core decides). SchemaVersionError if not."""
    if not _core_fn("scale_schema_registry_ok")([int(m.version) for m in MIGRATIONS]):
        raise SchemaVersionError("bad_registry", "the migrations registry is not numbered 2, 3, ... without a gap; "
                                                 "this build cannot decide the schema version")
    return tuple(MIGRATIONS)


def code_version() -> int:
    """The highest version this build knows."""
    return BASELINE_VERSION + len(registry())


_checksum: Optional[str] = None


def baseline_checksum() -> str:
    """`sha256:<hex>` over BASELINE_SOURCES (name and text, line endings normalised). A missing file counts as empty."""
    global _checksum
    if _checksum is None:
        root = Path(__file__).resolve().parent
        h = hashlib.sha256()
        for rel in BASELINE_SOURCES:
            try:
                text = (root / rel).read_text(encoding="utf-8")
            except OSError:
                text = ""
            h.update(rel.encode("utf-8") + b"\0" + text.replace("\r\n", "\n").encode("utf-8") + b"\0")
        _checksum = "sha256:" + h.hexdigest()
    return _checksum


def app_version() -> str:
    try:
        from context_compiler._version import VERSION
        return str(VERSION)
    except Exception:  # noqa: BLE001
        return ""


def read_state(conn: Any) -> dict:
    """What the database records: `{"version": int | None, "rows": [...], "baseline": row | None}`. Read only; the
    version table being absent is `version None`."""
    if conn.execute("SELECT to_regclass('cc_schema_version')").fetchone()[0] is None:
        return {"version": None, "rows": [], "baseline": None}
    rows = [{"version": int(r[0]), "description": r[1], "applied_at": r[2], "app_version": r[3], "checksum": r[4],
             "applied_by": r[5]}
            for r in conn.execute("SELECT version, description, applied_at, app_version, checksum, applied_by "
                                  "FROM cc_schema_version ORDER BY version").fetchall()]
    return {"version": rows[-1]["version"] if rows else None, "rows": rows,
            "baseline": next((r for r in rows if r["version"] == BASELINE_VERSION), None)}


def decide(state: dict, *, may_ddl: bool, explicit: bool) -> dict:
    """The core's plan for `state`: `{"action", "from", "to", "pending"}`. `explicit` (auto-migrate off, or the
    migrate command): the baseline counts as current only when `migrate` recorded it with this build's checksum; at
    an automatic start any record with this build's checksum does."""
    plan_fn = _core_fn("scale_schema_plan")
    base = state.get("baseline") or {}
    current = base.get("checksum") == baseline_checksum() and (not explicit or base.get("applied_by") == "migrate")
    try:
        return json.loads(plan_fn(json.dumps(
            {"db_version": state.get("version"), "code_version": code_version(), "auto_migrate": bool(may_ddl),
             "baseline_current": bool(current)})))
    except ValueError:
        raise SchemaVersionError("refuse_newer", "the schema version recorded in cc_schema_version is not a usable "
                                                 "number; this build does not start on it") from None


def refusal(plan: dict) -> Optional[SchemaVersionError]:
    """The error for a refusing plan (None for the others). The message names the exact command."""
    a, frm, to = plan["action"], plan.get("from"), plan["to"]
    if a == "refuse_newer":
        return SchemaVersionError(a, f"the database schema is at version {frm}, newer than this build (version {to}, "
                                     f"app {app_version()}): this build does not start on it. Run the newer build, or "
                                     "restore the backup taken before the upgrade (there are no down-migrations).")
    if a == "refuse_missing":
        return SchemaVersionError(a, f"{ENV_AUTO}=0 and the database has no recorded schema version: run "
                                     f"`{MIGRATE_COMMAND}` once as a role that may create tables, then start again.")
    if a == "refuse_stale":
        what = (f"is at version {frm}, this build needs {to}" if frm != to
                else "was not migrated by this build (the baseline differs or was applied at a start-up)")
        return SchemaVersionError(a, f"{ENV_AUTO}=0 and the database schema {what}: run `{MIGRATE_COMMAND}` as a "
                                     "role that may alter tables, then start again.")
    return None


# ---------------------------------------------------------------- start-up

def check(conn: Any, *, may_ddl: Optional[bool] = None) -> dict:
    """The plan for this process, raising SchemaVersionError for a refusal. Read only."""
    may = ddl_enabled() if may_ddl is None else bool(may_ddl)
    plan = decide(read_state(conn), may_ddl=may, explicit=not auto_migrate() or _force > 0)
    err = refusal(plan)
    if err is not None:
        raise err
    return plan


def record(conn: Any, plan: dict, *, applied_by: str = "startup") -> list:
    """Carry out a `baseline` / `migrate` plan inside the caller's transaction (which holds SCHEMA_LOCK_SQL): create
    cc_schema_version, record the baseline (or refresh its checksum), then apply and record each pending migration in
    order. Before a numbered migration runs, the whole baseline is applied (`apply_baseline`), so the migration finds
    every table whichever service started first. Returns the versions recorded. The caller commits."""
    if plan["action"] not in ("baseline", "migrate"):
        return []
    conn.execute(VERSION_TABLE_SQL)
    todo = [m for m in registry() if m.version in set(plan.get("pending") or ())]
    if todo and applied_by == "startup":
        apply_baseline(conn)
    done = []
    if plan["action"] == "baseline":
        conn.execute(
            """INSERT INTO cc_schema_version (version, description, app_version, checksum, applied_by)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (version) DO UPDATE SET app_version = EXCLUDED.app_version, checksum = EXCLUDED.checksum,
                   applied_by = EXCLUDED.applied_by""",
            (BASELINE_VERSION, BASELINE_DESCRIPTION, app_version(), baseline_checksum(), applied_by))
        done.append(BASELINE_VERSION)
    for m in todo:
        conn.execute(m.sql)
        conn.execute("INSERT INTO cc_schema_version (version, description, app_version, checksum, applied_by) "
                     "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (version) DO NOTHING",
                     (m.version, m.description, app_version(), m.checksum, applied_by))
        done.append(m.version)
        logger.info("schema migration %d applied: %s", m.version, m.description)
    return done


def start_up(conn: Any) -> dict:
    """A service's start-up step after its own DDL, in the same transaction and under SCHEMA_LOCK_SQL: refuse a newer
    database, else record the baseline and apply pending migrations. `{"action", "from", "to", "applied"}`."""
    plan = check(conn)
    plan["applied"] = record(conn, plan)
    return plan


def require_current(conn: Any) -> dict:
    """The start-up check with auto-migrate off: no DDL; anything but an up-to-date schema raises SchemaVersionError."""
    return check(conn, may_ddl=False)


def preflight(dsn: str) -> Optional[dict]:
    """Before a service that has no schema transaction of its own builds anything (the dashboard): refuse a newer
    database always, and a missing or stale one when auto-migrate is off. Returns the plan; None when the database
    cannot be reached (the service reports that itself)."""
    import psycopg
    try:
        conn = psycopg.connect(dsn, connect_timeout=5)
    except Exception:  # noqa: BLE001
        return None
    try:
        return check(conn)
    finally:
        conn.close()


def apply_pending(dsn: str) -> list:
    """After a service built its own tables (the dashboard): with auto-migrate on and a recorded version, apply the
    pending numbered migrations under the schema lock. An unrecorded database is left to the proxy's start-up (which
    builds the base tables). Returns the versions applied."""
    if not auto_migrate() or not registry():
        return []
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_LOCK_SQL
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute(SCHEMA_LOCK_SQL)
        plan = check(conn)
        if plan["action"] != "migrate":
            conn.rollback()
            return []
        done = record(conn, plan)
        conn.commit()
        return done


# ---------------------------------------------------------------- the baseline, as one step

def apply_baseline(conn: Any) -> None:
    """Every DDL statement the proxy and the dashboard run at start, in their order, on one connection (idempotent).
    The caller holds SCHEMA_LOCK_SQL and commits. python/tests/test_migrations_pg.py compares the result with a
    database the two services built."""
    from context_compiler import (attachments_store, catalog_store, context_units, eval_judging, eval_quality,
                                  incident_store, instance_settings, local_attribution, page_views, privacy_mode, provider_keys,
                                  response_ladder, rls, runs, runs_turn_repair, tool_decisions_store, trace, view_as,
                                  workflow_store)
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with forcing_ddl():
        conn.execute(SCHEMA_SQL)  # includes the eval, quality-ab and trace rollup blocks
        conn.execute(workflow_store.SCHEMA_SQL)
        conn.execute(trace.TRACE_TABLE_DDL)
        conn.execute(runs.RUN_TABLES_SQL)
        for ddl in (attachments_store.ATTACHMENTS_DDL, tool_decisions_store.TOOL_DECISIONS_DDL,
                    context_units.CONTEXT_UNITS_DDL, runs_turn_repair._CREATE, runs_turn_repair._CREATE_META,
                    eval_judging.TABLE_SQL, eval_quality.TABLE_SQL):
            conn.execute(ddl)
        privacy_mode.ensure_schema(conn)
        response_ladder.ensure_schema(conn)
        page_views.ensure_schema(conn)
        catalog_store.ensure_schema(conn)
        instance_settings.ensure_schema(conn)
        provider_keys.ensure_schema(conn)
        local_attribution.ensure_schema(conn)
        incident_store.ensure_schema(conn)
        view_as.ensure_schema(conn)
        rls.ensure_schema(conn)


def _ensure_idem_index(dsn: str) -> str:
    """The one index built outside a transaction (cc_llm_usage.idem_key, CONCURRENTLY): the proxy builds it in the
    background at an automatic start; `migrate --apply` builds it here. Returns its state."""
    import psycopg
    from context_compiler.metrics.postgres import USAGE_IDEM_INDEX, PostgresSink
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET lock_timeout = '5s'")
        row = conn.execute(PostgresSink._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
        if row is not None and row[0]:
            return "valid"
        if row is not None:
            conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {USAGE_IDEM_INDEX}")
        conn.execute(f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {USAGE_IDEM_INDEX} "
                     "ON cc_llm_usage (idem_key) WHERE idem_key IS NOT NULL")
        row = conn.execute(PostgresSink._IDEM_VALID_SQL, (USAGE_IDEM_INDEX,)).fetchone()
        return "valid" if row and row[0] else "invalid"


# ---------------------------------------------------------------- the command

def status(dsn: str) -> dict:
    """`migrate --status` / `--plan`: read only. `{"db_version", "code_version", "app_version", "auto_migrate",
    "action", "pending": [{"version", "description"}], "applied": [rows], "baseline_current"}`; `action` is what
    `--apply` would do (`ok`, `baseline`, `migrate`) or `refuse_newer`."""
    import psycopg
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        state = read_state(conn)
        conn.rollback()
    plan = decide(state, may_ddl=True, explicit=True)
    names = {BASELINE_VERSION: BASELINE_DESCRIPTION, **{m.version: m.description for m in registry()}}
    pending = [{"version": v, "description": names.get(v, "")} for v in plan.get("pending") or ()]
    if plan["action"] == "baseline" and not pending:
        pending = [{"version": BASELINE_VERSION, "description": "re-apply the baseline of this build (idempotent) and "
                                                                "record its checksum"}]
    return {"db_version": state["version"], "code_version": plan["to"], "app_version": app_version(),
            "auto_migrate": auto_migrate(), "action": plan["action"], "pending": pending,
            "applied": [{**r, "applied_at": r["applied_at"].isoformat() if r["applied_at"] else None}
                        for r in state["rows"]],
            "baseline_current": plan["action"] == "ok"}


def _apply_tenant_policies(dsn: str, app_role: Optional[str]) -> dict:
    """The tenant policies, FORCE RLS and grants of every tenant table (`rls.ensure_roles`, the one code path the
    dashboard's start-up and `db setup-roles` use), as the privileged role `migrate --apply` runs as: a release that
    adds tenant tables then needs no DDL from the application role. `app_role` is the application's login role
    (it owns the helper functions; default: the role running this). Without `app_role` and without an existing
    `cc_tenant` role (a single-user install), a role the migrating user may not create is skipped, not an error.
    `{"applied": bool, "tables": n}` or `{"applied": False, "skipped": reason}`."""
    import psycopg
    from context_compiler import rls
    with forcing_ddl(), psycopg.connect(dsn, autocommit=True, connect_timeout=10) as conn:
        wanted = bool(app_role) or rls.role_exists(conn)
        try:
            return dict(rls.ensure_roles(conn, member=app_role or None))
        except rls.RoleSetupError as e:
            if wanted:
                raise
            return {"applied": False, "skipped": str(e)}


def apply(dsn: str, app_role: Optional[str] = None) -> dict:
    """`migrate --apply`, as a role that may create and alter tables: under the schema lock, in one transaction,
    apply the whole baseline (idempotent), record it with this build's checksum, apply and record the pending
    migrations; then the tenant policies of the tables that exist (`_apply_tenant_policies`, idempotent: it only reads
    when they are in place); then build the one concurrent index. SchemaVersionError when the database is newer than
    this build. `{"action", "from", "to", "applied": [versions], "rls": {...}, "idem_index": state}`."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_LOCK_SQL
    with forcing_ddl():
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            conn.execute(SCHEMA_LOCK_SQL)
            plan = check(conn, may_ddl=True)
            if plan["action"] == "ok":
                conn.rollback()
                plan["applied"] = []
            else:
                apply_baseline(conn)
                plan["applied"] = record(conn, {**plan, "action": "baseline"}, applied_by="migrate")
                conn.commit()
        plan["rls"] = _apply_tenant_policies(dsn, app_role)
        try:
            plan["idem_index"] = _ensure_idem_index(dsn)
        except Exception as e:  # noqa: BLE001 - the index is an optimisation of replays; the proxy reports its state
            plan["idem_index"] = "error:" + type(e).__name__
    return plan
