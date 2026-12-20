"""GET /api/proxy-ops: how the proxy is doing, one outcome per question, never one blended "success" number.

Hardening Task 15 (D5, D10, D13, D14). The sections answer different questions and are not added together:

- `provider`: did the provider answer? The HTTP status of each forwarded request (the `forward` trace step).
- `stream`: did a streamed reply reach its end? `cc_llm_usage.completion` over streamed calls (rows with a NULL completion,
  from before the column or an old core, are counted apart as `unknown` and are in neither side of the rate).
  `success_rate_pct` = complete / (complete + incomplete + failed): `blocked` (the proxy's own policy ended the stream) and
  `client_gone` (the client left) are not provider failures and stay out of the denominator.
- `policy`: what the proxy's own rules stopped. A block is enforcement working, reported on its own, never a failure.
- `delivery`: the client side, streams the client dropped.
- `usage`: how far the recorded token numbers can be trusted (`usage_basis`); `estimated` figures are the proxy's own
  estimate and are labelled so.
- `recording` and `replicas`: process facts, not per-request: the proxy's outbox and the replica registry. They cannot be
  cut by client or workspace, so a workspace-scoped view gets `null` (shown as an em dash), never a guess.

Every rate is `None` when its denominator is 0 ("unknown", shown as an em dash), never 0 %. The `by_client` list
partitions the recorded calls: its rows add up to `totals.calls`.
"""
from __future__ import annotations

from typing import Any, Optional

COMPLETIONS = ("complete", "incomplete", "failed", "blocked", "client_gone")
USAGE_BASES = ("measured", "partial", "estimated", "missing")

#: Per (client, completion, termination, usage basis, estimated flag): the recorded calls of the window. `{cond}` holds
#: the window, relay, client and workspace predicates, all on alias `m`; the client is the run's (`cc_runs.client`),
#: '' for no run or an orphan run.
CALLS_SQL = """SELECT COALESCE(r.client, ''), m.completion, m.termination, m.usage_basis, COALESCE(m.estimated, FALSE),
       COUNT(*)
FROM cc_llm_usage m LEFT JOIN cc_runs r ON r.run_id = m.run_id
WHERE {cond} GROUP BY 1, 2, 3, 4, 5"""
LATENCY_SQL = """SELECT COUNT(m.latency_ms), percentile_cont(0.5) WITHIN GROUP (ORDER BY m.latency_ms),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY m.latency_ms)
FROM cc_llm_usage m WHERE {cond} AND m.latency_ms IS NOT NULL"""

#: The forwarded requests' provider status: one row per request (a retried request has one forward step per try).
STATUS_SQL = """SELECT {status}, action, COUNT(DISTINCT request_id) FROM cc_trace_steps
WHERE component = 'forward' AND created_at >= %(since)s{run} GROUP BY 1, 2"""
TIMING_SQL = """SELECT COUNT(*),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8)
FROM cc_trace_steps WHERE component = 'forward' AND created_at >= %(since)s
  AND detail->'timing' ? 'upstream_ttfb_ms'{run}"""
#: Requests a rule of the proxy stopped before or while forwarding (a trace step with action `blocked`).
BLOCKED_SQL = """SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps
WHERE created_at >= %(since)s AND action = 'blocked'{run}"""


def _rate(num: int, den: int) -> Optional[float]:
    return round(num / den * 100, 2) if den else None


def _ms(v) -> Optional[float]:
    return None if v is None else round(float(v), 1)


def shape(range_id: str, calls: list, status_rows: list, timing, latency, blocked_requests: int,
          recording: Optional[dict], replicas: Optional[dict], clients_scope: Optional[list],
          notes: Optional[list] = None) -> dict:
    """The response from the rows the database returned. `calls`: CALLS_SQL rows; `status_rows`: STATUS_SQL rows;
    `timing`: TIMING_SQL row; `latency`: LATENCY_SQL row."""
    by_completion = dict.fromkeys(COMPLETIONS, 0)
    unknown_completion = 0  # a NULL completion: not a stream, or recorded before the column / by an old core
    by_term: dict = {}
    basis = dict.fromkeys(USAGE_BASES, 0)
    basis_unknown = est_flag = total = 0
    per_client: dict = {}
    for client, completion, termination, ubasis, estimated, n in calls:
        n = int(n)
        total += n
        c = per_client.setdefault(client, {"client": client, "calls": 0, **{k: 0 for k in COMPLETIONS}, "unknown": 0})
        c["calls"] += n
        if completion in by_completion:
            by_completion[completion] += n
            c[completion] += n
            key = (completion, termination or "")
            by_term[key] = by_term.get(key, 0) + n
        else:
            unknown_completion += n
            c["unknown"] += n
        if ubasis in basis:
            basis[ubasis] += n
        else:
            basis_unknown += n
        if estimated:
            est_flag += n
    complete, incomplete, failed = (by_completion[k] for k in ("complete", "incomplete", "failed"))
    streamed = sum(by_completion.values())

    ptotal = pfail = unreachable = limited = server = client_err = 0
    for status, action, n in status_rows:
        n = int(n)
        ptotal += n
        if action == "error":
            unreachable += n
            pfail += n
        elif status is not None and int(status) >= 400:
            pfail += n
            if int(status) == 429:
                limited += n
            elif int(status) >= 500:
                server += n
            else:
                client_err += n
    warm = timing if timing and timing[0] else None
    lat = latency if latency and latency[0] else None

    return {
        "range": range_id,
        "clients": None if clients_scope is None else list(clients_scope),
        "totals": {"calls": total},
        "provider": {
            "basis": "HTTP status of each forwarded request",
            "requests": ptotal, "ok": ptotal - pfail, "failed": pfail, "unreachable": unreachable,
            "rate_limited": limited, "server_errors": server, "client_errors": client_err,
            "ok_pct": _rate(ptotal - pfail, ptotal), "rate_limited_pct": _rate(limited, ptotal),
            "server_error_pct": _rate(server, ptotal),
            "upstream_ttfb_p50_ms": None if warm is None else _ms(warm[1]),
            "upstream_ttfb_p95_ms": None if warm is None else _ms(warm[2]),
            "reply_latency_p50_ms": None if lat is None else _ms(lat[1]),
            "reply_latency_p95_ms": None if lat is None else _ms(lat[2]),
        },
        "stream": {
            "basis": "cc_llm_usage.completion over streamed calls",
            "streamed": streamed, **by_completion,
            "success_rate_pct": _rate(complete, complete + incomplete + failed),
            "unknown": unknown_completion,
            "by_termination": [{"completion": k[0], "termination": k[1], "calls": v}
                               for k, v in sorted(by_term.items(), key=lambda kv: (-kv[1], kv[0]))],
        },
        "policy": {
            "basis": "blocked is enforcement, not failure",
            "blocked_streams": by_completion["blocked"], "blocked_requests": int(blocked_requests),
        },
        "delivery": {"basis": "streams only", "client_gone": by_completion["client_gone"],
                     "client_gone_pct": _rate(by_completion["client_gone"], streamed)},
        "usage": {
            "basis": "cc_llm_usage.usage_basis", **basis, "unknown": basis_unknown,
            "estimated_rows": est_flag,
            "measured_pct": _rate(basis["measured"], total - basis_unknown),
        },
        "recording": recording,
        "replicas": replicas,
        "by_client": sorted(per_client.values(), key=lambda c: (-c["calls"], c["client"])),
        "notes": list(notes or []),
    }


def replica_summary(dp: Optional[dict]) -> Optional[dict]:
    """Counts from `workspace_store.dataplane_replicas`: replica names and numbers only, no secrets."""
    if not isinstance(dp, dict):
        return None
    reps = [r for r in dp.get("replicas") or () if isinstance(r, dict)]
    live = [r for r in reps if r.get("live")]
    ages = [r.get("heartbeat_age_s") for r in live if r.get("heartbeat_age_s") is not None]
    return {"registered": len(reps), "live": len(live), "not_ready": sum(1 for r in live if not r.get("ready")),
            "key_mismatch": sum(1 for r in live if r.get("key_mismatch")),
            "oldest_heartbeat_age_s": max(ages) if ages else None,
            "replicas": [{"replica_id": r.get("replica_id"), "kind": r.get("kind"), "live": bool(r.get("live")),
                          "ready": bool(r.get("ready")), "heartbeat_age_s": r.get("heartbeat_age_s")} for r in reps[:20]]}


def recording_summary(status: Optional[dict]) -> Optional[dict]:
    """The proxy's /__cc_status.recording, numbers only; None when the proxy cannot be reached or predates it."""
    if not isinstance(status, dict):
        return None
    out: dict[str, Any] = {}
    for k in ("outbox_backlog", "backlog_age_s", "optional_dropped", "mandatory_quarantined"):
        v = status.get(k)
        out[k] = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    out["outbox"] = status.get("outbox") if isinstance(status.get("outbox"), bool) else None
    out["locked_by_other"] = status.get("outbox_locked_by_other") if isinstance(
        status.get("outbox_locked_by_other"), bool) else None
    return out
