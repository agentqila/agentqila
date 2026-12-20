//! Parsing of model lists (Ollama `/api/tags`, OpenAI-compatible `/v1/models`), and the content-free Test: the request a
//! Test sends (a synthetic one-word prompt) and how its outcome is classified (error class and latency bucket only).

use crate::recommend::params_b;
use crate::{conn, presets, s};
use serde_json::{json, Value};

const MAX_MODELS: usize = 500;

pub fn parse_ollama_tags(body: &Value) -> Vec<Value> {
    let mut out: Vec<Value> = body
        .get("models")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|m| {
                    let name = m.get("name").or_else(|| m.get("model")).and_then(Value::as_str)?;
                    let size = m.get("size").and_then(Value::as_u64);
                    let ps = m.get("details").and_then(|d| d.get("parameter_size")).and_then(Value::as_str).and_then(|p| params_b(&p.to_ascii_lowercase()).or_else(|| p.trim_end_matches(['B', 'b']).parse().ok()));
                    Some(json!({"id": name, "size_bytes": size, "params_b": ps.or_else(|| params_b(name))}))
                })
                .collect()
        })
        .unwrap_or_default();
    out.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    out.truncate(MAX_MODELS);
    out
}

pub fn parse_openai_models(body: &Value) -> Vec<Value> {
    let mut out: Vec<Value> = body
        .get("data")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|m| m.get("id").and_then(Value::as_str)).map(|id| json!({"id": id, "size_bytes": Value::Null, "params_b": params_b(id)})).collect())
        .unwrap_or_default();
    out.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
    out.dedup_by(|a, b| a["id"] == b["id"]);
    out.truncate(MAX_MODELS);
    out
}

/// `parse_discovery {kind, body}`.
pub fn parse_op(v: &Value) -> Result<Value, String> {
    let body = v.get("body").ok_or("parse_discovery needs 'body'")?;
    let models = match s(v, "kind") {
        "ollama_tags" => parse_ollama_tags(body),
        "openai_models" => parse_openai_models(body),
        k => return Err(format!("unknown discovery kind '{k}'")),
    };
    Ok(json!({"models": models}))
}

/// The request a Test sends. Only loopback endpoints may be probed for discovery; a Test goes to the connection's endpoint.
pub fn test_plan_op(v: &Value) -> Value {
    let cv = conn::validate(v.get("connection").unwrap_or(&Value::Null));
    if cv["valid"] != true {
        return json!({"supported": false, "reason": "connection_invalid", "errors": cv["errors"]});
    }
    let c = &cv["normalized"];
    let model = s(v, "model");
    let ep = cv["effective_endpoint"].as_str().unwrap_or("");
    let proto = presets::provider(s(c, "provider")).map(|p| p.protocol).unwrap_or("");
    let ping = "ping";
    let (url, auth, headers, body): (String, Value, Value, Value) = match proto {
        "anthropic" => (
            format!("{ep}/v1/messages"),
            json!({"header": "x-api-key", "scheme": "raw"}),
            json!({"anthropic-version": "2023-06-01", "content-type": "application/json"}),
            json!({"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": ping}]}),
        ),
        "openai" => (
            format!("{ep}/v1/chat/completions"),
            json!({"header": "authorization", "scheme": "bearer"}),
            json!({"content-type": "application/json"}),
            json!({"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": ping}]}),
        ),
        "azure_openai" => {
            let ver = if s(c, "api_version").is_empty() { "2024-10-21" } else { s(c, "api_version") };
            (
                format!("{ep}/openai/deployments/{model}/chat/completions?api-version={ver}"),
                json!({"header": "api-key", "scheme": "raw"}),
                json!({"content-type": "application/json"}),
                json!({"max_tokens": 1, "messages": [{"role": "user", "content": ping}]}),
            )
        }
        "ollama" => (
            format!("{ep}/api/generate"),
            json!({"header": "", "scheme": "none"}),
            json!({"content-type": "application/json"}),
            json!({"model": model, "prompt": ping, "stream": false, "options": {"num_predict": 1}}),
        ),
        _ => {
            return json!({"supported": false, "reason": "signed_requests", "note": "Requests to this provider are signed by its own SDK, so Test checks the configuration only."});
        }
    };
    let auth = if s(c, "credential").is_empty() { json!({"header": "", "scheme": "none"}) } else { auth };
    json!({"supported": true, "method": "POST", "url": url, "auth": auth, "credential": s(c, "credential"), "headers": headers, "body": body,
           "discovery": presets::provider(s(c, "provider")).map(|p| p.discovery).unwrap_or("none"),
           "timeout_s": 20, "synthetic": true})
}

/// Classify a Test outcome, content-free. Input: `status` (HTTP, or null), `latency_ms`, `error` (`timeout`, `refused`, `dns`, `tls`, other).
pub fn classify_test_op(v: &Value) -> Value {
    let status = v.get("status").and_then(Value::as_u64);
    let err = s(v, "error");
    let class = match (status, err) {
        (Some(200..=299), _) => "ok",
        (Some(401 | 403), _) => "auth",
        (Some(404), _) => "not_found",
        (Some(429), _) => "rate_limited",
        (Some(400 | 422), _) => "bad_request",
        (Some(500..=599), _) => "server",
        (Some(_), _) => "other",
        (None, "timeout") => "timeout",
        (None, "url_refused") => "endpoint_refused",
        (None, "refused" | "dns" | "tls" | "network") => "unreachable",
        (None, "") => "other",
        (None, _) => "other",
    };
    let ms = v.get("latency_ms").and_then(Value::as_f64).unwrap_or(0.0);
    let bucket = if ms < 250.0 { "fast" } else if ms < 1000.0 { "ok" } else if ms < 5000.0 { "slow" } else { "very_slow" };
    let help = match class {
        "ok" => "The connection works.",
        "auth" => "The provider refused the key. Check the environment variable or file the credential points at.",
        "not_found" => "The endpoint or the model name was not found.",
        "rate_limited" => "The provider is rate limiting this key.",
        "bad_request" => "The provider rejected the request; check the model name.",
        "server" => "The provider had an error. Try again later.",
        "timeout" => "No answer in time.",
        "unreachable" => "Could not connect. Check the endpoint and that the server is running.",
        "endpoint_refused" => "This server may not call that address: link-local and metadata addresses never, loopback and private addresses on a shared install only when the operator listed them in CC_MODEL_ENDPOINT_ALLOW.",
        _ => "The test did not succeed.",
    };
    json!({"ok": class == "ok", "error_class": class, "latency_bucket": bucket, "message": help})
}
