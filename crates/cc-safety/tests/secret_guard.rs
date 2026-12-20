//! The Rust secret guard equals the proxy's Python one, on the fixtures recorded from it
//! (`tests/secret_guard/cases.json`, `scripts/secret_guard_fixtures.py`).
//!
//! Each piece case is checked twice:
//! - the decision the proxy now takes from Rust: [`check`] on exactly what the Python guard step was given (the text
//!   after the proxy's compression, the source, the counts) equals the recorded decision, block marker and trace
//!   outcomes;
//! - the embedded runtime's pipeline, which does not compress: [`detect`] then [`check`] on the input equals the
//!   recorded counts, decision and forwarded text, wherever the proxy's compression left the text as it was (the only
//!   pieces it reworded are sub-agent results, which the dictionary rewrites; they are counted and named).
//!
//! Each reply case: [`scan_reply`] on the reply text equals `_check_response_text`'s verdict, text and findings.
use cc_safety::secret_guard::{check, detect, outcome, pii_outcome, scan_reply};
use cc_safety::{GuardrailEngine, SafetyScanner};
use serde_json::Value;
use std::collections::BTreeSet;

fn cases() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/secret_guard/cases.json");
    serde_json::from_str(&std::fs::read_to_string(path).expect("cases.json")).expect("cases.json parses")
}

fn text_of(texts: &Value, id: &str) -> String {
    match &texts[id] {
        Value::String(s) => s.clone(),
        r => format!("{}{}", r["repeat"].as_str().unwrap().repeat(r["times"].as_u64().unwrap() as usize), r["suffix"].as_str().unwrap()),
    }
}

fn s(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}

fn n(v: &Value) -> usize {
    v.as_u64().unwrap_or(0) as usize
}

fn types(v: &Value) -> Vec<String> {
    v.as_array().into_iter().flatten().map(|t| s(t).to_string()).collect()
}

#[test]
fn request_pieces_equal_the_proxy() {
    let doc = cases();
    let (engine, scanner) = (GuardrailEngine::default_presets(), SafetyScanner::new());
    let pieces = doc["pieces"].as_array().unwrap();
    assert!(pieces.len() > 1000, "the corpus is all there");
    let (mut decided, mut piped) = (0, 0);
    let mut reworded = BTreeSet::new();
    for c in pieces {
        let id = format!("{} {} redact={} on_secrets={}", s(&c["text"]), s(&c["source"]), c["redact_pii"], c["on_secrets"]);
        let rec = &c["o0"]["record"];
        if rec.is_null() {
            assert_eq!(text_of(&doc["texts"], s(&c["text"])), "", "{id}: only the empty piece skips the guard");
            continue;
        }
        let on = c["on_secrets"].as_str();
        let want = (rec["passed"].as_bool().unwrap(), s(&rec["action"]), s(&rec["rule"]), rec["blocked"].as_bool().unwrap(), s(&rec["secret_action"]));
        let out_text = c["o0"]["text"].as_str();
        let gi = &c["o0"]["guard_in"];
        // the proxy's decision, from what its guard step was given
        if let Some(t) = gi["text"].as_str() {
            let d = check(&engine, t, s(&gi["source"]), n(&gi["pii_count"]), n(&gi["secrets_count"]), on);
            assert_eq!((d.passed, d.action.as_str(), d.rule.as_str(), d.blocked, d.secret_action.as_str()), want, "{id}: decision");
            assert_eq!(d.marker().as_deref().unwrap_or(t), out_text.unwrap_or(t), "{id}: forwarded text");
            decided += 1;
        }
        let (a, dec) = outcome(want.3, want.2, n(&rec["secrets_count"]), want.4, &types(&rec["secret_types"]));
        assert_eq!(serde_json::json!([a, dec]), rec["secret_guard"], "{id}: secret_guard outcome");
        assert_eq!(pii_outcome(n(&rec["pii_count"]), rec["pii_redacted"].as_bool().unwrap()).0, s(&rec["pii_vault"]), "{id}: pii_vault outcome");
        // the embedded pipeline, on the input as it is
        let input = text_of(&doc["texts"], s(&c["text"]));
        let det = detect(&scanner, &input, c["redact_pii"].as_bool().unwrap());
        if gi["text"].as_str().is_some_and(|t| t != det.text) {
            reworded.insert(format!("{} {}", s(&c["text"]), s(&c["source"])));
            continue;
        }
        let counts = (det.pii_count, det.pii_redacted, det.secrets_count, det.secret_types.clone());
        let want_counts = (n(&rec["pii_count"]), rec["pii_redacted"].as_bool().unwrap(), n(&rec["secrets_count"]), types(&rec["secret_types"]));
        assert_eq!(counts, want_counts, "{id}: counts");
        let d = check(&engine, &det.text, s(&c["source"]), det.pii_count, det.secrets_count, on);
        assert_eq!((d.passed, d.action.as_str(), d.rule.as_str(), d.blocked, d.secret_action.as_str()), want, "{id}: pipeline decision");
        if let Some(t) = out_text {
            assert_eq!(d.marker().unwrap_or(det.text), t, "{id}: pipeline text");
        }
        piped += 1;
    }
    assert!(decided > 1000 && piped > 900, "decided {decided}, piped {piped}");
    // compression is the host's (EM19): only the dictionary's rewording of sub-agent results differs here
    assert!(reworded.iter().all(|r| r.ends_with(" agent")), "{reworded:?}");
}

#[test]
fn replies_equal_the_proxy() {
    let doc = cases();
    let (engine, scanner) = (GuardrailEngine::default_presets(), SafetyScanner::new());
    let replies = doc["replies"].as_array().unwrap();
    assert!(replies.len() > 100);
    for c in replies {
        let id = format!("{} vault={} on_secrets={}", s(&c["text"]), c["vault"], c["on_secrets"]);
        let input = text_of(&doc["texts"], s(&c["text"]));
        let o = &c["o0"];
        let r = scan_reply(&scanner, &engine, &input, !c["vault"].as_bool().unwrap(), c["on_secrets"].as_str());
        assert_eq!(r.blocked, o["blocked"].as_bool().unwrap(), "{id}: blocked");
        if r.blocked {
            assert_eq!(r.text.as_deref(), o["text"].as_str(), "{id}: client text");
        } else if let Some(t) = o["text"].as_str() {
            assert_eq!(t, input, "{id}: an unblocked reply is returned as it came");
        }
        let findings: Vec<Value> = r.finding.into_iter().map(|(k, t)| serde_json::json!([k, t])).collect();
        assert_eq!(Value::Array(findings), o["findings"], "{id}: findings");
        assert_eq!(c["o2"]["blocked"], o["blocked"], "{id}: O2 decided as O0");
    }
}
