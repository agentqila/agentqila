//! Recommended-badge rules per role: a small local model for the Classifier and Compressor, a stronger model for the
//! Judge, an embedding model for the Embedder. The Router is never recommended (it is experimental).

use crate::s;
use serde_json::{json, Value};

/// Parameter count in billions read from a model name (`qwen2.5:3b`, `...-4B-GGUF`), or None.
pub fn params_b(model: &str) -> Option<f64> {
    static R: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let r = R.get_or_init(|| regex::Regex::new(r"(?:^|[^a-z0-9.])(\d+(?:\.\d+)?)b(?:[^a-z]|$)").expect("static pattern"));
    r.captures(&model.to_ascii_lowercase()).and_then(|c| c[1].parse().ok())
}

const STRONG: [&str; 7] = ["opus", "sonnet", "gpt-5", "gpt-4.1", "gpt-4o", "gemini-2.5-pro", "mistral-large"];

/// `(tier, reason)` where tier is `recommended`, `ok`, `not_recommended` or `n/a`.
pub fn recommend(role: &str, data_class: &str, model: &str) -> (&'static str, &'static str) {
    let m = model.to_ascii_lowercase();
    let small_local = matches!(data_class, "local" | "self_hosted") && params_b(&m).map_or(false, |p| p <= 8.0);
    match role {
        "classifier" | "compressor" => {
            if small_local {
                ("recommended", "A small model on your own hardware: free, private and fast enough.")
            } else if matches!(data_class, "local" | "self_hosted") {
                ("ok", "Works, but a model of 8B parameters or fewer is usually enough and faster.")
            } else {
                ("not_recommended", "A hosted model costs money and sends content out; use a small local model.")
            }
        }
        "judge" => {
            if STRONG.iter().any(|k| m.contains(k)) {
                ("recommended", "A stronger model judges more reliably.")
            } else if small_local {
                ("not_recommended", "Small local models score unreliably; use them for classification and compression instead.")
            } else {
                ("ok", "Check its scores against human labels before relying on it.")
            }
        }
        "embedder" => {
            if m.contains("embed") {
                ("recommended", "An embedding model.")
            } else {
                ("not_recommended", "Not an embedding model.")
            }
        }
        "shadow" => ("ok", "Use the model the request was sent to, so the measured saving is comparable. Each shadow call is billed."),
        "router" => ("not_recommended", "The Router is experimental and must prove itself on your traffic first."),
        _ => ("n/a", "The agent chooses its own upstream."),
    }
}

pub fn recommend_op(v: &Value) -> Value {
    let (tier, reason) = recommend(s(v, "role"), s(v, "data_class"), s(v, "model"));
    json!({"tier": tier, "recommended": tier == "recommended", "reason": reason})
}
