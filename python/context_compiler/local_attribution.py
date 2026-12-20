"""Traffic attribution in a local install with workspaces on (local-mode plan, phase L4).

Every decision (which workspace, whether a request without a token is refused, whether a mapping is valid) is
cc-catalog's (`_core.attribution_*`). This module stores the admin's client-profile -> workspace mappings, reads the
snapshot the proxy decides over, and calls Rust. Shared mode and a local install with CC_LOCAL_WORKSPACES=off never
build the proxy side (`start`), so their behaviour is unchanged."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import _core, instance_settings

logger = logging.getLogger(__name__)

ENFORCEMENT_SETTING = "CC_LOCAL_TOKEN_ENFORCEMENT"
TABLE_SQL = """CREATE TABLE IF NOT EXISTS cc_client_profile_workspaces (
    client_profile TEXT PRIMARY KEY,
    workspace_id   TEXT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by     TEXT NOT NULL DEFAULT 'system'
)"""
TTL_S = 5.0


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(TABLE_SQL)


def list_mappings(conn: Any) -> list:
    """`[{"client_profile", "workspace_id", "updated_by", "updated_at" (ISO 8601)}]`, ordered by profile."""
    return [{"client_profile": c, "workspace_id": w, "updated_by": b, "updated_at": t.isoformat() if t is not None else None}
            for c, w, b, t in conn.execute(
                "SELECT client_profile, workspace_id, updated_by, updated_at FROM cc_client_profile_workspaces ORDER BY 1").fetchall()]


def active_workspaces(conn: Any) -> list:
    return [r[0] for r in conn.execute(
        "SELECT workspace_id FROM cc_workspaces WHERE status = 'active' ORDER BY 1").fetchall()]


def validate_mapping(client: str, workspace: str, clients: list, active: list) -> tuple:
    """(True, "") or (False, reason), Rust's answer."""
    return _core.attribution_validate_mapping(str(client), str(workspace), list(clients), list(active))


def set_mapping(conn: Any, client: str, workspace: str, clients: list, actor: str) -> dict:
    """Map `client` to `workspace` (an upsert). Raises ValueError(reason) when Rust refuses it."""
    ok, reason = validate_mapping(client, workspace, clients, active_workspaces(conn))
    if not ok:
        raise ValueError(reason)
    conn.execute("INSERT INTO cc_client_profile_workspaces (client_profile, workspace_id, updated_at, updated_by) "
                 "VALUES (%s, %s, NOW(), %s) ON CONFLICT (client_profile) DO UPDATE SET "
                 "workspace_id = EXCLUDED.workspace_id, updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                 (client, workspace, (actor or "unknown")[:255]))
    return {"client_profile": client, "workspace_id": workspace}


def clear_mapping(conn: Any, client: str, workspace: str) -> Optional[dict]:
    """Remove `client`'s mapping when it points at `workspace`; None when there is none."""
    n = conn.execute("DELETE FROM cc_client_profile_workspaces WHERE client_profile = %s AND workspace_id = %s",
                     (client, workspace)).rowcount
    return {"client_profile": client, "workspace_id": workspace} if n else None


def enforcement(stored: Optional[dict] = None) -> str:
    """The setting's effective value, Rust-resolved: environment variable > `stored` (name -> value; the process
    snapshot when None) > default."""
    if stored is None:
        return instance_settings.effective(ENFORCEMENT_SETTING)
    return _core.instance_setting_resolve(ENFORCEMENT_SETTING, os.environ.get(ENFORCEMENT_SETTING),
                                          stored.get(ENFORCEMENT_SETTING))["value"]


def decide(token_workspace: Optional[str], client: Optional[str], mappings: list, active: list, mode: str) -> dict:
    """Rust's attribution decision: `{allowed, workspace, via, status, reason}`. `mappings` are `[(client, ws)]`."""
    return _core.attribution_decide(token_workspace, client, [(c, w) for c, w in mappings], list(active), mode)


class LocalAttribution:
    """The proxy side: a snapshot of (mappings, active workspaces, enforcement) read from the database at most every
    `ttl` seconds. `decide` never raises: with no snapshot ever read it answers None (the caller keeps today's
    behaviour); after one it keeps the last good snapshot through a failed refresh."""

    def __init__(self, pool: Any, ttl: float = TTL_S, clock: Callable[[], float] = time.monotonic):
        self._pool, self._ttl, self._clock = pool, ttl, clock
        self._snap: Optional[tuple] = None  # (mappings, active, enforcement)
        self._at = -1e9
        self._lock = threading.Lock()

    def _load(self) -> tuple:
        with self._pool.connection(timeout=2.0) as conn:
            maps = [(m["client_profile"], m["workspace_id"]) for m in list_mappings(conn)]
            active = active_workspaces(conn)
            stored = {n: v for n, v in conn.execute(
                "SELECT name, value FROM cc_instance_settings WHERE name = %s", (ENFORCEMENT_SETTING,)).fetchall()}
            conn.rollback()
        return maps, active, enforcement(stored)

    def snapshot(self) -> Optional[tuple]:
        now = self._clock()
        with self._lock:
            if self._snap is not None and now - self._at < self._ttl:
                return self._snap
        try:
            snap = self._load()
        except Exception as e:  # noqa: BLE001 - keep the last good snapshot
            logger.warning("local attribution snapshot not read: %s", type(e).__name__)
            with self._lock:
                self._at = now  # one retry per ttl, not one per request
                return self._snap
        with self._lock:
            self._snap, self._at = snap, now
        return snap

    def decide(self, client: Optional[str], token_workspace: Optional[str] = None) -> Optional[dict]:
        snap = self.snapshot()
        if snap is None:
            return None
        maps, active, mode = snap
        return decide(token_workspace, client, maps, active, mode)


def workspaces_on(mode: str, pool: Any, env: Any = os.environ) -> bool:
    """Whether the hierarchy is on for this proxy (Rust, as the dashboard resolves it): a stored UI value of
    CC_LOCAL_WORKSPACES counts unless the environment variable is set."""
    from context_compiler import catalog
    name = "CC_LOCAL_WORKSPACES"
    stored = None
    try:
        with pool.connection(timeout=3.0) as conn:
            row = conn.execute("SELECT value FROM cc_instance_settings WHERE name = %s", (name,)).fetchone()
            conn.rollback()
        stored = row[0] if row else None
    except Exception:  # noqa: BLE001 - no table or no database: the environment and the default decide
        pass
    raw = _core.instance_setting_resolve(name, env.get(name), stored)["value"]
    return bool(catalog.resolve_capabilities(True, value=mode, workspaces=raw)["workspaces_enabled"])


def start(mode: str, pool: Any, env: Any = os.environ) -> Optional[LocalAttribution]:
    """The proxy's attribution, or None: shared mode, workspaces off and no database each keep today's behaviour."""
    if mode != "local" or pool is None or not workspaces_on(mode, pool, env):
        return None
    try:
        with pool.connection(timeout=3.0) as conn:
            ensure_schema(conn)
            instance_settings.ensure_schema(conn)
            from context_compiler import provider_keys as _provider_keys
            _provider_keys.ensure_schema(conn)  # the console-stored provider keys the proxy reads (connect flow)
            conn.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("local attribution not started: %s", type(e).__name__)
        return None
    return LocalAttribution(pool)
