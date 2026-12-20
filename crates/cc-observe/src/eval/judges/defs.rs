//! A judge version: validation, canonical hash and the schema the UI builds its dropdowns from.

use serde_json::{json, Value};

use super::{num, s, strs};
use crate::eval::dataset::canonical_json;
use crate::quality_ab::pin_hash;

/// `unit_0_1` is a score computed directly (a deterministic check or a webhook); a model judge answers 1-5 or pass/fail.
pub const SCALES: [&str; 3] = ["binary", "ordinal_1_5", "unit_0_1"];
pub const SCOPE_KINDS: [&str; 6] = ["system", "org", "department", "workspace", "application", "agent"];
pub const TRIGGERS: [&str; 1] = ["run_completed"];
pub const EVIDENCE: [&str; 5] = ["input", "response", "retrieval_context", "plan", "tool_calls"];
pub const PLACEHOLDERS: [&str; 5] = ["input", "output", "expected", "context", "tool_calls"];
/// `stub` never opens a socket (tests and dry runs); `openai` and `anthropic` are the two live wire formats; `default`
/// means the judge model chosen in Settings > Evaluation (a built-in judge has no model of its own; the price is then
/// resolved at run time and an unknown price is a refusal).
pub const PROVIDERS: [&str; 4] = ["anthropic", "default", "openai", "stub"];
pub const FILTER_FIELDS: [&str; 5] = ["workspaces", "applications", "agents", "models", "tags"];
pub const VERSION_STATES: [&str; 3] = ["draft", "published", "retired"];
/// The review stages layered on the stored state (`published` = approved, active or retired once approved).
pub const STAGES: [&str; 5] = super::govern::STAGES;
pub const EXEC_STATES: [&str; 7] = ["queued", "claimed", "done", "failed", "dead", "skipped", "unscored"];
pub const SKIP_CODES: [&str; 24] = [
    "coverage_off", "metadata", "sealed", "encrypted", "no_content", "not_measurable", "too_large", "budget",
    "backpressure", "duplicate", "rule_paused_cap", "judge_archived", "no_price", "kill_switch", "rule_cap",
    "workspace_cap", "judging_off", "judge_cap", "org_cap", "rate_limit", "model_not_allowed", "policy_refused", "not_applicable", "judge_test_mode",
];
pub const MAX_PROMPT_CHARS: usize = 8_000;
pub const MAX_LABELS: usize = 8;
pub const MAX_LABEL_CHARS: usize = 40;

/// Largest USD a single call may be estimated at before it is refused outright.
pub const PER_CALL_CEILING_USD: f64 = 0.50;
/// Defaults (D18).
pub const DEFAULT_RULE_CAP_USD: f64 = 2.0;
pub const DEFAULT_WORKSPACE_CAP_USD: f64 = 5.0;
pub const SAMPLING_CEILING_PCT: f64 = 25.0;
pub const SAMPLING_CEILING_FREE_BELOW_USD: f64 = 1.0;
pub const BREAKER_MULTIPLE: f64 = 3.0;

pub fn schema() -> Value {
    json!({
        "scales": SCALES, "scope_kinds": SCOPE_KINDS, "triggers": TRIGGERS, "evidence": EVIDENCE,
        "placeholders": PLACEHOLDERS, "providers": PROVIDERS, "filter_fields": FILTER_FIELDS,
        "version_states": VERSION_STATES, "stages": STAGES, "config": super::config::schema(), "policy": super::govern::policy_schema(), "execution_states": EXEC_STATES, "skip_codes": SKIP_CODES,
        "target_kinds": ["judge", "collection"], "member_kinds": ["judge", "metric"],
        "free_metrics": super::collections::FREE_METRICS,
        "limits": {"max_prompt_chars": MAX_PROMPT_CHARS, "max_labels": MAX_LABELS, "max_label_chars": MAX_LABEL_CHARS,
            "per_call_ceiling_usd": PER_CALL_CEILING_USD, "default_rule_cap_usd": DEFAULT_RULE_CAP_USD,
            "default_workspace_cap_usd": DEFAULT_WORKSPACE_CAP_USD, "sampling_ceiling_pct": SAMPLING_CEILING_PCT,
            "max_sample_pct": 100.0, "max_members": super::collections::MAX_MEMBERS},
    })
}

/// Placeholders written as `{word}` in the prompt (a brace pair around an identifier).
fn placeholders_in(prompt: &str) -> Vec<String> {
    let b: Vec<char> = prompt.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        if b[i] == '{' {
            if let Some(j) = b[i + 1..].iter().position(|c| *c == '}') {
                let w: String = b[i + 1..i + 1 + j].iter().collect();
                if !w.is_empty() && w.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                    out.push(w);
                }
            }
        }
        i += 1;
    }
    out
}

/// Every problem with a version body; empty means valid. Codes are stable and content-free.
pub fn validate(body: &Value) -> Vec<Value> {
    let mut errs = Vec::new();
    let cfg_errs = super::config::validate_config(body);
    let mut e = |field: &str, code: &str, msg: String| errs.push(json!({"field": field, "code": code, "message": msg}));
    let free = super::config::is_free(body);
    let prompt = s(body, "prompt");
    if prompt.trim().is_empty() && !free {
        e("prompt", "required", "The criteria text is required.".into());
    }
    if prompt.chars().count() > MAX_PROMPT_CHARS {
        e("prompt", "too_long", format!("The criteria text is at most {MAX_PROMPT_CHARS} characters."));
    }
    for p in placeholders_in(prompt) {
        if !PLACEHOLDERS.contains(&p.as_str()) {
            e("prompt", "unknown_placeholder", format!("{{{p}}} is not a placeholder; use {{input}}, {{output}}, {{context}} or {{tool_calls}}."));
        }
    }
    let scale = s(body, "scale");
    if !SCALES.contains(&scale) {
        e("scale", "bad_scale", "Scale must be binary, ordinal_1_5 or unit_0_1.".into());
    } else if scale == "unit_0_1" && !free {
        e("scale", "scale_needs_check", "A model judge answers on binary or ordinal_1_5; unit_0_1 is for checks and webhooks.".into());
    }
    let ev = strs(body, "evidence");
    if ev.is_empty() {
        e("evidence", "required", "Pick the evidence the judge reads.".into());
    }
    for x in &ev {
        if !EVIDENCE.contains(&x.as_str()) {
            e("evidence", "bad_evidence", format!("'{x}' is not an evidence kind."));
        }
    }
    if prompt.contains("{context}") && !ev.iter().any(|x| x == "retrieval_context") {
        e("evidence", "context_needs_evidence", "{context} needs the retrieval_context evidence.".into());
    }
    if prompt.contains("{tool_calls}") && !ev.iter().any(|x| x == "tool_calls") {
        e("evidence", "tool_calls_needs_evidence", "{tool_calls} needs the tool_calls evidence.".into());
    }
    if free {
        let labels = strs(body, "labels");
        if labels.len() > MAX_LABELS {
            e("labels", "bad_labels", format!("At most {MAX_LABELS} labels."));
        }
        errs.extend(cfg_errs);
        return errs;
    }
    let provider = s(body, "provider");
    if !PROVIDERS.contains(&provider) {
        e("provider", "bad_provider", "Pick a provider from the list.".into());
    }
    if s(body, "model").trim().is_empty() && provider != "default" {
        e("model", "required", "Pick a model.".into());
    }
    if provider != "stub" && provider != "default" {
        let (pi, po) = (num(body, "price_in_per_mtok"), num(body, "price_out_per_mtok"));
        let ok = |p: Option<f64>| p.map_or(false, |x| x.is_finite() && x >= 0.0);
        if !(ok(pi) && ok(po) && pi.unwrap_or(0.0) + po.unwrap_or(0.0) > 0.0) {
            e("model", "no_price", "Only models with a known price can judge: the cap cannot be enforced without one.".into());
        }
    }
    let labels = strs(body, "labels");
    if labels.len() > MAX_LABELS || labels.iter().any(|l| l.is_empty() || l.chars().count() > MAX_LABEL_CHARS) {
        e("labels", "bad_labels", format!("At most {MAX_LABELS} labels of 1-{MAX_LABEL_CHARS} characters."));
    }
    errs.extend(cfg_errs);
    errs
}

/// The audited hash: blake3 of the canonical JSON of the body (keys sorted, no whitespace).
pub fn body_hash(body: &Value) -> String {
    pin_hash(&canonical_json(body))
}

pub fn validate_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("validate_version needs a 'body'")?;
    let errs = validate(body);
    Ok(json!({"valid": errs.is_empty(), "errors": errs, "hash": if errs.is_empty() { Value::String(body_hash(body)) } else { Value::Null }}))
}

pub fn hash_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("hash_version needs a 'body'")?;
    Ok(json!({"hash": body_hash(body)}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn good() -> Value {
        json!({"prompt": "Rate {output} for {input}", "scale": "ordinal_1_5", "evidence": ["input", "response"],
               "provider": "anthropic", "model": "m", "price_in_per_mtok": 1.0, "price_out_per_mtok": 5.0, "labels": []})
    }

    #[test]
    fn a_good_body_is_valid_and_hash_ignores_key_order() {
        assert!(validate(&good()).is_empty());
        let a = good();
        let b: Value = serde_json::from_str(r#"{"labels":[],"price_out_per_mtok":5.0,"price_in_per_mtok":1.0,"model":"m","provider":"anthropic","evidence":["input","response"],"scale":"ordinal_1_5","prompt":"Rate {output} for {input}"}"#).unwrap();
        assert_eq!(body_hash(&a), body_hash(&b));
        let mut c = good();
        c["prompt"] = json!("different");
        assert_ne!(body_hash(&a), body_hash(&c));
    }

    #[test]
    fn unknown_placeholder_scale_and_unpriced_model_are_refused() {
        let mut b = good();
        b["prompt"] = json!("Rate {outptu}");
        b["scale"] = json!("0-10");
        b["price_in_per_mtok"] = json!(0.0);
        b["price_out_per_mtok"] = json!(0.0);
        let codes: Vec<String> = validate(&b).iter().map(|e| e["code"].as_str().unwrap().to_string()).collect();
        for c in ["unknown_placeholder", "bad_scale", "no_price"] {
            assert!(codes.contains(&c.to_string()), "{c} in {codes:?}");
        }
    }

    #[test]
    fn context_placeholder_needs_context_evidence_and_stub_needs_no_price() {
        let mut b = good();
        b["prompt"] = json!("{context} {output}");
        assert!(validate(&b).iter().any(|e| e["code"] == "context_needs_evidence"));
        let st = json!({"prompt": "x {output}", "scale": "binary", "evidence": ["response"], "provider": "stub", "model": "stub"});
        assert!(validate(&st).is_empty());
    }

    #[test]
    fn the_default_provider_needs_no_model_or_price_here() {
        let d = json!({"prompt": "x {output}", "scale": "ordinal_1_5", "evidence": ["response"], "provider": "default"});
        assert!(validate(&d).is_empty());
    }

    #[test]
    fn json_braces_in_a_prompt_are_not_placeholders() {
        let mut b = good();
        b["prompt"] = json!("Reply {\"score\": 1} about {output}");
        assert!(validate(&b).is_empty());
    }
}
