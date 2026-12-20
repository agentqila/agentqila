"""The conformance cases (crates/cc-rules/tests/conformance/*.json) through the Python binding, driven the way the
proxy drives it: fingerprint of the body as received for the check, edits applied with rules_apply_edits, the edited
body's fingerprint and the check time handed to after_response. Same outcomes as the Rust, Node and WASM runners."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from context_compiler import _core
from context_compiler.guard import input_hash

CASES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-rules" / "tests" / "conformance").glob("*.json"))
APPLIES = ("done", "done (turn)")


def check(want, got, path, errs):
    if isinstance(want, dict):
        if "$prefix" in want:
            if not (isinstance(got, str) and got.startswith(want["$prefix"])):
                errs.append(f"{path}: want a string starting with {want['$prefix']!r}, got {got!r}")
            return
        if "$gt" in want or "$gte" in want:
            n, strict = (want["$gt"], True) if "$gt" in want else (want["$gte"], False)
            ok = isinstance(got, (int, float)) and not isinstance(got, bool) and (got > n if strict else got >= n)
            if not ok:
                errs.append(f"{path}: want {'>' if strict else '>='} {n}, got {got!r}")
            return
        if "$contains" in want:
            def hit(g):
                e: list = []
                check(want["$contains"], g, path, e)
                return not e
            if not (isinstance(got, list) and any(hit(g) for g in got)):
                errs.append(f"{path}: no element matches {want['$contains']!r}; got {got!r}")
            return
        if "$absent" in want:
            if got is not None:
                errs.append(f"{path}: want absent, got {got!r}")
            return
        if not isinstance(got, dict):
            errs.append(f"{path}: want an object, got {got!r}")
            return
        for k, w in want.items():
            check(w, got.get(k), f"{path}.{k}", errs)
        return
    if isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            errs.append(f"{path}: want {want!r}, got {got!r}")
            return
        for i, (w, g) in enumerate(zip(want, got)):
            check(w, g, f"{path}[{i}]", errs)
        return
    if isinstance(want, (int, float)) and not isinstance(want, bool) and isinstance(got, (int, float)) \
            and not isinstance(got, bool):
        if abs(want - got) > 1e-9 * max(1.0, abs(want)):
            errs.append(f"{path}: want {want}, got {got}")
        return
    if want != got or (isinstance(want, bool) != isinstance(got, bool)):
        errs.append(f"{path}: want {want!r}, got {got!r}")


def _bytes(body) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())


class Driver:
    def __init__(self, case: dict):
        self.e = _core.RuleEngine(10000)
        if case.get("prices"):
            self.e.set_prices(json.dumps(case["prices"]))
        self.e.load_rules(json.dumps(case["rules"]))
        self.pending: dict = {}
        self.queued: dict = {}  # request_id -> (ctx, body, out): a subagent queued for a slot, edits not yet applied

    def _send(self, ctx, body, out):
        """Apply the outcome's edits to body (in place) and register the request for after_response; True when the
        body changed."""
        changed = False
        if any(e["outcome"] in APPLIES for e in out["edits"]):
            results = _core.rules_apply_edits(body, out["edits"])
            for e, (_, oc) in zip(out["edits"], results):
                e["outcome"] = oc
            changed = any(oc in APPLIES for _, oc in results)
        self.pending[ctx["request_id"]] = (ctx.get("conv") or "main", _core.rules_fingerprint(body),
                                           out["guard"]["at"], _bytes(body), body.get("model"))
        return changed

    def before_request(self, a):
        ctx, body = a["ctx"], copy.deepcopy(a["body"])
        root = ctx.get("root_run_id") or ctx["run_id"]
        out = self.e.before_request(
            run_id=ctx["run_id"], root_run_id=root, turn_seq=ctx["turn_seq"], conv=ctx.get("conv") or "main",
            model=ctx.get("model") or body.get("model"), client=ctx.get("client", ""),
            subagent_type=ctx.get("subagent_type", ""), body_bytes=_bytes(body), request_id=ctx["request_id"],
            tool_use_id=ctx.get("tool_use_id", ""), now=ctx["now"], starts_turn=bool(ctx["starts_turn"]),
            fingerprint=_core.rules_fingerprint(body), body=body,
            quota=None if ctx.get("quota") is None else json.dumps(ctx["quota"], separators=(",", ":")))
        changed = False
        if out["block"] is None and (out.get("throttle") or {}).get("slot_wait"):
            self.queued[ctx["request_id"]] = (ctx, body, out)  # nothing is sent until the slot answer
        elif out["block"] is None:
            changed = self._send(ctx, body, out)
        out["request"] = body if changed else None
        return out

    def slot_wait(self, a):
        """Poll the slot like a host: while waiting, the poll as is; once it ends, the final answer with the
        outcome to record and the body to send (`outcome.request`, null when unchanged or blocked)."""
        rid = a["request_id"]
        p = dict(self.e.slot_wait(a["run_id"], a.get("root_run_id") or a["run_id"], rid, a["now"]))
        if p.get("state") == "wait":
            return p
        ctx, body, out = self.queued.pop(rid)
        blocked = p.get("state") == "over" and p.get("over") == "block"
        p["block"] = (p.get("message") or "") if blocked else None
        if blocked:
            for e in out["edits"]:
                if e["outcome"] in APPLIES:
                    e["outcome"] = "overridden"
            out["request"] = None
        else:
            out["request"] = body if self._send(ctx, body, out) else None
        p["outcome"] = out
        return p

    def after_response(self, a):
        p = self.pending.pop(a["request_id"], None)
        return self.e.after_response(
            run_id=a["run_id"], usage=a["usage"], now=a["now"], root_run_id=a.get("root_run_id") or a["run_id"],
            model=a.get("model") or (p[4] if p else None), client=a.get("client", ""), conv=p[0] if p else None,
            body_bytes=p[3] if p else 0, guard_at=p[2] if p else None, fingerprint=p[1] if p else None,
            request_id=a["request_id"])

    def step(self, call: str, a: dict):
        if call == "before_request":
            return self.before_request(a)
        if call == "after_response":
            return self.after_response(a)
        if call == "tool_call":
            return self.e.tool_call(a["run_id"], a["tool_use_id"], a["name"], input_hash(a.get("input")), a["now"])
        if call == "tool_result":
            return self.e.tool_result(a["run_id"], a["tool_use_id"], bool(a.get("is_error")), a["now"])
        if call == "tick":
            return self.e.tick(a["now"])
        if call == "set_stops":
            self.e.set_stops(list(a["ids"]))
            return None
        if call == "load_rules":
            return self.e.load_rules(json.dumps(a["rules"]))
        if call == "slot_wait":
            return self.slot_wait(a)
        if call == "request_done":
            self.pending.pop(a["request_id"], None)
            self.e.request_done(a["run_id"], a.get("root_run_id") or a["run_id"], a["request_id"])
            return None
        raise AssertionError(f"unknown call {call}")


@pytest.mark.parametrize("path", CASES, ids=[p.name for p in CASES])
def test_conformance_case_on_the_python_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    d = Driver(case)
    errs: list = []
    for i, s in enumerate(case["steps"]):
        at = f"{path.name} step {i + 1} ({s['call']})"
        try:
            got = d.step(s["call"], s.get("args") or {})
        except ValueError as e:
            if not s.get("expect_error"):
                errs.append(f"{at}: {e}")
            continue
        if s.get("expect_error"):
            errs.append(f"{at}: expected an error")
        elif "expect" in s:
            check(s["expect"], json.loads(json.dumps(got)), at, errs)
    assert not errs, "\n".join(errs)


def test_there_are_cases():
    assert len(CASES) >= 10
