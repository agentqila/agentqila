"""Policy locks and policy exceptions of the Context catalog Policy tab: the rows, and the thin calls to Rust.

Every decision (is this lock valid, which lock applies, may this exception be requested, approved or revoked, what state is a
row in at this time) is `cc-catalog` `policy_model` and `level_view` through `_core`. This module only stores and reads rows.
A lock is set on a node (`org_`, `cat_`, `ns_`) for one setting; an exception is a time-boxed, approved permission to change a
locked setting on one asset.
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any, Optional

from context_compiler import _core

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_policy_locks (
    node_id        VARCHAR(48) NOT NULL,
    key            VARCHAR(24) NOT NULL,
    mandatory      BOOLEAN NOT NULL DEFAULT FALSE,
    overridable_to VARCHAR(16),
    set_by         VARCHAR(255) NOT NULL,
    set_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (node_id, key)
);
CREATE TABLE IF NOT EXISTS cc_policy_exceptions (
    exception_id  VARCHAR(40) PRIMARY KEY,
    asset_id      VARCHAR(48) NOT NULL,
    key           VARCHAR(24) NOT NULL,
    reason        VARCHAR(500) NOT NULL,
    requested_by  VARCHAR(255) NOT NULL,
    requested_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at    TIMESTAMPTZ NOT NULL,
    status        VARCHAR(12) NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'approved', 'denied', 'revoked')),
    decided_by    VARCHAR(255),
    decided_at    TIMESTAMPTZ,
    decision_note VARCHAR(500)
);
CREATE INDEX IF NOT EXISTS idx_policy_exceptions_asset ON cc_policy_exceptions(asset_id, status);
"""

MAX_ROWS = 500
_COLS = ("exception_id, asset_id, key, reason, requested_by, EXTRACT(EPOCH FROM requested_at)::bigint, "
         "EXTRACT(EPOCH FROM expires_at)::bigint, status, decided_by, EXTRACT(EPOCH FROM decided_at)::bigint, decision_note")


class PolicyRefused(Exception):
    """Rust refused; `code` is its stable reason and `text` its sentence."""

    def __init__(self, code: str, text: str = ""):
        super().__init__(code)
        self.code, self.text = code, text


def _call(fn_name: str, payload: dict) -> dict:
    fn = getattr(_core, fn_name, None)
    if fn is None:
        raise RuntimeError("core_too_old")
    out = json.loads(fn(json.dumps(payload)))
    if out.get("ok") is not True:
        raise RuntimeError(str(out.get("error") or "engine_error"))
    return out


def model(payload: dict) -> dict:
    """Rust's `policy_model` answer (`{ok, allowed?, reason?, text?, ...}`). Raises RuntimeError when the core is too old."""
    return _call("catalog_policy_model", payload)


def level_view(payload: dict) -> dict:
    """Rust's `level_view` answer. Raises RuntimeError on `ok: false` or a core too old for it."""
    return _call("catalog_level_view", payload)


def _need(out: dict) -> dict:
    if out.get("allowed") is not True:
        raise PolicyRefused(str(out.get("reason") or "refused"), str(out.get("text") or ""))
    return out


def _row(r: Any) -> dict:
    return {"id": r[0], "asset_id": r[1], "key": r[2], "reason": r[3], "requested_by": r[4], "requested_s": r[5],
            "expires_s": r[6], "status": r[7], "decided_by": r[8], "decided_s": r[9], "decision_note": r[10]}


# ---- locks ----

def lock_set(conn: Any, node_id: str, key: str, mandatory: bool, overridable_to: Optional[str], actor: str) -> dict:
    """Set (or replace) the lock of `key` on `node_id`. The caller commits. Raises PolicyRefused with Rust's reason, or
    LookupError for a node the catalog does not have."""
    _need(model({"op": "lock_validate", "key": key, "node_id": node_id, "mandatory": bool(mandatory),
                 "overridable_to": overridable_to}))
    if node_name(conn, node_id) is None:
        raise LookupError("no such node")
    conn.execute("""INSERT INTO cc_policy_locks (node_id, key, mandatory, overridable_to, set_by) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (node_id, key) DO UPDATE SET mandatory = EXCLUDED.mandatory,
                    overridable_to = EXCLUDED.overridable_to, set_by = EXCLUDED.set_by, set_at = NOW()""",
                 (node_id, key, bool(mandatory), None if mandatory else overridable_to, str(actor)[:255]))
    return {"node_id": node_id, "key": key, "mandatory": bool(mandatory), "overridable_to": None if mandatory else overridable_to}


def lock_delete(conn: Any, node_id: str, key: str) -> bool:
    """Remove one lock; False when there was none. The caller commits."""
    return conn.execute("DELETE FROM cc_policy_locks WHERE node_id = %s AND key = %s RETURNING node_id", (node_id, key)).fetchone() is not None


def node_name(conn: Any, node_id: str) -> Optional[str]:
    from context_compiler import catalog_store as store
    for n in store.read_nodes(conn)[1]:
        if n["id"] == node_id:
            return n["name"]
    return None


def locks_listing(conn: Any, node_id: Optional[str] = None) -> list:
    """The stored locks (of one node, or all), each with the node's name and level."""
    from context_compiler import catalog_store as store
    names = {n["id"]: n["name"] for n in store.read_nodes(conn)[1]}
    sql = "SELECT node_id, key, mandatory, overridable_to, set_by, EXTRACT(EPOCH FROM set_at)::bigint FROM cc_policy_locks"
    rows = conn.execute(sql + (" WHERE node_id = %s" if node_id else "") + " ORDER BY node_id, key LIMIT %s",
                        ((node_id, MAX_ROWS) if node_id else (MAX_ROWS,))).fetchall()
    return [{"node_id": n, "node_name": names.get(n), "key": k, "mandatory": bool(m), "overridable_to": o, "set_by": by, "set_s": at}
            for n, k, m, o, by, at in rows if n in names]


def path_locks(conn: Any, node_id: str) -> list:
    """The locks on `node_id` and every ancestor (Rust's lineage), as Rust's policy model takes them."""
    from context_compiler import catalog_store as store
    nodes = store.read_nodes(conn)[1]
    ids = level_view({"op": "lineage", "nodes": nodes, "node": node_id})["ids"]
    names = {n["id"]: n["name"] for n in nodes}
    rows = conn.execute("SELECT node_id, key, mandatory, overridable_to FROM cc_policy_locks WHERE node_id = ANY(%s)", (ids,)).fetchall()
    return [{"node_id": n, "key": k, "mandatory": bool(m), "overridable_to": o, "node_name": names.get(n)} for n, k, m, o in rows]


def asset_locks(conn: Any, asset_id: str) -> list:
    """The locks that apply to an asset: those on its namespace and above."""
    from context_compiler import catalog_store as store
    ns = store.asset_namespace(conn, asset_id)
    return path_locks(conn, ns) if ns else []


# ---- exceptions ----

def exception_request(conn: Any, asset_id: str, key: str, reason: str, expires_s: Any, actor: str, now_s: Optional[int] = None) -> dict:
    """Store a pending exception request after Rust validates it. The caller commits."""
    now = int(now_s if now_s is not None else time.time())
    out = _need(model({"op": "exception_validate", "key": key, "reason": reason if isinstance(reason, str) else "",
                       "expires_s": expires_s if isinstance(expires_s, int) and not isinstance(expires_s, bool) else None,
                       "now_s": now}))
    eid = "pex_" + secrets.token_hex(8)
    conn.execute("""INSERT INTO cc_policy_exceptions (exception_id, asset_id, key, reason, requested_by, expires_at)
                    VALUES (%s, %s, %s, %s, %s, to_timestamp(%s))""", (eid, asset_id, key, out["reason_text"], str(actor)[:255], expires_s))
    return {"id": eid, "asset_id": asset_id, "key": key, "reason": out["reason_text"], "requested_by": actor,
            "requested_s": now, "expires_s": expires_s, "status": "pending", "state": "pending"}


def exception_get(conn: Any, exception_id: str, lock: bool = False) -> Optional[dict]:
    r = conn.execute(f"SELECT {_COLS} FROM cc_policy_exceptions WHERE exception_id = %s" + (" FOR UPDATE" if lock else ""),
                     (exception_id,)).fetchone()
    return _row(r) if r else None


def exceptions_list(conn: Any, asset_id: Optional[str] = None, status: Optional[str] = None,
                    requested_by: Optional[str] = None, now_s: Optional[int] = None) -> list:
    """Stored exceptions, newest first, each with Rust's `state` (an approved one past its end is `expired`) and `days_left`."""
    where, params = [], []
    for col, v in (("asset_id", asset_id), ("status", status), ("requested_by", requested_by)):
        if v:
            where.append(f"{col} = %s")
            params.append(v)
    rows = [_row(r) for r in conn.execute(
        f"SELECT {_COLS} FROM cc_policy_exceptions" + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY requested_at DESC LIMIT %s", (*params, MAX_ROWS)).fetchall()]
    now = int(now_s if now_s is not None else time.time())
    return model({"op": "exceptions_view", "now_s": now, "rows": rows})["rows"]


def exception_decide(conn: Any, exception_id: str, action: str, actor: str, note: str, allow_self: bool,
                     now_s: Optional[int] = None) -> Optional[dict]:
    """Approve, deny or revoke one exception (Rust decides). None when there is no such exception. The caller commits."""
    cur = exception_get(conn, exception_id, lock=True)
    if cur is None:
        return None
    now = int(now_s if now_s is not None else time.time())
    out = _need(model({"op": "exception_decide", "status": cur["status"], "expires_s": cur["expires_s"], "now_s": now,
                       "action": action, "requester": cur["requested_by"], "actor": actor, "allow_self": bool(allow_self)}))
    conn.execute("UPDATE cc_policy_exceptions SET status = %s, decided_by = %s, decided_at = NOW(), decision_note = %s "
                 "WHERE exception_id = %s", (out["status"], str(actor)[:255], (note or "")[:500], exception_id))
    return exception_get(conn, exception_id)


def active_exception_keys(conn: Any, asset_id: str, now_s: Optional[int] = None) -> set:
    """The setting keys of an asset that an approved, unexpired exception covers right now."""
    return {r["key"] for r in exceptions_list(conn, asset_id, "approved", None, now_s) if r["state"] == "approved"}


def enforce_edit(conn: Any, asset_id: str, fields: list) -> None:
    """Refuse a governance edit that changes a locked setting (Rust `lock_check`) unless an approved exception covers it.
    Raises PolicyRefused. A database without the policy tables (not migrated yet) enforces nothing."""
    try:
        with conn.transaction():
            locks = asset_locks(conn, asset_id)
            active = active_exception_keys(conn, asset_id) if locks else set()
    except Exception:
        return
    for key in fields:
        out = model({"op": "lock_check", "key": key, "locks": locks, "exception_active": key in active})
        if out.get("allowed") is not True:
            raise PolicyRefused("policy_locked", str(out.get("text") or ""))
