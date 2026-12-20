"""C3 R3 gateways through the Python binding: the contract 3 conformance cases
(crates/cc-identity/tests/conformance/gateway, exact match), the reconcile fixtures (crates/cc-rules/tests/reconcile)
and the decision-summary fixtures (crates/cc-telemetry/tests/decision_summary), plus the wrapper fail-closed answers."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core, gateway_core

ROOT = Path(__file__).resolve().parents[2]
GATEWAY = sorted((ROOT / "crates" / "cc-identity" / "tests" / "conformance" / "gateway").glob("*.json"))
RECONCILE = sorted((ROOT / "crates" / "cc-rules" / "tests" / "reconcile").glob("*.json"))
_DS = ROOT / "crates" / "cc-telemetry" / "tests" / "decision_summary"
SUMMARY = sorted(p for p in _DS.glob("*.json") if not p.name.startswith("steps_"))
STEPS = sorted(_DS.glob("steps_*.json"))  # the step-normaliser cases (decision_steps)


def test_the_core_answers_contracts_one_to_five():
    assert list(_core.identity_contracts()) == [1, 2, 3, 4, 5, 6, 7]
    assert gateway_core.core_supports_gateway()


def test_the_fixtures_exist():
    assert len(GATEWAY) >= 30 and len(RECONCILE) >= 20 and len(SUMMARY) >= 4


@pytest.mark.parametrize("path", GATEWAY, ids=lambda p: p.stem)
def test_gateway_case_exact(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    pairs = [(case["op"], case["in"], case["out"])]
    pairs += [(a.get("op", case["op"]), a["in"], a["out"]) for a in case.get("also") or ()]
    for op, fields, out in pairs:
        req = {"v": 3, "op": op, **fields}  # a `v` in the case overrides 3, as in the Rust runner
        assert json.loads(_core.identity_handle(json.dumps(req))) == out, case["name"]


def _call(step):
    a = step["args"]
    try:
        if step["call"] == "reply_facts":
            return json.loads(_core.rules_reconcile_facts(a["kind"], json.dumps(a["headers"]))), None
        if step["call"] == "parse_logs":
            page = a["page"] if isinstance(a["page"], str) else json.dumps(a["page"])
            if "cc_keys" in a:
                return json.loads(_core.rules_reconcile_parse_keyed(a["kind"], page, json.dumps(a["cc_keys"]))), None
            return json.loads(_core.rules_reconcile_parse(a["kind"], page)), None
        return json.loads(_core.rules_reconcile_run(
            json.dumps(a["cc_rows"]), json.dumps(a["gw_rows"]), json.dumps(a["prices"]),
            json.dumps(a["params"]) if "params" in a else "")), None
    except ValueError as e:
        return None, str(e)


@pytest.mark.parametrize("path", RECONCILE, ids=lambda p: p.stem)
def test_reconcile_fixture(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    for i, step in enumerate(case["steps"], 1):
        got, err = _call(step)
        if "expect_error" in step:
            assert err == step["expect_error"], (path.name, i)
            continue
        assert err is None, (path.name, i, err)
        assert got == step["expect"], (path.name, i)
        text = json.dumps(got)
        for f in step.get("forbidden") or ():
            assert f not in text, (path.name, i, f)


def test_decision_summary_fixtures():
    base = None
    for path in SUMMARY:
        case = json.loads(path.read_text(encoding="utf-8"))
        outs = []
        for run in case["runs"]:
            raw = run["raw"] if "raw" in run else json.dumps(run["steps"])
            if "error" in run:
                with pytest.raises(ValueError, match=run["error"]):
                    _core.telemetry_decision_summary(raw)
                assert gateway_core.decision_summary(raw) is None
                continue
            got = _core.telemetry_decision_summary(raw)
            assert got == run["out"], path.name
            assert gateway_core.decision_summary(run["steps"]) == got
            outs.append(got)
        if case.get("same"):
            assert len(set(outs)) == 1
        if case.get("base"):
            base = outs[0]
        if case.get("differs"):
            assert outs[0] != base, path.name
    assert base is not None


def test_decision_steps_fixtures():
    """The step normaliser on the Python binding and wrapper: every case's steps and summary (the same files run in
    Rust and on the Node binding); a malformed input is the closed answer None."""
    from context_compiler import gateway_upstream as gu
    assert len(STEPS) >= 6
    for path in STEPS:
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["op"] == "decision_steps", path.name
        for c in doc["cases"]:
            at = (path.name, c["name"])
            if "error" in c:
                with pytest.raises(ValueError, match=c["error"]):
                    _core.telemetry_decision_steps(json.dumps(c["identity"]), json.dumps(c["steps"]))
                assert gu.decision_steps(c["identity"], c["steps"]) is None, at
                assert gu.decision_summary(c["identity"], c["steps"]) is None, at
                continue
            raw = _core.telemetry_decision_steps(json.dumps(c["identity"]), json.dumps(c["steps"]))
            assert json.loads(raw) == c["out"], at
            assert gu.decision_steps(c["identity"], c["steps"]) == c["out"], at
            assert gu.decision_summary(c["identity"], c["steps"]) == c["summary"], at
            tuples = [tuple(s) for s in c["steps"] or ()]  # the proxy's trace holds tuples
            assert gu.decision_steps(c["identity"], tuples) == c["out"], at


def test_a_core_without_contract_three_refuses(monkeypatch):
    monkeypatch.setattr(gateway_core, "_SUPPORTED", False)
    out = gateway_core.inbound(headers=[])
    assert out["ok"] is False and out["refuse"] == "unsupported_core" and out["status"] == 503


def test_a_binding_error_refuses(monkeypatch):
    class Boom:
        @staticmethod
        def identity_handle(raw):
            raise RuntimeError("x")

        @staticmethod
        def rules_reconcile_run(*a):
            raise RuntimeError("x")

        @staticmethod
        def rules_reconcile_facts(*a):
            return "[1]"

        @staticmethod
        def telemetry_decision_summary(*a):
            raise RuntimeError("x")

        @staticmethod
        def telemetry_decision_steps(*a):
            raise RuntimeError("x")
    monkeypatch.setattr(gateway_core, "_core", Boom)
    monkeypatch.setattr(gateway_core, "_SUPPORTED", True)
    out = gateway_core.outbound(kind="litellm")
    assert out["ok"] is False and out["refuse"] == "engine_error"
    assert gateway_core.reconcile([], [], {})["verdict"] == "unknown"
    assert gateway_core.reply_facts("litellm", [])["gateway_call_id"] is None
    assert gateway_core.decision_summary([]) is None
    assert gateway_core.decision_steps(None, []) is None
    assert gateway_core.handle("no_such_op")["ok"] is False


def test_caller_fields_cannot_override_version_or_op(monkeypatch):
    seen = []

    class Fake:
        @staticmethod
        def identity_handle(raw):
            seen.append(json.loads(raw))
            return json.dumps({"ok": True})
    monkeypatch.setattr(gateway_core, "_core", Fake)
    monkeypatch.setattr(gateway_core, "_SUPPORTED", True)
    gateway_core.handle("gateway_hop_sign", v=1, op="x")
    assert (seen[0]["v"], seen[0]["op"]) == (3, "gateway_hop_sign")
