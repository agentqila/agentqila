//! The data-handling guard: what a model of a given data class may be sent.
//!
//! `handling` is `metadata_only < redacted < full`. The effective handling is the least of what the role asks for, what
//! the scope's content policy allows and what the connection's data class allows. A third-party connection gets
//! content of any kind only when an admin has explicitly allowed it AND the scope's policy permits that much. Local and
//! self-hosted connections are limited by the scope's policy alone. The Upstream role is the application's own traffic
//! and is not decided here.

use crate::roles::{handling_rank, role_spec, HANDLING_BY_RANK};
use crate::{s};
use serde_json::{json, Value};

/// The verdict for one `(role, data_class, requested handling, policy)` fact set.
pub fn decide(role: &str, data_class: &str, requested: Option<&str>, policy: &Value) -> Value {
    let Some(spec) = role_spec(role) else {
        return json!({"allow": false, "code": "bad_role", "handling": "metadata_only", "reason": "Unknown role."});
    };
    if spec.exempt {
        return json!({"allow": true, "code": "exempt", "handling": "full", "reason": "The Upstream role carries the application's own traffic; the application chose its upstream."});
    }
    let want = requested.filter(|r| handling_rank(r).is_some()).unwrap_or(spec.needs);
    let want_rank = handling_rank(want).unwrap();
    let policy_cap = handling_rank(s(policy, "content_policy")).unwrap_or(0); // no policy stated: metadata only
    let admin_allows = policy.get("third_party_content_allowed").and_then(Value::as_bool).unwrap_or(false);
    let redaction_ok = policy.get("redaction_available").and_then(Value::as_bool).unwrap_or(true);
    let mut cap = policy_cap;
    let mut blocked_by = "policy_forbids_content";
    if !matches!(data_class, "local" | "self_hosted" | "third_party") {
        cap = 0;
        blocked_by = "bad_data_class";
    } else if data_class == "third_party" && !admin_allows {
        cap = 0;
        blocked_by = "third_party_content_forbidden";
    }
    if data_class == "third_party" && cap > 0 {
        // Allowed content goes to a third party redacted unless full text was allowed separately.
        let full_ok = policy.get("third_party_full_allowed").and_then(Value::as_bool).unwrap_or(false);
        if !redaction_ok && !full_ok {
            cap = 0;
            blocked_by = "redaction_unavailable";
        } else if !full_ok {
            cap = cap.min(1);
            blocked_by = "third_party_full_forbidden";
        }
    }
    let eff = want_rank.min(cap);
    let need = handling_rank(spec.needs).unwrap();
    if eff < need {
        return json!({"allow": false, "code": blocked_by, "handling": HANDLING_BY_RANK[eff],
            "reason": reason(blocked_by)});
    }
    let degraded = eff < want_rank;
    json!({"allow": true, "code": if degraded { "degraded" } else { "ok" }, "handling": HANDLING_BY_RANK[eff],
           "reason": if degraded { "Allowed at a lower handling than asked for." } else { "Allowed." }})
}

fn reason(code: &str) -> &'static str {
    match code {
        "third_party_content_forbidden" => "This connection is run by a third party and no admin has allowed it to receive content.",
        "redaction_unavailable" => "Content may only go to a third party redacted, and redaction is not available.",
        "third_party_full_forbidden" => "A third party may receive redacted content here, and this role needs the full text.",
        "bad_data_class" => "The connection's data class is not recognised.",
        _ => "The scope's content policy does not allow this role to see content.",
    }
}

pub fn guard_op(v: &Value) -> Value {
    decide(s(v, "role"), s(v, "data_class"), v.get("requested").and_then(Value::as_str), v.get("policy").unwrap_or(&Value::Null))
}

/// The scope's policy with the connection's own explicit allow merged in: `content_allowed` on a connection is the
/// admin's decision that a third party may receive `redacted` or `full` content through it. Whatever the caller put in
/// the third-party fields of `policy` is replaced, so only the connection row can grant it.
pub fn with_connection(policy: &Value, connection: &Value) -> Value {
    let mut p = policy.as_object().cloned().unwrap_or_default();
    let allowed = s(connection, "content_allowed");
    p.insert("third_party_content_allowed".into(), json!(allowed == "redacted" || allowed == "full"));
    p.insert("third_party_full_allowed".into(), json!(allowed == "full"));
    Value::Object(p)
}

/// The scope's content policy from the facts the Protection settings already decide: content may reach a model only in
/// the readable (`standard`) privacy mode with content storage on, and never above the organisation's judging ceiling.
pub fn scope_policy_op(v: &Value) -> Value {
    let readable = s(v, "privacy_mode") == "standard";
    let stored = v.get("content_storage").and_then(Value::as_bool) == Some(true);
    let ceiling_ok = matches!(s(v, "ceiling"), "" | "content");
    let content = readable && stored && ceiling_ok;
    json!({"content_policy": if content { "full" } else { "metadata_only" }, "redaction_available": true,
           "why": if content { "Content storage is on in readable mode." } else if !readable { "The privacy mode does not allow content to leave." }
                  else if !stored { "Content storage is off, so there is no content." } else { "The organisation ceiling is below content." }})
}
