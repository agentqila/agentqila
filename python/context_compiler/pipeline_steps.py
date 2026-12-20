"""Trace steps for the proxy stages that had none: run / turn linking, guard rule actions, auto cache, tool calls in
the reply, and the recording stages (where this request's data is written).

Rows are kept few: run / turn and tool calls ride in an existing row's detail (TraceRecorder.sub: the provider_policy
and response_scan rows), the six recording stages share one `recording` row, rule actions write a row only when a
rule acted, and a stage that is off by config writes nothing (the graph shows it off from trace.STAGE_SWITCHES).

Every helper records counts and short notes only, never content, and never raises into the request: the proxy wraps
each call in its fail-open `_trace_safe`. The one decision made here is made in Rust (auto cache:
cc-policy::auto_cache through `_core.auto_cache_plan`); this module records it, prices it and, in apply mode,
applies the plan.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from context_compiler.provider_policy import policy_on


# ── run / turn (rides in the provider_policy row) ──

def run_step(trace: Any, ctx: Any) -> None:
    """How the request was linked to its run (RunIdentity.resolve). Reads only."""
    if ctx is None:
        return
    n = int(getattr(ctx, "turn_seq", 0) or 0)
    if not getattr(ctx, "counted", True):
        what = "linked, not counted (count_tokens)"
    elif getattr(ctx, "retry", False):
        what = f"turn {n}: retry of the turn prompt"
    elif getattr(ctx, "new_turn", False):
        what = f"turn {n}: new turn"
    else:
        what = f"turn {n}: loop request"
    if getattr(ctx, "parent_run_id", None):
        what = "subagent run, " + what
    trace.sub("run_tracker", "passed", n, what)


# ── guard rule actions ──

def _has_step(trace: Any, component: str) -> bool:
    return any(s[0] == component for s in getattr(trace, "_steps", ()) or ())


def rule_actions_step(trace: Any, decision: Any) -> None:
    """A row for host actions the rules queued (notify, record, tag) on a request whose rules changed nothing on it
    (edits and throttles record their own rule_actions rows). Nothing fired or nothing queued: no row (the graph
    counts rule actions as having run wherever the runaway guard ran)."""
    if decision is None or _has_step(trace, "rule_actions"):
        return
    firings = list(getattr(decision, "firings", None) or ())
    actions: dict = {}
    for a in getattr(decision, "actions", None) or ():
        name = str((a or {}).get("action") or "action") if isinstance(a, dict) else "action"
        actions[name] = actions.get(name, 0) + 1
    if not firings or not actions:
        return
    enforced = sum(1 for f in firings if isinstance(f, dict) and f.get("mode") == "enforce")
    trace.step("rule_actions", "applied",
               f"{len(firings)} rule firing(s), {enforced} enforced; queued: "
               + ", ".join(f"{k} ×{v}" for k, v in sorted(actions.items())),
               detail={"firings": len(firings), "actions": actions})


# ── debug mode hold ──

def debug_hold_step(trace: Any, step: Any) -> None:
    """The `debug_hold` row cc-debug made for a request a debugger held or refused (how long, how it ended). The step
    is built in Rust (ids, numbers and codes only); this records it. No step, no row."""
    if not isinstance(step, dict) or step.get("component") != "debug_hold":
        return
    trace.step("debug_hold", str(step.get("action") or "applied"), str(step.get("decision") or "")[:200],
               duration_ms=float(step.get("duration_ms") or 0.0), detail=step.get("detail") if isinstance(step.get("detail"), dict) else None)


# ── auto cache ──

AUTO_CACHE_MODES = ("advisory", "apply", "off")
_PLANNER: Any = None  # _core.auto_cache_plan, False once found missing (checked once per process)


def _planner():
    global _PLANNER
    if _PLANNER is None:
        try:
            from context_compiler._core import auto_cache_plan
            _PLANNER = auto_cache_plan
        except Exception:
            _PLANNER = False
    return _PLANNER or None


def auto_cache_mode(policy: Optional[dict]) -> str:
    """The policy's auto cache mode: advisory, apply or off (an older policy dict: on means advisory)."""
    p = policy if isinstance(policy, dict) else {}
    m = (p.get("modes") or {}).get("auto_cache") if isinstance(p.get("modes"), dict) else None
    if m in AUTO_CACHE_MODES:
        return m
    return "advisory" if policy_on(policy, "auto_cache") else "off"


def _marker() -> dict:
    return {"type": "ephemeral"}


def apply_cache_plan(data: dict, breakpoints: list) -> int:
    """Add the plan's cache_control markers to the parsed body in place; returns how many were added. A string
    system prompt or message content becomes one text block carrying the marker (the same prompt)."""
    added = 0
    for bp in breakpoints:
        kind, i, j = bp.get("kind"), bp.get("index"), bp.get("block")
        if kind == "tools":
            data["tools"][i]["cache_control"] = _marker()
        elif kind == "system":
            if i is None:
                data["system"] = [{"type": "text", "text": data["system"], "cache_control": _marker()}]
            else:
                data["system"][i]["cache_control"] = _marker()
        elif kind == "message":
            msg = data["messages"][i]
            if j is None:
                msg["content"] = [{"type": "text", "text": msg["content"], "cache_control": _marker()}]
            else:
                msg["content"][j]["cache_control"] = _marker()
        else:
            continue
        added += 1
    return added


def cache_saving_per_turn(model: str, read_tokens: int, write_tokens: int) -> float:
    """Estimated USD saved on each later turn once the cache is warm, at the model's prices (llm_usage): the prefix
    read from cache instead of sent as input, less the write premium on the turn's new content."""
    from context_compiler.llm_usage import cost_parts
    read = max(int(read_tokens or 0), 0)
    write = max(min(int(write_tokens or 0), read), 0)
    as_input = cost_parts(model, read, 0)["input"]
    as_read = cost_parts(model, 0, 0, cache_read=read)["cache_read"]
    premium = cost_parts(model, 0, 0, cache_write=write)["cache_write"] - cost_parts(model, write, 0)["input"]
    return as_input - as_read - premium


def auto_cache_step(trace: Any, policy: Optional[dict], body: bytes, model: str, is_messages: bool) -> bytes:
    """Auto cache for one request about to be forwarded: returns the bytes to send and records the auto_cache step.
    Off by policy: no row. Advisory (the default): the plan and its estimated saving, the request unchanged. Apply:
    the breakpoints are added. The placement is cc-policy's (Rust)."""
    t0 = time.perf_counter()
    mode = auto_cache_mode(policy)
    if mode == "off":
        return body
    if not is_messages:
        trace.step("auto_cache", "skipped", "not a Messages call", detail={"mode": mode})
        return body
    plan_fn = _planner()
    if plan_fn is None:
        trace.step("auto_cache", "skipped", "extension too old (rebuild the Rust extension)", detail={"mode": mode})
        return body
    plan = json.loads(plan_fn(body.decode("utf-8", "surrogatepass"), model or "", mode))
    detail = {"mode": mode, **{k: plan.get(k) for k in ("min_tokens", "prefix_tokens", "client_markers",
                                                        "est_read_tokens", "est_write_tokens")}}
    ms = lambda: (time.perf_counter() - t0) * 1000  # noqa: E731
    if plan.get("action") != "applied" or not plan.get("breakpoints"):
        trace.step("auto_cache", "skipped", f"{mode}: {plan.get('reason') or 'no breakpoint'}", duration_ms=ms(),
                   detail=detail)
        return body
    n = len(plan["breakpoints"])
    read, write = int(plan.get("est_read_tokens") or 0), int(plan.get("est_write_tokens") or 0)
    usd = cache_saving_per_turn(model or "", read, write)
    detail.update(breakpoints=plan["breakpoints"], est_usd_saved_per_turn=round(usd, 6))
    estimate = f"est. prefix read ≈{read:,} tok/turn after turn 1, ≈${usd:.4f} saved/turn"
    if mode != "apply":
        trace.step("auto_cache", "passed", f"advisory: would add {n} breakpoint(s); {estimate}", duration_ms=ms(),
                   detail=detail)
        return body
    data = json.loads(body)
    apply_cache_plan(data, plan["breakpoints"])
    new = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    trace.step("auto_cache", "applied", f"apply: added {n} breakpoint(s) ({plan.get('reason')}); {estimate}",
               duration_ms=ms(), detail=detail)
    return new


# ── compile checkpoint (C3 R3 cache recovery, CR21) ──

#: The checkpoint's process counters, in `_core.checkpoint_counters()` order.
CHECKPOINT_COUNTS = ("restored", "pinned", "mismatched", "errors")


def checkpoint_counters() -> Optional[tuple]:
    """The open checkpoint's process counters (atomic loads, never a lock a flush holds), None without one."""
    try:
        from context_compiler._core import checkpoint_counters as counters
        out = counters()
        return tuple(int(x) for x in out) if out else None
    except Exception:
        return None


def checkpoint_step(trace: Any, checkpoint: Any, cold: str, before: Optional[tuple], after: Optional[tuple]) -> None:
    """This request's checkpoint outcome: `restored n / pinned n / mismatched n` (the counters' difference across
    the request's compression, which runs under the proxy's compression lock), or `cold: <reason>` when its items
    took no checkpoint. Counts and codes only. Switched off (CC_PROXY_CHECKPOINT=0): no row."""
    if checkpoint is None:
        return
    if not getattr(checkpoint, "enabled", False):
        off = str(getattr(checkpoint, "off_reason", "") or "off")
        if off != "disabled":
            trace.step("checkpoint", "skipped", f"cold: {off}", detail={"cold": off})
        return
    if cold:
        trace.step("checkpoint", "skipped", f"cold: {cold}", detail={"cold": cold})
        return
    zero = (0,) * len(CHECKPOINT_COUNTS)
    counts = {k: max(0, a - b) for k, b, a in zip(CHECKPOINT_COUNTS, before or zero, after or zero)}
    decision = " / ".join(f"{k} {counts[k]}" for k in ("restored", "pinned", "mismatched"))
    if counts["errors"]:
        decision += f" / errors {counts['errors']}"
    trace.step("checkpoint", "applied" if counts["restored"] else "passed", decision, detail=counts)


# ── tool calls in the reply (ride in the response_scan row) ──

def count_tool_uses(content: Any) -> tuple:
    """(tool_use blocks, Task/Agent subagent spawns) in a reply's content list."""
    uses = spawns = 0
    for b in content or ():
        if isinstance(b, dict) and b.get("type") == "tool_use":
            uses += 1
            spawns += b.get("name") in ("Task", "Agent")
    return uses, spawns


def tool_calls_step(trace: Any, uses: int, spawns: int, guarded: bool) -> None:
    """The reply's tool calls, counted. Reads only."""
    if not uses:
        trace.sub("tool_calls", "passed", 0, "no tool calls")
        return
    note = f"{uses} tool call(s) issued"
    if spawns:
        note += f", {spawns} subagent spawn(s) linked"
    note += "; fed to the guard's loop check" if guarded else "; guard off or request not linked to a run"
    trace.sub("tool_calls", "passed", uses, note)


# ── recording (one row: `recording`, a sub-stage per place data is written) ──

def recording_steps(trace: Any, *, writer: Any, store_content: bool, content_protection: Optional[str],
                    debug_log: bool, live_feed: bool, cbe_available: bool) -> None:
    """Where this request's data goes. States: queued (handed to a background writer; its failures are counted in
    /__cc_status), written (on disk now), skipped (nothing to write), error. A stage that is off by config gets no
    entry; with all six off there is no row."""
    content = list(getattr(trace, "content", None) or ())
    recorded = sum(1 for r in content if getattr(r, "recorded", False))
    stored = sum(1 for r in content if getattr(r, "stored", False))
    stores = bool(writer is not None and getattr(writer, "stores", False))
    exporter = writer is not None and getattr(writer, "exporter", None) is not None
    states: list = []

    def sub(stage, state, count, note):
        trace.sub(stage, state, count, note)
        states.append((stage, state))

    if stores:
        cbe = (getattr(trace, "recorded", None) or {}).get("cbe")
        if not cbe_available:
            sub("cbe_eval", "skipped", 0, "CBE unavailable (Rust extension)")
        elif cbe == "queued":
            sub("cbe_eval", "queued", 1, "reply for evaluation")
        else:
            sub("cbe_eval", "skipped", 0, str(cbe or "no reply text"))

    if store_content:
        failed = max(recorded - stored, 0)
        if failed:
            sub("content_store", "error", failed, f"{failed} content pair(s) not stored (storage gate failed)")
        elif stored:
            sub("content_store", "queued", stored, f"{stored} content pair(s) ({content_protection or 'redacted'})")
        else:
            sub("content_store", "skipped", 0, "nothing new (resent history is not stored again)")

    if debug_log:
        if content:
            sub("debug_log", "written", len(content), f"{len(content)} entries (redacted)")
        else:
            sub("debug_log", "skipped", 0, "nothing compressed")

    if stores:
        parts = ["trace steps"]
        run = getattr(trace, "run", None)
        if run is not None and getattr(run, "counted", True):
            parts.append("run delta")
        n_dec = len(getattr(trace, "tool_decisions", None) or ())
        if n_dec:
            parts.append(f"{n_dec} tool decision(s)")
        if getattr(trace, "usage_row", None):
            parts.append("usage row")
        if recorded:
            parts.append(f"{recorded} packet(s)")
        sub("runs_db", "queued", recorded, ", ".join(parts))

    if exporter:
        n_dec = len(getattr(trace, "tool_decisions", None) or ())
        sub("otel_export", "queued", 1, "request record" + (f", {n_dec} tool decision(s)" if n_dec else ""))

    if live_feed:
        if recorded:
            sub("live_feed", "queued", recorded, f"{recorded} packet(s) for the dashboard")
        else:
            sub("live_feed", "skipped", 0, "nothing new to push")

    if not states:
        return
    by: dict = {}
    for stage, state in states:
        by.setdefault(state, []).append(stage)
    action = "error" if "error" in by else "applied" if ("queued" in by or "written" in by) else "skipped"
    trace.step("recording", action, "; ".join(f"{st}: {', '.join(v)}" for st, v in by.items()))


# ── stale-result truncation (CC_STALE_TRUNCATE; the decision is Rust's: cc-rules stale.rs) ──

STALE_BLOCK_CODE = "stale_truncate_risk"
STALE_BLOCK_MESSAGE = "AgentQila: stale_truncate_risk: stale-result truncation could not be applied safely"
#: risk word of a step -> trace action (a warn-mode risk is a warning, a block-mode risk blocks)
STALE_MONTH_ALERTS = {"month_80pct": "80% of the monthly stale-truncation extra-cost cap is used",
                      "month_cap_reached": "the monthly stale-truncation extra-cost cap is reached; new cuts are off until next month"}


def stale_settings(env: Any) -> dict:
    """The stale truncation switches from the environment (read once): CC_STALE_TRUNCATE off|shadow|on (default off),
    CC_STALE_TRUNCATE_ON_RISK warn|block (default warn). The thresholds and the per-request / monthly extra-cost caps
    are the core's compression configuration (`cc_compiler::config`: env names unchanged, validated, defaults on a
    refused value); this only passes the environment through. Words are parsed in Rust; anything unknown is off / warn."""
    from context_compiler import _core
    mode = str(env.get("CC_STALE_TRUNCATE", "")).strip().lower()
    mode = mode if mode in ("shadow", "on") else "off"
    risk = "block" if str(env.get("CC_STALE_TRUNCATE_ON_RISK", "")).strip().lower() == "block" else "warn"
    v = json.loads(_core.compression_config_parse({str(k): str(x) for k, x in dict(env).items()},
                                                  str(env.get("CC_COMPRESSION_CONFIG", "")) or None))["values"]
    return {"mode": mode, "on_risk": risk, "month_cap_usd": v["stale_month_extra_usd"],
            "config": {"threshold_bytes": int(v["stale_threshold_bytes"]), "keep_bytes": int(v["stale_keep_bytes"]),
                       "recent_turns": int(v["stale_recent_turns"]), "horizon_turns": int(v["stale_horizon_turns"]),
                       "min_saved_tokens": int(v["stale_min_saved_tokens"]),
                       "max_extra_usd": v["stale_max_extra_usd"]}}


def make_stale_truncator() -> Any:
    from context_compiler import _core
    return _core.StaleTruncator()


def apply_stale_ops(data: dict, ops: list) -> None:
    """Apply the Rust step's ops to the request dict in place (tool_result: set content; tool_use_input: set the
    string fields). Raises on a position that does not exist (the caller then forwards the original bytes)."""
    msgs = data["messages"]
    for op in ops:
        block = msgs[op["message"]]["content"][op["block"]]
        if op["kind"] == "tool_result":
            block["content"] = op["text"]
        else:
            block["input"].update(op["fields"])


def _stale_detail(rep: dict) -> dict:
    gate = rep.get("gate") or {}
    d = {"mode": rep.get("mode"), "reason": rep.get("reason"), "risk": rep.get("risk"), "cache": rep.get("cache"),
         "candidates": rep.get("candidates", 0), "cuts": len(rep.get("cuts") or ()),
         "replays": sum(1 for c in rep.get("cuts") or () if c.get("replay")),
         "bytes_before": rep.get("bytes_before", 0), "bytes_after": rep.get("bytes_after", 0),
         "gate": gate.get("reason"), "break_even_turns": gate.get("break_even_turns"),
         "est_tokens_saved": gate.get("saved_tokens"),
         "est_extra_usd": round(float(rep.get("est_extra_usd") or 0.0), 6),
         "est_saving_usd": round(float(rep.get("est_saving_usd") or 0.0), 6),
         "net_usd": round(float(rep.get("net_usd") or 0.0), 6), "horizon_turns": rep.get("horizon_turns", 0),
         "month_used_usd": rep.get("month_used_usd"), "token_estimate": "bytes/4"}
    d["items"] = [{k: c.get(k) for k in ("kind", "tool", "id", "bytes_before", "bytes_after", "hash", "replay")}
                  for c in (rep.get("cuts") or ())[:50]]
    return {k: v for k, v in d.items() if v is not None}


def stale_truncate_step(trace: Any, truncator: Any, settings: dict, signal: Optional[dict], data: dict, conv: str,
                        workspace: str = "", now: float = 0.0, detail_hook: Any = None) -> dict:
    """Run the step on the request dict (after compression, before the guard fingerprints it). Returns the Rust
    report. `on`/applied: the ops are applied to `data` in place; a risk in warn mode leaves it unchanged; a risk in
    block mode sets report["block"] (the proxy answers 422 stale_truncate_risk). Shadow never changes anything.
    Records the `stale_truncate` trace row (counts, sizes, hashes and codes only)."""
    rep = truncator.process(data, signal, conv, settings["mode"], settings["on_risk"], settings["config"],
                            workspace, float(now), float(settings.get("month_cap_usd") or 0.0))
    if rep.get("action") == "applied" and rep.get("ops"):
        apply_stale_ops(data, rep["ops"])
    action = {"applied": "applied", "shadow": "passed", "skipped": "skipped"}.get(rep["action"], "skipped")
    if rep["action"] == "risk":
        action = "blocked" if rep.get("block") else "warned"
    note = f"{rep['mode']}: {rep['reason']}"
    if rep.get("cuts"):
        note += f", {len(rep['cuts'])} block(s), {rep['bytes_before']} -> {rep['bytes_after']} bytes"
    if rep.get("block"):
        note += f"; refused 422 {STALE_BLOCK_CODE}"
    detail = _stale_detail(rep)
    if detail_hook is not None:  # the quality monitor's arm and rework counts (content-free), never able to fail the step
        try:
            detail.update(detail_hook(rep) or {})
        except Exception:
            pass
    trace.step("stale_truncate", action, note,
               tokens_before=int(rep.get("bytes_before", 0)) // 4, tokens_after=int(rep.get("bytes_after", 0)) // 4,
               detail=detail)
    return rep
