"""The audit log hash chain: the one way a `cc_audit_log` row is written, and the verification walk.

Rust decides everything that makes the chain a chain (`cc_integrations::audit_chain`, through `_core.audit_chain_op`):
the canonical encoding of a row, its hash, the walk that finds the first broken link, the head comparison and the
head export. This module only reads and writes rows:

- `append(conn, ...)` writes one row in the CALLER's transaction: it takes the chain's head row (`FOR UPDATE`, through
  the SECURITY DEFINER function `cc_audit_chain_lock`), asks Rust for the hash, inserts the row and moves the head.
  The head row lock is held until the caller commits, so concurrent writers of one chain are serialised by the
  database, in any number of processes. A caller's rollback undoes the row and the head together.
- One chain per organization: the table's `org_id` column (rows without one, which is every row of a local install,
  share the chain `""`).
- `verify(conn)` walks every chain and reports the first broken link by chain, row id, sequence number and a reason
  code, never a row's contents.
- Rows written before the chain existed are the unchained prefix: their count and highest id are recorded once, when
  the FIRST chained row is written (`cc_audit_chain_meta`, under the head lock), so a row an old-code writer adds
  during a rolling upgrade, before that moment, belongs to the prefix. They are reported as unverified, never as
  verified; an unchained row after the prefix is a break. A row with only one of `chain_seq` and `row_hash` is
  unchained too.

What this does and does not protect against is in docs/security.md ("Audit log" and "Audit chain").
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger("context_compiler.audit_chain")

#: Idempotent. The same text is in metrics/schema.sql (a test compares them), after the `org_id` column exists.
CHAIN_DDL = """
-- Audit log hash chain (audit_chain.py; the encoding and the walk are Rust: cc_integrations::audit_chain).
CREATE TABLE IF NOT EXISTS cc_audit_chain_heads (
    chain       VARCHAR(255) PRIMARY KEY,
    seq         BIGINT NOT NULL DEFAULT 0,
    head_hash   VARCHAR(64) NOT NULL DEFAULT '0000000000000000000000000000000000000000000000000000000000000000',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_audit_chain_meta (
    id              BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    prefix_max_id   BIGINT NOT NULL,
    prefix_rows     BIGINT NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
DO $cc_chain$
DECLARE path text := 'pg_catalog, ' || quote_ident(current_schema()) || ', pg_temp';
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_audit_log' AND column_name = 'row_hash') THEN
        ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS chain_seq BIGINT,
                                 ADD COLUMN IF NOT EXISTS prev_hash VARCHAR(64),
                                 ADD COLUMN IF NOT EXISTS row_hash VARCHAR(64);
    END IF;
    -- a row has both chain columns or neither (rows already in the table that break this stay, and verify reports them)
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_audit_chain_columns_together'
                   AND conrelid = to_regclass('cc_audit_log')) THEN
        ALTER TABLE cc_audit_log ADD CONSTRAINT cc_audit_chain_columns_together
            CHECK ((chain_seq IS NULL) = (row_hash IS NULL)) NOT VALID;
    END IF;
    EXECUTE format($fn$
        CREATE OR REPLACE FUNCTION cc_audit_chain_lock(p_chain text) RETURNS TABLE(seq bigint, head_hash text)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = %s AS $body$
        BEGIN
            IF current_setting('role') = 'cc_tenant' AND p_chain <> COALESCE(cc_audit_org(), '') THEN
                RAISE EXCEPTION 'audit chain is not this session''s' USING ERRCODE = '42501';
            END IF;
            INSERT INTO cc_audit_chain_heads (chain) VALUES (p_chain) ON CONFLICT (chain) DO NOTHING;
            -- the unchained prefix: the rows that exist when the FIRST chained row is written, counted once
            IF NOT EXISTS (SELECT 1 FROM cc_audit_chain_meta) THEN
                INSERT INTO cc_audit_chain_meta (prefix_max_id, prefix_rows)
                    SELECT COALESCE(MAX(id), 0), COUNT(*) FROM cc_audit_log WHERE chain_seq IS NULL OR row_hash IS NULL
                    ON CONFLICT (id) DO NOTHING;
            END IF;
            RETURN QUERY SELECT h.seq, h.head_hash::text FROM cc_audit_chain_heads h WHERE h.chain = p_chain FOR UPDATE;
        END $body$
    $fn$, path);
    EXECUTE format($fn$
        CREATE OR REPLACE FUNCTION cc_audit_chain_advance(p_chain text, p_seq bigint, p_hash text) RETURNS bigint
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = %s AS $body$
        BEGIN
            IF current_setting('role') = 'cc_tenant' AND p_chain <> COALESCE(cc_audit_org(), '') THEN
                RAISE EXCEPTION 'audit chain is not this session''s' USING ERRCODE = '42501';
            END IF;
            UPDATE cc_audit_chain_heads SET seq = p_seq, head_hash = p_hash, updated_at = NOW()
                WHERE chain = p_chain AND seq = p_seq - 1;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'audit chain head moved' USING ERRCODE = '40001';
            END IF;
            RETURN p_seq;
        END $body$
    $fn$, path);
    REVOKE ALL ON FUNCTION cc_audit_chain_lock(text) FROM PUBLIC;
    REVOKE ALL ON FUNCTION cc_audit_chain_advance(text, bigint, text) FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_tenant') THEN
        GRANT EXECUTE ON FUNCTION cc_audit_chain_lock(text) TO cc_tenant;
        GRANT EXECUTE ON FUNCTION cc_audit_chain_advance(text, bigint, text) TO cc_tenant;
    END IF;
END $cc_chain$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_chain_seq ON cc_audit_log (COALESCE(org_id, ''), chain_seq)
    WHERE chain_seq IS NOT NULL;
"""

#: The functions a role needs EXECUTE on to append (rls.ensure_roles gives them to cc_tenant; `protect` to an app role).
CHAIN_FUNCTIONS = ("cc_audit_chain_lock(text)", "cc_audit_chain_advance(text, bigint, text)")
_CHAIN_COLUMNS = frozenset({"chain_seq", "prev_hash", "row_hash", "org_id"})
#: How long an append waits for another writer's transaction to release the chain head before it fails.
LOCK_TIMEOUT_MS = 10000
SESSION_ORG = object()  # `org=` default: the org of the session (cc_audit_org()), as the column default was
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LIMITS = {"action": 50, "resource_id": 255, "ip_address": 45, "user_agent": 500, "actor": 255}

_lock = threading.Lock()
_failures = {"count": 0, "last_at": None, "last_action": None}
_warned_unchained = False


class AuditUnavailable(RuntimeError):
    """The audit row could not be written."""


def _core(op: str, payload: dict) -> dict:
    from context_compiler import _core as core
    return json.loads(core.audit_chain_op(op, json.dumps(payload)))


def note_failure(action: str, error: BaseException) -> None:
    """An audit row was not written: one error-level log line (the action id and the error's type, never the row)
    and the process counter `failures()` reports."""
    with _lock:
        _failures["count"] += 1
        _failures["last_at"] = time.time()
        _failures["last_action"] = str(action)[:50]
    logger.error("audit row not written: action=%s error=%s", str(action)[:50], type(error).__name__)


def failures() -> dict:
    """Audit rows this process failed to write since it started: {count, last_at (epoch s), last_action}."""
    with _lock:
        return dict(_failures)


def ensure_schema(conn: Any) -> bool:
    """Apply CHAIN_DDL when `cc_audit_log` exists with its `org_id` column (the caller holds the schema lock and
    commits). False: the table is not ready, nothing was done."""
    row = conn.execute("""SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                          AND table_name = 'cc_audit_log' AND column_name = 'org_id'""").fetchone()
    if row is None:
        return False
    conn.execute(CHAIN_DDL)
    return True


def _clean(value: Any, limit: Optional[int] = None) -> str:
    text = ("" if value is None else str(value)).replace("\x00", "")
    return text[:limit] if limit else text


def _micros(at: datetime) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1)


def _state(conn: Any) -> tuple:
    """(columns of cc_audit_log or None when there is no table, the chain functions exist, cc_audit_org() exists)."""
    row = conn.execute(
        """SELECT (SELECT array_agg(attname::text) FROM pg_attribute
                   WHERE attrelid = to_regclass('cc_audit_log') AND attnum > 0 AND NOT attisdropped),
                  to_regprocedure('cc_audit_chain_lock(text)') IS NOT NULL
                  AND to_regprocedure('cc_audit_chain_advance(text, bigint, text)') IS NOT NULL,
                  to_regprocedure('cc_audit_org()') IS NOT NULL""").fetchone()
    return (set(row[0]) if row and row[0] else None), bool(row and row[1]), bool(row and row[2])


def append(conn: Any, *, action: str, actor: str, resource_id: str = "", ip_address: str = "", user_agent: str = "",
           detail: str = "", org: Any = SESSION_ORG, at: Optional[datetime] = None) -> Optional[int]:
    """Write one audit row in the caller's transaction (the caller commits) and return its chain sequence number.

    `org`: the row's organization; by default the session's single org (`cc_audit_org()`), as the column default
    always was. The chain is the org's (`""` without one). Raises when the row cannot be written; nothing is
    swallowed here.

    The head row stays locked until the caller commits, so every other audit write of the same chain waits (at most
    `LOCK_TIMEOUT_MS`, then fails). Call this right before the commit of a long transaction, not at its start.

    A database whose audit table has no chain columns yet (the schema step has not run) gets a plain row and one
    warning per process, and None is returned: such a row is unchained, and `verify` says so."""
    global _warned_unchained
    columns, functions, org_fn = _state(conn)
    if columns is None or not {"action", "actor"} <= columns:
        raise AuditUnavailable("audit_unavailable")
    f = {k: _clean(v, _LIMITS[k]) for k, v in (("action", action), ("resource_id", resource_id),
                                                 ("ip_address", ip_address), ("user_agent", user_agent))}
    f["actor"] = _clean(actor or "unknown", _LIMITS["actor"])
    f["detail"] = _clean(detail)
    at = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    at = at.replace(microsecond=at.microsecond)  # timestamptz keeps microseconds: what is hashed is what is stored
    if not (functions and _CHAIN_COLUMNS <= columns):
        if not _warned_unchained:
            _warned_unchained = True
            logger.warning("cc_audit_log has no hash chain yet (the schema step has not run): rows are written unchained")
        names = [c for c in ("action", "resource_id", "ip_address", "user_agent", "detail", "actor") if c in columns]
        values = [f[c] for c in names]
        if "username" in columns:
            names.append("username")
            values.append(f["actor"])
        if org is not SESSION_ORG and "org_id" in columns:
            names.append("org_id")
            values.append(org)
        conn.execute(f"INSERT INTO cc_audit_log (timestamp, {', '.join(names)}) "
                     f"VALUES (%s, {', '.join(['%s'] * len(names))})", [at] + values)
        return None
    # the head of the chain, locked until the caller's transaction ends; a writer never waits longer than the timeout
    previous = conn.execute("SELECT current_setting('lock_timeout')").fetchone()[0]
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{LOCK_TIMEOUT_MS}ms",))
    if org is SESSION_ORG:
        org_sql = "cc_audit_org()" if org_fn else "NULL::text"
        row = conn.execute(f"SELECT o.org, l.seq, l.head_hash FROM (SELECT {org_sql} AS org) o, "
                           "LATERAL cc_audit_chain_lock(COALESCE(o.org, '')) l").fetchone()
        org_id = row[0]
    else:
        org_id = None if org is None else _clean(org, 255)
        row = conn.execute("SELECT %s::text, l.seq, l.head_hash FROM cc_audit_chain_lock(%s) l",
                           (org_id, org_id or "")).fetchone()
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (previous,))
    chain, seq, prev_hash = org_id or "", int(row[1]) + 1, row[2]
    row_hash = _core("hash", {"prev_hash": prev_hash, "row": {
        "chain": chain, "seq": seq, "ts_micros": _micros(at), **f, "org_id": org_id}})["row_hash"]
    names = ["timestamp", "action", "resource_id", "ip_address", "user_agent", "detail", "actor", "org_id",
             "chain_seq", "prev_hash", "row_hash"]
    values = [at, f["action"], f["resource_id"], f["ip_address"], f["user_agent"], f["detail"], f["actor"], org_id,
              seq, prev_hash, row_hash]
    if "username" in columns:  # the legacy column older readers use: the same value as actor (not hashed)
        names.append("username")
        values.append(f["actor"])
    # no RETURNING: a tenant session that cannot see its own row (cc_audit_org() NULL) would fail the SELECT policy on it
    conn.execute(f"INSERT INTO cc_audit_log ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))})", values)
    conn.execute("SELECT cc_audit_chain_advance(%s, %s, %s)", (chain, seq, row_hash))
    return seq


_ROW_SQL = """SELECT id, chain_seq, timestamp, action, COALESCE(resource_id, ''), COALESCE(ip_address, ''),
       COALESCE(user_agent, ''), COALESCE(detail, ''), actor, org_id, COALESCE(prev_hash, ''), COALESCE(row_hash, '')
FROM cc_audit_log WHERE COALESCE(org_id, '') = %s AND chain_seq IS NOT NULL AND chain_seq > %s
ORDER BY chain_seq LIMIT %s"""


def verify(conn: Any, *, orgs: Optional[list] = None, batch: int = 2000) -> dict:
    """Walk the chains and report the first broken link. `orgs` None: every chain (and the install-wide checks of the
    unchained rows); else only the chains of those organizations. Read-only, on one snapshot. The result names
    chains, row ids, sequence numbers and reason codes only:

    {status: "ok" | "broken" | "not_enabled", version, chains: [{chain, rows, seq, head_hash, broken}],
     first_break: None | {chain, id, seq, reason}, unchained_prefix: {rows_recorded, max_id, recorded_at, rows_now},
     head_export: None | {lines, digest}, write_failures: {...}}

    Reasons: the walk's (`sequence_gap`, `sequence_repeat`, `prev_hash_mismatch`, `row_hash_mismatch`,
    `wrong_chain`), the head's (`tail_missing`, `head_mismatch`, `head_missing`), and for the rows outside any chain
    `unchained_row` (written after the chain started) and `prefix_rows_changed` (the unchained prefix no longer has
    the number of rows recorded for it)."""
    conn.rollback()
    genesis = _core("genesis", {})
    out: dict = {"status": "not_enabled", "version": genesis["version"], "chains": [], "first_break": None,
                 "unchained_prefix": None, "head_export": None, "write_failures": failures()}
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        columns, functions, _ = _state(conn)
        if columns is None or not (_CHAIN_COLUMNS <= columns) or \
                conn.execute("SELECT to_regclass('cc_audit_chain_heads') IS NOT NULL "
                             "AND to_regclass('cc_audit_chain_meta') IS NOT NULL").fetchone()[0] is not True:
            return out
        breaks: list = []
        meta = conn.execute("SELECT prefix_max_id, prefix_rows, recorded_at FROM cc_audit_chain_meta").fetchone()
        max_id = int(meta[0]) if meta else 0
        started = meta is not None or conn.execute(
            "SELECT EXISTS (SELECT 1 FROM cc_audit_log WHERE chain_seq IS NOT NULL OR row_hash IS NOT NULL) "
            "OR EXISTS (SELECT 1 FROM cc_audit_chain_heads)").fetchone()[0]
        if meta is None and not started:  # no chained row yet: every unchained row is the prefix, still growing
            max_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM cc_audit_log").fetchone()[0])
        if orgs is None:
            now_rows = conn.execute("SELECT COUNT(*) FROM cc_audit_log WHERE (chain_seq IS NULL OR row_hash IS NULL) "
                                    "AND id <= %s", (max_id,)).fetchone()[0]
            if meta is None and not started:
                meta = (max_id, now_rows, None)
            out["unchained_prefix"] = {"rows_recorded": int(meta[1]) if meta else 0, "max_id": max_id,
                                       "recorded_at": meta[2].isoformat() if meta and meta[2] else None, "rows_now": int(now_rows),
                                       "verified": False}
            if meta is None or int(now_rows) != int(meta[1]):
                breaks.append({"chain": None, "id": None, "seq": None, "reason": "prefix_rows_changed"})
            late = conn.execute("SELECT COUNT(*), MIN(id) FROM cc_audit_log "
                                "WHERE (chain_seq IS NULL OR row_hash IS NULL) AND id > %s",
                                (max_id,)).fetchone()
            out["unchained_after_prefix"] = {"rows": int(late[0]), "first_id": late[1]}
            if late[0]:
                breaks.append({"chain": None, "id": int(late[1]), "seq": None, "reason": "unchained_row"})
        heads = {r[0]: (int(r[1]), r[2]) for r in conn.execute(
            "SELECT chain, seq, head_hash FROM cc_audit_chain_heads").fetchall()}
        present = {r[0] for r in conn.execute(
            "SELECT DISTINCT COALESCE(org_id, '') FROM cc_audit_log WHERE chain_seq IS NOT NULL").fetchall()}
        names = sorted(set(heads) | present)
        if orgs is not None:
            names = [n for n in names if n in set(orgs)]
        exported = []
        for chain in names:
            seq, head, rows, broken = 0, genesis["genesis"], 0, None
            while broken is None:
                fetched = conn.execute(_ROW_SQL, (chain, seq, batch)).fetchall()
                if not fetched:
                    break
                walk = _core("verify", {"chain": chain, "seq": seq, "hash": head, "rows": [
                    {"id": r[0], "chain": chain, "seq": int(r[1]), "ts_micros": _micros(r[2].astimezone(timezone.utc)),
                     "action": r[3], "resource_id": r[4], "ip_address": r[5], "user_agent": r[6], "detail": r[7],
                     "actor": r[8], "org_id": r[9], "prev_hash": r[10], "row_hash": r[11]} for r in fetched]})
                rows += walk["checked"]
                seq, head, broken = walk["seq"], walk["hash"], walk["broken"]
            if broken is None:
                if chain not in heads:
                    broken = {"id": None, "seq": seq, "reason": "head_missing"}
                else:
                    reason = _core("head_check", {"seq": seq, "hash": head, "head_seq": heads[chain][0],
                                                  "head_hash": heads[chain][1]})["reason"]
                    if reason:
                        broken = {"id": None, "seq": seq, "reason": reason}
            out["chains"].append({"chain": chain, "rows": rows, "seq": seq, "head_hash": head, "broken": broken})
            if broken is not None:
                breaks.append({"chain": chain, **broken})
            else:
                exported.append({"chain": chain, "seq": seq, "hash": head})
        out["status"] = "broken" if breaks else "ok"
        # the first break: of the chains, the one earliest in the table; else the finding about unchained rows
        chained = sorted((b for b in breaks if b["chain"] is not None), key=lambda b: (b["id"] is None, b["id"] or 0))
        out["first_break"] = (chained or breaks or [None])[0]
        if not breaks:
            out["head_export"] = _core("export", {"heads": exported})
    return out


def protect(conn: Any, app_roles: tuple = ()) -> dict:
    """Database-level protection where roles are separated: UPDATE, DELETE and TRUNCATE on the audit table, and every
    write privilege (INSERT, UPDATE, DELETE, TRUNCATE) on the chain's head tables, are revoked from PUBLIC, from the tenant role (`cc_tenant`, when it exists)
    and from each role in `app_roles`; those roles keep INSERT (and whatever SELECT they had) and get EXECUTE on the
    two functions that move a chain's head. A role that owns the table is skipped and reported in `owner_roles`: an
    owner can always grant itself the privilege again, so revoking it would only look like protection. The caller
    (the table's owner or a superuser) commits. Returns {owner, revoked_from, owner_roles, separated}."""
    from psycopg import sql
    owner = conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass('cc_audit_log')"
                         ).fetchone()
    if owner is None:
        raise AuditUnavailable("audit_unavailable")
    owner = owner[0]
    wanted = ["cc_tenant"] + [r for r in app_roles if r and r != "cc_tenant"]
    existing = {r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (wanted,)).fetchall()}
    heads = conn.execute("SELECT to_regclass('cc_audit_chain_heads') IS NOT NULL").fetchone()[0]
    revoked, owners = [], []
    conn.execute("REVOKE UPDATE, DELETE, TRUNCATE ON cc_audit_log FROM PUBLIC")
    for role in wanted:
        if role not in existing:
            continue
        if role == owner:
            owners.append(role)
            continue
        ident = sql.Identifier(role)
        conn.execute(sql.SQL("REVOKE UPDATE, DELETE, TRUNCATE ON cc_audit_log FROM {}").format(ident))
        if heads:
            # SELECT stays: GET /api/audit/verify and `db audit-verify` read the heads with the application's role
            conn.execute(sql.SQL("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON cc_audit_chain_heads, cc_audit_chain_meta "
                                 "FROM {}").format(ident))
            for fn in CHAIN_FUNCTIONS:
                conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(sql.SQL(fn), ident))
        revoked.append(role)
    return {"owner": owner, "revoked_from": revoked, "owner_roles": owners,
            "separated": bool([r for r in revoked if r != "cc_tenant"]) or (bool(app_roles) and not owners)}
