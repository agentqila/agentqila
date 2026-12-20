"""cc-a2a through the Python binding: every gate fixture (crates/cc-a2a/tests/conformance/gate, the matcher of
crates/cc-a2a/tests/gate.rs), every contract 1 case (crates/cc-a2a/tests/conformance/card, .../methods, .../ids,
.../parts, .../push), the wrapper's fail-closed answers, panics and the GIL."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from context_compiler import _core, a2a_core

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "crates/cc-a2a/tests/conformance/gate"
HANDLE_SUITES = [ROOT / s for s in ("crates/cc-a2a/tests/conformance/card", "crates/cc-a2a/tests/conformance/methods",
                                    "crates/cc-a2a/tests/conformance/ids", "crates/cc-a2a/tests/conformance/parts",
                                    "crates/cc-a2a/tests/conformance/push")]
GATE_FIXTURES = sorted(GATE.glob("*.json"))
HANDLE_CASES = sorted(p for d in HANDLE_SUITES for p in d.glob("*.json"))
MIN_GATE = 60


def _check(want, got, at, vars_, errs):
    if isinstance(want, dict):
        if "$absent" in want:
            if got is not None:
                errs.append(f"{at}: want absent, got {got!r}")
            return
        if isinstance(want.get("$var"), str):
            name = want["$var"]
            if name in vars_:
                if vars_[name] != got:
                    errs.append(f"{at}: ${name} is {vars_[name]!r}, got {got!r}")
            elif got is None:
                errs.append(f"{at}: ${name} cannot bind null")
            else:
                vars_[name] = got
            return
        if not isinstance(got, dict):
            errs.append(f"{at}: want an object, got {got!r}")
            return
        for k, w in want.items():
            _check(w, got.get(k), f"{at}.{k}", vars_, errs)
    elif isinstance(want, list):
        if isinstance(got, list) and len(got) == len(want):
            for i, (w, g) in enumerate(zip(want, got)):
                _check(w, g, f"{at}[{i}]", vars_, errs)
        else:
            errs.append(f"{at}: want {want!r}, got {got!r}")
    elif want != got or isinstance(want, bool) != isinstance(got, bool):
        errs.append(f"{at}: want {want!r}, got {got!r}")


def _subst(v, vars_):
    if isinstance(v, dict):
        if len(v) == 1 and isinstance(v.get("$var"), str):
            return vars_[v["$var"]]
        return {k: _subst(x, vars_) for k, x in v.items()}
    if isinstance(v, list):
        return [_subst(x, vars_) for x in v]
    return v


def _str(v):
    return v if isinstance(v, str) else json.dumps(v)


def _decoded(raw):
    v = json.loads(raw)
    for k in ("message", "answer", "data"):
        if isinstance(v.get(k), str):
            v[k] = json.loads(v[k])
    for k in ("before", "events"):
        if isinstance(v.get(k), list):
            v[k] = [json.loads(s) for s in v[k]]
    return v


#: Every gate call a fixture makes, on the raw binding (JSON text in and out).
CALLS = {
    "prepare": lambda g, a: g.prepare(a[0], a[1]),
    "decide": lambda g, a: g.decide(a[0], a[1]),
    "apply_packages": lambda g, a: g.apply_packages(a[0]),
    "list_tasks": lambda g, a: g.list_tasks(a[0]),
    "push_config": lambda g, a: g.push_config(a[0]),
    "extended_card": lambda g, a: g.extended_card(a[0], a[1]),
    "server": lambda g, a: g.server(a[0]),
    "event": lambda g, a: g.event(a[0]),
    "finish": lambda g, a: g.finish(),
}


def test_enough_gate_fixtures():
    assert len(GATE_FIXTURES) >= MIN_GATE


@pytest.mark.parametrize("path", GATE_FIXTURES, ids=lambda p: p.stem[:3])
def test_gate_fixture(path):
    c = json.loads(path.read_text(encoding="utf-8"))
    try:
        g = _core.A2aGate._seeded(_str(c["state"]), c.get("seed", 1), _core.A2A_TEST_IDS_TOKEN)
    except ValueError as e:
        assert c.get("new_error") == str(e), f"new refused the state: {e}"
        return
    assert "new_error" not in c, "want a refusal, got a gate"
    errs, vars_ = [], {}
    for i, step in enumerate(c["steps"]):
        args = [_str(_subst(x, vars_)) for x in step.get("args", [])]
        raw = CALLS[step["call"]](g, args)
        at = f"step {i} ({step['call']})"
        errs += [f"{at}: answer contains {s!r}" for s in step.get("lacks", []) if s in raw]
        _check(step["expect"], _decoded(raw), at, vars_, errs)
    assert errs == []


def _contains(got, want):
    if isinstance(got, dict) and isinstance(want, dict):
        return all(k in got and _contains(got[k], v) for k, v in want.items())
    return got == want and isinstance(got, bool) == isinstance(want, bool)


def _run_handle(c):
    req = c["request_text"] if "request_text" in c else json.dumps(c["request"])
    raw = _core.a2a_handle(req)
    got = json.loads(raw)
    assert _contains(got, c["expect"]), (got, c["expect"])
    if "answer_json" in c:
        assert _contains(json.loads(got["answer"]), c["answer_json"])
    for s in c.get("not_contains", []):
        assert s not in raw
    if "id_kind" in c:
        prefix = "a2at_" if c["id_kind"] == "task" else "a2ac_"
        assert got["id"].startswith(prefix) and len(got["id"]) == len(prefix) + 22
    if "compare" in c:
        other = json.loads(_core.a2a_handle(json.dumps(c["compare"]["request"])))
        assert isinstance(got["digest"], str)
        assert (got["digest"] == other["digest"]) == (c["compare"]["digest"] == "same")


@pytest.mark.parametrize("path", HANDLE_CASES, ids=lambda p: f"{p.parent.name}-{p.stem[:3]}")
def test_contract_1_case(path):
    c = json.loads(path.read_text(encoding="utf-8"))
    _run_handle(c)
    for extra in c.get("also", []):
        _run_handle(extra)


def test_wrapper_answers_objects_and_fails_closed():
    assert a2a_core.core_supports_a2a_core()
    assert a2a_core.handle({"v": 1, "op": "contract"})["contract"] == 1
    g = a2a_core.gate({})
    assert g.error == "invalid_state"
    assert g.prepare("{}", {}) == {"ok": False, "error": "invalid_state"}
    fixture = json.loads(GATE_FIXTURES[0].read_text(encoding="utf-8"))
    g = a2a_core.gate(fixture["state"])
    out = g.prepare(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}}), {"A2A-Version": "1.0"})
    assert out["ok"] and out["action"] == "lookup"
    assert g.list_tasks([])["action"] == "answer"
    assert g.server("{}") == {"ok": False, "error": "out_of_order"}


def test_deterministic_ids_need_the_test_token():
    fixture = json.loads(GATE_FIXTURES[0].read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="not_a_test"):
        _core.A2aGate._seeded(json.dumps(fixture["state"]), 1, "guess")
    assert not hasattr(a2a_core, "seeded_gate")


def test_unsupported_core_answers_closed(monkeypatch):
    monkeypatch.setattr(a2a_core, "_SUPPORTED", False)
    assert a2a_core.handle({"v": 1, "op": "contract"}) == {"ok": False, "error": "unsupported_core"}
    assert a2a_core.gate({}).error == "unsupported_core"


def test_a_panic_answers_engine_error_and_poisons_the_gate():
    fixture = json.loads(GATE_FIXTURES[0].read_text(encoding="utf-8"))
    g = _core.A2aGate._seeded(json.dumps(fixture["state"]), 1, _core.A2A_TEST_IDS_TOKEN)
    with pytest.raises(ValueError):
        g._arm_test_panic("wrong")
    g._arm_test_panic(_core.A2A_TEST_PANIC_TOKEN)
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}})
    assert json.loads(g.prepare(req, '{"A2A-Version":"1.0"}')) == {"ok": False, "error": "engine_error"}
    assert json.loads(g.list_tasks("[]")) == {"ok": False, "error": "engine_error"}


def test_the_gil_is_released_during_a_scan():
    fixture = json.loads(GATE_FIXTURES[0].read_text(encoding="utf-8"))
    text = "plain words " * 200_000
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                      "params": {"message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}}})
    ticks = []
    stop = threading.Event()

    def tick():
        while not stop.is_set():
            ticks.append(time.perf_counter())
            time.sleep(0.001)

    t = threading.Thread(target=tick)
    t.start()
    try:
        g = _core.A2aGate(json.dumps(fixture["state"]))
        assert json.loads(g.prepare(req, '{"A2A-Version":"1.0"}'))["action"] == "lookup"
        start = time.perf_counter()
        json.loads(g.decide("{}", "null"))
        end = time.perf_counter()
    finally:
        stop.set()
        t.join()
    assert any(start < x < end for x in ticks) or end - start < 0.005
