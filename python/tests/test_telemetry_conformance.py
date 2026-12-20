"""The cc-telemetry conformance cases (crates/cc-telemetry/tests/conformance/*.json) through the Python binding:
the same outcomes as the Rust runner (crates/cc-telemetry/tests/conformance.rs)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core

CASES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-telemetry" / "tests" / "conformance").glob("*.json"))


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.name)
def test_guard_sections(path):
    case = _load(path)
    if "filter" in case:
        key = bytes.fromhex(case["key_hex"]) if case.get("key_hex") else None
        g = _core.TelemetryGuard(json.dumps(case["facts"]), case["level"], key)
        for i, st in enumerate(case["filter"]):
            assert g.filter(st["signal"], st["in"]) == st["out"], i
            assert [list(d) for d in g.take_dropped()] == st["dropped"], i
    for a, b in case.get("model_name", []):
        assert _core.telemetry_model_name(a) == b, a
    for a, b in case.get("bounded_tool", []):
        assert _core.telemetry_bounded_tool(a) == b, a


def test_every_rust_case_is_replayed():
    names = {p.name for p in CASES}
    assert {"01_export_guard.json", "02_no_key.json", "03_short_key.json", "04_adversarial_values.json",
            "05_classifier.json"} <= names
    # Guard cases carry "filter" (test_guard_sections); classifier cases "classify" (test_classifier_sections).
    assert all("filter" in _load(p) or "classify" in _load(p) for p in CASES)


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.name)
def test_classifier_sections(path):
    case = _load(path)
    for a, b in case.get("command_class", []):
        assert _core.telemetry_command_class(a) == b, a
    for tool, cls, want in case.get("allow_entry", []):
        assert _core.telemetry_allow_entry(tool, cls) == want, (tool, cls)
    for i, c in enumerate(case.get("classify", [])):
        got = _core.telemetry_classify(c["body"], c["client"], c["version"])
        assert {k: got[k] for k in ("unclassified_errors", "interrupted", "decisions")} == c["want"], i
