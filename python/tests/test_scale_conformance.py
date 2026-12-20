"""The cc-scale conformance cases through the Python binding: the same outcomes as the Rust runner
(crates/cc-scale/tests/conformance.rs) and the Node runner (sdk/nodejs/test/scale-conformance.test.js).

Each case is {name, op, in, out}; the answer must contain every key of out (nested objects the same way; arrays and
scalars exactly). Times JSON cannot carry are "nan", "inf", "-inf"; a step's `raw` field is sent as that exact text."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core

ROOT = Path(__file__).resolve().parents[2]
GROUPS = (
    "crates/cc-scale/tests/conformance/window",
    "crates/cc-scale/tests/conformance/gauge",
    "crates/cc-scale/tests/conformance/freshness",
    "crates/cc-scale/tests/conformance/single_use",
    "crates/cc-scale/tests/conformance/quota",
)
CASES = [p for g in GROUPS for p in sorted((ROOT / g).glob("*.json"))]


def _num(v):
    return {"nan": float("nan"), "inf": float("inf"), "-inf": float("-inf")}.get(v, v) if isinstance(v, str) else v


def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(got, list) and len(got) == len(want) and all(_contains(a, b) for a, b in zip(got, want))
    if isinstance(want, bool) or isinstance(got, bool):
        return got is want
    return got == want


def _err(f):
    try:
        return f()
    except ValueError as e:
        return {"error": str(e)}


def _doc(step: dict, field: str) -> str:
    return step["raw"] if "raw" in step else json.dumps(step[field])


def _hit(r):
    return "admit" if r is None else {"retry_after": r}


def _repeat(step, f):
    if "times" not in step:
        return _hit(f())
    admitted = sum(1 for _ in range(step["times"]) if f() is None)
    return {"admitted": admitted, "refused": step["times"] - admitted}


def _ok(f):
    return _err(lambda: (f(), "ok")[1])


def _run_window(i):
    b = _core.ScaleWindowBook()
    out = []
    for st in i["steps"]:
        op = st["op"]
        if op == "hit":
            out.append(_repeat(st, lambda: b.hit(st["scope"], st["key"], st["limit"], _num(st["now"]))))
        elif op == "hit_in":
            out.append(_repeat(st, lambda: b.hit_in(st["scope"], st["group"], st["member"], st["limit"],
                                                    _num(st["now"]))))
        elif op == "view":
            out.append(_err(lambda: json.loads(b.view(st["scope"], st["key"], st["limit"], _num(st["now"])))))
        elif op == "take":
            out.append(json.loads(b.take_deltas()))
        elif op == "restore":
            out.append(_ok(lambda: b.restore_deltas(_doc(st, "deltas"))))
        elif op == "set_shared":
            out.append(_ok(lambda: b.set_shared(_doc(st, "shared"), _num(st["read_at"]))))
        elif op == "status":
            out.append(json.loads(b.status(_num(st["now"]))))
        else:
            raise AssertionError(f"unknown window step {op}")
    return {"results": out}


def _run_gauge(i):
    b = _core.ScaleGaugeBook()
    out = []
    for st in i["steps"]:
        op = st["op"]
        if op == "enter":
            out.append(_repeat(st, lambda: b.enter(st["scope"], st["key"], st["limit"], _num(st["now"]))))
        elif op == "leave":
            out.append(b.leave(st["scope"], st["key"]))
        elif op == "current":
            out.append(json.loads(b.current()))
        elif op == "view":
            out.append(_err(lambda: json.loads(b.view(st["scope"], st["key"], st["limit"], _num(st["now"])))))
        elif op == "set_shared":
            out.append(_ok(lambda: b.set_shared(_doc(st, "shared"), _num(st["read_at"]))))
        elif op == "status":
            out.append(json.loads(b.status(_num(st["now"]))))
        else:
            raise AssertionError(f"unknown gauge step {op}")
    return {"results": out}


def _run(op, i):
    if op == "window":
        return _run_window(i)
    if op == "gauge":
        return _run_gauge(i)
    if op == "freshness":
        return _err(lambda: json.loads(_core.scale_freshness(json.dumps(i))))
    if op == "single_use":
        return _err(lambda: {"outcome": _core.scale_single_use_decide(i["local_hit"], i["shared"])})
    if op == "single_use_digest":
        return _err(lambda: {"digest": _core.scale_single_use_digest(i["key"], i["kind"], i["value"])})
    if op == "single_use_derive_key":
        return _err(lambda: {"key": _core.scale_single_use_derive_key(i["key"])})
    if op == "single_use_fingerprint":
        return _err(lambda: {"fp": _core.scale_single_use_fingerprint(i["key"])})
    if op == "conversation_digest":
        return _err(lambda: {"digest": _core.scale_conversation_digest(i["key"], i["workspace"], i["conversation"])})
    if op == "quota_facts":
        return json.loads(_core.scale_quota_facts(i["window_total"], i["gauge_total"]))
    if op == "quota_check":
        return _err(lambda: json.loads(_core.scale_quota_check(
            json.dumps(i["facts"]), json.dumps(i["limits"]), i["streaming"], _num(i["now"]))))
    raise AssertionError(f"unknown op {op}")


def test_there_are_enough_cases():
    assert len(CASES) >= 60
    assert all(any((ROOT / g).glob("*.json")) for g in GROUPS)


@pytest.mark.parametrize("path", CASES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_case(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    got = _run(case["op"], case["in"])
    assert _contains(got, case["out"]), f"{case['name']}\n want {case['out']}\n got  {got}"
