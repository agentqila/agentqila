//! Connector framework (plan 2026-11-22, section 2). Rust decides every verdict: the kinds and their config schema,
//! validation (secret references only, egress check), the delivery envelope, the retry plan, the buffer admission,
//! dead-letter shape, health and the Test classification. Hosts (Python) store rows and do the network I/O; nothing here
//! opens a socket, reads the clock or reads a secret. Time and jitter are injected.
pub mod audit;
pub mod audit_chain;
pub mod buffer;
pub mod deadletter;
pub mod egress;
pub mod envelope;
pub mod health;
pub mod kind;
pub mod retry;
pub mod secret;
pub mod testop;
pub mod delivery;
pub mod presets;
pub mod siem;
pub mod wire;
pub mod usage_pull;
pub mod validate;

use serde_json::{json, Value};

/// The contract version a host checks (a binding refuses everything when it does not see the number it expects).
pub const CONNECTOR_CONTRACT: u32 = 1;

/// Whether the `connectors` flag is on. `setting` is the resolved `CC_CONNECTORS` value: `on`, `off` or `auto`
/// (anything else is `auto`). `auto` is ON in a local install and OFF in a shared one. No connector exists until one
/// is configured, so ON local creates nothing.
pub fn flag_on(setting: &str, shared: bool) -> bool {
    match setting.trim().to_ascii_lowercase().as_str() {
        "on" => true,
        "off" => false,
        _ => !shared,
    }
}

/// One JSON entry point for hosts: `op` names the decision, `input` is a JSON object, the answer is JSON text.
/// Unknown ops and bad input are an `Err` with a plain message (never the input echoed back).
pub fn run_op(op: &str, input: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input).map_err(|_| "input is not valid JSON".to_string())?;
    let s = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("").to_string();
    let b = |k: &str| v.get(k).and_then(Value::as_bool).unwrap_or(false);
    let u = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let null = Value::Null;
    let out = match op {
        "contract" => json!(CONNECTOR_CONTRACT),
        "schema" => kind::schema_json(),
        "flag_on" => json!(flag_on(&s("setting"), b("shared"))),
        "validate" => validate::validate_value(
            &s("kind"),
            v.get("config").unwrap_or(&null),
            &s("scope"),
            b("shared"),
            v.get("failure_mode").and_then(Value::as_str),
        ),
        "check_target" => egress::check_target_json(&s("url"), b("shared")),
        "resolve_ref" => secret::resolve_plan(&s("reference")),
        "envelope" => envelope::envelope_value(&s("kind"), v.get("config").unwrap_or(&null), v.get("event").unwrap_or(&null))?,
        "retry_plan" => retry::plan_value(&v),
        "accept" => buffer::accept_value(&v),
        "dead_letter" => deadletter::build_value(&v)?,
        "health" => health::health_value(&v),
        "test_plan" => testop::plan_value(&s("kind"), v.get("config").unwrap_or(&null), b("shared")),
        "test_result" => testop::classify_value(&v),
        "audit" => audit::audit_value(&s("op"), &s("kind"), &s("connector_id"), v.get("changed").unwrap_or(&null))?,
        "changed_fields" => audit::changed_value(v.get("old").unwrap_or(&null), v.get("new").unwrap_or(&null)),
        "wire" => wire::wire_value(&s("kind"), &v),
        "sign" => json!(wire::sign(&s("secret"), &s("body"))),
        "plan_pull" => delivery::plan_pull_value(&v),
        "sources" => json!(delivery::sources(&s("setting"))),
        "settle" => delivery::settle(&v),
        "admit" => delivery::admit(u("len"), u("capacity"), kind::FailureMode::parse(&s("failure_mode")).unwrap_or(kind::FailureMode::FailOpen)),
        "cursor_next" => delivery::cursor_next_value(&v),
        "initial_cursor" => delivery::initial_cursor_value(&v),
        "gate" => delivery::gate_value(&v),
        "preset_build" => presets::build(&s("id"), v.get("values").unwrap_or(&null)),
        "preset_draft" => presets::draft(&s("id"), v.get("values").unwrap_or(&null), b("shared")),
        "latency_bucket" => json!(testop::latency_bucket(u("ms"))),
        "pull_facts" => usage_pull::facts(&s("kind")),
        other => match usage_pull::op(other, &v) {
            Some(o) => o,
            None => return Err(format!("unknown connector op: {}", other.chars().take(40).collect::<String>())),
        },
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flag_is_on_local_and_off_shared_by_default() {
        assert!(flag_on("auto", false));
        assert!(!flag_on("auto", true));
        assert!(!flag_on("", true));
        assert!(flag_on("on", true));
        assert!(!flag_on("off", false));
        assert!(!flag_on(" OFF ", false));
    }

    #[test]
    fn unknown_op_and_bad_input_are_errors_without_echo() {
        assert!(run_op("nope", "{}").is_err());
        let e = run_op("validate", "not json secret-xyz").unwrap_err();
        assert!(!e.contains("secret-xyz"));
    }
}
