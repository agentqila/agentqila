"""Tests for the guardrail engine."""
from __future__ import annotations
import pytest
from context_compiler.guardrails import GuardrailEngine, GuardrailResult


def test_default_guardrails_pass_clean_text():
    """Clean text passes all default guardrails."""
    engine = GuardrailEngine()
    result = engine.check(text="Hello world", pii_count=0, secrets_count=0)
    assert result.passed is True
    assert result.action == "pass"


def test_pii_redact_action():
    """on_pii='redact' passes but flags PII."""
    engine = GuardrailEngine(on_pii="redact")
    result = engine.check(text="email found", pii_count=3, secrets_count=0)
    assert result.passed is True
    assert result.action == "redact"
    assert result.rule_name == "pii_detected"


def test_pii_block_action():
    """on_pii='block' blocks when PII detected."""
    engine = GuardrailEngine(on_pii="block")
    result = engine.check(text="has pii", pii_count=1, secrets_count=0)
    assert result.passed is False
    assert result.action == "block"


def test_secrets_block_action():
    """on_secrets='block' blocks when secrets detected."""
    engine = GuardrailEngine(on_secrets="block")
    result = engine.check(text="has secret", pii_count=0, secrets_count=1)
    assert result.passed is False
    assert result.action == "block"


def test_secrets_warn_action():
    """on_secrets='warn' passes but flags warning."""
    engine = GuardrailEngine(on_secrets="warn")
    result = engine.check(text="has secret", pii_count=0, secrets_count=1)
    assert result.passed is True
    assert result.action == "warn"


def test_custom_regex_rule_blocks():
    """Custom regex rule can block content."""
    engine = GuardrailEngine()
    engine.add_rule(
        name="no_sql_injection",
        pattern=r"(?i)(DROP|DELETE|TRUNCATE)\s+TABLE",
        action="block",
    )
    result = engine.check(text="DROP TABLE users;", pii_count=0, secrets_count=0)
    assert result.passed is False
    assert result.action == "block"
    assert result.rule_name == "no_sql_injection"


def test_custom_regex_rule_passes_clean():
    """Custom regex rule passes when pattern not found."""
    engine = GuardrailEngine()
    engine.add_rule(name="no_sql", pattern=r"DROP TABLE", action="block")
    result = engine.check(text="SELECT * FROM users", pii_count=0, secrets_count=0)
    assert result.passed is True


def test_custom_callable_rule():
    """Custom callable check can block based on arbitrary logic."""
    engine = GuardrailEngine()
    engine.add_check(
        name="max_length",
        check=lambda text: len(text) < 1000,
        action="block",
    )
    result = engine.check(text="x" * 2000, pii_count=0, secrets_count=0)
    assert result.passed is False
    assert result.rule_name == "max_length"


def test_custom_callable_rule_passes():
    """Custom callable passes when check returns True."""
    engine = GuardrailEngine()
    engine.add_check(name="max_length", check=lambda text: len(text) < 1000, action="block")
    result = engine.check(text="short", pii_count=0, secrets_count=0)
    assert result.passed is True


def test_multiple_rules_first_failure_wins():
    """When multiple rules fail, the first one's action is used."""
    engine = GuardrailEngine(on_pii="warn", on_secrets="block")
    result = engine.check(text="data", pii_count=1, secrets_count=1)
    # PII check runs first (warn), then secrets (block) — block wins
    assert result.passed is False
    assert result.action == "block"


def test_no_pii_no_secrets_passes():
    """Zero PII and zero secrets always passes built-in checks."""
    engine = GuardrailEngine(on_pii="block", on_secrets="block")
    result = engine.check(text="clean data", pii_count=0, secrets_count=0)
    assert result.passed is True


# ── Integration with interceptor ─────────────────────────────────

def test_interceptor_with_guardrails_blocks():
    """ContextInterceptor with guardrails blocks secrets in tool output."""
    from context_compiler.interceptor import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink

    sink = InMemorySink()
    cc = ContextInterceptor(
        safety=True,
        redact_pii=True,
        metrics_sink=sink,
        guardrails=True,
        on_secrets="block",
    )

    @cc.intercept
    def leaky_tool() -> str:
        return "Access key: AKIA1234567890ABCDEF and secret data here"

    result = leaky_tool()
    # Result should be blocked message, not the raw secret key
    assert "AKIA1234567890ABCDEF" not in result
    assert "BLOCKED" in result or result._cc_meta.guardrail_passed is False


def test_interceptor_blocks_secret_even_when_pii_triggers_first():
    """PII (warn/redact) and a secret in the same content: the secret's block must win.
    Only the first trigger used to be checked, so PII earlier in the list let the secret through."""
    from context_compiler.interceptor import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink

    cc = ContextInterceptor(safety=True, guardrails=True, redact_pii=True, on_secrets="block",
                            metrics_sink=InMemorySink(), context_window=0)
    text = "contact alice@example.com\nexport OPENAI_API_KEY=sk-" + "Q7" * 20
    out = str(cc.intercept_value(text, source="tool", name="Bash"))
    assert out.startswith("[BLOCKED") and "Q7" * 10 not in out
