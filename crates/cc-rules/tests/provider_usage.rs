//! Usage read through provider profiles: the shared fixture's `usage` cases, and the guarantee that the `openai`
//! profile reads exactly what the chat reader reads (so reading through a profile moves no existing figure).
use cc_rules::cost::{usage_row_profile_json, UsageRow};
use cc_policy::providers::Registry;
use serde_json::{json, Value};
use std::path::PathBuf;

#[test]
fn profile_usage_rows_match_the_shared_fixture() {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/provider_profiles.json");
    let f: Value = serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap();
    for c in f["usage"].as_array().unwrap() {
        let name = c["name"].as_str().unwrap();
        let out: Value = serde_json::from_str(&usage_row_profile_json(c["profile"].as_str().unwrap(), "m", &c["usage"].to_string()).unwrap()).unwrap();
        for k in ["input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens"] {
            assert_eq!(out[k], c["row"][k], "{name} {k}");
        }
    }
    assert_eq!(usage_row_profile_json("nope", "m", "{}"), Err("bad_profile"));
    assert_eq!(usage_row_profile_json("openai", "m", "[1]"), Err("bad_usage"));
}

#[test]
fn the_openai_profile_reads_chat_usage_like_the_chat_reader() {
    let reg = Registry::builtin();
    let openai = reg.get("openai").unwrap();
    for usage in [
        json!({"prompt_tokens": 100, "completion_tokens": 20}),
        json!({"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 30}}),
        json!({"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 99}}),
        json!({"prompt_tokens": 0, "completion_tokens": 0}),
        json!({"prompt_tokens": 7, "completion_tokens": 3, "prompt_tokens_details": {}}),
    ] {
        assert_eq!(UsageRow::from_profile(openai, &usage), UsageRow::from_usage_family(cc_shape::Family::OpenaiChat, &usage), "{usage}");
    }
    let anth = reg.get("anthropic").unwrap();
    let u = json!({"input_tokens": 5, "output_tokens": 6, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 8,
                   "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 5}});
    assert_eq!(UsageRow::from_profile(anth, &u), UsageRow::from_usage_family(cc_shape::Family::Anthropic, &u));
}

#[test]
fn operator_prices_make_a_model_priced_and_never_move_an_existing_price() {
    use cc_rules::cost::{Prices, BUNDLED_PRICES};
    let mut prices = Prices::from_json(BUNDLED_PRICES).unwrap();
    assert!(prices.lookup("acme-large-1").is_none(), "unpriced is None, never zero");
    let text = json!({"schema": "cc.providers/1", "profiles": [{"id": "acme", "family": "openai_chat", "hosts": ["llm.acme.corp"],
        "auth": {"kind": "bearer"}, "usage": {"input": ["prompt_tokens"], "output": ["completion_tokens"]},
        "pricing": {"acme-large": {"input": 1.0, "output": 4.0, "cache_read": 0.1}, "gpt-4o": {"input": 99.0, "output": 99.0}}}]}).to_string();
    let (r, _) = Registry::builtin().with_operator(&text).unwrap();
    let before = prices.get("gpt-4o");
    prices.extend_with_profile_prices(&r.price_rows());
    assert_eq!(prices.get("gpt-4o"), before);
    let (p, _) = prices.lookup("acme-large-1").unwrap();
    assert_eq!((p.input, p.output, p.cached_input), (1.0, 4.0, 0.1));
}

#[test]
fn the_bedrock_profile_reads_converse_usage_like_the_bedrock_reader() {
    let reg = Registry::builtin();
    let bedrock = reg.get("bedrock").unwrap();
    for usage in [
        json!({"inputTokens": 60, "outputTokens": 20, "totalTokens": 80}),
        json!({"inputTokens": 60, "outputTokens": 20, "cacheReadInputTokens": 40, "cacheWriteInputTokens": 0, "totalTokens": 120}),
        json!({"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheWriteInputTokens": 4}),
        json!({}),
    ] {
        assert_eq!(UsageRow::from_profile(bedrock, &usage), UsageRow::from_usage_family(cc_shape::Family::BedrockConverse, &usage), "{usage}");
    }
}
