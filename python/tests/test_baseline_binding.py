"""The cc-baseline binding: handshake, replay through _core, fail-closed behaviour."""
import json

import pytest

from context_compiler import baseline

core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "baseline_contract"):
    pytest.skip("core built before cc-baseline", allow_module_level=True)

HOUR = 3600


def _hist(values):
    return [{"t": i * HOUR, "value": v, "count": 100} for i, v in enumerate(values)]


def test_contract_handshake():
    assert list(core.baseline_contract()) == [1, 2, 3]
    assert baseline.status() == "available"


def test_catalogue_is_data():
    ids = [s["id"] for s in baseline.catalogue()]
    assert ids == ["cost_per_run", "tokens_per_request", "latency_ms", "cache_miss_rate", "compression_ratio",
                   "guard_blocks", "tool_error_rate"]
    assert all(s["params"]["sensitivity"] == 4.0 for s in baseline.catalogue())


def test_constant_quiet_and_step_alerts():
    flat = _hist([100.0] * 24 * 20)
    assert baseline.replay("tokens_per_request", flat) == []
    step = _hist([100.0 + (i % 3) for i in range(24 * 14)] + [900.0 + (i % 3) for i in range(24 * 6)])
    a = baseline.replay("tokens_per_request", step, scope="ws")
    assert len(a) == 1 and a[0]["window_start"] == 24 * 14 * HOUR and a[0]["scope"] == "ws"
    assert baseline.signature("tokens_per_request", "ws") == "tokens_per_request|ws"
    g = baseline.group(a)
    assert g[0]["signature"] == "tokens_per_request|ws" and g[0]["anomalies"] == 1


def test_overrides_and_fixed_error_codes():
    step = _hist([100.0 + (i % 3) for i in range(24 * 14)] + [900.0] * 24)
    assert baseline.replay("tokens_per_request", step, {"floor_value": 1e9}) == []
    with pytest.raises(ValueError, match="bad_series"):
        baseline.replay("nope", [])
    with pytest.raises(ValueError, match="bad_params"):
        baseline.replay("latency_ms", [], {"sensitivity": 0})
    with pytest.raises(ValueError, match="bad_history"):
        core.baseline_replay("latency_ms", "", "secret-text", "")


def test_fails_closed_without_matching_core(monkeypatch):
    class Old:
        @staticmethod
        def baseline_contract():
            return [0]

    import context_compiler
    monkeypatch.setattr(context_compiler, "_core", Old, raising=False)
    monkeypatch.setitem(__import__("sys").modules, "context_compiler._core", Old)
    assert baseline.status() == "unavailable"
    with pytest.raises(baseline.BaselineUnavailable):
        baseline.replay("latency_ms", [])


def test_primary_run_is_chosen_by_the_core():
    runs = [{"run_id": "a", "cost_usd": 1.0, "at": 300}, {"run_id": "b", "cost_usd": 9.0, "at": 100}]
    assert baseline.lifecycle("primary_run", {"series": "cost_per_run", "runs": runs}) == {"run_id": "b"}
    assert baseline.lifecycle("primary_run", {"series": "guard_blocks", "runs": runs}) == {"run_id": "a"}
    assert baseline.lifecycle("primary_run", {"series": "guard_blocks", "runs": []}) == {"run_id": None}


def test_lifecycle_rules_come_from_the_core():
    assert baseline.lifecycle("transition", {"from": "open", "to": "acknowledged"}) == {"ok": True, "event": "acknowledged"}
    assert baseline.lifecycle("transition", {"from": "acknowledged", "to": "open"})["ok"] is False
    d = baseline.lifecycle("decide", {"existing": {"status": "open", "last_seen": 0}, "start": 7 * HOUR, "now": 7 * HOUR})
    assert d == {"decision": "supersede_then_new"}
    assert baseline.lifecycle("auto_resolve", {"in_baseline": 6})["resolve"] is True
    assert baseline.lifecycle("severity", {"anomalies": 3})["severity"] == "confirmed"
    with pytest.raises(ValueError, match="bad_op"):
        baseline.lifecycle("nope", {})
    step = _hist([100.0 + (i % 3) for i in range(24 * 14)] + [900.0 + (i % 3) for i in range(24 * 3)] + [100.0] * 8)
    assert baseline.trailing_in_baseline("tokens_per_request", step, 0) == 8
