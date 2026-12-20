"""The run-state binding (ops slice O2): proxy/run rows in, per-run assessments out. Logic is Rust (cc-runstate)."""
from __future__ import annotations

import json

import pytest

core = pytest.importorskip("context_compiler._core")

MIN = 60_000
T0 = 1_000_000 * MIN


def _assess(payload: dict) -> list:
    return json.loads(core.runstate_assess(json.dumps(payload)))


def test_runstate_assess_is_exported():
    assert hasattr(core, "runstate_assess")


def test_rows_become_states_with_the_stuck_thresholds():
    runs = [
        {"run_id": "tool", "spans": [{"span_id": "s1", "kind": "tool", "name": "cargo", "started_ms": T0}]},
        {"run_id": "quiet", "spans": [{"span_id": "t", "kind": "turn", "started_ms": T0}], "usage": [{"ts_ms": T0 + MIN}]},
        {"run_id": "held", "spans": [{"span_id": "t", "kind": "turn", "started_ms": T0}],
         "holds": [{"held_id": "h7", "held_ms": T0 + MIN}]},
        {"run_id": "none"},
    ]
    out = _assess({"now_ms": T0 + 12 * MIN, "settings": None, "runs": runs})
    by = {r["run_id"]: r for r in out}
    assert [r["run_id"] for r in out] == ["tool", "quiet", "held", "none"]
    assert (by["tool"]["state"], by["tool"]["cause"]) == ("possibly_stalled", "tool_over_limit")
    assert by["tool"]["threshold"] == {"value_s": 600, "rule": "tool_min"}  # default tool_min 10
    assert (by["quiet"]["state"], by["quiet"]["since_ms"]) == ("running", T0 + MIN)  # default agent_min 15
    assert (by["held"]["state"], by["held"]["basis"], by["held"]["confidence"]) == ("waiting_approval", "observed", "high")
    assert by["none"]["state"] == "unknown"
    assert "heartbeat" in by["tool"]["missing"]


def test_effective_stuck_settings_are_the_expectations():
    eff = json.loads(core.stuck_settings(json.dumps({"install": {"tool_min": 3}})))["effective"]
    runs = [{"run_id": "r", "spans": [{"span_id": "s1", "kind": "tool", "name": "ls", "started_ms": T0}]}]
    out = _assess({"now_ms": T0 + 4 * MIN, "settings": eff, "runs": runs})
    assert out[0]["state"] == "possibly_stalled"
    assert out[0]["severity"] == "warn"


def test_bad_input_is_a_value_error():
    with pytest.raises(ValueError):
        core.runstate_assess("{not json")
    with pytest.raises(ValueError):
        core.runstate_assess(json.dumps({"now_ms": 1, "runs": [{"spans": []}]}))  # run_id missing
