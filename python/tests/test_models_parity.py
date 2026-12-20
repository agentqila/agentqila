"""Parity (E16, migration by wrapping): the role bindings derived from the existing settings name exactly the model, endpoint,
price and credential reference those settings produce today. The old settings stay the inputs and keep their behaviour;
these tests build the real objects from them (the evaluation judge, the clarity judge config, the upstream) and compare."""
from __future__ import annotations

import json

import pytest

from context_compiler import eval_judging as ejs, models_store as ms
from context_compiler.prompt_scoring.config import PromptScoringConfig, apply_instance_settings

SCENARIOS = {
    "defaults": {},
    "anthropic_pinned": {"CC_EVAL_JUDGE_MODEL": "claude-sonnet-5-5", "CC_EVAL_JUDGING": "content"},
    "local_ollama": {"CC_EVAL_JUDGE_PROVIDER": "local_ollama", "CC_EVAL_JUDGE_MODEL": "qwen2.5:7b", "CC_EVAL_JUDGING": "content"},
    "openai_compatible": {"CC_EVAL_JUDGE_PROVIDER": "openai_compatible", "CC_EVAL_JUDGE_MODEL": "gpt-4o", "CC_EVAL_JUDGE_BASE_URL": "https://api.example.com/v1",
                          "CC_EVAL_JUDGE_KEY_ENV": "CC_MODEL_SECRET_MY_JUDGE", "CC_EVAL_JUDGE_PRICE_IN": "2.5", "CC_EVAL_JUDGE_PRICE_OUT": "10"},
    "clarity_and_upstream": {"CC_CLARITY_JUDGE_URL": "http://localhost:11500", "CC_CLARITY_JUDGE_MODEL": "qwen2.5:3b", "CC_CLARITY_JUDGE_TIMEOUT_S": "90",
                             "CC_UPSTREAM": "http://litellm.internal:4000"},
}


def _eff(env: dict) -> tuple:
    values, sources = ms.settings_values(env)
    out = ms.effective(values, sources)
    conns = {c["connection_id"]: c for c in out["connections"]}
    binds = {b["role"]: b for b in out["bindings"]}
    return values, sources, conns, binds


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_judge_binding_matches_the_judge_the_settings_build(name):
    env = SCENARIOS[name]
    values, _, conns, binds = _eff(env)
    price = ms._core.eval_judging_price(values["judge_provider"], values["judge_model"],
                                        float(values["judge_price_in"]) if values["judge_price_in"] else None,
                                        float(values["judge_price_out"]) if values["judge_price_out"] else None)
    b, c = binds["judge"], conns[binds["judge"]["connection_id"]]
    assert b["model"] == values["judge_model"]
    assert b["handling"] == ("redacted" if values["evaluation_judging"] == "content" else "metadata_only")
    assert b["active"] == (values["evaluation_judging"] == "content")
    assert b["spend_cap_usd_day"] == float(values["daily_cap_usd"])
    row = c["cost_table"][b["model"]]
    if price is None:
        assert row == {"price_in": None, "price_out": None}  # unknown stays unknown, never zero
    else:
        assert (row["price_in"], row["price_out"]) == price
    # the object the existing code would build from the same settings agrees on endpoint, model and key variable
    try:
        judge = ejs.build_judge(values, {**env, values["judge_key_env"]: "x"})
    except ValueError:
        judge = None  # not buildable today (no price or no URL): the binding says so by an unknown price or an incomplete connection
        assert price is None or c["incomplete"]
    if judge is not None:
        assert c["endpoint"] == judge.base_url
        assert c["models"] == [judge.name]
        assert c["credential"] == ("env:" + values["judge_key_env"] if values["judge_provider"] != "local_ollama" else "")
    # the data class follows the provider and where it is
    expect = {"anthropic": "third_party", "local_ollama": "local"}.get(values["judge_provider"])
    if expect:
        assert c["data_class"] == expect
    assert b["source"]["deprecated"] is True and b["source"]["read_only"] is True


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_classifier_binding_matches_the_clarity_judge_config(name):
    env = SCENARIOS[name]
    cfg = PromptScoringConfig()
    apply_instance_settings(cfg, {}, env)
    _, _, conns, binds = _eff(env)
    b = binds["classifier"]
    assert b["model"] == cfg.judge_model
    assert conns[b["connection_id"]]["endpoint"] == cfg.judge_url
    assert b["timeout_s"] == cfg.judge_timeout_s


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_upstream_binding_matches_cc_upstream(name):
    env = SCENARIOS[name]
    from context_compiler.doctor import DEFAULT_UPSTREAM
    _, _, conns, binds = _eff(env)
    assert conns[binds["upstream"]["connection_id"]]["endpoint"] == (env.get("CC_UPSTREAM") or DEFAULT_UPSTREAM).strip()
    assert binds["upstream"]["source"]["kind"] == ("settings" if env.get("CC_UPSTREAM") else "default")


def test_wrapping_changes_nothing_it_reads():
    """Calling the wrapper leaves the settings registries and the environment exactly as they were."""
    env = dict(SCENARIOS["openai_compatible"])
    before = json.dumps(ejs.resolve({}, env, "content"), sort_keys=True)
    _eff(env)
    assert json.dumps(ejs.resolve({}, env, "content"), sort_keys=True) == before
    assert env == SCENARIOS["openai_compatible"]


def test_wrapped_connections_hold_no_secret_value():
    env = {**SCENARIOS["openai_compatible"], "MY_JUDGE_KEY": "sk-live-abcdefghijklmnopqrstuvwxyz0123456789"}
    values, sources, _, _ = _eff(env)
    assert "sk-live" not in json.dumps(ms.effective(values, sources))
