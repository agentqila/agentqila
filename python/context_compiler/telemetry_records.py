"""Export records (spec Phases A/C), built in Rust (cc_telemetry::records) from facts this module reads off the
trace. build_records turns a finished request (TraceRecorder, its cc_trace_steps rows, its usage row and its tool
decisions) into {"spans", "metrics", "logs"} whose attributes all passed the export guard; firing_records does the
same for a batch of guard firings. The OTel exporter (otel.py) only maps them onto the SDK, so these records are
exactly what can leave.

The exporter interface (RecordingExporter here; the OTel exporter later) is two methods:
`record(trace, rows, usage_row, decisions)` and `record_firings(firings, ctx)`. They are called from two threads, the
TraceWriter thread (`record`) and the RuleActionRunner worker (`record_firings`, through the proxy's
`_export_firings`), possibly at the same time. An exporter must therefore be thread-safe, and must not block on I/O:
hand the records to the SDK's batching processor or a bounded queue of its own and return.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _int(v: Any) -> int:
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


def _float(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _detail(row: dict) -> dict:
    raw = row.get("detail")
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except (TypeError, ValueError):
        return {}


def _step(r: dict) -> dict:
    d = _detail(r)
    packets = d.get("packets")
    items = (sum(1 for p in packets if isinstance(p, dict) and p.get("action") == r.get("action"))
             if isinstance(packets, list) else 0)
    err = d.get("error")
    return {"component": str(r.get("component") or ""), "action": str(r.get("action") or ""),
            "decision": str(r.get("decision") or ""), "error_type": err if isinstance(err, str) else None,
            "secret_items": items or None, "tokens_before": _int(r.get("tokens_before")),
            "tokens_after": _int(r.get("tokens_after")), "duration_ms": _float(r.get("duration_ms"))}


def _decision(d: dict) -> dict:
    gap = d.get("gap_ms")
    return {"tool": str(d.get("tool") or ""), "command_class": str(d.get("command_class") or ""),
            "outcome": str(d.get("outcome") or ""), "interrupted": bool(d.get("interrupted")),
            "gap_ms": int(gap) if isinstance(gap, (int, float)) and not isinstance(gap, bool) else None,
            "client_version": str(d.get("client_version") or "")}


def request_facts(trace: Any, rows: Any, usage_row: Any, decisions: Any) -> dict:
    """The facts cc_telemetry::records::RequestFacts reads, as plain data. Never raises on odd values."""
    from context_compiler.llm_usage import row_cost
    from context_compiler.trace import compression_of
    policy = trace.policy if isinstance(getattr(trace, "policy", None), dict) else {}
    u = usage_row if isinstance(usage_row, dict) else None
    model = str((u or {}).get("model") or getattr(trace, "model", "") or "")
    usage = {k: _int(u.get(k)) for k in _TOKENS} if u else None
    cost = row_cost({**u, "model": model}) if u else None  # None: unpriced (plan 2026-11-08), never the default
    flags = getattr(trace, "timing_flags", None) or {}
    turn = getattr(trace, "turn_seq", None)
    return {"client": str(policy.get("client") or "unknown"), "provider": str(policy.get("provider") or "generic"),
            "model": model, "started_at": _float(getattr(trace, "started_at", 0.0)),
            "marks": {k: _float(v) for k, v in (trace.marks() if hasattr(trace, "marks") else {}).items()},
            "streamed": bool(flags["streamed"]) if "streamed" in flags else None,
            "run_id": str(trace.run_id) if getattr(trace, "run_id", None) else None,
            "request_id": str(trace.request_id) if getattr(trace, "request_id", None) else None,
            "conversation_id": str(getattr(trace, "conversation_id", "") or "") or None,
            "turn_seq": turn if isinstance(turn, int) and not isinstance(turn, bool) else None,
            "steps": [_step(r) for r in rows or () if isinstance(r, dict)], "usage": usage, "cost_usd": cost,
            "tokens_saved": _int(compression_of(trace)["tokens_saved"]),
            "decisions": [_decision(d) for d in decisions or () if isinstance(d, dict)]}


def _now_ms() -> int:
    return int(time.time() * 1000)


def build_records(trace: Any, rows: Any, usage_row: Any, decisions: Any, guard: Any,
                  workspace: Optional[str] = None) -> dict:
    """Records of one finished request. With a `workspace` the guard applies that workspace's telemetry schema profile
    (client from the facts, user = the request's principal when the proxy identified one); without, today's filter."""
    facts = request_facts(trace, rows, usage_row, decisions)
    if workspace is None:
        return guard.build_request(facts)
    ident = getattr(trace, "identity", None)
    ident = ident if isinstance(ident, dict) else {}
    ws = str(ident.get("workspace") or workspace)
    user = ident.get("principal")
    return guard.build_request(facts, ws, str(user) if user else None, _now_ms())


def firing_records(firings: Any, ctx: Optional[dict], guard: Any, at: Optional[float] = None) -> dict:
    """Records of one batch of guard firings (engine dicts); ctx carries run_id / request_id (pseudonymized)."""
    ctx = ctx or {}
    ids = {"cc.run.id": ctx.get("run_id") or None, "cc.request.id": ctx.get("request_id") or None}
    fs = [f for f in firings or () if isinstance(f, dict)]
    when = time.time() if at is None else float(at)
    if not ctx.get("workspace"):  # no scope: today's filter
        return guard.build_firings(fs, when, ids)
    user, client = ctx.get("principal"), ctx.get("client")
    return guard.build_firings(fs, when, ids, str(ctx["workspace"]), str(client) if client else None,
                               str(user) if user else None, _now_ms())


class RecordingExporter:
    """An exporter that keeps the records instead of sending them (tests; a dry run of what would leave)."""

    def __init__(self, guard: Any):
        self.guard = guard
        self.requests: list = []
        self.firings: list = []

    @property
    def records(self) -> list:
        return self.requests + self.firings

    def record(self, trace: Any, rows: Any, usage_row: Any, decisions: Any) -> None:
        self.requests.append(build_records(trace, rows, usage_row, decisions, self.guard))

    def record_firings(self, firings: Any, ctx: Optional[dict] = None) -> None:
        self.firings.append(firing_records(firings, ctx, self.guard))
