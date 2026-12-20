"""_core.JsonEngine: the JSON host engine (cc_rules::host::JsonEngine) that in-app Python hosts drive. The host
chores live in Rust; these tests pin that the binding passes JSON through and fails the way hosts expect."""
import json
from pathlib import Path

import pytest

from context_compiler import _core

T0 = 1_791_779_400.0
OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
CASES = Path(__file__).resolve().parents[2] / "crates" / "cc-rules" / "tests" / "conformance"
PANIC_TOKEN = "cc-rules: panic on the next engine call (tests only)"


def engine(rules):
    e = _core.JsonEngine(1000)
    e.load_rules(json.dumps(rules))
    return e


def before(e, ctx, body):
    return json.loads(e.before_request(json.dumps(ctx), json.dumps(body)))


def prompt(model, text):
    return {"model": model, "max_tokens": 4096, "messages": [{"role": "user", "content": text}]}


def test_edits_come_back_applied_with_request_ids_and_turns():
    e = engine([{"id": "sw", "on": "before_request", "scope": "session",
                 "when": {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
                 "then": [{"action": "switch_model", "to": SONNET}, {"action": "compress_more", "level": 2}]}])
    out = before(e, {"run_id": "r", "now": T0, "request_id": None, "root_run_id": None}, prompt(OPUS, "hi"))
    assert out["request"]["model"] == SONNET
    assert out["request_id"].startswith("ccje-") and out["turn_seq"] == 1 and out["starts_turn"] is True
    assert [x["outcome"] for x in out["edits"]] == ["done", "skipped: compressor has no level"]
    usage = {"run_id": "r", "request_id": out["request_id"], "now": T0 + 1, "usage": {"input_tokens": 10, "output_tokens": 2},
             "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"p": 1}}]}
    after = json.loads(e.after_response(json.dumps(usage)))
    assert len(after["tool_calls"]) == 1


def test_tool_results_in_the_body_are_noted_by_the_engine():
    e = engine([{"id": "tool-errors", "on": "tool_result", "scope": "session",
                 "when": {"all": [{"metric": "tool.consecutive_errors", "op": ">=", "value": 1}]},
                 "then": [{"action": "audit"}]}])
    before(e, {"run_id": "r", "request_id": "q1", "now": T0}, prompt(SONNET, "go"))
    e.after_response(json.dumps({"run_id": "r", "request_id": "q1", "now": T0 + 1, "usage": {"input_tokens": 1},
                                 "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}))
    body = {"model": SONNET, "max_tokens": 10, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x", "is_error": True}]}]}
    out = before(e, {"run_id": "r", "request_id": "q2", "now": T0 + 2}, body)
    assert any(f["rule_id"] == "tool-errors" for t in out["tool_results"] for f in t["firings"])


def test_slot_waits_end_with_the_final_outcome():
    e = engine([{"id": "one-sub", "on": "before_request", "scope": "session",
                 "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": True}]},
                 "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 5, "over": "block"}]}])
    for i in range(2):
        out = before(e, {"run_id": f"sub-{i}", "root_run_id": "root", "request_id": f"s{i}", "now": T0}, prompt(SONNET, "t"))
    assert out["throttle"]["slot_wait"] is True
    p = json.loads(e.slot_wait("sub-1", "root", "s1", T0 + 1))
    assert p["state"] == "wait" and 1 <= p["wait_ms"] <= 1000
    p = json.loads(e.slot_wait("sub-1", "root", "s1", T0 + 6))
    assert p["state"] == "over" and p["over"] == "block" and p["block"]
    firing = next(f for f in p["outcome"]["firings"] if f["rule_id"] == "one-sub")
    assert firing["action_outcomes"] == ["over: block"]
    e.request_done("sub-1", "root", "s1")
    e.request_done("sub-0", None, "s0")  # root None: the run is its own root


def test_errors_are_value_errors_and_panics_runtime_errors():
    e = _core.JsonEngine()
    with pytest.raises(ValueError, match="run_id"):
        e.before_request('{"now": 1}', "{}")
    with pytest.raises(ValueError) as bad:
        e.load_rules('[{"id": 1}]')
    assert json.loads(str(bad.value))[0]["field"]
    with pytest.raises(ValueError):
        e.set_stops("{}")
    e._arm_test_panic(PANIC_TOKEN)
    with pytest.raises(RuntimeError, match="cc-rules engine panic"):
        e.tick(T0)
    assert json.loads(e.tick(T0))["firings"] == []  # the engine keeps working


def _check(want, got, path, errs):
    """The conformance matcher (crates/cc-rules/tests/conformance.rs `check`)."""
    if isinstance(want, dict):
        if "$prefix" in want:
            if not (isinstance(got, str) and got.startswith(want["$prefix"])):
                errs.append(f"{path}: want prefix {want['$prefix']!r}, got {got!r}")
        elif "$gt" in want or "$gte" in want:
            ok = isinstance(got, (int, float)) and not isinstance(got, bool) and (
                got > want["$gt"] if "$gt" in want else got >= want["$gte"])
            if not ok:
                errs.append(f"{path}: want {want}, got {got!r}")
        elif "$contains" in want:
            if not (isinstance(got, list) and any(not _check(want["$contains"], g, path, []) for g in got)):
                errs.append(f"{path}: no element matches {want['$contains']}; got {got!r}")
        elif "$absent" in want:
            if got is not None:
                errs.append(f"{path}: want absent, got {got!r}")
        elif not isinstance(got, dict):
            errs.append(f"{path}: want an object, got {got!r}")
        else:
            for k, w in want.items():
                _check(w, got.get(k), f"{path}.{k}", errs)
    elif isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            errs.append(f"{path}: want {want}, got {got!r}")
        else:
            for i, (w, g) in enumerate(zip(want, got)):
                _check(w, g, f"{path}[{i}]", errs)
    elif isinstance(want, (int, float)) and not isinstance(want, bool) and isinstance(got, (int, float)) \
            and not isinstance(got, bool):
        if abs(want - got) > 1e-9 * max(abs(want), 1.0):
            errs.append(f"{path}: want {want}, got {got}")
    elif want != got:
        errs.append(f"{path}: want {want!r}, got {got!r}")
    return errs


@pytest.mark.parametrize("path", sorted(CASES.glob("*.json")), ids=lambda p: p.stem)
def test_conformance_cases_through_the_python_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    e = _core.JsonEngine(10_000)
    if "prices" in case:
        e.set_prices(json.dumps(case["prices"]))
    e.load_rules(json.dumps(case["rules"]))
    errs = []
    for i, step in enumerate(case["steps"]):
        call, a = step["call"], step["args"]
        try:
            if call == "before_request":
                got = e.before_request(json.dumps(a["ctx"]), json.dumps(a["body"]))
            elif call == "after_response":
                got = e.after_response(json.dumps(a))
            elif call == "tool_call":
                got = e.tool_call(a["run_id"], a["tool_use_id"], a["name"], json.dumps(a.get("input")), a["now"])
            elif call == "tool_result":
                got = e.tool_result(a["run_id"], a["tool_use_id"], bool(a.get("is_error")), a["now"])
            elif call == "tick":
                got = e.tick(a["now"])
            elif call == "set_stops":
                got = json.dumps(e.set_stops(json.dumps(a["ids"])))
            elif call == "load_rules":
                got = e.load_rules(json.dumps(a["rules"]))
            elif call == "slot_wait":
                got = e.slot_wait(a["run_id"], a.get("root_run_id") or a["run_id"], a["request_id"], a["now"])
            elif call == "request_done":
                got = json.dumps(e.request_done(a["run_id"], a.get("root_run_id") or a["run_id"], a["request_id"]))
            else:
                raise AssertionError(f"unknown call {call}")
        except ValueError as err:
            if not step.get("expect_error"):
                errs.append(f"step {i + 1} ({call}): {err}")
            continue
        if step.get("expect_error"):
            errs.append(f"step {i + 1} ({call}): expected an error")
        elif "expect" in step:
            _check(step["expect"], json.loads(got), f"step {i + 1} ({call})", errs)
    assert not errs, "\n".join(errs)


def test_the_matcher_rejects_what_it_should():
    def bad(w, g):
        return bool(_check(w, g, "$", []))
    assert bad({"a": 1}, {"a": 2})
    assert bad([1], [1, 2])
    assert bad({"$contains": {"x": 1}}, [{"x": 2}])
    assert bad({"$prefix": "ab"}, "b")
    assert bad({"$gt": 0}, 0)
    assert bad({"$absent": True}, 1)
    assert not bad({"a": None}, {})



@pytest.mark.parametrize("make", [lambda: _core.NotifyGate(), lambda: _core.JsonEngine(10)])
def test_notify_rate_gate_is_the_rust_gate_on_the_engine_and_standalone(make):
    g = make()
    take = getattr(g, "take", None) or g.notify_take
    fail = getattr(g, "failed", None) or g.notify_failed
    assert take("r", "ops", "s", 1000.0) and not take("r", "ops", "s", 1059.0)
    assert take("r", "ops", "other", 1000.0)
    fail("r", "ops", "other", 1000.0)
    assert not take("r", "ops", "other", 1009.0) and take("r", "ops", "other", 1010.0)
