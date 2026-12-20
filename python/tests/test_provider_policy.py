"""Provider/client policy via the native cc-policy binding."""
import json
import sys
import types

from context_compiler.provider_policy import RULES, policy_on, resolve_policy

CC_HEADERS = [("anthropic-version", "2023-06-01"), ("User-Agent", "claude-cli/2.1.291 (external, cli)")]


def test_claude_code_on_anthropic():
    p = resolve_policy("claude-opus-5-5", "/v1/messages?beta=true", CC_HEADERS)
    assert (p["provider"], p["client"], p["model"]) == ("anthropic", "claude_code", "claude-opus-5-5")
    # Claude Code places its own cache_control markers: auto cache stays off for it.
    assert not policy_on(p, "auto_cache") and not policy_on(p, "model_routing")
    assert set(p["rules"]) == set(RULES)
    assert policy_on(p, "cache_pricing") and policy_on(p, "history_byte_stable")
    assert p["pricing"] == "anthropic" and p["warnings"] == []
    # The user's own agent: no PII masking, secrets warned on instead of blocked.
    assert not policy_on(p, "pii_redaction") and not policy_on(p, "secrets_block")


def test_rules_mirror_matches_native():
    """RULES here is a copy of cc-policy's list; resolving any request returns exactly those rules."""
    p = resolve_policy("m", "/v1/messages", CC_HEADERS)
    assert tuple(sorted(p["rules"])) == tuple(sorted(RULES))
    assert "pii_redaction" in RULES and "secrets_block" in RULES


def test_other_clients_keep_pii_redaction_and_secret_blocking():
    for path, headers, system in [
        ("/v1/messages", [("anthropic-version", "2023-06-01"), ("User-Agent", "anthropic-python/1.2.0")], ""),
        ("/v1/chat/completions", [("User-Agent", "OpenAI/Python 2.1.0")], ""),
        ("/api/generate", [], ""),
    ]:
        p = resolve_policy("m", path, headers, system)
        assert policy_on(p, "pii_redaction") and policy_on(p, "secrets_block"), (path, p["client"])


def test_safety_rules_overridable_from_config():
    p = resolve_policy("m", "/v1/messages", CC_HEADERS,
                       overrides={"anthropic+claude_code": {"pii_redaction": True, "secrets_block": True}})
    assert policy_on(p, "pii_redaction") and policy_on(p, "secrets_block") and p["warnings"] == []


def test_openai_allows_model_routing():
    p = resolve_policy("gpt-5", "/v1/chat/completions", [("User-Agent", "OpenAI/Python 2.1.0")])
    assert p["provider"] == "openai" and policy_on(p, "model_routing") and not policy_on(p, "auto_cache")


def test_overrides_apply_and_bad_keys_warn():
    p = resolve_policy("m", "/v1/messages", CC_HEADERS,
                       overrides={"anthropic+*": {"auto_cache": False}, "x+y": {}})
    assert not policy_on(p, "auto_cache")
    assert len(p["warnings"]) == 1 and "x+y" in p["warnings"][0]


def test_header_values_never_appear_in_result():
    secret = "sk-" "ant-api03-" + "S" * 40
    p = resolve_policy("m", "/v1/messages", CC_HEADERS + [("x-api-key", secret)])
    assert "SSSSSSSS" not in json.dumps(p)


def test_fail_open_when_native_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "context_compiler._core", types.ModuleType("context_compiler._core"))
    p = resolve_policy("m", "/v1/messages", CC_HEADERS)
    assert p["provider"] == "generic" and policy_on(p, "history_byte_stable")
    assert not policy_on(p, "auto_cache") and p["warnings"][0].startswith("policy unavailable")
    # Fail safe, not open, for the safety rules: masking and blocking stay on.
    assert policy_on(p, "pii_redaction") and policy_on(p, "secrets_block")


def test_policy_on_tolerates_garbage():
    assert policy_on(None, "auto_cache") is False
    assert policy_on({"rules": None}, "x") is False


def test_unknown_model_still_resolves_from_path_and_headers():
    p = resolve_policy("", "/v1/messages", CC_HEADERS)
    assert p["provider"] == "anthropic" and p["model"] == ""
