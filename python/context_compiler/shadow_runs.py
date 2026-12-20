"""Sampled shadow runs: re-send a sampled request uncompressed to measure the real saving instead of estimating it.

OFF by default and never turned on by this code. A shadow call is a second provider call that you pay for, so it needs
all of: the flag `CC_SHADOW_RUNS`, the owner's explicit consent (`CC_SHADOW_CONSENT`), the kill switch off
(`CC_SHADOW_KILL`), a sample (`CC_SHADOW_SAMPLE_PCT`, a deterministic draw per request id) and room under the workspace's
daily cap in cents (`CC_SHADOW_CAP_CENTS`). Rust decides (`_core.trust_op("shadow_decide")`, `cc_trust::shadow`) and
fails closed; this module reads the day's spend, takes the lock that serialises the check and the reservation (so
concurrent workers can never pass the cap together), makes the call only AFTER the money is held, settles the actual
cost, records measured versus estimated, and writes an audited `cc_shadow_cap_events` row when a cap or the kill switch
stopped a call. The same pattern as the judges' caps (`judge_engine.py`).

The provider is a parameter (`provider.send(body) -> {"input_tokens", "output_tokens"}`): tests pass a fake, the live
proxy path is NOT wired here (see docs-site/docs/concepts/how-we-count.md for what remains).
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import Any, Optional, Protocol

from context_compiler import _core
from context_compiler import cost_tracker
from context_compiler import instance_settings as iset

logger = logging.getLogger("context_compiler.shadow_runs")

FLAG, CONSENT, KILL, SAMPLE, CAP = ("CC_SHADOW_RUNS", "CC_SHADOW_CONSENT", "CC_SHADOW_KILL", "CC_SHADOW_SAMPLE_PCT",
                                    "CC_SHADOW_CAP_CENTS")


class ShadowProvider(Protocol):
    def send(self, body: dict) -> dict:  # pragma: no cover - protocol
        ...


def op(name: str, payload: dict) -> dict:
    return json.loads(_core.trust_op(name, json.dumps(payload, default=str)))


def settings(environ: Optional[dict] = None) -> dict:
    """The settings in force, read fresh on every call (a flip takes effect on the next request). The kill switch fails
    closed: anything but an explicit off is on."""
    def flag(name: str) -> bool:
        return iset.flag_on(name, environ)
    kill_raw = str(iset.effective(KILL, environ)).strip().lower()
    return {"flag": flag(FLAG), "consent": flag(CONSENT), "kill_switch": kill_raw not in ("off", "0", "false", "no", ""),
            "sample_pct": float(iset.effective(SAMPLE, environ)), "cap_cents": float(iset.effective(CAP, environ))}


def enabled(environ: Optional[dict] = None) -> bool:
    s = settings(environ)
    return bool(s["flag"] and s["consent"] and not s["kill_switch"])


def prices(model: str) -> Optional[tuple]:
    """`(input, output)` dollars per million tokens, or None when the model has no price."""
    p = cost_tracker._lookup(model)
    if p is None:
        return None
    return float(p.get("input", 0)), float(p.get("output", 0))


def resolve_model(conn: Any, ws: str, org_id: str = "") -> Optional[str]:
    """The model a shadow call uses: the workspace's binding of the `shadow` role in MODEL CONNECTIONS (cc-models), else the
    organization's. There is no shadow-model setting; with no binding there is no shadow call."""
    from context_compiler import models_store as ms
    for kind, sid in (("workspace", ws), ("org", org_id)):
        if not sid:
            continue
        b = ms.get_binding(conn, kind, sid, "shadow")
        if b and b.get("model"):
            return str(b["model"])
    return None


def _day(now: datetime) -> date:
    return now.astimezone(timezone.utc).date()


def _spent(conn: Any, ws: str, day: date) -> tuple:
    r = conn.execute("SELECT COALESCE(settled_usd, 0), COALESCE(reserved_usd, 0) FROM cc_shadow_spend_day "
                     "WHERE workspace_id = %s AND day = %s", (ws, day)).fetchone()
    return (float(r[0]), float(r[1])) if r else (0.0, 0.0)


def reserve(conn: Any, ws: str, request_id: str, model: str, uncompressed_tokens: int, max_output_tokens: int,
            now: datetime, environ: Optional[dict] = None) -> dict:
    """Rust's decision for one candidate request and, when it allows, the money held for it. One advisory lock per
    workspace serialises the check and the write. A denial that is a cap (or the kill switch) writes the audited row.
    Returns `{allow, code, request_usd}`; the caller commits."""
    s = settings(environ)
    pr = prices(model)
    est = op("shadow_estimate", {"input_tokens": max(0, int(uncompressed_tokens)), "max_output_tokens": max(0, int(max_output_tokens)),
                                 "price_in_per_mtok": pr[0] if pr else None, "price_out_per_mtok": pr[1] if pr else None})
    usd = float(est["usd"]) if est.get("known") else 0.0
    day = _day(now)
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("shadow-spend/" + ws,))
        spent, reserved = _spent(conn, ws, day)
        d = op("shadow_decide", {"flag": s["flag"], "consent": s["consent"], "kill_switch": s["kill_switch"],
                                 "sample_pct": s["sample_pct"], "request_id": request_id, "price_known": bool(est.get("known")),
                                 "request_usd": usd, "spent_usd": spent, "reserved_usd": reserved, "cap_cents": s["cap_cents"]})
        if d["allow"]:
            conn.execute("INSERT INTO cc_shadow_spend_day (workspace_id, day, reserved_usd) VALUES (%s,%s,%s) "
                         "ON CONFLICT (workspace_id, day) DO UPDATE SET reserved_usd = cc_shadow_spend_day.reserved_usd + EXCLUDED.reserved_usd",
                         (ws, day, usd))
        elif d.get("audit_cap_reached") or d["code"] == "kill_switch":
            conn.execute("INSERT INTO cc_shadow_cap_events (workspace_id, day, code, spent_usd, cap_usd) VALUES (%s,%s,%s,%s,%s) "
                         "ON CONFLICT DO NOTHING", (ws, day, d["code"], spent + reserved, s["cap_cents"] / 100.0))
    return {**d, "request_usd": usd}


def _settle(conn: Any, ws: str, day: date, held: float, actual: float) -> None:
    conn.execute("UPDATE cc_shadow_spend_day SET reserved_usd = GREATEST(0, reserved_usd - %s), settled_usd = settled_usd + %s "
                 "WHERE workspace_id = %s AND day = %s", (held, actual, ws, day))


def maybe_shadow(conn: Any, ws: str, provider: ShadowProvider, *, request_id: str, run_id: Optional[str], request_model: str = "",
                 body: dict, actual_input_tokens: int, estimated_saved_tokens: int, now: Optional[datetime] = None,
                 environ: Optional[dict] = None, shadow_model: Optional[str] = None, org_id: str = "") -> dict:
    """The whole path for one sampled request. `body` is the UNCOMPRESSED request; `actual_input_tokens` what the provider
    billed for the compressed one the user's call really sent; `estimated_saved_tokens` what the compressor claimed.
    Returns `{state, code, ...}`: `skipped` (with Rust's code, no call made), `error` (the call failed; the held money is
    released) or `done` (with the measurement). Commits its own steps; the caller's transaction must be clean."""
    now = now or datetime.now(timezone.utc)
    model = shadow_model or resolve_model(conn, ws, org_id)  # the bound model, not the request's
    if not model:
        return {"state": "skipped", "code": "no_model_binding"}
    body = {**body, "model": model} if isinstance(body, dict) else body
    max_out = int(body.get("max_tokens") or 1024) if isinstance(body, dict) else 1024
    d = reserve(conn, ws, request_id, model, int(actual_input_tokens) + int(estimated_saved_tokens), max_out, now, environ)
    conn.commit()  # the held money is visible to every other worker BEFORE the provider is called
    if not d["allow"]:
        return {"state": "skipped", "code": d["code"]}
    day, held = _day(now), float(d["request_usd"])
    try:
        reply = provider.send(body)
        shadow_in, shadow_out = int(reply["input_tokens"]), int(reply.get("output_tokens") or 0)
    except Exception as e:  # noqa: BLE001 - a failed shadow call must never reach the user's request
        logger.warning("shadow call failed: %s", type(e).__name__)
        _settle(conn, ws, day, held, 0.0)
        conn.commit()
        return {"state": "error", "code": type(e).__name__}
    pr = prices(model) or (0.0, 0.0)
    cost = op("shadow_estimate", {"input_tokens": shadow_in, "max_output_tokens": shadow_out,
                                  "price_in_per_mtok": pr[0], "price_out_per_mtok": pr[1]}).get("usd") or 0.0
    m = op("shadow_measure", {"actual_input_tokens": int(actual_input_tokens), "shadow_input_tokens": shadow_in,
                              "estimated_saved_tokens": int(estimated_saved_tokens), "price_in_per_mtok": pr[0]})
    _settle(conn, ws, day, held, float(cost))
    conn.execute("INSERT INTO cc_shadow_runs (workspace_id, request_id, run_id, model, actual_input_tokens, shadow_input_tokens, "
                 "estimated_saved_tokens, measured_saved_tokens, verdict, cost_usd) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                 "ON CONFLICT (workspace_id, request_id) DO NOTHING",
                 (ws, request_id, run_id, model[:100], int(actual_input_tokens), shadow_in, int(estimated_saved_tokens),
                  int(m["measured_saved_tokens"]), m["verdict"], float(cost)))
    conn.commit()
    return {"state": "done", "code": "ok", "cost_usd": float(cost), **m}


def summary(conn: Any, ws: str, days: int = 30) -> dict:
    """What the shadow runs measured: how many, the measured versus estimated tokens, and the verdict counts."""
    r = conn.execute("SELECT COUNT(*), COALESCE(SUM(measured_saved_tokens), 0), COALESCE(SUM(estimated_saved_tokens), 0), "
                     "COALESCE(SUM(cost_usd), 0) FROM cc_shadow_runs WHERE workspace_id = %s AND created_at >= NOW() - make_interval(days => %s)",
                     (ws, int(days))).fetchone()
    v = dict(conn.execute("SELECT verdict, COUNT(*) FROM cc_shadow_runs WHERE workspace_id = %s AND created_at >= NOW() - make_interval(days => %s) "
                          "GROUP BY verdict", (ws, int(days))).fetchall())
    return {"runs": int(r[0]), "measured_saved_tokens": int(r[1]), "estimated_saved_tokens": int(r[2]), "cost_usd": float(r[3]), "verdicts": v}
