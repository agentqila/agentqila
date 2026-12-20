"""Tests for evaluate_for_storage helper function."""
from __future__ import annotations
import json
import pytest
from context_compiler._core import PolicyEngine
from context_compiler.cbe import evaluate_for_storage


def test_evaluate_for_storage_without_policy():
    """Test evaluate_for_storage with policy_engine=None."""
    result = evaluate_for_storage(
        context="test context",
        task="test task",
        response="test response",
        policy_engine=None,
    )

    # Check the dict shape and basic properties
    assert isinstance(result, dict)
    assert "overall_score" in result
    assert "policy_score" in result
    assert "policy_violations" in result
    assert "breakdown" in result

    # Verify score is in valid range
    assert isinstance(result["overall_score"], float)
    assert 0.0 <= result["overall_score"] <= 1.0

    # Verify policy fields are unset
    assert result["policy_score"] is None
    assert result["policy_violations"] == []

    # Verify breakdown contains expected CBE categories
    breakdown = result["breakdown"]
    assert isinstance(breakdown, dict)
    assert "groundedness" in breakdown


def test_evaluate_for_storage_with_policy_clean():
    """Test evaluate_for_storage with an empty PolicyEngine (no violations)."""
    policy_engine = PolicyEngine.empty()
    result = evaluate_for_storage(
        context="test context",
        task="test task",
        response="test response",
        policy_engine=policy_engine,
    )

    # Verify policy score is perfect when no violations
    assert result["policy_score"] == 1.0
    assert result["policy_violations"] == []


def test_evaluate_for_storage_with_policy_violation():
    """Test evaluate_for_storage with a PolicyEngine that has matching rule."""
    yaml_config = """
version: "1.0"
policies:
  - name: no_secret_keywords
    keywords: ["SECRET_TOKEN"]
    severity: critical
"""
    policy_engine = PolicyEngine.from_yaml(yaml_config)
    response_with_violation = "This contains SECRET_TOKEN in the response"
    result = evaluate_for_storage(
        context="test context",
        task="test task",
        response=response_with_violation,
        policy_engine=policy_engine,
    )

    # Verify a violation was detected
    assert result["policy_score"] < 1.0
    assert len(result["policy_violations"]) == 1

    # Verify violation structure
    violation = result["policy_violations"][0]
    assert isinstance(violation, dict)
    assert violation["rule_name"] == "no_secret_keywords"
    assert "matched_text" in violation
    assert "severity" in violation


def test_evaluate_for_storage_is_json_serializable():
    """Test that evaluate_for_storage result is JSON-serializable."""
    result = evaluate_for_storage(
        context="test context",
        task="test task",
        response="test response",
    )

    # This should not raise—it's a concrete property both downstream
    # callers depend on (Postgres JSONB write).
    json_str = json.dumps(result)
    assert isinstance(json_str, str)

    # Verify round-trip
    parsed = json.loads(json_str)
    assert parsed["overall_score"] == result["overall_score"]


def test_empty_manifest_hallucination_is_not_measured():
    """No provenance is available to evaluate_for_storage: hallucination is None, not 0, and the overall score
    is the 4/7 groundedness + 3/7 relevancy reweighting."""
    result = evaluate_for_storage(
        context="the login function checks the password",
        task="how does login work",
        response="login checks the password with UserManager and SessionCache",
    )
    assert result["hallucination_score"] is None
    assert result["breakdown"]["hallucination"]["measured"] is False
    expected = (result["groundedness_score"] * 4 + result["relevancy_score"] * 3) / 7
    assert abs(result["overall_score"] - expected) < 1e-4
