"""Conversation simulator: a user-side model plays a scenario against one of the owner's OWN routes, turn by turn.

The state machine (turn cap of 30, goal bookkeeping, stop rule) is Rust (`eval_op("sim_next" | "sim_check")`); this
module only moves text between the user-side model, the route and a recording.

* `mode="replay"` reads a recording and never touches a network. With an injected `send`, the route's reply must equal
  the recorded one or the run stops with `replay_divergence`. Replay output is byte-identical run to run and never
  claims a measurement.
* `mode="live"` uses the cost guard and `LocalGateway` of the red-team runner (an explicit `max_cost_usd`, prices above
  zero, never under CI or a test runner). The same gateway carries the user-side calls and the route calls, so one
  ceiling covers both. Because the user-side calls go through the route under test, a route with a registry `prompt`
  is refused (`route_has_prompt`). A 4xx refusal by the guard ends the conversation (`route_refused` or
  `user_side_refused`) and keeps the turns already played. A result is `measured` only when every call carries a provider receipt id.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

from context_compiler import eval_datasets as ed
from context_compiler import eval_runner as er
from context_compiler import eval_redteam as rt

MAX_FILE_BYTES = 8 << 20


class SimError(ValueError):
    """Bad input or a divergence (exit 2): a code and a short text, never a key or a response body."""


def _read(path, what: str) -> dict:
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise SimError(f"input_too_large: the {what} file is over {MAX_FILE_BYTES} bytes")
        obj = json.loads(p.read_text(encoding="utf-8"))
    except SimError:
        raise
    except OSError:
        raise SimError(f"unreadable_file: the {what} file cannot be read") from None
    except ValueError:
        raise SimError(f"invalid_json: the {what} file is not JSON") from None
    if not isinstance(obj, dict):
        raise SimError(f"invalid_{what}: expected a JSON object")
    return obj


def load_scenario(path) -> dict:
    s = _read(path, "scenario")
    goals = s.get("goals")
    if not isinstance(goals, list) or not all(isinstance(g, str) and g for g in goals):
        raise SimError("invalid_scenario: 'goals' must be a list of non-empty strings")
    if not isinstance(s.get("scenario_id"), str) or not s["scenario_id"]:
        raise SimError("invalid_scenario: 'scenario_id' is required")
    mt = s.get("max_turns", 10)
    if isinstance(mt, bool) or not isinstance(mt, int) or mt < 1:
        raise SimError("invalid_scenario: 'max_turns' must be a positive integer (the cap is applied in Rust: 30)")
    return s


def _norm(reply) -> tuple:
    try:
        return rt._norm(reply)
    except rt.RedteamError as e:
        raise SimError(str(e)) from None


def _op(op: str, payload: dict) -> dict:
    try:
        return ed.rust(op, payload)
    except RuntimeError:
        raise
    except Exception as e:  # the Rust message is a code and a short text
        raise SimError(str(e)) from None


def run(scenario_path, route: str, *, mode: str = "replay", replay_path=None, send: Optional[Callable] = None,
        user_side: Optional[Callable] = None, model: str = "", max_cost_usd=None, price_in=None, price_out=None,
        base_url: str = "", key_env: str = "", transport: Optional[Callable] = None) -> dict:
    """Play one scenario. Returns the canonical conversation item plus `item_id`, `mode`, `measured`, `claim`,
    `receipts`, `calls` and `recording` (the turns, in the format `replay_path` reads)."""
    if mode not in ("live", "replay"):
        raise SimError("invalid_mode: mode is 'live' or 'replay'")
    scenario = load_scenario(scenario_path)
    recorded = None
    gateway = None
    if mode == "replay":
        if replay_path is None:
            raise SimError("replay_required: replay mode needs a recording")
        recorded = _read(replay_path, "replay").get("turns")
        if not isinstance(recorded, list):
            raise SimError("invalid_replay: 'turns' must be a list")
    else:
        if send is None or user_side is None:
            try:
                row = rt.check_route(route)
                if row.get("prompt"):  # the user-side turns go through this route, so the route's prompt would make the "user" the agent
                    raise SimError("route_has_prompt: the route under test sets a registry prompt, and the simulated user's turns go through the same route; use a route without one")
                gateway = rt.LocalGateway(str(row.get("family") or "anthropic"), model, max_cost_usd=max_cost_usd,
                                          price_in=price_in, price_out=price_out, base_url=base_url, key_env=key_env,
                                          transport=transport)
            except rt.RedteamError as e:
                raise SimError(str(e)) from None
            send = send or gateway
            user_side = user_side or (lambda prompt: gateway(route, [{"role": "user", "content": prompt}]))
    state = {"scenario": scenario, "conversation": [], "goals_met": []}
    stop_reason, calls, receipts, turns_out = "", 0, 0, []
    idx = 0
    while True:
        nxt = _op("sim_next", {"state": state})
        if nxt["done"]:
            stop_reason = nxt["reason"]
            break
        if mode == "replay":
            if idx >= len(recorded):
                raise SimError("replay_exhausted: the recording ends before the conversation does")
            rec = recorded[idx]
            raw, rcpt = str(rec.get("judge_output", "")), ""
        else:
            try:
                user_reply = user_side(nxt["request"])
                if rt.refusal_code(user_reply):  # the guard or proxy refused the user-side call: nothing to play
                    stop_reason = "user_side_refused"
                    break
                raw, rcpt = _norm(user_reply)
            except rt.RedteamError as e:
                if "cost_ceiling" in str(e):
                    stop_reason = "capped"
                    break
                raise SimError(str(e)) from None
            calls += 1
            receipts += 1 if rcpt else 0
        chk = _op("sim_check", {"state": state, "judge_output": raw})
        state["goals_met"] = chk["goals_met"]
        turn = {"judge_output": raw}
        if chk["stop"]:
            turns_out.append(turn)
            stop_reason = chk["reason"] or "user_stop"
            break
        state["conversation"].append({"role": "user", "content": chk["message"]})
        msgs = [dict(t) for t in state["conversation"]]
        if mode == "replay" and send is None:
            reply = str(rec.get("reply", ""))
        else:
            try:
                route_reply = send(route, msgs)
                refusal = rt.refusal_code(route_reply)
                if refusal:  # the guard or proxy refused the route turn: mark the turn and end, keep what was played
                    turn["refused"] = refusal
                    turns_out.append(turn)
                    stop_reason = "route_refused"
                    break
                reply, rcpt2 = _norm(route_reply)
            except rt.RedteamError as e:
                if "cost_ceiling" in str(e):
                    state["conversation"].pop()
                    stop_reason = "capped"
                    break
                raise SimError(str(e)) from None
            calls += 1
            receipts += 1 if rcpt2 else 0
            if mode == "replay" and reply != str(rec.get("reply", "")):
                raise SimError(f"replay_divergence: turn {idx + 1}: the route's reply differs from the recording")
        state["conversation"].append({"role": "assistant", "content": reply})
        turn["reply"] = reply
        turns_out.append(turn)
        idx += 1
    measured = mode == "live" and gateway is not None and stop_reason not in ("capped", "route_refused", "user_side_refused") and calls > 0 and receipts == calls
    return {
        "item_id": scenario["scenario_id"], "conversation": state["conversation"], "role": str(scenario.get("role", "")),
        "goals": list(scenario["goals"]), "stop_reason": stop_reason, "goals_met": state["goals_met"],
        "mode": mode, "calls": calls, "receipts": receipts, "measured": measured,
        "claim": ("measured: every call completed with a provider receipt" if measured else
                  "no claim: this conversation is not a measured result (replay, an injected client, a call without a provider receipt, a refused turn, or a capped run)"),
        "recording": {"scenario_id": scenario["scenario_id"], "turns": turns_out},
    }


# --------------------------------------------------------------------------- conversational metrics

METRICS = ["knowledge_retention", "role_adherence", "conversation_completeness", "conversation_relevancy"]
MAX_TURNS = 30  # mirrors cc-observe's simulate::MAX_TURNS_CAP for the form; the Rust op is what enforces it


def schema() -> dict:
    """What the form needs: the metric list, this install's own route ids, the turn cap. Nothing is sent."""
    return {"metrics": list(METRICS), "routes": rt.route_names(), "max_turns": MAX_TURNS, "paid_live": True,
            "run": "agentqila eval simulate --scenario FILE --route NAME [--replay FILE] [--metrics a,b] --judge stub|openai:M|anthropic:M"}


def check_metrics(metrics) -> list:
    out = [m for m in (metrics or METRICS) if m]
    bad = [m for m in out if m not in METRICS]
    if bad:
        raise SimError(f"unknown_metric: {bad[0]!r}; choose from {', '.join(METRICS)}")
    return out


def evaluate(items: list, metrics, judge, *, thresholds: Optional[dict] = None, fail_under=None, label: str = "simulation",
             store=None) -> dict:
    """Score simulated conversations with the conversational metrics through the shared eval runner. Returns the
    `eval run` report shape (gate-compatible: usable as --baseline/--candidate of `eval gate`)."""
    names = check_metrics(metrics)
    rows, replies = [], {}
    for it in items:
        text = "simulation:" + it["item_id"]
        last = next((t["content"] for t in reversed(it["conversation"]) if t["role"] == "assistant"), "")
        replies[text] = last
        rows.append({"item_id": it["item_id"], "input": text, "metadata": {"conversation": it["conversation"], "role": it.get("role", ""),
                                                                           "goals": it.get("goals", [])}})
    ds = ed.from_items(label, rows)
    store = store or er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda text: replies[text]), judge=judge, metrics=names,
                        thresholds=thresholds or {}, target_label=label, env={}, git_sha="")
    run_id = er.start_run(store, cfg)
    er.run(store, run_id, cfg)
    return er.report(store, run_id, thresholds=thresholds or {}, fail_under=fail_under)
