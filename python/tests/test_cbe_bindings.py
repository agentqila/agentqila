"""Tests for CBE (Compression-Based Evaluation) and PolicyEngine pyo3 bindings."""
from __future__ import annotations
import json
import pytest
from context_compiler._core import RollingManifest, cbe_evaluate, PolicyEngine
from context_compiler.cbe import evaluate as cbe_evaluate_wrapped


def test_rolling_manifest_constructs():
    manifest = RollingManifest()
    assert manifest is not None


def test_cbe_evaluate_basic():
    manifest = RollingManifest()
    result = cbe_evaluate(manifest, "some context", "some task", "a response")
    assert 0.0 <= result.overall_score <= 1.0
    assert result.latency_us >= 0
    assert result.signal_count >= 1


def test_cbe_evaluate_to_json_round_trips():
    manifest = RollingManifest()
    result = cbe_evaluate(manifest, "context text", "task", "response text")
    parsed = json.loads(result.to_json())
    assert "groundedness" in parsed
    assert "hallucination" in parsed
    assert "relevancy" in parsed
    # Every optional category key is present in the JSON (even when null).
    category_keys = [
        "tool_validation", "safety", "reliability",
        "compliance", "multi_agent", "temporal",
    ]
    assert all(k in parsed for k in category_keys), (
        f"missing: {[k for k in category_keys if k not in parsed]}"
    )


def test_cbe_evaluate_with_tool_calls():
    manifest = RollingManifest()
    tool_calls = json.dumps([{
        "tool": "search", "args_json": "{}", "result_text": "found it",
        "status": "Success", "timestamp": 0,
    }])
    result = cbe_evaluate(
        manifest, "context", "task", "response",
        tool_calls_json=tool_calls, allowed_tools=["search"],
    )
    parsed = json.loads(result.to_json())
    assert parsed["tool_validation"] is not None


def test_cbe_evaluate_with_guardrail_engine_runs_safety():
    from context_compiler._core import GuardrailEngine
    manifest = RollingManifest()
    engine = GuardrailEngine.default_presets()
    result = cbe_evaluate(
        manifest, "context", "task", "response", guardrail_engine=engine,
    )
    parsed = json.loads(result.to_json())
    assert parsed["safety"] is not None
    assert result.signal_count == 2
    assert 0.0 <= result.overall_score <= 1.0
    # The engine is shared (Arc), not consumed: still usable afterwards.
    assert engine.rule_count > 0
    assert cbe_evaluate(
        manifest, "context", "task", "response", guardrail_engine=engine,
    ).signal_count == 2


def test_policy_engine_empty_scores_clean():
    engine = PolicyEngine.empty()
    result = engine.check("anything at all")
    assert result.score == 1.0
    assert result.violations == []


def test_policy_engine_from_yaml_detects_violation():
    yaml_config = """
version: "1.0"
policies:
  - name: no_competitor_mentions
    keywords: ["CompetitorX"]
    severity: critical
"""
    engine = PolicyEngine.from_yaml(yaml_config)
    result = engine.check("We work with CompetitorX occasionally.")
    assert result.score < 1.0
    assert len(result.violations) == 1
    assert result.violations[0].rule_name == "no_competitor_mentions"


def test_cbe_wrapper_attribute_access():
    manifest = RollingManifest()
    result = cbe_evaluate_wrapped(manifest, "context", "task", "response")
    assert result.groundedness.score is not None
    assert result.overall_score >= 0.0
    # A category this minimal surface doesn't compute should read as None,
    # not raise.
    assert result.reliability is None
