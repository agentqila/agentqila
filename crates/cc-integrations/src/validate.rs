//! `validate_config`: the verdict on a connector config before it is stored. Secret VALUES are rejected (references
//! only), URLs go through the egress check, fixed sets must be members of their options, unknown fields are refused,
//! and fail-closed is only accepted on audit sinks. An error never echoes the offending value.
use crate::egress::{check_target, Target};
use crate::kind::{find, FailureMode, FieldKind, Scope};
use crate::secret::parse_ref;
use serde_json::{json, Map, Value};

/// One problem, addressed to a field.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Problem {
    /// The field (empty for the config as a whole).
    pub field: String,
    /// Stable code.
    pub code: &'static str,
    /// Plain words (no value in it).
    pub message: String,
}

fn p(field: &str, code: &'static str, message: &str) -> Problem {
    Problem { field: field.to_string(), code, message: message.to_string() }
}

/// The verdict.
#[derive(Debug, Clone, PartialEq)]
pub struct Verdict {
    /// What is wrong; empty means acceptable.
    pub problems: Vec<Problem>,
    /// The normalised config (known fields only, trimmed); meaningful when `problems` is empty.
    pub config: Value,
    /// The failure mode that applies.
    pub failure_mode: FailureMode,
}

fn header_name_ok(n: &str) -> bool {
    !n.is_empty() && n.len() <= 100 && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

/// Validate a config for `kind_id` at `scope`. `failure_mode`: the chosen mode, if any.
pub fn validate(kind_id: &str, config: &Value, scope: &str, shared: bool, failure_mode: Option<&str>) -> Verdict {
    let mut problems = Vec::new();
    let Some(kind) = find(kind_id) else {
        return Verdict { problems: vec![p("kind", "unknown_kind", "no such connector kind")], config: Value::Null, failure_mode: FailureMode::FailOpen };
    };
    match Scope::parse(scope) {
        Some(s) if kind.scopes.contains(&s) => {}
        _ => problems.push(p("scope", "scope_not_allowed", "this connector cannot be created at that scope")),
    }
    let mode = match failure_mode {
        None | Some("") => kind.default_failure_mode,
        Some(m) => match FailureMode::parse(m) {
            Some(FailureMode::FailClosed) if !kind.audit_sink => {
                problems.push(p("failure_mode", "fail_closed_not_allowed", "fail-closed is only available on audit sinks"));
                FailureMode::FailOpen
            }
            Some(m) => m,
            None => {
                problems.push(p("failure_mode", "bad_choice", "choose fail_open or fail_closed"));
                FailureMode::FailOpen
            }
        },
    };
    let Some(obj) = config.as_object() else {
        problems.push(p("", "bad_config", "the config must be an object"));
        return Verdict { problems, config: Value::Null, failure_mode: mode };
    };
    for k in obj.keys() {
        if !kind.fields.iter().any(|f| f.name == k) {
            problems.push(p(k, "unknown_field", "this field does not exist on this connector"));
        }
    }
    let mut out = Map::new();
    for f in kind.fields {
        let Some(v) = obj.get(f.name).filter(|v| !v.is_null()) else {
            if f.required {
                problems.push(p(f.name, "missing", "this field is required"));
            }
            continue;
        };
        let text = v.as_str().map(str::trim);
        match f.kind {
            FieldKind::Text { max } => match text {
                Some(t) if t.chars().count() <= max => {
                    out.insert(f.name.into(), json!(t));
                }
                _ => problems.push(p(f.name, "bad_text", "text of the allowed length is required")),
            },
            FieldKind::Slug => match text {
                Some(t) if !t.is_empty() && t.len() <= 64 && t.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_') => {
                    out.insert(f.name.into(), json!(t));
                }
                _ => problems.push(p(f.name, "bad_slug", "use lower-case letters, digits, - and _ (up to 64)")),
            },
            FieldKind::Url => match text.map(|t| (t, check_target(t, shared))) {
                Some((t, Target::Connect(_) | Target::Resolve { .. })) => {
                    out.insert(f.name.into(), json!(t));
                }
                Some((_, Target::Refused(r))) => problems.push(p(f.name, "egress_refused", &format!("this address may not be called ({r})"))),
                None => problems.push(p(f.name, "bad_url", "an http(s) URL is required")),
            },
            FieldKind::Int { min, max } => match v.as_i64() {
                Some(n) if (min..=max).contains(&n) => {
                    out.insert(f.name.into(), json!(n));
                }
                _ => problems.push(p(f.name, "bad_int", &format!("a whole number from {min} to {max}"))),
            },
            FieldKind::Choice(options) => match text {
                Some(t) if options.contains(&t) => {
                    out.insert(f.name.into(), json!(t));
                }
                _ => problems.push(p(f.name, "bad_choice", "choose one of the listed options")),
            },
            FieldKind::SecretRef => match text.map(parse_ref) {
                Some(Ok(_)) => {
                    out.insert(f.name.into(), json!(text.unwrap_or("")));
                }
                Some(Err(e)) => problems.push(p(f.name, e.code(), e.message())),
                None => problems.push(p(f.name, "secret_value", "give a reference such as env:NAME, never the value")),
            },
            FieldKind::HeaderRefs => match v.as_object() {
                Some(h) if h.len() <= 20 => {
                    let mut norm = Map::new();
                    for (name, val) in h {
                        if !header_name_ok(name) {
                            problems.push(p(f.name, "bad_header_name", "header names use letters, digits, - and _"));
                            continue;
                        }
                        match val.as_str().map(parse_ref) {
                            Some(Ok(_)) => {
                                norm.insert(name.clone(), json!(val.as_str().unwrap_or("").trim()));
                            }
                            Some(Err(e)) => problems.push(p(&format!("{}.{}", f.name, name), e.code(), e.message())),
                            None => problems.push(p(&format!("{}.{}", f.name, name), "secret_value", "give a reference such as env:NAME, never the value")),
                        }
                    }
                    out.insert(f.name.into(), Value::Object(norm));
                }
                _ => problems.push(p(f.name, "bad_headers", "an object of header name to reference, at most 20")),
            },
        }
    }
    kind_checks(kind_id, &out, shared, &mut problems);
    Verdict { problems, config: Value::Object(out), failure_mode: mode }
}

fn addr_ok(a: &str) -> bool {
    let a = a.trim();
    match a.split_once('@') {
        Some((l, d)) => {
            !l.is_empty() && d.contains('.') && !d.contains('@') && a.len() <= 254
                && !a.chars().any(|c| c.is_control() || c.is_whitespace() || matches!(c, '<' | '>' | ',' | ';' | '"' | '(' | ')'))
        }
        None => false,
    }
}

/// The recipients of an email connector's `to` field.
pub fn recipients(to: &str) -> Vec<String> {
    to.split(',').map(|a| a.trim().to_string()).filter(|a| !a.is_empty()).collect()
}

/// Checks that need more than one field, or a field in context (only when the per-field checks left the field in `out`).
fn kind_checks(kind_id: &str, out: &Map<String, Value>, shared: bool, problems: &mut Vec<Problem>) {
    let has = |k: &str| out.get(k).is_some();
    match kind_id {
        "siem_webhook" if has("url") && has("webhook_url") => problems.push(p("webhook_url", "conflict", "give a URL or a secret URL, not both")),
        "siem_webhook" if !has("url") && !has("webhook_url") && !problems.iter().any(|e| e.field == "url" || e.field == "webhook_url") => {
            problems.push(p("url", "missing", "give a URL, or a reference to a secret URL"));
        }
        "siem_file" => {
            if shared {
                problems.push(p("path", "local_only", "a file sink writes on the server: it is available on a local install only"));
            } else if let Some(path) = out.get("path").and_then(Value::as_str) {
                if !crate::secret::path_ok(path) {
                    problems.push(p("path", "bad_path", "an absolute path without .. is required"));
                }
            }
        }
        k if crate::usage_pull::is_pull_kind(k) => {
            if let Some(url) = out.get("base_url").and_then(Value::as_str) {
                if let Some(msg) = crate::usage_pull::base_url_problem(k, url, shared) {
                    problems.push(p("base_url", "host_not_allowed", msg));
                }
            }
        }
        "alert_email" => {
            if let Some(host) = out.get("smtp_host").and_then(Value::as_str) {
                let host_ok = !host.is_empty() && host.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | ':' | '[' | ']'));
                if !host_ok || matches!(check_target(&format!("https://{host}"), shared), Target::Refused(_)) {
                    problems.push(p("smtp_host", "egress_refused", "this mail server may not be called"));
                }
            }
            if out.get("security").and_then(Value::as_str) == Some("none") && shared {
                problems.push(p("security", "tls_required", "a shared install must use starttls or ssl"));
            }
            if let Some(f) = out.get("from").and_then(Value::as_str) {
                if !addr_ok(f) {
                    problems.push(p("from", "bad_address", "an e-mail address is required"));
                }
            }
            if let Some(to) = out.get("to").and_then(Value::as_str) {
                let list = recipients(to);
                if list.is_empty() || list.len() > 10 || !list.iter().all(|a| addr_ok(a)) {
                    problems.push(p("to", "bad_address", "one to ten e-mail addresses, comma separated"));
                }
            }
            if has("username") != has("password") {
                problems.push(p("password", "missing", "give both a username and a password reference, or neither"));
            }
        }
        _ => {}
    }
}

/// [`validate`] as JSON: `{ok, errors[{field,code,message}], config, failure_mode}`.
pub fn validate_value(kind_id: &str, config: &Value, scope: &str, shared: bool, failure_mode: Option<&str>) -> Value {
    let v = validate(kind_id, config, scope, shared, failure_mode);
    json!({
        "ok": v.problems.is_empty(),
        "errors": v.problems.iter().map(|e| json!({"field": e.field, "code": e.code, "message": e.message})).collect::<Vec<_>>(),
        "config": v.config, "failure_mode": v.failure_mode.id(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn codes(v: &Verdict) -> Vec<(String, &'static str)> {
        v.problems.iter().map(|e| (e.field.clone(), e.code)).collect()
    }

    #[test]
    fn validate_rejects_secret_value() {
        let pasted = "https://hooks.slack.com/services/T000/B000/XXXXXXXX";
        let v = validate("alert_slack", &json!({"webhook_url": pasted}), "org", true, None);
        assert_eq!(codes(&v), vec![("webhook_url".to_string(), "secret_value")]);
        assert!(!format!("{:?}", v).contains("XXXXXXXX"), "the value is never echoed");
        // a header value that is a raw token
        let v = validate("alert_webhook", &json!({"url": "https://example.com/h", "headers": {"Authorization": "Bearer abc123"}}), "org", true, None);
        assert_eq!(codes(&v), vec![("headers.Authorization".to_string(), "secret_value")]);
        assert!(!format!("{:?}", v).contains("abc123"));
        // references pass
        let v = validate("alert_slack", &json!({"webhook_url": "env:SLACK_WEBHOOK_URL"}), "org", true, None);
        assert!(v.problems.is_empty(), "{:?}", v.problems);
        let v = validate("alert_webhook", &json!({"url": "https://example.com/h", "format": "teams", "headers": {"X-Token": "file:/run/secrets/t"}}), "workspace", true, None);
        assert!(v.problems.is_empty(), "{:?}", v.problems);
        // a number or object in a secret field is refused too
        let v = validate("alert_slack", &json!({"webhook_url": 42}), "org", true, None);
        assert_eq!(codes(&v), vec![("webhook_url".to_string(), "secret_value")]);
    }

    #[test]
    fn urls_go_through_the_egress_check() {
        let v = validate("alert_webhook", &json!({"url": "http://169.254.169.254/x"}), "org", false, None);
        assert_eq!(codes(&v), vec![("url".to_string(), "egress_refused")]);
        let v = validate("alert_webhook", &json!({"url": "https://10.0.0.1/x"}), "org", true, None);
        assert_eq!(codes(&v), vec![("url".to_string(), "egress_refused")]);
        let v = validate("alert_webhook", &json!({"url": "http://127.0.0.1:9/x"}), "org", false, None);
        assert!(v.problems.is_empty());
    }

    #[test]
    fn department_scope_is_allowed_for_alert_connectors_only() {
        let ok = json!({"webhook_url": "env:SLACK_WEBHOOK_URL"});
        assert!(validate("alert_slack", &ok, "department", true, None).problems.is_empty());
        let v = validate("otlp_export", &json!({"endpoint": "https://otel.example.com"}), "department", true, None);
        assert_eq!(codes(&v), vec![("scope".to_string(), "scope_not_allowed")]);
    }

    #[test]
    fn choices_unknown_fields_scope_and_missing() {
        let v = validate("otlp_export", &json!({"endpoint": "https://otel.example.com", "protocol": "carrier-pigeon", "bogus": 1}), "org", true, None);
        assert_eq!(codes(&v), vec![("bogus".to_string(), "unknown_field"), ("protocol".to_string(), "bad_choice")]);
        let v = validate("otlp_export", &json!({"endpoint": "https://otel.example.com"}), "workspace", true, None);
        assert_eq!(codes(&v), vec![("scope".to_string(), "scope_not_allowed")]);
        let v = validate("alert_webhook", &json!({}), "org", true, None);
        assert_eq!(codes(&v), vec![("url".to_string(), "missing")]);
        assert_eq!(codes(&validate("nope", &json!({}), "org", true, None)), vec![("kind".to_string(), "unknown_kind")]);
    }

    #[test]
    fn fail_closed_is_refused_on_a_non_audit_kind() {
        let ok = json!({"webhook_url": "env:X"});
        assert_eq!(codes(&validate("alert_slack", &ok, "org", true, Some("fail_closed"))), vec![("failure_mode".to_string(), "fail_closed_not_allowed")]);
        assert!(validate("alert_slack", &ok, "org", true, Some("fail_open")).problems.is_empty());
        assert_eq!(codes(&validate("alert_slack", &ok, "org", true, Some("maybe"))), vec![("failure_mode".to_string(), "bad_choice")]);
    }
}
