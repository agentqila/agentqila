"""Extensions, the storage half (tracks E10/E13). Every decision is Rust (`cc_ext`, through `ext_core.op`): validation, risk,
integrity, the lifecycle, approvals. This module only keeps rows:

- `cc_extensions`: one install of an extension (instance scope in this slice): the manifest as validated, its computed risk and
  integrity label, its status.
- `cc_extension_state`: where it is ENABLED (`enabled`, per scope: system / org / workspace; scope ladder: it only narrows) and
  the approval requests of risky ones (`pending` -> `enabled` | `rejected` | `cancelled`).

Callers (ext_api) write the audit row FIRST and refuse the change when it cannot be written. The manifest names secret
REFERENCES only; no value is ever stored."""
from __future__ import annotations

import json
import secrets
from typing import Any, Iterable, Optional

KIND_OF = {"instance": "system", "org": "org", "department": "department", "workspace": "workspace"}
LEVEL_OF = {v: k for k, v in KIND_OF.items()}
INSTALL_COLS = ("extension_id", "version", "name", "kind", "publisher", "status", "risky", "signature", "content_hash", "permissions",
                "manifest", "reviewed_by", "reviewed_at", "scope_kind", "scope_id", "installed_by", "installed_at", "updated_at")
STATE_COLS = ("state_id", "extension_id", "scope_kind", "scope_id", "org_id", "workspace_id", "state", "risky", "approval_code",
              "requested_by", "requested_at", "decided_by", "decided_at", "decision_note")


def new_id() -> str:
    return "es_" + secrets.token_hex(12)


def _iso(d: dict, keys: Iterable[str]) -> dict:
    for k in keys:
        if d.get(k) is not None and hasattr(d[k], "isoformat"):
            d[k] = d[k].isoformat()
    return d


def _install(r: Iterable[Any]) -> dict:
    d = _iso(dict(zip(INSTALL_COLS, r)), ("reviewed_at", "installed_at", "updated_at"))
    for k in ("permissions", "manifest"):
        if isinstance(d[k], str):
            d[k] = json.loads(d[k])
    return d


def _state(r: Iterable[Any]) -> dict:
    return _iso(dict(zip(STATE_COLS, r)), ("requested_at", "decided_at"))


def get_install(conn: Any, extension_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(INSTALL_COLS)} FROM cc_extensions WHERE scope_kind = 'system' AND scope_id = '' AND extension_id = %s",
                     (extension_id,)).fetchone()
    return _install(r) if r else None


def list_installs(conn: Any, include_removed: bool = False) -> list:
    q = f"SELECT {', '.join(INSTALL_COLS)} FROM cc_extensions WHERE scope_kind = 'system' AND scope_id = ''"
    if not include_removed:
        q += " AND status <> 'removed'"
    return [_install(r) for r in conn.execute(q + " ORDER BY extension_id").fetchall()]


def save_install(conn: Any, summary: dict, manifest: dict, *, status: str, signature: str, actor: str) -> dict:
    """Insert or replace the instance-level install of `summary["id"]` (a re-install after removal, or an update)."""
    conn.execute(
        """INSERT INTO cc_extensions (extension_id, version, name, kind, publisher, status, risky, signature, content_hash, permissions,
                                      manifest, scope_kind, scope_id, installed_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,'system','',%s)
           ON CONFLICT (scope_kind, scope_id, extension_id) DO UPDATE SET version = EXCLUDED.version, name = EXCLUDED.name,
              kind = EXCLUDED.kind, publisher = EXCLUDED.publisher, status = EXCLUDED.status, risky = EXCLUDED.risky,
              signature = EXCLUDED.signature, content_hash = EXCLUDED.content_hash, permissions = EXCLUDED.permissions,
              manifest = EXCLUDED.manifest, installed_by = EXCLUDED.installed_by, updated_at = NOW(), reviewed_by = '', reviewed_at = NULL""",
        (summary["id"], summary["version"], summary["name"], summary["kind"], (summary.get("publisher") or {}).get("id", ""), status,
         bool(summary["risky"]), signature, summary["content_hash"], json.dumps(summary["permissions"]), json.dumps(manifest), actor))
    return get_install(conn, summary["id"]) or {}


def set_status(conn: Any, extension_id: str, status: str, actor: str = "", reviewed: bool = False) -> None:
    conn.execute("UPDATE cc_extensions SET status = %s, updated_at = NOW(), reviewed_by = CASE WHEN %s THEN %s ELSE reviewed_by END, "
                 "reviewed_at = CASE WHEN %s THEN NOW() ELSE reviewed_at END WHERE scope_kind = 'system' AND scope_id = '' AND extension_id = %s",
                 (status, reviewed, actor, reviewed, extension_id))


def enabled_rows(conn: Any, extension_id: str) -> list:
    rows = conn.execute(f"SELECT {', '.join(STATE_COLS)} FROM cc_extension_state WHERE extension_id = %s AND state = 'enabled' ORDER BY requested_at",
                        (extension_id,)).fetchall()
    return [_state(r) for r in rows]


def enabled_levels(conn: Any, extension_id: str) -> list:
    return sorted({LEVEL_OF[r["scope_kind"]] for r in enabled_rows(conn, extension_id)})


def get_state(conn: Any, state_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(STATE_COLS)} FROM cc_extension_state WHERE state_id = %s", (state_id,)).fetchone()
    return _state(r) if r else None


def pending_for(conn: Any, extension_id: str, scope_kind: str, scope_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(STATE_COLS)} FROM cc_extension_state WHERE state = 'pending' AND extension_id = %s "
                     "AND scope_kind = %s AND scope_id = %s", (extension_id, scope_kind, scope_id)).fetchone()
    return _state(r) if r else None


def list_requests(conn: Any, limit: int = 50) -> list:
    rows = conn.execute(f"SELECT {', '.join(STATE_COLS)} FROM cc_extension_state ORDER BY requested_at DESC LIMIT %s",
                        (max(1, min(int(limit), 200)),)).fetchall()
    return [_state(r) for r in rows]


def create_state(conn: Any, extension_id: str, scope: tuple, *, state: str, risky: bool, actor: str, approval_code: str = "", note: str = "") -> dict:
    """`scope` = (scope_kind, scope_id, org_id, workspace_id). `state` is `pending` or `enabled`."""
    sid = new_id()
    conn.execute(
        """INSERT INTO cc_extension_state (state_id, extension_id, scope_kind, scope_id, org_id, workspace_id, state, risky, approval_code,
                                           requested_by, decided_by, decided_at, decision_note)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s = 'enabled' THEN NOW() END,%s)""",
        (sid, extension_id, scope[0], scope[1], scope[2], scope[3], state, risky, approval_code, actor,
         actor if state == "enabled" else "", state, note[:300]))
    return get_state(conn, sid) or {}


def decide(conn: Any, state_id: str, state: str, actor: str, note: str = "", approval_code: str = "") -> Optional[dict]:
    """pending -> enabled | rejected | cancelled; None when it is not pending any more (decided by someone else)."""
    r = conn.execute(
        """UPDATE cc_extension_state SET state = %s, decided_by = %s, decided_at = NOW(), decision_note = %s,
                  approval_code = CASE WHEN %s <> '' THEN %s ELSE approval_code END
           WHERE state_id = %s AND state = 'pending' RETURNING state_id""",
        (state, actor, note[:500], approval_code, approval_code, state_id)).fetchone()
    return get_state(conn, r[0]) if r else None


def disable_scope(conn: Any, extension_id: str, scope_kind: str, scope_id: str, actor: str) -> int:
    return conn.execute("UPDATE cc_extension_state SET state = 'disabled', decided_by = %s, decided_at = NOW() WHERE extension_id = %s "
                        "AND state = 'enabled' AND scope_kind = %s AND scope_id = %s", (actor, extension_id, scope_kind, scope_id)).rowcount


def disable_all(conn: Any, extension_id: str, actor: str) -> int:
    """Kill, remove, or a widened update: every enablement and every waiting request ends."""
    n = conn.execute("UPDATE cc_extension_state SET state = 'disabled', decided_by = %s, decided_at = NOW() WHERE extension_id = %s AND state = 'enabled'",
                     (actor, extension_id)).rowcount
    conn.execute("UPDATE cc_extension_state SET state = 'cancelled', decided_by = %s, decided_at = NOW() WHERE extension_id = %s AND state = 'pending'",
                 (actor, extension_id))
    return n


def effective_scope(conn: Any, extension_id: str, workspace_id: str) -> Optional[dict]:
    """Where `extension_id` is enabled FOR a workspace: the enabled state that wins on the ladder workspace > department >
    org > system (cc_policy::scope_ladders, through scope_ladders.resolve), or None when it is enabled nowhere that
    reaches the workspace. The workspace's department comes from cc_workspace_departments."""
    from context_compiler import scope_ladders
    org, dept = scope_ladders.viewer_of(conn, workspace_id)
    chain = scope_ladders.resolve(enabled_rows(conn, extension_id), org_id=org, department_id=dept, workspace_id=workspace_id)
    return chain["winner"]
