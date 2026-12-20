"""Tests for the MonitorConfig PyO3 binding."""
import pytest


def test_default_config():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    assert config.should_compress("tool", 100) is True
    assert config.should_compress("user_message", 100) is False
    assert config.should_scan_pii("llm_response") is True
    assert config.should_run_guardrails("system_prompt") is False


def test_tool_compressed_above_threshold():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    # min_tokens for tool is 50
    assert config.should_compress("tool", 30) is False
    assert config.should_compress("tool", 100) is True


def test_user_message_never_compressed():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    # compress=False for user_message regardless of token count
    assert config.should_compress("user_message", 100) is False
    assert config.should_compress("user_message", 10000) is False


def test_system_prompt_no_pii_no_guardrails():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    assert config.should_scan_pii("system_prompt") is False
    assert config.should_run_guardrails("system_prompt") is False


def test_unknown_source_permissive_default():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    policy = config.policy_for("unknown_source")
    assert policy.compress is True
    assert policy.scan_pii is True
    assert policy.guardrails is True
    assert policy.log_metrics is True


def test_custom_yaml():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig.from_yaml("""
sources:
  tool:
    compress: true
    min_tokens: 200
    scan_pii: false
    guardrails: true
    log_content: true
    log_metrics: true
spans:
  heavy-task:
    budget_limit: 200000
    max_tool_calls: 20
""")
    assert config.should_compress("tool", 100) is False
    assert config.should_compress("tool", 300) is True
    assert config.should_scan_pii("tool") is False
    assert config.span_policy("heavy-task").budget_limit == 200000
    assert config.span_policy("heavy-task").max_tool_calls == 20


def test_span_override_log_content():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig.from_yaml("""
sources:
  user_message:
    compress: false
    min_tokens: 500
    scan_pii: true
    guardrails: true
    log_content: false
    log_metrics: true
spans:
  debug-span:
    budget_limit: 128000
    max_tool_calls: 10
    alert_on_pii: true
    log_content: true
""")
    # user_message normally doesn't log content
    assert config.should_log_content("user_message") is False
    # but in debug-span, the span override forces it on
    assert config.should_log_content("user_message", "debug-span") is True


def test_policy_for_tool_defaults():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    policy = config.policy_for("tool")
    assert policy.compress is True
    assert policy.min_tokens == 50
    assert policy.scan_pii is True
    assert policy.guardrails is True
    assert policy.log_content is True
    assert policy.log_metrics is True


def test_span_policy_default_fallback():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    # "nonexistent" span falls back to "default" span
    sp = config.span_policy("nonexistent")
    assert sp.budget_limit == 128000
    assert sp.max_tool_calls == 10
    assert sp.alert_on_pii is True


def test_span_policy_direct():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    sp = config.span_policy("default")
    assert sp.budget_limit == 128000


def test_invalid_yaml_raises():
    from context_compiler._core import MonitorConfig

    with pytest.raises(Exception):
        MonitorConfig.from_yaml("sources: [this: is: invalid: yaml: ::::")


def test_should_log_metrics_defaults():
    from context_compiler._core import MonitorConfig

    config = MonitorConfig()
    # All default sources have log_metrics=True
    for source in ("tool", "user_message", "system_prompt", "llm_response", "memory", "mcp", "rag"):
        assert config.should_log_metrics(source) is True
