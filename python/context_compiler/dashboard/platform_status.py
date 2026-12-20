"""GET /api/platform/status: the platform's own state in four SEPARATE answers (proxy, policy, recording), reduced from the
proxy's /__cc_status to booleans, ages in seconds and short codes. No names, paths, keys, hosts or counts of people.

The live-event stream (the WebSocket the page holds) is NOT here: the browser knows that itself, and it says nothing about
the proxy. Every state is one of measured | stale | unavailable (the dashboard's status vocabulary), decided here; the
browser only words it. Pure functions: server.py reads the proxy and calls reduce()."""
from __future__ import annotations

from typing import Any, Optional

#: A policy load older than this reads stale (the proxy reloads on change and at least every few minutes).
POLICY_STALE_AFTER_S = 15 * 60
#: A recording backlog older than this reads stale (the outbox normally drains in seconds).
BACKLOG_STALE_AFTER_S = 5 * 60
#: How long the answer is reused by the server (seconds).
CACHE_TTL_S = 15

_IDEM_CODES = {"valid", "valid_dedup_off", "building", "building_elsewhere", "invalid", "owner_denied", "missing", "error"}


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _age(then: Any, now: float) -> Optional[int]:
    t = _num(then)
    return max(0, int(now - t)) if t is not None else None


def unavailable(now: float) -> dict:
    """The answer when the proxy did not answer in time: every part unavailable, nothing guessed."""
    return {"checked_at": int(now), "cache_ttl_s": CACHE_TTL_S,
            "proxy": {"state": "unavailable", "reachable": False, "core_build_match": None, "version_match": None},
            "policy": {"state": "unavailable", "loaded_age_s": None, "rules_loaded": None, "rules_error": None, "load_failures": None},
            "recording": {"state": "unavailable", "outbox": None, "backlog": None, "backlog_age_s": None, "quarantined": None,
                          "idem_index": None, "errors": None},
            "upstreams": None, "telemetry": None, "checkpoint": None, "notices": None,
            "clarity_judge": clarity_unavailable()}


def clarity_unavailable() -> dict:
    return {"state": "unavailable", "configured": None, "paused": None, "paused_until": None, "reason": "", "failures": None,
            "model": "", "timeout_s": None}


def clarity_block(raw: Any) -> dict:
    """The clarity judge's circuit breaker from /__cc_status.clarity_judge. `paused` + `paused_until` (epoch seconds) + `reason`
    (`timeouts` or `unavailable`) say when it will be tried again; a proxy that predates the field, or has prompt scoring
    off, is `unavailable` / not configured (never reads as healthy)."""
    if not isinstance(raw, dict):
        return clarity_unavailable()
    until = _num(raw.get("paused_until"))
    paused = raw.get("paused") is True
    reason = raw.get("reason") if raw.get("reason") in ("timeouts", "unavailable") else ""
    return {"state": "stale" if paused else "measured", "configured": raw.get("configured") is True, "paused": paused,
            "paused_until": int(until) if paused and until is not None else None, "reason": reason if paused else "",
            "failures": int(_num(raw.get("failures")) or 0), "model": str(raw.get("model") or "")[:200],
            "timeout_s": _num(raw.get("timeout_s"))}


def reduce(raw: Optional[dict], now: float) -> dict:
    """The /__cc_status body (or None: no answer) -> the platform answer."""
    if not isinstance(raw, dict):
        return unavailable(now)
    cb = raw.get("core_build") if isinstance(raw.get("core_build"), dict) else {}
    cb_status = cb.get("status")
    core_match = True if cb_status == "match" else False if cb_status in ("stale", "incompatible") else None
    ver = raw.get("version") if isinstance(raw.get("version"), dict) else {}
    ver_match = ver.get("match") if isinstance(ver.get("match"), bool) else None
    proxy = {"state": "measured", "reachable": True, "core_build_match": core_match, "version_match": ver_match}

    ld = raw.get("loader") if isinstance(raw.get("loader"), dict) else None
    rules = raw.get("rules") if isinstance(raw.get("rules"), dict) else {}
    if raw.get("guard_enabled") is False:
        policy = {"state": "unavailable", "loaded_age_s": None, "rules_loaded": None, "rules_error": None, "load_failures": None,
                  "guard_enabled": False}
    elif ld is None:  # a proxy without a settings loader (no database): the rules in force are its start-up ones
        n = _num(rules.get("count"))
        policy = {"state": "measured" if n is not None else "unavailable", "loaded_age_s": None,
                  "rules_loaded": (n > 0) if n is not None else None, "rules_error": bool(rules.get("error")) if "error" in rules else None,
                  "load_failures": None}
    else:
        age = _age(ld.get("loaded_at"), now)
        fails = _num(ld.get("failures"))
        n = _num(rules.get("count"))
        stale = ld.get("stale") is True or (age is not None and age > POLICY_STALE_AFTER_S) or bool(ld.get("last_error"))
        state = "unavailable" if age is None else "stale" if stale else "measured"
        policy = {"state": state, "loaded_age_s": age, "rules_loaded": (n > 0) if n is not None else None,
                  "rules_error": bool(rules.get("error") or ld.get("rules_error")),
                  "load_failures": int(fails) if fails is not None else None}

    rec = raw.get("recording") if isinstance(raw.get("recording"), dict) else None
    if rec is None:
        recording = {"state": "unavailable", "outbox": None, "backlog": None, "backlog_age_s": None, "quarantined": None,
                     "idem_index": None, "errors": None}
    else:
        backlog, bage = _num(rec.get("outbox_backlog")), _num(rec.get("backlog_age_s"))
        idem = rec.get("idem_index")
        quar = _num(rec.get("mandatory_quarantined"))
        errors = bool(rec.get("error")) or bool(quar)
        stale = (bage is not None and bage > BACKLOG_STALE_AFTER_S) or (idem is not None and idem not in ("valid", "valid_dedup_off"))
        recording = {"state": "stale" if stale else "measured", "outbox": rec.get("outbox") if isinstance(rec.get("outbox"), bool) else None,
                     "backlog": int(backlog) if backlog is not None else None, "backlog_age_s": int(bage) if bage is not None else None,
                     "quarantined": int(quar) if quar is not None else None,
                     "idem_index": idem if idem in _IDEM_CODES else None, "errors": errors}
    return {"checked_at": int(now), "cache_ttl_s": CACHE_TTL_S, "proxy": proxy, "policy": policy, "recording": recording,
            **_extras(raw), "clarity_judge": clarity_block(raw.get("clarity_judge"))}


_CIRCUITS = {"closed", "open", "half_open"}


def _extras(raw: dict) -> dict:
    """Additive parts for the Control Tower: upstream circuits (id, enabled, key set, circuit), telemetry export, the
    checkpoint store and the count of proxy notices. Whitelisted scalars only: no host, path, key fingerprint or notice text."""
    up = raw.get("upstreams") if isinstance(raw.get("upstreams"), dict) else None
    if up is None:
        upstreams = None
    else:
        rows = []
        for u in (up.get("upstreams") if isinstance(up.get("upstreams"), list) else [])[:20]:
            if isinstance(u, dict) and isinstance(u.get("id"), str) and len(u["id"]) <= 40:
                rows.append({"id": u["id"], "enabled": u.get("enabled") is not False, "key_configured": u.get("key_configured") is True,
                             "circuit": u.get("circuit") if u.get("circuit") in _CIRCUITS else None})
        upstreams = {"ok": up.get("ok") is True, "rows": rows}
    otel = raw.get("otel") if isinstance(raw.get("otel"), dict) else None
    ready = raw.get("readiness") if isinstance(raw.get("readiness"), dict) else None
    telemetry = None
    if otel is not None or ready is not None:
        telemetry = {"export_enabled": (otel or {}).get("enabled") is True,
                     "export_available": (otel or {}).get("available") is True if otel and otel.get("enabled") else None,
                     "breaker": ready.get("breaker") if ready and ready.get("breaker") in _CIRCUITS else None,
                     "dropped": int(_num(ready.get("dropped")) or 0) if ready else None}
    cp = raw.get("checkpoint") if isinstance(raw.get("checkpoint"), dict) else None
    checkpoint = None
    if cp is not None:
        checkpoint = {"enabled": cp.get("enabled") is True, "dirty": int(_num(cp.get("dirty")) or 0),
                      "flush_errors": int(_num(cp.get("flush_errors")) or 0), "load_errors": int(_num(cp.get("load_errors")) or 0)}
    notices = raw.get("notices")
    return {"upstreams": upstreams, "telemetry": telemetry, "checkpoint": checkpoint,
            "notices": len(notices) if isinstance(notices, list) else None}
