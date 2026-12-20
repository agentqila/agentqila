//! Evaluation trace viewer decisions (phase E7): what kind of span each one is, which spans a metric's evidence came
//! from, and whether stored text may be shown. Pure; Python passes facts in as JSON and renders the answer.
use crate::eval_coverage::metric;
use serde_json::{json, Map, Value};

/// Category of a span from its recorded kind and name.
pub fn classify(kind: &str, name: &str) -> &'static str {
    let n = name.to_ascii_lowercase();
    match kind {
        "request" => "model",
        "agent" => "agent",
        _ if n.contains("todo") || n.contains("plan") => "plan",
        _ if ["retriev", "rag", "search", "vector", "lookup", "grep", "glob"].iter().any(|k| n.contains(k)) => "retrieval",
        _ => "tool",
    }
}

/// The evidence kinds a metric reads.
pub fn needs_of(metric_id: &str) -> Vec<&'static str> {
    if let Some(m) = metric(metric_id) {
        return m.needs.to_vec();
    }
    if metric_id.contains("plan") {
        vec!["plan", "tool_calls"]
    } else if ["tool", "mcp", "trajectory", "step"].iter().any(|k| metric_id.contains(k)) {
        vec!["tool_calls"]
    } else if metric_id.contains("context") {
        vec!["input", "retrieval_context"]
    } else {
        vec!["input", "response"]
    }
}

/// `(shows_text, code, sentence)`: privacy mode first, then the role, then whether text was kept.
pub fn visibility(privacy_mode: &str, store_content: Option<bool>, can_read_text: bool) -> (bool, &'static str, &'static str) {
    match privacy_mode {
        "sealed" => (false, "sealed", "Sealed scope: structure and metrics only; no text is kept."),
        "encrypted" => (false, "encrypted", "Encrypted scope: structure and metrics only; the dashboard does not decrypt text."),
        _ if !can_read_text => (false, "role", "Your role cannot see stored text."),
        _ if store_content != Some(true) => (false, "storage_off", "Text was not kept: content storage is off by default."),
        _ => (true, "visible", ""),
    }
}

fn ids(spans: &[(String, &'static str)], pick: &dyn Fn(&str) -> bool) -> Vec<String> {
    spans.iter().filter(|s| pick(s.1)).map(|s| s.0.clone()).collect()
}

/// The whole answer for one run: `{categories, visibility, evidence}`.
pub fn view(input: &Value) -> Value {
    let spans: Vec<(String, &'static str)> = input["spans"].as_array().map(|a| a.iter().filter_map(|s| {
        let id = s["id"].as_str()?.to_string();
        Some((id, classify(s["kind"].as_str().unwrap_or(""), s["name"].as_str().unwrap_or(""))))
    }).collect()).unwrap_or_default();
    let v = &input["viewer"];
    let (text, code, message) = visibility(v["privacy_mode"].as_str().unwrap_or("standard"), v["store_content"].as_bool(), v["can_read_text"].as_bool().unwrap_or(false));
    let mut cats = Map::new();
    for (id, c) in &spans {
        cats.insert(id.clone(), json!(c));
    }
    let last_model: Vec<String> = ids(&spans, &|c| c == "model").pop().into_iter().collect();
    let mut evidence = Map::new();
    for m in input["metrics"].as_array().cloned().unwrap_or_default() {
        let Some(mid) = m.as_str() else { continue };
        let mut all: Vec<String> = Vec::new();
        let kinds: Vec<Value> = needs_of(mid).into_iter().map(|k| {
            let found = match k {
                "response" | "input" => last_model.clone(),
                "retrieval_context" => ids(&spans, &|c| c == "retrieval"),
                "plan" => ids(&spans, &|c| c == "plan"),
                "tool_calls" => ids(&spans, &|c| c == "tool" || c == "retrieval"),
                _ => Vec::new(),
            };
            for s in &found {
                if !all.contains(s) {
                    all.push(s.clone());
                }
            }
            json!({"key": k, "span_ids": found, "found": !found.is_empty()})
        }).collect();
        evidence.insert(mid.to_string(), json!({"kinds": kinds, "span_ids": all}));
    }
    json!({"categories": cats, "visibility": {"text": text, "code": code, "message": message}, "evidence": evidence})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies() {
        assert_eq!(classify("request", "claude"), "model");
        assert_eq!(classify("tool", "TodoWrite"), "plan");
        assert_eq!(classify("tool", "mcp__kb__search_docs"), "retrieval");
        assert_eq!(classify("tool", "Bash"), "tool");
        assert_eq!(classify("agent", "Task"), "agent");
    }

    #[test]
    fn visibility_order() {
        assert_eq!(visibility("sealed", Some(true), true).1, "sealed");
        assert_eq!(visibility("encrypted", Some(true), true).1, "encrypted");
        assert_eq!(visibility("standard", Some(true), false).1, "role");
        assert_eq!(visibility("standard", None, true).1, "storage_off");
        assert_eq!(visibility("standard", Some(false), true).1, "storage_off");
        assert!(visibility("standard", Some(true), true).0);
    }

    #[test]
    fn evidence_maps_to_spans() {
        let v = view(&json!({"spans": [{"id": "a", "kind": "request", "name": "m"}, {"id": "b", "kind": "tool", "name": "kb_search"},
            {"id": "c", "kind": "tool", "name": "Bash"}, {"id": "d", "kind": "request", "name": "m"}],
            "metrics": ["faithfulness", "tool_correctness", "plan_adherence"], "viewer": {"privacy_mode": "standard", "store_content": true, "can_read_text": true}}));
        assert_eq!(v["evidence"]["faithfulness"]["span_ids"], json!(["d", "b"]));
        assert_eq!(v["evidence"]["tool_correctness"]["span_ids"], json!(["b", "c"]));
        assert_eq!(v["evidence"]["plan_adherence"]["kinds"][0]["found"], json!(false));
        assert_eq!(v["categories"]["b"], "retrieval");
    }
}
