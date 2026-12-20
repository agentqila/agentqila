//! Usage parsing parity: `UsageRow::from_usage` / `from_usage_family` against `python/tests/fixtures/usage_rows.json`,
//! the cases `llm_usage.usage_row` (the `_core.usage_row` binding) and Node's `BudgetBook.charge` are checked against
//! too (Anthropic, OpenAI chat-completions and OpenAI Responses usage shapes, RM4).
use cc_rules::budget::BudgetBook;
use cc_rules::cost::{is_openai_usage, usage_row_json, Prices, UsageRow};
use serde_json::{json, Value};
use std::path::PathBuf;

fn cases() -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/usage_rows.json");
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {}: {e}", path.display()));
    let v: Value = serde_json::from_str(&text).expect("usage_rows.json is JSON");
    v["cases"].as_array().expect("cases").clone()
}

fn row_json(r: &UsageRow) -> Value {
    json!({"input_tokens": r.input, "cache_read_tokens": r.cache_read, "cache_write_tokens": r.cache_write,
           "cache_write_1h_tokens": r.cache_write_1h, "output_tokens": r.output})
}

#[test]
fn usage_rows_match_the_shared_fixture() {
    let all = cases();
    assert!(all.len() >= 30, "RM4: at least 30 usage objects");
    let prices = Prices::from_json(cc_rules::cost::BUNDLED_PRICES).unwrap();
    let book = BudgetBook::new();
    book.set_prices(cc_rules::cost::BUNDLED_PRICES).unwrap();
    for c in all {
        let name = c["name"].as_str().unwrap();
        let fam = cc_shape::Family::parse(c["family"].as_str().unwrap()).expect("family");
        let by_family = UsageRow::from_usage_family(fam, &c["usage"]);
        assert_eq!(row_json(&by_family), c["row"], "case {name} (family)");
        assert_eq!(row_json(&UsageRow::from_usage(&c["usage"])), c["row"], "case {name} (shape)");
        let model = c["model"].as_str().unwrap();
        let micros = (prices.cost(model, &by_family) * 1e6).round() as i64;
        assert_eq!(micros, c["micros"].as_i64().unwrap(), "case {name} (micro-dollars)");
        let charged = book.charge_family("ws_rm4", model, c["family"].as_str().unwrap(), &c["usage"].to_string(), 1_791_779_400.0);
        assert_eq!(charged, Ok(micros), "case {name} (budget charge)");
        assert_eq!(book.charge("ws_rm4", model, &c["usage"].to_string(), 1_791_779_400.0), Ok(micros), "case {name} (charge by shape)");
        let bound: Value = serde_json::from_str(&usage_row_json(c["family"].as_str().unwrap(), model, &c["usage"].to_string()).unwrap()).unwrap();
        assert_eq!(bound["model"], model);
        for k in ["input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens"] {
            assert_eq!(bound[k], c["row"][k], "case {name} (binding {k})");
        }
        if fam == cc_shape::Family::OpenaiResponses {
            // RM4: input + cache read is the reported input; output is output_tokens (reasoning is inside it)
            let n = |v: &Value| cc_rules::cost::py_int(Some(v)).unwrap_or(0).max(0);
            assert_eq!(by_family.input + by_family.cache_read, n(&c["usage"]["input_tokens"]), "case {name}");
            assert_eq!(by_family.output, n(&c["usage"]["output_tokens"]), "case {name}");
            assert_eq!((by_family.cache_write, by_family.cache_write_1h), (0, 0), "case {name}");
        }
    }
}

#[test]
fn an_unknown_family_charges_nothing() {
    let book = BudgetBook::new();
    assert_eq!(book.charge_family("ws", "gpt-4o", "sk-secret", "{}", 1_791_779_400.0), Err("invalid family".into()));
    assert_eq!(book.take_deltas(), "[]");
}

#[test]
fn openai_usage_is_told_apart_from_anthropic() {
    assert!(is_openai_usage(&json!({"prompt_tokens": 1, "completion_tokens": 1})));
    assert!(!is_openai_usage(&json!({"input_tokens": 1, "output_tokens": 1})));
    assert!(!is_openai_usage(&json!({"input_tokens": 1, "prompt_tokens": 1})));
    let r = UsageRow::from_usage(&json!({"prompt_tokens": 2006, "completion_tokens": 300,
                                         "prompt_tokens_details": {"cached_tokens": 1920}}));
    assert_eq!((r.input, r.cache_read, r.cache_write, r.output), (86, 1920, 0, 300));
    assert_eq!(r.in_tokens(), 2006);
}
