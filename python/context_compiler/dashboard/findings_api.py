"""Findings workflow state routes (docs/findings-state.md). Registered by dashboard/server.py with one call.

The team's ack / snooze / fix / dismiss / reopen / owner of a "Needs attention" finding, stored per workspace and keyed
by `detector:entity`. Every decision (is the key valid, is the step legal, has new evidence reopened it, has the snooze
run out) is the Rust core's (`cc_analytics::findings` through `_core.findings_op`); this module reads and writes rows.

- `GET /api/findings/state?keys=k1,k2&ev=e1&ev=e2` (`read`, scope `workspace`): the effective state of up to 200 keys
  in the request's workspace. `ev` (optional, aligned with `keys`) is the live evidence of each item; when it differs
  from what was recorded, a fixed or dismissed finding comes back open ("new evidence").
- `POST /api/findings/{key}/action` (`write`, scope `workspace`): `{action, reason?, until?, owner?, evidence,
  expected_version?}`. Body at most 4 KiB. The dashboard audit row is written first (503 when it cannot be: nothing
  changed); the state row and its `cc_finding_audit` row are written in one transaction, guarded by the row version
  (409 `stale`). Findings whose state belongs to another service (approvals, incidents) take only `ack` and `assign`
  (409 `authoritative_elsewhere`): the approval or incident itself is decided by its own routes.
- `GET /api/findings/{key}/history` (`read`, scope `workspace`): the audit trail of that finding in the workspace.

Workspace and actor always come from the credential and the resolved scope, never from the body. When the core has no
`findings_op` (an older build) or the tables are missing, every route answers 503 `{"available": false}`: the client
then keeps its own browser state (fail-open for the UI; nothing is written).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("context_compiler.dashboard.findings_api")

ROUTES = (
    ("GET", "/api/findings/state"),
    ("POST", "/api/findings/{key}/action"),
    ("GET", "/api/findings/{key}/history"),
)
MAX_KEYS = 200
MAX_BODY = 4096
WRITES_PER_MIN = 60
HISTORY_LIMIT = 200
ACTIONS = ("ack", "snooze", "fix", "dismiss", "reopen", "assign")
# a cheap pre-filter only; the Rust core is the judge of a key
_KEY_CHARS = re.compile(r"^[A-Za-z0-9._:@-]{3,256}$")  # detector [A-Za-z0-9._@-]{1,64}, then :entity

_STATE_COLS = "status, owner, reason, snooze_until, evidence, version"


class Unavailable(Exception):
    """The native core or the tables are not there."""


def _err(code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=code)


def _unavailable() -> JSONResponse:
    return _err(503, "findings_state_unavailable", available=False)


def core_op() -> Optional[Callable[[str], str]]:
    """`_core.findings_op`, or None on an older core."""
    try:
        from context_compiler import _core
    except Exception:  # noqa: BLE001
        return None
    return getattr(_core, "findings_op", None)


def _call(op: Callable[[str], str], payload: dict) -> dict:
    return json.loads(op(json.dumps(payload)))


def _ms(dt: Optional[datetime]) -> Optional[int]:
    return None if dt is None else int(dt.timestamp() * 1000)


def _row_state(row: Optional[tuple]) -> dict:
    if row is None:
        return {"status": "open", "owner": "", "reason": "", "snooze_until": None, "evidence": "", "version": 0}
    status, owner, reason, until, evidence, version = row
    return {"status": status, "owner": owner or "", "reason": reason or "", "snooze_until": _ms(until),
            "evidence": evidence or "", "version": int(version or 0)}


def _is_missing_table(e: Exception) -> bool:
    return type(e).__name__ in ("UndefinedTable", "UndefinedColumn")


class _Limiter:
    """Writes per actor per minute (in process)."""

    def __init__(self, per_min: int, clock: Callable[[], float]) -> None:
        self.per_min, self.clock, self.hits, self.lock = per_min, clock, {}, threading.Lock()

    def allow(self, who: str) -> bool:
        now = self.clock()
        with self.lock:
            hits = [t for t in self.hits.get(who, []) if now - t < 60.0]
            ok = len(hits) < self.per_min
            if ok:
                hits.append(now)
            self.hits[who] = hits
            return ok


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable[..., Any]] = None,
                    clock: Callable[[], float] = time.time, get_op: Callable[[], Any] = core_op) -> None:
    """`audit(actor, action, resource_id, request, detail)` is the dashboard's strict audit writer (raises when the
    row cannot be written). `clock` and `get_op` are injectable for tests."""
    limiter = _Limiter(WRITES_PER_MIN, clock)

    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None) or {}
        return str(u.get("sub") or "unknown")[:128] if isinstance(u, dict) else "unknown"

    def _workspace(request: Request) -> Optional[str]:
        """The request's workspace when the caller may see it, else None. Local mode (or no guard): the header's."""
        from context_compiler.dashboard import scope as sc
        s = sc.current_scope()
        if s is None or s.get("mode") != "shared" or s.get("all"):
            ws = sc.request_workspace(request.headers)
            return ws or None
        ws = s.get("workspace") or ""
        if not ws or not (s.get("namespaces") or s.get("org_wide")):
            return None  # a non-member or an unknown workspace: as if nothing is there
        return ws

    def _db(write: bool = False) -> Any:
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None
        if write and getattr(db, "read_only", False):
            return None
        return db

    def _parse_key(op: Callable, key: str) -> Optional[dict]:
        if not isinstance(key, str) or not _KEY_CHARS.match(key):
            return None
        r = _call(op, {"op": "parse_key", "key": key})
        return r if r.get("ok") else None

    @app.get("/api/findings/state")
    async def findings_state(request: Request):
        op = get_op()
        db = _db()
        if op is None or db is None:
            return _unavailable()
        raw = request.query_params.get("keys", "")
        keys = [k for k in raw.split(",") if k] if raw else []
        if not keys:
            return _err(400, "keys_required")
        if len(keys) > MAX_KEYS:
            return _err(400, "too_many_keys", max=MAX_KEYS)
        evs = request.query_params.getlist("ev")
        if evs and len(evs) != len(keys):
            return _err(400, "evidence_not_aligned")
        parsed, bad_keys, kept_ev = [], [], []
        for i, k in enumerate(keys):  # a bad key is skipped and named, never fatal for the batch
            p = _parse_key(op, k)
            if p is None:
                bad_keys.append(k[:256])
                continue
            parsed.append(p["key"])
            kept_ev.append(evs[i] if evs else None)
        ws = _workspace(request)
        if ws is None or not parsed:
            return {"available": True, "workspace": ws, "states": {}, "bad_keys": bad_keys}

        def read() -> dict:
            with db._pool.connection() as conn:
                try:
                    rows = conn.execute(f"SELECT finding_key, {_STATE_COLS} FROM cc_finding_state "
                                        "WHERE workspace_id = %s AND finding_key = ANY(%s)", (ws, parsed)).fetchall()
                finally:
                    conn.rollback()
            return {r[0]: _row_state(r[1:]) for r in rows}
        try:
            stored = await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            if _is_missing_table(e):
                return _unavailable()
            logger.warning("findings state read failed: %s", type(e).__name__)
            return _err(503, "findings_state_unavailable", available=False)
        items = [{"key": k, "evidence": (kept_ev[i] if kept_ev[i] is not None else stored.get(k, {}).get("evidence", ""))[:256]}
                 for i, k in enumerate(parsed)]
        view = _call(op, {"op": "merge_view", "items": items, "states": stored, "now": int(clock() * 1000)})
        return {"available": True, "workspace": ws, "bad_keys": bad_keys,
                "states": {v["key"]: {kk: v[kk] for kk in ("status", "owner", "reason", "until", "version", "reopened")}
                           for v in view.get("view", [])}}

    @app.post("/api/findings/{key}/action")
    async def findings_action(key: str, request: Request):
        op = get_op()
        db = _db(write=True)
        if op is None or db is None:
            return _unavailable()
        try:
            if int(request.headers.get("content-length") or 0) > MAX_BODY:
                return _err(413, "body_too_large")
        except ValueError:
            return _err(400, "bad_body")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            return _err(400, "bad_body")
        if not isinstance(body, dict):
            return _err(400, "bad_body")
        p = _parse_key(op, key)
        if p is None:
            return _err(400, "bad_key")
        fkey = p["key"]
        action = body.get("action")
        if action not in ACTIONS:
            return _err(400, "unknown_action")
        act: dict = {"action": action}
        if action in ("fix", "dismiss"):
            reason = body.get("reason", "")
            if not isinstance(reason, str):
                return _err(400, "bad_body")
            act["reason"] = reason
        if action == "snooze":
            until = body.get("until")
            if isinstance(until, bool) or not isinstance(until, int):
                return _err(400, "bad_until")
            act["until"] = until
        evidence = body.get("evidence", "")
        owner = body.get("owner")
        expected = body.get("expected_version")
        if not isinstance(evidence, str) or (owner is not None and not isinstance(owner, str)) \
                or (expected is not None and (isinstance(expected, bool) or not isinstance(expected, int))):
            return _err(400, "bad_body")
        ws = _workspace(request)
        if ws is None:
            return _err(404, "finding_not_found")
        actor = _actor(request)
        if not limiter.allow(actor):
            return _err(429, "rate_limited")

        def read_current() -> dict:
            with db._pool.connection() as conn:
                try:
                    row = conn.execute(f"SELECT {_STATE_COLS} FROM cc_finding_state "
                                       "WHERE workspace_id = %s AND finding_key = %s", (ws, fkey)).fetchone()
                finally:
                    conn.rollback()
            return _row_state(row)
        try:
            cur = await run_in_threadpool(read_current)
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("findings state read failed: %s", type(e).__name__)
            return _unavailable()
        if expected is not None and expected != cur["version"]:
            return _err(409, "stale", version=cur["version"])
        now_ms = int(clock() * 1000)
        out = _call(op, {"op": "transition", "key": fkey, "current": cur, "action": act, "now": now_ms,
                         "evidence": evidence, "owner": owner})
        if not out.get("ok"):
            code = out.get("refusal", {}).get("code", "refused")
            status = 409 if code in ("invalid_transition", "authoritative_elsewhere") else 400
            return _err(status, code)
        nxt, from_status = out["state"], out["from"]
        reason = nxt.get("reason", "") if action in ("fix", "dismiss") else ""
        if audit is not None:  # the record comes first: no change without an audit row
            try:
                await audit(actor, f"finding_{action}", f"{ws}/{fkey}"[:300], request,
                            f"from={from_status}; to={nxt['status']}; version={nxt['version']}")
            except Exception:  # noqa: BLE001
                return _err(503, "audit_unavailable")
        until_dt = (datetime.fromtimestamp(nxt["snooze_until"] / 1000, tz=timezone.utc)
                    if nxt.get("snooze_until") is not None else None)

        def write() -> bool:
            with db._pool.connection() as conn:
                with conn.transaction():
                    vals = (nxt["status"], nxt["owner"], nxt["reason"], until_dt, nxt["evidence"], actor,
                            nxt["version"])
                    if cur["version"] == 0:
                        n = conn.execute(
                            "INSERT INTO cc_finding_state (status, owner, reason, snooze_until, evidence, updated_by, "
                            "version, workspace_id, finding_key, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW()) "
                            "ON CONFLICT (workspace_id, finding_key) DO NOTHING", vals + (ws, fkey)).rowcount
                    else:
                        n = conn.execute(
                            "UPDATE cc_finding_state SET status=%s, owner=%s, reason=%s, snooze_until=%s, evidence=%s, "
                            "updated_by=%s, version=%s, updated_at=NOW() WHERE workspace_id=%s AND finding_key=%s "
                            "AND version=%s", vals + (ws, fkey, cur["version"])).rowcount
                    if n != 1:
                        return False
                    conn.execute("INSERT INTO cc_finding_audit (workspace_id, finding_key, action, from_status, "
                                 "to_status, actor, reason, evidence) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                 (ws, fkey, action, from_status, nxt["status"], actor, reason, nxt["evidence"]))
            return True
        async def failed(why: str) -> None:
            """The audit row above claimed a change that did not happen: say so (best effort)."""
            if audit is None:
                return
            try:
                await audit(actor, f"finding_{action}_failed", f"{ws}/{fkey}"[:300], request, f"reason={why}")
            except Exception:  # noqa: BLE001
                logger.warning("audit_write_failed (finding_%s_failed)", action)
        try:
            ok = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("findings state write failed: %s", type(e).__name__)
            await failed("db_error")
            return _unavailable()
        if not ok:
            await failed("stale")
            return _err(409, "stale")
        return {"key": fkey, "status": nxt["status"], "owner": nxt["owner"], "reason": nxt["reason"],
                "until": nxt.get("snooze_until"), "version": nxt["version"], "from": from_status}

    @app.get("/api/findings/{key}/history")
    async def findings_history(key: str, request: Request):
        op = get_op()
        db = _db()
        if op is None or db is None:
            return _unavailable()
        p = _parse_key(op, key)
        if p is None:
            return _err(400, "bad_key")
        ws = _workspace(request)
        if ws is None:
            return {"key": p["key"], "events": []}

        def read() -> list:
            with db._pool.connection() as conn:
                try:
                    return conn.execute(
                        "SELECT action, from_status, to_status, actor, reason, at FROM cc_finding_audit "
                        "WHERE workspace_id = %s AND finding_key = %s ORDER BY id DESC LIMIT %s",
                        (ws, p["key"], HISTORY_LIMIT)).fetchall()
                finally:
                    conn.rollback()
        try:
            rows = await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("findings history read failed: %s", type(e).__name__)
            return _unavailable()
        return {"key": p["key"], "events": [
            {"action": a, "from": f, "to": t, "actor": who, "reason": r, "at": at.isoformat() if at else None}
            for a, f, t, who, r, at in rows]}
