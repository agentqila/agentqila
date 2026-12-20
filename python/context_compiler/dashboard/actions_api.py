"""Action Center routes (docs/superpowers/specs/2026-11-29-action-center.md). Registered by dashboard/server.py with one call.

- `GET /api/actions?level=&scope=` (`read`, scope `workspace`, leveled): the ranked list of actions for the viewer's level,
  with the roll-up of what is owned below them. `level` is `user|workspace|department|org`; a local install ignores it (one
  level: everything is yours). In shared mode a level above what the request's scope allows is a 403. `scope` keeps the
  actions detected at that place (`run:<id>`, `workspace`).
- `GET /api/runs/{run_id}/actions` (`read`, scope `run`): that run's actions (advisor findings, signals that are watch or
  bad, open stuck alerts), ranked; the run page shows them all (a run is one place, there is no federation inside it).
- `POST /api/actions/{key}/state` (`write`, scope `workspace`): `{action: accept|snooze|dismiss|escalate|done|reopen,
  reason?, until_ms?, owner?, kind?, run_id?, expected_version?}`. The decision is Rust's (`cc_analytics::actions`); the
  dashboard audit row is written first (503 when it cannot be); the row is guarded by its version (409 `stale`).

- `POST /api/actions/{key}/preview` (`read`, scope `workspace`): `{window_days: 7|30, scope?: "workspace"|"agent:<id>"}`.
  Simulates the action's fix over recorded request sizes (`cc_analytics::preview`, via `action_preview`), and keeps the
  answer with the action (`cc_action_previews`; `saved: false` when the install is read-only). It changes nothing else.
  404 `no_preview` when the action offers none.

- `POST /api/actions/{key}/pilot` (`write`, scope `workspace`): `{scope?: "workspace"|"agent:<id>", days?: 1..30 (7),
  run_id?, expected_version?}`. Starts a pilot of the fix. `POST /api/actions/{key}/promote` (`write`): `{run_id?,
  expected_version?}` keeps what the pilot did. `POST /api/actions/{key}/apply` (`write`): `{scope: "parent", run_id?,
  expected_version?}` applies to the whole parent level (the action's `escalates_to`; in shared mode only a viewer whose
  scope reaches that level may). The steps are Rust's (`cc_analytics::action_meta`); the audit row is written first (503
  when it cannot be); the row is guarded by its version (409 `stale`). The pilot status is in each action of the list.
- `GET /api/actions/{key}/example-request` (`read`, scope `workspace`): `?window_days=7|30&scope=`. One recorded request
  as sent and as it would be sent with the fix (sizes and ids). Content capture off (or unknown): metadata only.
  404 `no_example` when the action offers no fix to show, 404 `no_example_request` when no recorded request would change.

Each action in the list also carries `verify.target` (stored with the action), `preview_range` and `range_verdict` (the
last saved preview and the measured effect against it), `pilot`, `detected_assets` and `rank`. The routes are documented
with examples in docs/api/actions.md.

Producers are read through what already exists (never new analysis). A producer that cannot be read is named in `partial`,
never an error and never zero. Without the Rust op (`_core.actions_op`, an older build) every route answers
`{"available": false}` with 503.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import action_preview as ap
from context_compiler import actions as act
from context_compiler.dashboard.findings_api import _Limiter

logger = logging.getLogger("context_compiler.dashboard.actions_api")

MAX_BODY = 4096
WRITES_PER_MIN = 60
STATE_ROWS = 5000
ACTIONS = ("accept", "snooze", "dismiss", "escalate", "done", "reopen")
_KEY_OK = re.compile(r"^[A-Za-z0-9._:@~-]{3,256}$")
_KIND_OK = re.compile(r"^[a-z_]{1,32}$")
_SCOPE_OK = re.compile(r"^(workspace|agent:[A-Za-z0-9._:@ -]{1,200})$")
_RUN_OK = re.compile(r"^[0-9a-fA-F-]{36}$")
STATE_SQL = ("SELECT action_key, kind, status, owner, reason, snooze_until, escalated_to, accepted_at, done_at, verified_at, "
             "realised_usd, version, baseline_value FROM cc_action_state WHERE workspace_id = %s ORDER BY updated_at DESC LIMIT %s")
ONE_SQL = ("SELECT action_key, kind, status, owner, reason, snooze_until, escalated_to, accepted_at, done_at, verified_at, "
           "realised_usd, version, baseline_value FROM cc_action_state WHERE workspace_id = %s AND action_key = %s")
INSERT_SQL = ("INSERT INTO cc_action_state (workspace_id, action_key, kind, status, owner, reason, snooze_until, escalated_to, "
              "accepted_at, done_at, verified_at, realised_usd, baseline_value, updated_by, version, updated_at) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW()) ON CONFLICT (workspace_id, action_key) DO NOTHING")
UPDATE_SQL = ("UPDATE cc_action_state SET kind=COALESCE(NULLIF(%s, ''), kind), status=%s, owner=%s, reason=%s, snooze_until=%s, escalated_to=%s, "
              "accepted_at=%s, done_at=%s, verified_at=%s, realised_usd=%s, baseline_value=%s, updated_by=%s, version=%s, updated_at=NOW() "
              "WHERE workspace_id=%s AND action_key=%s AND version=%s")


def _err(code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=code)


def _unavailable() -> JSONResponse:
    return _err(503, "actions_unavailable", available=False)


def _is_missing_table(e: Exception) -> bool:
    return type(e).__name__ in ("UndefinedTable", "UndefinedColumn")


def _ms(dt: Optional[datetime]) -> Optional[int]:
    return None if dt is None else int(dt.timestamp() * 1000)


def _dt(ms: Optional[int]) -> Optional[datetime]:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def row_state(r: tuple) -> dict:
    """A cc_action_state row as the Rust StateRow."""
    (_key, _kind, status, owner, reason, snooze, esc, acc, done, ver, real, version) = r[:12]
    base = r[12] if len(r) > 12 else None
    return {"baseline": None if base is None else float(base), "status": status, "owner": owner or "", "reason": reason or "", "snooze_until_ms": _ms(snooze),
            "escalated_to": esc or "", "accepted_at_ms": _ms(acc), "done_at_ms": _ms(done), "verified_at_ms": _ms(ver),
            "realised_usd": None if real is None else float(real), "version": int(version or 0)}


META_SQL = ("SELECT action_key, verify_from, pilot_status, pilot_scope, pilot_days, pilot_started, pilot_ends, promoted_at, "
            "applied_at, applied_scope, pilot_version FROM cc_action_meta WHERE workspace_id = %s LIMIT %s")
META_ONE_SQL = ("SELECT action_key, verify_from, pilot_status, pilot_scope, pilot_days, pilot_started, pilot_ends, promoted_at, "
                "applied_at, applied_scope, pilot_version FROM cc_action_meta WHERE workspace_id = %s AND action_key = %s")
#: The newest saved preview that gave a number, per action.
PREVIEW_SQL = ("SELECT DISTINCT ON (action_key) action_key, predicted_low_usd_week, predicted_high_usd_week, window_days, scope, "
               "created_at, measured_usd_per_week FROM cc_action_previews WHERE workspace_id = %s AND predicted_low_usd_week IS NOT NULL "
               "AND predicted_high_usd_week IS NOT NULL ORDER BY action_key, created_at DESC LIMIT %s")
#: The verify "from" is kept once: a later refresh never moves it (COALESCE keeps the first). Pilot columns are not touched.
VERIFY_FROM_SQL = ("INSERT INTO cc_action_meta (workspace_id, action_key, verify_from, updated_by) VALUES (%s,%s,%s,'system') "
                   "ON CONFLICT (workspace_id, action_key) DO UPDATE SET verify_from = COALESCE(cc_action_meta.verify_from, EXCLUDED.verify_from)")
PILOT_UPSERT_SQL = ("INSERT INTO cc_action_meta (workspace_id, action_key, pilot_status, pilot_scope, pilot_days, pilot_started, pilot_ends, "
                    "promoted_at, applied_at, applied_scope, pilot_version, updated_by, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW()) ON CONFLICT (workspace_id, action_key) DO UPDATE SET "
                    "pilot_status=EXCLUDED.pilot_status, pilot_scope=EXCLUDED.pilot_scope, pilot_days=EXCLUDED.pilot_days, "
                    "pilot_started=EXCLUDED.pilot_started, pilot_ends=EXCLUDED.pilot_ends, promoted_at=EXCLUDED.promoted_at, "
                    "applied_at=EXCLUDED.applied_at, applied_scope=EXCLUDED.applied_scope, pilot_version=EXCLUDED.pilot_version, "
                    "updated_by=EXCLUDED.updated_by, updated_at=NOW() WHERE cc_action_meta.pilot_version = %s")
PILOT_STEPS = {"pilot": "pilot", "promote": "promote", "apply": "apply"}


def row_pilot(r: tuple) -> dict:
    """The pilot columns of a cc_action_meta row (after action_key, verify_from) as the Rust PilotRow."""
    (status, scope_, days, started, ends, promoted, applied, applied_scope, version) = r[2:11]
    return {"status": status or "none", "scope": scope_ or "", "days": int(days or 0), "started_ms": _ms(started), "ends_ms": _ms(ends),
            "promoted_ms": _ms(promoted), "applied_ms": _ms(applied), "applied_scope": applied_scope or "", "version": int(version or 0)}


def read_meta(db: Any, ws: str) -> dict:
    """The stored extras by action key, as Rust's `Meta`: `{verify_from, pilot, preview}`. A missing table is "none"."""
    out: dict = {}
    try:
        with db._pool.connection() as conn:
            try:
                rows = conn.execute(META_SQL, (ws, STATE_ROWS)).fetchall()
                prev = conn.execute(PREVIEW_SQL, (ws, STATE_ROWS)).fetchall()
            finally:
                conn.rollback()
    except Exception as e:  # noqa: BLE001
        if not _is_missing_table(e):
            logger.warning("action meta read failed: %s", type(e).__name__)
        return out
    for r in rows:
        out[r[0]] = {"verify_from": None if r[1] is None else float(r[1]), "pilot": row_pilot(r)}
    for r in prev:
        out.setdefault(r[0], {})["preview"] = {
            "low_usd_week": None if r[1] is None else float(r[1]), "high_usd_week": None if r[2] is None else float(r[2]),
            "window_days": int(r[3] or 0), "scope": r[4] or "", "at_ms": _ms(r[5]),
            "measured_usd_week": None if r[6] is None else float(r[6])}
    return out


def keep_verify_targets(wdb: Any, ws: str, ranked: dict, meta: dict) -> int:
    """Persist the verify "from" of every action that has none stored yet (best effort: a failure never blocks the read).
    Returns how many were stored."""
    todo = []
    for a in ranked.get("actions") or ():
        frm = ((a.get("verify") or {}).get("target") or {}).get("from")
        if frm is not None and (meta.get(a.get("id")) or {}).get("verify_from") is None:
            todo.append((a["id"], float(frm)))
    if not todo or wdb is None:
        return 0
    try:
        with wdb._pool.connection() as conn:
            with conn.transaction():
                for key, frm in todo:
                    conn.execute(VERIFY_FROM_SQL, (ws, key, frm))
    except Exception as e:  # noqa: BLE001
        if not _is_missing_table(e):
            logger.warning("action verify target not kept: %s", type(e).__name__)
        return 0
    return len(todo)


def read_states(db: Any, ws: str) -> tuple:
    """(states by key, dismissal counts by kind, available). A missing table is "no states", not an error."""
    try:
        with db._pool.connection() as conn:
            try:
                rows = conn.execute(STATE_SQL, (ws, STATE_ROWS)).fetchall()
            finally:
                conn.rollback()
    except Exception as e:  # noqa: BLE001
        if not _is_missing_table(e):
            logger.warning("action state read failed: %s", type(e).__name__)
        return {}, {}, False
    states, dismissals = {}, {}
    for r in rows:
        states[r[0]] = row_state(r)
        if r[2] == "dismissed" and r[1]:
            dismissals[r[1]] = dismissals.get(r[1], 0) + 1
    return states, dismissals, True


# ---- gathering: the existing producers, shaped by actions.py --------------------------------------------------------

def gather_run(db: Any, run_id: str) -> tuple:
    """(actions, partial): the run's advisor findings, signals (watch / bad) and open stuck alerts."""
    from context_compiler.dashboard import server as srv
    out, partial = [], []
    try:
        d = db.query_run_advisor(run_id)
        if d is None:
            return None, []
        payload = srv._advisor_payload(d, db)
        out += [act.from_advisor_finding(f, run_id) for f in payload.get("findings") or ()]
    except Exception as e:  # noqa: BLE001
        logger.warning("actions: advisor not read: %s", type(e).__name__)
        partial.append("advisor")
    try:
        sig = db.query_run_signals(run_id)
        out += act.from_run_signals(sig or {}, run_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("actions: signals not read: %s", type(e).__name__)
        partial.append("signals")
    try:
        alerts = (db.query_stuck_alerts("open", 7, None) or {}).get("alerts") or ()
        out += [act.from_stuck_alert(a) for a in alerts if run_id in (a.get("root_run_id"), a.get("run_id"))]
    except Exception as e:  # noqa: BLE001
        logger.warning("actions: stuck alerts not read: %s", type(e).__name__)
        partial.append("stuck")
    return out, partial


def gather_list(db: Any, f: Optional[dict], advisor_scan: Optional[Callable[[], Any]]) -> tuple:
    """(actions, partial) for a list read. `f` is the request's run filter (scope.workspace_filter): None in local mode.
    The advisor scan and the tool-access counts are install-wide reads with no workspace key, so they are used in local
    mode and for an org-wide view only; a narrower scope names them in `partial`."""
    wide = f is None or (f.get("org_wide") is True and not f.get("owner"))
    out, partial = [], []
    if wide and advisor_scan is not None:
        try:
            from context_compiler import advisor, tool_decisions_api
            scan = advisor_scan()
            agg = advisor.aggregate(scan["runs"], db.advisor_actions(), datetime.now(timezone.utc))
            out += [act.from_advisor_group(g) for g in agg.get("fixes") or ()]
            out += [act.from_advisor_group(g) for g in (tool_decisions_api.weekly_tool_report(db).get("fixes") or ())]
            if scan.get("partial"):
                partial.append("advisor_scan_partial")
        except Exception as e:  # noqa: BLE001
            logger.warning("actions: advisor aggregate not read: %s", type(e).__name__)
            partial.append("advisor")
    else:
        partial.append("advisor")
    try:
        alerts = (db.query_stuck_alerts("open", 7, f) or {}).get("alerts") or ()
        out += [act.from_stuck_alert(a) for a in alerts]
    except Exception as e:  # noqa: BLE001
        logger.warning("actions: stuck alerts not read: %s", type(e).__name__)
        partial.append("stuck")
    if wide:
        try:
            from context_compiler import tool_access_store
            with db._pool.connection() as conn:
                try:
                    rows = tool_access_store.top_unregistered(conn, 7)
                finally:
                    conn.rollback()
            out += act.from_shadow_tools(rows, 7)
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("actions: shadow tools not read: %s", type(e).__name__)
            partial.append("shadow_tools")
        try:  # the catalog registry's findings, built by Rust (cc-catalog usage_registry)
            from context_compiler import usage_registry
            with db._pool.connection() as conn:
                try:
                    out += usage_registry.registry_actions(conn)
                finally:
                    conn.rollback()
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("actions: registry findings not read: %s", type(e).__name__)
            partial.append("registry")
    else:
        partial.append("shadow_tools")
        partial.append("registry")
    return out, partial


def run_verification(db: Any, ws: str, actions: list, states: dict, partial: list, now_ms: int, core: Any,
                     applied: Optional[Callable[[str, dict, dict], None]] = None) -> int:
    """The 7-day pass for the actions in state `done` that recorded a baseline: Rust compares it with the current figure
    and decides (`verified` closes the loop; `did_not_help` reopens it). Only actions measured by `evidence_count` are
    compared here: the figure is the first evidence value of the same action now, or 0 when the producer was read and the
    finding is gone. Returns how many rows changed; a state that moved under us (version guard) is left for the next read."""
    by_id = {a.get("id"): a for a in actions}
    registry_read = "registry" not in partial
    items = []
    for key, st in states.items():
        if st.get("status") != "done" or st.get("baseline") is None or not key.startswith("registry:"):
            continue
        a = by_id.get(key)
        if a is not None:
            if (a.get("verify") or {}).get("measure") != "evidence_count" or not a.get("why"):
                continue
            cur = (a["why"][0] or {}).get("value")
        elif registry_read:
            cur = 0.0
        else:
            continue
        items.append({"id": key, "state": st, "current": cur, "expected": "down"})
    if not items:
        return 0
    changed = 0
    for v in act.verification_pass(items, now_ms, core):
        st = states[v["id"]]
        outcome = "verified" if v["outcome"] == "verified" else "no_effect"
        res = act.transition(st, {"action": "verify", "outcome": outcome, "realised_usd": 0.0}, now_ms=now_ms, actor="system", core=core)
        if not res.get("ok"):
            continue
        nxt = res["state"]
        if applied is not None:
            applied(v["id"], nxt, v)
        vals = (nxt["status"], nxt["owner"], nxt["reason"], _dt(nxt.get("snooze_until_ms")), nxt["escalated_to"],
                _dt(nxt.get("accepted_at_ms")), _dt(nxt.get("done_at_ms")), _dt(nxt.get("verified_at_ms")),
                nxt.get("realised_usd"), nxt.get("baseline"), "system", nxt["version"])
        with db._pool.connection() as conn:
            with conn.transaction():
                n = conn.execute(UPDATE_SQL, ("",) + vals + (ws, v["id"], st["version"])).rowcount
        if n == 1:
            states[v["id"]] = nxt
            changed += 1
    return changed


def viewer_level(f: Optional[dict], requested: str) -> Any:
    """(level, error): `local` for a local install; else the requested level when the scope reaches it, else a refusal."""
    if f is None:
        return "local", None
    allowed = f.get("level") if f.get("workspaces") is not None else "workspace"
    if allowed not in act.LEVELS:
        allowed = "workspace"
    if not requested:
        return allowed, None
    if requested not in act.LEVELS:
        return None, "bad_level"
    if act.LEVELS.index(requested) > act.LEVELS.index(allowed):
        return None, "level_not_allowed"
    return requested, None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable[..., Any]] = None,
                    advisor_scan: Optional[Callable[[], Any]] = None, clock: Callable[[], float] = time.time,
                    get_core: Optional[Callable[[], Any]] = None,
                    content_capture: Optional[Callable[[], Optional[bool]]] = None) -> None:
    """`audit(actor, action, resource_id, request, detail)` is the dashboard's strict audit writer. `advisor_scan` returns
    the advisor's cached scan (`{"runs", "partial"}`). `content_capture` says whether the proxy stores content (None: not
    known, treated as off). `clock` and `get_core` are injectable for tests."""
    limiter = _Limiter(WRITES_PER_MIN, clock)

    def core() -> Any:
        if get_core is not None:
            return get_core()
        try:
            from context_compiler import _core
        except Exception:  # noqa: BLE001
            return None
        return _core if hasattr(_core, "actions_op") else None

    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None) or {}
        return str(u.get("sub") or "unknown")[:128] if isinstance(u, dict) else "unknown"

    def _workspace(request: Request) -> Optional[str]:
        from context_compiler.dashboard import scope as sc
        s = sc.current_scope()
        if s is None or s.get("mode") != "shared" or s.get("all"):
            return sc.request_workspace(request.headers) or None
        ws = s.get("workspace") or ""
        if not ws or not (s.get("namespaces") or s.get("org_wide")):
            return None
        return ws

    def _persists(request: Request) -> bool:
        """Whether this read may store state (a verification result, a verify baseline): a local install, or a shared one
        reading ONE workspace. An organization-wide or department read has no single workspace; storing under the default
        one would be wrong, and the tenant role refuses a row outside the scope anyway."""
        from context_compiler.dashboard import scope as sc
        s = sc.current_scope()
        if s is None or s.get("mode") != "shared" or s.get("all"):
            return True
        return _workspace(request) is not None

    def _db(write: bool = False) -> Any:
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None
        if write and getattr(db, "read_only", False):
            return None
        return db

    def _filter() -> Optional[dict]:
        from context_compiler.dashboard.scope import workspace_filter
        return workspace_filter()

    @app.get("/api/actions")
    async def list_actions(request: Request):
        db, c = _db(), core()
        if db is None or c is None:
            return _unavailable()
        f = _filter()
        level, bad = viewer_level(f, request.query_params.get("level", ""))
        if bad:
            return _err(403 if bad == "level_not_allowed" else 400, bad)
        where = request.query_params.get("scope", "")[:120]
        ws = _workspace(request) or "ws_default"

        def work() -> dict:
            actions, partial = gather_list(db, f, advisor_scan)
            if where:
                actions = [a for a in actions if str(a.get("detected_at", "")).startswith(where)]
            states, dismissals, avail = read_states(db, ws)
            wdb = _db(write=True) if _persists(request) else None
            if avail and wdb is not None:  # the 7-day verification pass (Rust decides; a failure never blocks the list)
                try:
                    run_verification(wdb, ws, actions, states, partial, int(clock() * 1000), c)
                except Exception as e:  # noqa: BLE001
                    logger.warning("actions: verification pass failed: %s", type(e).__name__)
            meta = read_meta(db, ws) if avail else {}
            ranked = act.rank(actions, level=level, states=states, dismissals=dismissals, now_ms=int(clock() * 1000), core=c, meta=meta)
            keep_verify_targets(wdb, ws, ranked, meta)
            # the levels the viewer may switch between: every level up to the one their scope reaches (a local install: none)
            levels = [] if level == "local" else list(act.LEVELS[:act.LEVELS.index((f or {}).get("level") or "workspace") + 1]
                                                      if (f or {}).get("level") in act.LEVELS else act.LEVELS[:2])
            return {"available": True, "level": level, "levels": levels, "scope": where or None, "partial": partial,
                    "state_available": avail, **ranked}
        try:
            return await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001
            logger.warning("actions list failed: %s", type(e).__name__)
            return _err(503, "actions_unavailable", available=False)

    @app.get("/api/runs/{run_id}/actions")
    async def run_actions(run_id: str, request: Request):
        db, c = _db(), core()
        if not _RUN_OK.match(run_id or ""):
            return _err(400, "invalid run id")
        if db is None or c is None:
            return _unavailable()
        ws = _workspace(request) or "ws_default"

        def work() -> Any:
            got, partial = gather_run(db, run_id.lower())
            if got is None:
                return None
            states, dismissals, avail = read_states(db, ws)
            meta = read_meta(db, ws) if avail else {}
            ranked = act.rank(got, level="local", states=states, dismissals=dismissals, now_ms=int(clock() * 1000), core=c, meta=meta)
            keep_verify_targets(_db(write=True) if _persists(request) else None, ws, ranked, meta)
            return {"available": True, "run_id": run_id.lower(), "partial": partial, "state_available": avail, **ranked}
        try:
            out = await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001
            logger.warning("run actions failed: %s", type(e).__name__)
            return _err(503, "actions_unavailable", available=False)
        return out if out is not None else _err(404, "run not found")

    @app.post("/api/actions/{key}/preview")
    async def action_preview(key: str, request: Request):
        c = core()
        db = _db()
        if db is None or c is None or not hasattr(c, "preview_op"):
            return _unavailable()
        if not _KEY_OK.match(key or ""):
            return _err(400, "bad_key")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            return _err(400, "bad_body")
        if not isinstance(body, dict):
            return _err(400, "bad_body")
        window, scope_ = body.get("window_days", 7), body.get("scope") or "workspace"
        if isinstance(window, bool) or not isinstance(window, int) or not isinstance(scope_, str) or not _SCOPE_OK.match(scope_):
            return _err(400, "bad_body")
        shared = _filter() is not None
        ws = _workspace(request) or (None if shared else "ws_default")
        if ws is None:
            return _err(404, "action_not_found")
        actor = _actor(request)
        if not limiter.allow(actor):
            return _err(429, "rate_limited")
        fix = await run_in_threadpool(ap.fix_for_action, key, c)
        if not fix:
            return _err(404, "no_preview")
        now = clock()

        def work() -> dict:
            with db._pool.connection() as conn:
                try:
                    reqs, truncated = ap.gather(conn, window, now, ws if shared else None)
                finally:
                    conn.rollback()
            out = ap.simulate(reqs, fix, window, scope_, truncated, core=c)
            if not out.get("ok"):
                return {"_refusal": (out.get("refusal") or {}).get("code", "refused")}
            result, saved = out["result"], False
            wdb = _db(write=True)
            if wdb is not None:
                try:
                    with wdb._pool.connection() as conn:
                        with conn.transaction():
                            ap.save(conn, ws, key, result, actor)
                    saved = True
                except Exception as e:  # noqa: BLE001
                    if not _is_missing_table(e):
                        logger.warning("action preview not saved: %s", type(e).__name__)
            return {"available": True, "key": key, "saved": saved, "truncated": truncated, **result}
        try:
            out = await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001
            logger.warning("action preview failed: %s", type(e).__name__)
            return _err(503, "preview_unavailable", available=False)
        if "_refusal" in out:
            return _err(400, out["_refusal"])
        return out

    @app.post("/api/actions/{key}/state")
    async def action_state(key: str, request: Request):
        db, c = _db(write=True), core()
        if db is None or c is None:
            return _unavailable()
        if not _KEY_OK.match(key or ""):
            return _err(400, "bad_key")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            return _err(400, "bad_body")
        if not isinstance(body, dict) or body.get("action") not in ACTIONS:
            return _err(400, "unknown_action")
        kind = body.get("kind") or ""
        expected = body.get("expected_version")
        run_id = body.get("run_id")
        if (not isinstance(kind, str) or (kind and not _KIND_OK.match(kind))
                or (expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)))
                or (run_id is not None and not (isinstance(run_id, str) and _RUN_OK.match(run_id)))):
            return _err(400, "bad_body")
        ws = _workspace(request)
        if ws is None:
            return _err(404, "action_not_found")
        actor = _actor(request)
        if not limiter.allow(actor):
            return _err(429, "rate_limited")
        t: dict = {"action": body["action"]}
        for field in ("reason", "owner"):
            if field in body:
                if not isinstance(body[field], str):
                    return _err(400, "bad_body")
                t[field] = body[field]
        if "until_ms" in body:
            if isinstance(body["until_ms"], bool) or not isinstance(body["until_ms"], int):
                return _err(400, "bad_until")
            t["until_ms"] = body["until_ms"]
        f = _filter()

        def read_current() -> dict:
            with db._pool.connection() as conn:
                try:
                    row = conn.execute(ONE_SQL, (ws, key)).fetchone()
                finally:
                    conn.rollback()
            return row_state(row) if row else {"status": "open", "version": 0}

        def find_action() -> Optional[dict]:
            if run_id:
                got, _ = gather_run(db, run_id.lower())
            else:
                got, _ = gather_list(db, f, advisor_scan)
            for a in got or ():
                if a["id"] == key:
                    return a
            return None

        def find_escalation() -> str:
            """The action's own `escalates_to`, decided by its adapter, never by the body."""
            a = find_action()
            return (a or {}).get("escalates_to") or ""

        def find_baseline() -> Optional[float]:
            """The verify metric now, for the 7-day check: read from the producer, never taken from the body."""
            a = find_action()
            if not a or (a.get("verify") or {}).get("measure") != "evidence_count" or not a.get("why"):
                return None
            v = (a["why"][0] or {}).get("value")
            return None if v is None else float(v)
        try:
            cur = await run_in_threadpool(read_current)
            if body["action"] == "escalate":
                t["to"] = await run_in_threadpool(find_escalation)
                if not t["to"]:
                    return _err(404, "action_not_found")
            elif body["action"] == "done" and key.startswith("registry:"):
                t["baseline"] = await run_in_threadpool(find_baseline)
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("action state read failed: %s", type(e).__name__)
            return _unavailable()
        if expected is not None and expected != cur.get("version", 0):
            return _err(409, "stale", version=cur.get("version", 0))
        now_ms = int(clock() * 1000)
        out = act.transition(cur, t, now_ms=now_ms, actor=actor, core=c)
        if not out.get("ok"):
            code = (out.get("refusal") or {}).get("code", "refused")
            return _err(409 if code in ("invalid_transition", "already_escalated") else 400, code)
        nxt, from_status = out["state"], out["from"]
        if audit is not None:  # the record comes first: no change without an audit row
            try:
                await audit(actor, f"action_{body['action']}", f"{ws}/{key}"[:300], request,
                            f"from={from_status}; to={nxt['status']}; version={nxt['version']}")
            except Exception:  # noqa: BLE001
                return _err(503, "audit_unavailable")

        def write() -> bool:
            vals = (nxt["status"], nxt["owner"], nxt["reason"], _dt(nxt.get("snooze_until_ms")), nxt["escalated_to"],
                    _dt(nxt.get("accepted_at_ms")), _dt(nxt.get("done_at_ms")), _dt(nxt.get("verified_at_ms")),
                    nxt.get("realised_usd"), nxt.get("baseline"), actor, nxt["version"])
            with db._pool.connection() as conn:
                with conn.transaction():
                    if cur.get("version", 0) == 0:
                        n = conn.execute(INSERT_SQL, (ws, key, kind) + vals).rowcount
                    else:
                        n = conn.execute(UPDATE_SQL, (kind,) + vals + (ws, key, cur["version"])).rowcount
            return n == 1
        try:
            ok = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("action state write failed: %s", type(e).__name__)
            return _unavailable()
        if not ok:
            return _err(409, "stale")
        return {"key": key, "status": nxt["status"], "owner": nxt["owner"], "reason": nxt["reason"],
                "snooze_until_ms": nxt.get("snooze_until_ms"), "escalated_to": nxt["escalated_to"],
                "version": nxt["version"], "from": from_status}

    # ---- pilot, promote, apply --------------------------------------------------------------------------------------

    async def _pilot_step(key: str, request: Request, step: str):
        db, c = _db(write=True), core()
        if db is None or c is None:
            return _unavailable()
        if not _KEY_OK.match(key or ""):
            return _err(400, "bad_key")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            return _err(400, "bad_body")
        if not isinstance(body, dict):
            return _err(400, "bad_body")
        expected, run_id = body.get("expected_version"), body.get("run_id")
        if ((expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)))
                or (run_id is not None and not (isinstance(run_id, str) and _RUN_OK.match(run_id)))):
            return _err(400, "bad_body")
        rust: dict = {"action": step}
        if step == "pilot":
            scope_, days = body.get("scope", ""), body.get("days")
            if (not isinstance(scope_, str) or (scope_ and not _SCOPE_OK.match(scope_))
                    or (days is not None and (isinstance(days, bool) or not isinstance(days, int)))):
                return _err(400, "bad_body")
            rust["scope"] = scope_
            if days is not None:
                rust["days"] = days
        elif step == "apply":
            if not isinstance(body.get("scope"), str):
                return _err(400, "bad_scope")
            rust["scope"] = body["scope"]
        ws = _workspace(request)
        if ws is None:
            return _err(404, "action_not_found")
        actor = _actor(request)
        if not limiter.allow(actor):
            return _err(429, "rate_limited")
        f = _filter()

        def find_action() -> Optional[dict]:
            got, _ = gather_run(db, run_id.lower()) if run_id else gather_list(db, f, advisor_scan)
            return next((a for a in got or () if a["id"] == key), None)

        def read_current() -> dict:
            with db._pool.connection() as conn:
                try:
                    row = conn.execute(META_ONE_SQL, (ws, key)).fetchone()
                finally:
                    conn.rollback()
            return row_pilot(row) if row else {"status": "none", "version": 0}
        try:
            action = await run_in_threadpool(find_action)
            if action is None:
                return _err(404, "action_not_found")
            cur = await run_in_threadpool(read_current)
        except Exception as e:  # noqa: BLE001
            if not _is_missing_table(e):
                logger.warning("action pilot read failed: %s", type(e).__name__)
            return _unavailable()
        if step == "apply":
            parent = action.get("escalates_to") or ""
            rust["parent_level"] = parent
            if parent:
                lvl, bad = viewer_level(f, parent)  # a viewer whose scope does not reach the parent level may not apply to it
                if bad == "level_not_allowed":
                    return _err(403, "level_not_allowed")
        if expected is not None and expected != cur.get("version", 0):
            return _err(409, "stale", version=cur.get("version", 0))
        out = act.pilot_step(cur, rust, now_ms=int(clock() * 1000), core=c)
        if not out.get("ok"):
            code = (out.get("refusal") or {}).get("code", "refused")
            return _err(409 if code == "invalid_transition" else 400, code)
        nxt, view, from_phase = out["state"], out["view"], out["from"]
        if audit is not None:  # the record comes first: no change without an audit row
            try:
                await audit(actor, f"action_{step}", f"{ws}/{key}"[:300], request,
                            f"from={from_phase}; to={view['status']}; scope={nxt.get('applied_scope') or nxt.get('scope') or ''}; version={nxt['version']}")
            except Exception:  # noqa: BLE001
                return _err(503, "audit_unavailable")

        def write() -> bool:
            vals = (ws, key, nxt["status"], nxt["scope"], nxt["days"], _dt(nxt.get("started_ms")), _dt(nxt.get("ends_ms")),
                    _dt(nxt.get("promoted_ms")), _dt(nxt.get("applied_ms")), nxt["applied_scope"], nxt["version"], actor,
                    cur.get("version", 0))
            with db._pool.connection() as conn:
                with conn.transaction():
                    return conn.execute(PILOT_UPSERT_SQL, vals).rowcount == 1
        try:
            ok = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("action pilot write failed: %s", type(e).__name__)
            return _unavailable()
        if not ok:
            return _err(409, "stale")
        return {"key": key, "step": step, "from": from_phase, "pilot": view}

    @app.post("/api/actions/{key}/pilot")
    async def action_pilot(key: str, request: Request):
        return await _pilot_step(key, request, "pilot")

    @app.post("/api/actions/{key}/promote")
    async def action_promote(key: str, request: Request):
        return await _pilot_step(key, request, "promote")

    @app.post("/api/actions/{key}/apply")
    async def action_apply(key: str, request: Request):
        return await _pilot_step(key, request, "apply")

    # ---- look at a request ------------------------------------------------------------------------------------------

    @app.get("/api/actions/{key}/example-request")
    async def example_request(key: str, request: Request):
        c = core()
        db = _db()
        if db is None or c is None or not hasattr(c, "preview_op"):
            return _unavailable()
        if not _KEY_OK.match(key or ""):
            return _err(400, "bad_key")
        q = request.query_params
        window_s, scope_ = q.get("window_days", "7"), q.get("scope") or "workspace"
        if window_s not in ("7", "30") or not _SCOPE_OK.match(scope_):
            return _err(400, "bad_query")
        window = int(window_s)
        shared = _filter() is not None
        ws = _workspace(request) or (None if shared else "ws_default")
        if ws is None:
            return _err(404, "action_not_found")
        if not await run_in_threadpool(ap.fix_for_action, key, c):
            return _err(404, "no_example")
        try:
            on = bool(content_capture()) if content_capture is not None else False
        except Exception:  # noqa: BLE001
            on = False  # unknown is off
        now = clock()

        def work() -> Any:
            with db._pool.connection() as conn:
                try:
                    reqs, truncated = ap.gather(conn, window, now, ws if shared else None)
                finally:
                    conn.rollback()
            return act.example_request(reqs, scope_, on, core=c), truncated
        try:
            ex, truncated = await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001
            logger.warning("example request failed: %s", type(e).__name__)
            return _err(503, "example_unavailable", available=False)
        if ex is None:
            return _err(404, "no_example_request")
        return {"available": True, "key": key, "window_days": window, "scope": scope_, "truncated": truncated,
                "content_capture": "on" if on else "off", "example": ex}
