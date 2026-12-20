"""Expectations ("this is expected"): create, preview, renew, revoke and list. SQL and glue only. Everything that
decides (the band, the 30-day default and the 180-day maximum, the recurrence window, what is matched, what is never
suppressed, the preview counts) is the Rust core (`cc_baseline::expectations`, through `context_compiler.baseline`).

An expectation is created from an incident ("This is expected"): it covers that incident's series and scope, up to a
band, until it expires. Creating one resolves the incident it was made from (its later detections inside the band are
stored as suppressed and open nothing). Revoking sets `revoked_at`; rows are never deleted by the product. The caller
(the API) writes the audit row first and strictly.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from context_compiler import baseline, incident_store as st

MAX_LIVE = 200  # expectations in force per workspace: a rule list that long is not being reviewed
PREVIEW_DAYS = 30
PREVIEW_LOOKBACK_DAYS = 46  # 30 days to judge plus the longest baseline window (14) and a margin


class ExpectationError(Exception):
    """A refused change; `code` is a fixed string (`not_found`, `incident_not_found`, `too_many`, or a core refusal such as
    `bad_days`, `bad_cap`, `bad_window`, `reason_required`, `unknown_series`, `already_revoked`)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _request_args(inc: dict, observed: list[float], body: dict, now: int) -> dict:
    s = inc.get("summary") or {}
    args = {"series": inc["series"], "scope": inc["scope"], "observed": observed,
            "baseline": float(s.get("baseline", 0.0) or 0.0), "mad": float(s.get("mad", 0.0) or 0.0),
            "reason": str(body.get("reason", "")), "now": now}
    for k in ("days", "cap_factor", "cap_mode", "window"):
        if body.get(k) is not None:
            args[k] = body[k]
    return args


def _incident_inputs(conn: Any, incident_id: int, keep_tx: bool = False) -> tuple[dict, list[float]]:
    inc = st.get_incident(conn, incident_id, keep_tx=keep_tx, workspaces=[st.ANY_WORKSPACE])
    if inc is None:
        raise ExpectationError("incident_not_found")
    observed = [float(a["observed"]) for a in inc["anomalies"] if a.get("suppressed_by") is None]
    if not observed and (inc.get("summary") or {}).get("observed") is not None:
        observed = [float(inc["summary"]["observed"])]
    return inc, observed


def _norm(args: dict) -> dict:
    try:
        return baseline.expectations("normalise", args)
    except ValueError as e:
        raise ExpectationError(str(e)) from None


def _row(r: Any, now: Optional[float] = None) -> dict:
    return {"id": r[0], "workspace_id": r[1], "series": r[2], "scope": r[3], "side": r[4], "limit": float(r[5]),
            "baseline": float(r[6]), "cap_factor": float(r[7]), "cap_mode": r[8], "window": r[9], "reason": r[10],
            "incident_id": r[11], "created_by": r[12], "created_at": float(r[13]), "expires_at": float(r[14]),
            "edited_by": r[15], "edited_at": None if r[16] is None else float(r[16]), "revoked_by": r[17],
            "revoked_at": None if r[18] is None else float(r[18]), "revoke_reason": r[19], "matched": r[20],
            "last_matched_at": None if r[21] is None else float(r[21]), "effective_from": float(r[22])}


_COLS = """id, workspace_id, series, scope_key, side, limit_value, baseline, cap_factor, cap_mode, window_json, reason,
    incident_id, created_by, extract(epoch FROM created_at), extract(epoch FROM expires_at), edited_by,
    extract(epoch FROM edited_at), revoked_by, extract(epoch FROM revoked_at), revoke_reason, matched_count,
    extract(epoch FROM last_matched_at), extract(epoch FROM effective_from)"""


def preview(conn: Any, incident_id: int, body: dict, now: Optional[int] = None) -> dict:
    """What the expectation would have done over the last 30 days, by the Rust replay over the stored history:
    `{computable, detections, detections_suppressed, incidents, incidents_suppressed, ...}`. When the history of the
    series cannot be read (the source table is missing, or too little history) `computable` is false and `why` says so.
    Raises ExpectationError for a bad request or an unknown incident."""
    from context_compiler import anomaly_tick  # late: anomaly_tick imports the store
    now = int(now if now is not None else time.time())
    inc, observed = _incident_inputs(conn, incident_id)
    conn.rollback()
    args = _request_args(inc, observed, {**body, "reason": body.get("reason") or "preview"}, now)
    n = _norm(args)
    out = {"computable": False, "why": "", "series": inc["series"], "scope": inc["scope"], "band": n,
           "days": PREVIEW_DAYS}
    try:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '30s'")
        jobs = anomaly_tick.collect(conn, now, days=PREVIEW_LOOKBACK_DAYS)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        out["why"] = "The stored history could not be read (" + type(e).__name__ + ")."
        return out
    finally:
        conn.rollback()
    job = next((j for j in jobs if j["series"] == inc["series"] and j["scope"] == inc["scope"]), None)
    if job is None or not job["history"]:
        out["why"] = "There is no stored history for this series and scope, so a replay is not possible."
        return out
    cand = {"id": 0, "series": n["series"], "scope": n["scope"], "side": n["side"], "limit": n["limit"], "created_at": 0,
            "expires_at": n["expires_at"], "revoked": False, "window": n["window"]}
    try:
        res = baseline.expectations("preview", {"candidate": cand, "series": inc["series"], "scope": inc["scope"],
                                                "history": job["history"], "now": now, "days": PREVIEW_DAYS})
    except ValueError as e:
        out["why"] = "The replay was refused (" + str(e) + ")."
        return out
    out.update(res)
    out["computable"] = True
    return out


def create(conn: Any, incident_id: int, body: dict, actor: str, now: Optional[int] = None) -> dict:
    """Create the expectation for an incident and resolve that incident (one transaction). Idempotent: a second call for
    the same incident while the first is in force returns it (`existing: true`) and writes nothing."""
    now = int(now if now is not None else time.time())
    row = conn.execute("SELECT workspace_id, signature FROM cc_incidents WHERE id = %s", (incident_id,)).fetchone()
    if row is None:
        conn.rollback()
        raise ExpectationError("incident_not_found")
    ws, sig = row
    st._lock(conn, ws + "|" + sig)
    try:
        inc, observed = _incident_inputs(conn, incident_id, keep_tx=True)
        n = _norm(_request_args(inc, observed, body, now))
        have = conn.execute(f"SELECT {_COLS} FROM cc_run_expectations WHERE incident_id = %s AND revoked_at IS NULL "
                            "AND expires_at > NOW() ORDER BY id LIMIT 1", (incident_id,)).fetchone()
        if have is not None:
            conn.rollback()
            return {**_row(have), "existing": True}
        live = conn.execute("SELECT count(*) FROM cc_run_expectations WHERE workspace_id = %s AND revoked_at IS NULL "
                            "AND expires_at > NOW()", (ws,)).fetchone()[0]
        if live >= MAX_LIVE:
            conn.rollback()
            raise ExpectationError("too_many")
        first_seen = min([inc["first_seen"]] + [a["window_start"] for a in inc["anomalies"]])
        r = conn.execute(
            f"""INSERT INTO cc_run_expectations (workspace_id, series, scope_key, side, limit_value, baseline, cap_factor, cap_mode,
                       window_json, reason, incident_id, created_by, effective_from, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, to_timestamp(%s), to_timestamp(%s))
                RETURNING {_COLS}""",
            (ws, n["series"], n["scope"], n["side"], n["limit"], float((inc.get("summary") or {}).get("baseline", 0.0) or 0.0),
             n["cap_factor"], n["cap_mode"], None if n["window"] is None else json.dumps(n["window"]),
             str(body.get("reason", "")).strip()[:500], incident_id, actor[:200], first_seen, n["expires_at"])).fetchone()
        exp_id = r[0]
        st._event(conn, ws, incident_id, "marked_expected", actor,
                  {"expectation_id": exp_id, "expires_at": n["expires_at"], "reason": str(body.get("reason", ""))[:200]})
        if inc["status"] != "resolved":
            st._close(conn, ws, incident_id, actor, auto=False, detail={"reason": "marked expected", "expectation_id": exp_id})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {**_row(r), "existing": False}


def renew(conn: Any, expectation_id: int, days: int, reason: str, actor: str, now: Optional[int] = None) -> dict:
    """Change the expiry to `days` from now (1..180, by the core). A required reason. Raises ExpectationError."""
    now = int(now if now is not None else time.time())
    if not str(reason).strip():
        raise ExpectationError("reason_required")
    try:
        at = baseline.expectations("renew", {"days": int(days), "now": now})["expires_at"]
    except (ValueError, TypeError) as e:
        raise ExpectationError(str(e) if isinstance(e, ValueError) else "bad_days") from None
    r = conn.execute(
        f"""UPDATE cc_run_expectations SET expires_at = to_timestamp(%s), edited_by = %s, edited_at = NOW()
            WHERE id = %s AND revoked_at IS NULL RETURNING {_COLS}""", (at, actor[:200], expectation_id)).fetchone()
    if r is None:
        conn.rollback()
        raise ExpectationError("not_found")
    conn.commit()
    return _row(r)


def revoke(conn: Any, expectation_id: int, reason: str, actor: str) -> dict:
    """Stop an expectation. A required reason. Idempotent: revoking a revoked one returns it unchanged."""
    if not str(reason).strip():
        raise ExpectationError("reason_required")
    r = conn.execute(
        f"""UPDATE cc_run_expectations SET revoked_at = NOW(), revoked_by = %s, revoke_reason = %s
            WHERE id = %s AND revoked_at IS NULL RETURNING {_COLS}""", (actor[:200], reason.strip()[:500], expectation_id)).fetchone()
    if r is None:
        got = conn.execute(f"SELECT {_COLS} FROM cc_run_expectations WHERE id = %s", (expectation_id,)).fetchone()
        conn.rollback()
        if got is None:
            raise ExpectationError("not_found")
        return {**_row(got), "already_revoked": True}
    conn.commit()
    return {**_row(r), "already_revoked": False}


def get(conn: Any, expectation_id: int) -> Optional[dict]:
    r = conn.execute(f"SELECT {_COLS} FROM cc_run_expectations WHERE id = %s", (expectation_id,)).fetchone()
    conn.rollback()
    return None if r is None else _row(r)


def list_expectations(conn: Any, include_ended: bool = False, now: Optional[int] = None, limit: int = 200) -> list[dict]:
    """The review list. In force by default (not revoked, not expired); `include_ended` adds revoked and lapsed ones.
    Each row carries what it suppressed (detections and, grouped like the store does, incidents), the days left and the
    Rust review flag (lapses within 7 days)."""
    now = int(now if now is not None else time.time())
    where = "workspace_id = %s" + ("" if include_ended else " AND revoked_at IS NULL AND expires_at > NOW()")
    rows = conn.execute(
        f"""SELECT {_COLS},
                   (SELECT count(*) FROM (SELECT window_start, lag(window_end) OVER (ORDER BY window_start) AS pe
                                           FROM cc_anomalies a WHERE a.suppressed_by = cc_run_expectations.id) t
                    WHERE pe IS NULL OR window_start - pe > interval '6 hours') AS suppressed_incidents,
                   (SELECT count(*) FROM cc_anomalies a WHERE a.exceeds_by = cc_run_expectations.id) AS exceeded
            FROM cc_run_expectations WHERE {where} ORDER BY (revoked_at IS NULL AND expires_at > NOW()) DESC, expires_at LIMIT %s""",
        (st.WORKSPACE, max(1, min(int(limit), 500)))).fetchall()
    conn.rollback()
    out = [{**_row(r), "suppressed_incidents": r[23], "exceeded": r[24]} for r in rows]
    if out:
        try:
            rev = baseline.expectations("review", {"now": now, "expectations": [
                {"id": e["id"], "series": e["series"], "scope": e["scope"], "side": e["side"], "limit": e["limit"],
                 "created_at": int(e["effective_from"]), "expires_at": int(e["expires_at"]), "revoked": e["revoked_at"] is not None}
                for e in out]})
            by = {x["id"]: x for x in rev["rows"]}
            for e in out:
                x = by.get(e["id"], {})
                lapsed = e["revoked_at"] is None and e["expires_at"] <= now
                e.update(days_left=x.get("days_left", 0), needs_review=bool(x.get("needs_review")),
                         lapsed=lapsed, status="revoked" if e["revoked_at"] is not None else "lapsed" if lapsed else "in_force")
        except Exception:  # noqa: BLE001 - an older core: no review flag, the list itself still shows
            for e in out:
                e.update(days_left=None, needs_review=False, lapsed=False,
                         status="revoked" if e["revoked_at"] is not None else "in_force")
    return out
