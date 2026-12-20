"""Run interventions (ops slice O5). Registered by dashboard/server.py with one call.

- `POST /api/runs/{run_id}/interventions` (`write`, scope `run`): `{action, reason?, expires_days?}`, body at most 4 KiB.
  The run's current state comes from the operations queue read (cc-runstate); which actions it supports, and whether
  the request is valid, is the Rust core's (`_core.runstate_controls`): an unsupported action is 409 `not_supported`,
  a notification over the per-run cooldown or the workspace's hourly cap (shared with the stuck alerts; only `sent`
  counts) is 429 `rate_limited`, an identical request within a minute is 409 `duplicate`; in each case nothing is
  written or sent. The dashboard audit row is written first (503 when it cannot be: nothing changed), then the
  `cc_interventions` row (with the state seen), then the send. `notify_owner` posts one message to the workspace
  channel (CC_STUCK_WEBHOOK_URL) with the run id prefix, the state word and minutes only: no actor, workspace,
  reason, title or other text; a failed send answers 502 with the recorded outcome. `mark_expected` needs a reason
  (stored through the privacy mode's protection, never raw) and an expiry of at most 30 days. Nothing here stops,
  cancels or kills anything.
- `GET /api/runs/{run_id}/interventions` (`read`, scope `run`): the run's interventions, newest first, each with the
  verification verdict computed now (progress seen / run ended within the window / no progress / pending) and
  whether a mark has expired. The reason is shown only to a principal with the `content` permission; others see
  `recorded` and its length.

- `GET /api/runs/{run_id}/controls` (`read`, scope `run`): the actions the run offers now (the Rust core's
  `controls()` for its current state and the workspace channel), each with the privilege it needs and, for a post,
  whether the rate limit applies now. The page shows a button only for these.

Workspace and actor come from the credential and the resolved scope, never from the body.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("context_compiler.dashboard.interventions_api")

ROUTES = (("POST", "/api/runs/{run_id}/interventions"), ("GET", "/api/runs/{run_id}/interventions"),
          ("GET", "/api/runs/{run_id}/controls"))
#: The privilege each control needs: the POST route is `config`; links open pages with their own gates.
PERMISSION = {"notify_owner": "config", "mark_expected": "config"}
MAX_BODY = 4096
LIST_LIMIT = 50
WINDOW_S = 600
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_OUTCOME_TEXT = {"sent": "Notified the workspace channel.",
                 "failed": "The workspace channel did not accept the message: not delivered.",
                 "timeout": "The workspace channel did not answer in time: not delivered.",
                 "refused_by_outbound_policy": "The channel address is not an allowed outbound target: not delivered."}


def _err(code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=code)


def _core_op() -> Optional[Callable[[str], str]]:
    try:
        from context_compiler import _core
    except Exception:  # noqa: BLE001
        return None
    return getattr(_core, "runstate_controls", None)


def _call(op: Callable[[str], str], payload: dict) -> dict:
    return json.loads(op(json.dumps(payload)))


def _ms(dt: Optional[datetime]) -> Optional[int]:
    return None if dt is None else int(dt.timestamp() * 1000)


_ENDED = ("completed", "failed", "cancelled", "ended_unknown")
_LABEL = {"possibly_stalled": "Possibly stalled", "waiting_approval": "Waiting for approval", "waiting_user": "Waiting for user",
          "waiting_child": "Waiting for child agent", "waiting_capacity": "Waiting for capacity", "generating": "Generating",
          "tool_running": "Tool running", "running": "Running", "disconnected": "Disconnected?"}


def notice(run_id: str, row: dict) -> str:
    """The outbound message: the run id prefix, the state word and minutes only. No actor, workspace, reason, title or
    any other text."""
    mins = max(0, int(row.get("age_s") or 0)) // 60
    state = _LABEL.get(str(row.get("state")), "Unknown")
    return (f"Attention requested from the AgentQila dashboard: run {run_id[:8]} is {state} for {mins} min. "
            "This is a quiet signal from proxy rows, not a verdict.")


REASON_COLUMN = "interventions.reason"


def store_reason(text: str, mode: Optional[str] = None) -> str:
    """The reason as stored: through the privacy mode's protection (Standard redacts PII and secrets, Encrypted keeps
    ciphertext, Sealed a length-and-hash view). Never the raw text; fails closed."""
    if not text:
        return ""
    from context_compiler import privacy_mode as pm
    try:
        out = pm.protect_stored(text, mode, column=REASON_COLUMN)
    except Exception:  # noqa: BLE001 - fail closed
        out = None
    return (out if out is not None else pm.UNAVAILABLE)[:2000]


def reason_view(stored: Optional[str], can_view_content: bool) -> dict:
    """The reason for one reader: the readable form with the `content` permission, else `recorded` and its length."""
    if not stored:
        return {"reason": "", "reason_chars": 0}
    if not can_view_content:
        return {"reason": "recorded", "reason_chars": len(stored)}
    from context_compiler import privacy_mode as pm
    return {"reason": pm.reveal_stored(stored, column=REASON_COLUMN), "reason_chars": len(stored)}


def _can_view_content(request: Request) -> bool:
    from context_compiler.dashboard.auth import Role
    u = getattr(getattr(request, "state", None), "user", None) or {}
    return Role.has_permission(str(u.get("role") or ""), "content") if isinstance(u, dict) else False


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable[..., Any]] = None,
                    runs_filter: Callable[[], Optional[dict]] = lambda: None, clock: Callable[[], float] = time.time,
                    get_op: Callable[[], Any] = _core_op) -> None:
    """`audit` is the dashboard's strict audit writer; `runs_filter` the caller's run set (shared mode)."""

    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None) or {}
        return str(u.get("sub") or "unknown")[:128] if isinstance(u, dict) else "unknown"

    def _workspace(request: Request) -> str:
        from context_compiler.dashboard import scope as sc
        s = sc.current_scope()
        if s is None or s.get("mode") != "shared" or s.get("all"):
            return sc.request_workspace(request.headers) or "ws_default"
        return s.get("workspace") or "ws_default"

    def _db(write: bool = False) -> Any:
        db = get_db()
        if db is None or not hasattr(db, "_pool") or (write and getattr(db, "read_only", False)):
            return None
        return db

    def _state_of(db: Any, run_id: str) -> dict:
        row = db.runs_ops_one(run_id, runs_filter())
        return row or {"run_id": run_id, "state": "unknown"}

    def _rate_inputs(db: Any, ws: str, run_id: str, action: str) -> dict:
        """The rate inputs of the Rust decision: the run's newest notify (any outcome: the cooldown), the workspace's
        notifications SENT in the last hour (stuck alerts and interventions: one shared cap), its hourly cap, and the
        newest identical request on the run (double submit)."""
        from context_compiler import stuck_alerts
        with db._pool.connection() as conn:
            last_notify = conn.execute(
                "SELECT MAX(at) FROM cc_interventions WHERE workspace_id = %s AND run_id = %s::uuid "
                "AND action = 'notify_owner'", (ws, run_id)).fetchone()[0]
            last_same = conn.execute(
                "SELECT MAX(at) FROM cc_interventions WHERE workspace_id = %s AND run_id = %s::uuid AND action = %s",
                (ws, run_id, action)).fetchone()[0]
            sent = stuck_alerts.sent_last_hour(conn, ws)
            try:
                base, per_ws = stuck_alerts.workspace_settings(conn)
                cap = int((per_ws.get(ws) or base).get("notify_per_hour", 5))
            except Exception:  # noqa: BLE001 - an old core: the install default
                cap = 5
        return {"last_notify_ms": _ms(last_notify), "last_same_ms": _ms(last_same) if action != "notify_owner" else None,
                "sent_last_hour": int(sent), "notify_per_hour": cap}

    def _channel() -> tuple:
        from context_compiler import stuck_alerts
        return stuck_alerts.webhook()

    @app.post("/api/runs/{run_id}/interventions")
    async def post_intervention(run_id: str, request: Request):
        op, db = get_op(), _db(write=True)
        if op is None or db is None:
            return _err(503, "interventions_unavailable")
        if not _UUID.match(run_id or ""):
            return _err(400, "invalid run id")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            return _err(400, "bad_body")
        if not isinstance(body, dict) or not isinstance(body.get("action", ""), str) \
                or not isinstance(body.get("reason", ""), str):
            return _err(400, "bad_body")
        days = body.get("expires_days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 3650):
            return _err(400, "bad_body")
        run_id = run_id.lower()
        try:
            row = await run_in_threadpool(lambda: _state_of(db, run_id))
        except Exception as e:  # noqa: BLE001
            logger.warning("intervention state read failed: %s", type(e).__name__)
            return _err(503, "interventions_unavailable")
        url, kind = _channel()
        ws, actor, action = _workspace(request), _actor(request), str(body.get("action", ""))
        try:
            rate = await run_in_threadpool(lambda: _rate_inputs(db, ws, run_id, action))
        except Exception as e:  # noqa: BLE001
            logger.warning("intervention rate read failed: %s", type(e).__name__)
            return _err(503, "interventions_unavailable")
        ctx = {"state": row.get("state", "unknown"), "notify_channel": bool(url), "held_ref": None,
               "now_ms": int(clock() * 1000), **rate}
        req = {"action": action, "reason": body.get("reason", ""), "expires_days": days}
        v = _call(op, {"op": "validate", "ctx": ctx, "request": req})
        if not v.get("ok"):  # refused before any audit row, write or send
            code = v.get("code", "refused")
            return _err({"not_supported": 409, "duplicate": 409, "rate_limited": 429}.get(code, 400), code)
        if audit is not None:  # the record comes first: no action without an audit row
            try:
                await audit(actor, f"run_intervention_{action}", f"{ws}/{run_id}", request,
                            f"state={ctx['state']}; days={days or ''}")
            except Exception:  # noqa: BLE001
                return _err(503, "audit_unavailable")
        expires = (datetime.now(timezone.utc) + timedelta(days=int(days))) if action == "mark_expected" else None
        reason = store_reason(req["reason"].strip()[:200]) if action == "mark_expected" else ""
        first = "sending" if action == "notify_owner" else "recorded"

        def write() -> int:
            with db._pool.connection() as conn:
                with conn.transaction():
                    return conn.execute(
                        "INSERT INTO cc_interventions (workspace_id, run_id, action, actor, reason, expires_at, outcome, "
                        "window_s, state_seen) VALUES (%s, %s::uuid, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                        (ws, run_id, action, actor, reason, expires, first, WINDOW_S, ctx["state"][:24])).fetchone()[0]
        try:
            iid = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("intervention write failed: %s", type(e).__name__)
            if audit is not None:
                try:
                    await audit(actor, f"run_intervention_{action}_failed", f"{ws}/{run_id}", request, "reason=db_error")
                except Exception:  # noqa: BLE001
                    pass
            return _err(503, "interventions_unavailable")
        out = {"id": iid, "run_id": run_id, "action": action, "outcome": first, "verdict": "pending",
               "window_s": WINDOW_S, "state_seen": ctx["state"]}
        if action == "mark_expected":
            out["message"] = (f"Recorded as expected until {expires.date().isoformat()}; the state is still shown "
                              "as it is.")
            return out
        from context_compiler import stuck_alerts
        text = notice(run_id, row)
        outcome = await run_in_threadpool(lambda: stuck_alerts.send_notice({}, url, kind, text=text))

        def record() -> None:
            with db._pool.connection() as conn:
                with conn.transaction():
                    conn.execute("UPDATE cc_interventions SET outcome = %s WHERE id = %s", (outcome, iid))
        try:
            await run_in_threadpool(record)
            out["recorded"] = True
        except Exception as e:  # noqa: BLE001
            logger.warning("intervention outcome write failed: %s", type(e).__name__)
            out["recorded"] = False  # sent or not, the outcome is not on the row: said, not hidden
        out["outcome"] = outcome
        out["message"] = _OUTCOME_TEXT.get(outcome, "Not delivered.")
        return out if outcome == "sent" else JSONResponse(out, status_code=502)

    @app.get("/api/runs/{run_id}/controls")
    async def get_controls(run_id: str, request: Request):
        op, db = get_op(), _db()
        if op is None or db is None:
            return _err(503, "interventions_unavailable")
        if not _UUID.match(run_id or ""):
            return _err(400, "invalid run id")
        run_id, ws = run_id.lower(), _workspace(request)
        url, _kind = _channel()

        def read() -> tuple:
            return _state_of(db, run_id), _rate_inputs(db, ws, run_id, "notify_owner")
        try:
            row, rate = await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            logger.warning("controls read failed: %s", type(e).__name__)
            return _err(503, "interventions_unavailable")
        ctx = {"state": row.get("state", "unknown"), "notify_channel": bool(url), "held_ref": None,
               "now_ms": int(clock() * 1000), **rate}
        out = []
        for c in _call(op, {"op": "controls", "ctx": ctx}).get("controls", []):
            limited = False
            if c.get("kind") == "post" and c.get("action") == "notify_owner":
                v = _call(op, {"op": "validate", "ctx": ctx, "request": {"action": "notify_owner"}})
                limited = v.get("code") == "rate_limited"
            out.append({**c, "permission": PERMISSION.get(c.get("action"), "read"), "rate_limited": limited})
        return {"run_id": run_id, "state": ctx["state"], "controls": out}

    @app.get("/api/runs/{run_id}/interventions")
    async def get_interventions(run_id: str, request: Request):
        op, db = get_op(), _db()
        if op is None or db is None:
            return _err(503, "interventions_unavailable")
        if not _UUID.match(run_id or ""):
            return _err(400, "invalid run id")
        run_id, ws = run_id.lower(), _workspace(request)

        def read() -> tuple:
            with db._pool.connection() as conn:
                rows = conn.execute(
                    "SELECT id, action, actor, reason, expires_at, outcome, at, window_s FROM cc_interventions "
                    f"WHERE workspace_id = %s AND run_id = %s::uuid ORDER BY at DESC LIMIT {LIST_LIMIT}", (ws, run_id)).fetchall()
            return rows, (_state_of(db, run_id) if rows else {})
        try:
            rows, st = await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            logger.warning("intervention read failed: %s", type(e).__name__)
            return _err(503, "interventions_unavailable")
        now = int(clock() * 1000)
        can = _can_view_content(request)
        ended = st.get("since_ms") if st.get("state") in _ENDED else None
        out = []
        for iid, action, actor, reason, expires, outcome, at, window in rows:
            verdict = _call(op, {"op": "verify", "at_ms": _ms(at), "window_s": int(window), "now_ms": now,
                                 "last_progress_ms": st.get("last_progress_ms"), "ended_ms": ended})["verdict"]
            exp_ms = _ms(expires)
            out.append({"id": iid, "action": action, "actor": actor, **reason_view(reason, can), "expires_at": exp_ms,
                        "expired": exp_ms is not None and exp_ms <= now, "outcome": outcome, "at": _ms(at),
                        "window_s": int(window), "verdict": verdict})
        return {"run_id": run_id, "interventions": out}
