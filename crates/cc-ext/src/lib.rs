//! Extensions (plan 2026-11-22, section 5; tracks E10 foundation, E13, E14): manifest, permissions and risk, integrity and
//! signatures, the install lifecycle, the out-of-process contract with its conformance suite, and declarative packs.
//! Rust decides every verdict. Hosts (Python) store rows and do the I/O; nothing here opens a socket, reads the clock, or
//! reads a secret. Time is injected. Sandboxed code (WASM, track E12) is reserved and refused.
pub mod community;
pub mod conformance;
pub mod integrity;
pub mod lifecycle;
pub mod manifest;
pub mod pack;
pub mod perm;
pub mod remote;

use serde_json::{json, Map, Value};

/// The extension contract version a host checks.
pub const EXT_CONTRACT: u32 = 1;

/// The closed vocabularies, for forms (dropdowns) and docs: kinds, permissions, pack sections, endpoints, statuses.
pub fn schema_json() -> Value {
    json!({
        "contract": EXT_CONTRACT, "manifest_schema": manifest::SCHEMA, "host_version": manifest::HOST_VERSION,
        "kinds": [
            {"id": "pack", "label": "Declarative pack", "about": "Data only: connector presets, dashboards, widgets (and judge and rule definitions, stored). No code, no network."},
            {"id": "connector", "label": "Connector (out of process)", "about": "Your own HTTP server receives signed events (sink, alert, audit stream)."},
            {"id": "judge", "label": "Judge (out of process)", "about": "Your HTTP server scores a run."},
            {"id": "enrichment", "label": "Enrichment (out of process)", "about": "Your HTTP server returns extra fields for an event."},
        ],
        "reserved_kinds": ["wasm"],
        "permissions": [
            {"pattern": "data.read:<group>", "options": perm::DATA_GROUPS, "risky": false},
            {"pattern": "connector.<family>", "options": perm::CONNECTOR_FAMILIES, "risky": false},
            {"pattern": "ui.widget", "risky": false}, {"pattern": "ui.nav", "risky": false},
            {"pattern": "secret.ref:<ENV_NAME>", "risky": false},
            {"pattern": "egress:<host>", "risky": true}, {"pattern": "content.read", "risky": true},
            {"pattern": "action.write:<action_id>", "risky": true}, {"pattern": "code.sandbox", "risky": true},
        ],
        "never_addressable": perm::NON_ADDRESSABLE,
        "pack_sections": {"applied": pack::APPLIED, "stored_only": ["judges", "rule_packs"]},
        "endpoints": {"health": "GET /v1/health", "connector": "POST /v1/event", "judge": "POST /v1/judge", "enrichment": "POST /v1/enrich"},
        "statuses": lifecycle::STATUSES,
        "limits": {"response_bytes": remote::MAX_RESPONSE, "timeout_ms": [100, 10000], "default_timeout_ms": remote::DEFAULT_TIMEOUT_MS, "clock_skew_s": remote::TOLERANCE_S},
    })
}

fn obj<'a>(v: &'a Value, k: &str) -> Option<&'a Map<String, Value>> {
    v.get(k).and_then(Value::as_object)
}

fn strs(v: &Value, k: &str) -> Vec<String> {
    v.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default()
}

/// One JSON entry point for hosts: `op` names the decision, `input` is a JSON object, the answer is JSON text.
/// Unknown ops and bad input are an `Err` with a plain message (never the input echoed back).
pub fn run_op(op: &str, input: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input).map_err(|_| "input is not valid JSON".to_string())?;
    let s = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("").to_string();
    let n = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let null = Value::Null;
    let empty = Map::new();
    let out = match op {
        "contract" => json!(EXT_CONTRACT),
        "schema" => schema_json(),
        "validate_text" => manifest::validate_text(&s("text")),
        "validate" => manifest::validate(v.get("manifest").unwrap_or(&null)),
        "classify" => perm::classify_value(&strs(&v, "permissions")),
        "perm_diff" => perm::diff_value(&strs(&v, "old"), &strs(&v, "new")),
        "content_hash" => json!(integrity::content_hash(v.get("manifest").unwrap_or(&null))),
        "sha256" => json!(integrity::sha256_hex(s("text").as_bytes())),
        "verify" => integrity::verify_value(v.get("manifest").unwrap_or(&null), obj(&v, "files"), obj(&v, "trusted").unwrap_or(&empty)),
        "seal" => integrity::seal_value(v.get("manifest").unwrap_or(&null), obj(&v, "files").unwrap_or(&empty),
                                         v.get("seed").and_then(Value::as_str), &s("key_id")),
        "sign" => integrity::sign_value(&s("seed"), &s("hash")),
        "pubkey" => integrity::public_key_hex(&s("seed")).map(|k| json!(k)).ok_or("the seed is 64 hex characters")?,
        "lifecycle" => lifecycle::decide(&v),
        "pack_applies" => pack::applies(v.get("manifest").unwrap_or(&null)),
        "remote_headers" => remote::headers_value(&s("secret"), n("ts"), &s("call_id"), &s("body")),
        "remote_verify" => match remote::verify_call(&s("secret"), &s("ts"), &s("call_id"), &s("signature"), &s("body"), n("now")) {
            Ok(()) => json!({"ok": true}),
            Err(c) => json!({"ok": false, "code": c}),
        },
        "remote_prepare" => match remote::prepare_value(&v) {
            Ok(b) => json!({"ok": true, "body": b}),
            Err(c) => json!({"ok": false, "code": c}),
        },
        "remote_response" => remote::response_value(&s("kind"), n("status"), &s("body"), &s("extension")),
        "remote_egress" => remote::egress_value(&strs(&v, "hosts"), &s("url"), v.get("shared").and_then(Value::as_bool).unwrap_or(false)),
        "remote_failure" => remote::failure_value(&v),
        "community_schema" => community::schema_value(),
        "community_seed" => community::seed(),
        "community_validate" => community::validate_index(v.get("index").unwrap_or(&null)),
        "community_catalog" => community::catalog_value(&v),
        "community_revoked" => community::revoked_value(&v),
        "community_verify_index" => json!(community::verify_index(v.get("index").unwrap_or(&null), obj(&v, "registry_keys").unwrap_or(&empty))),
        "community_seed_member" => community::seed_member_value(&v),
        "community_sign_seed" => community::sign_seed_value(v.get("index").unwrap_or(&null), &s("seed"), &s("key_id")),
        "community_seal_index" => community::seal_index(v.get("index").unwrap_or(&null), &s("seed"), &s("key_id")),
        "conformance_plan" => conformance::plan_value(&s("kind"), &s("secret"), &s("extension"), n("now")),
        "conformance_grade" => conformance::grade_value(&s("kind"), &s("extension"), &s("case"), n("status"), &s("body"), n("elapsed_ms"),
                                                         n("timeout_ms").max(1)),
        "conformance_report" => conformance::report_value(&v.get("results").and_then(Value::as_array).cloned().unwrap_or_default()),
        other => return Err(format!("unknown extension op: {}", other.chars().take(40).collect::<String>())),
    };
    Ok(out.to_string())
}
