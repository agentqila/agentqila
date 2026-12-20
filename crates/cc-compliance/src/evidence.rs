//! The evidence catalogue: every key a pack may read, its type, and which existing module the host reads it from.
//! The host collects values; nothing here duplicates what those modules compute. A key the host cannot read is left out of the
//! evidence, and the control that needs it is then "not assessed".
use serde_json::{json, Value};

/// `(key, type, source module, plain description)`.
pub const KEYS: &[(&str, &str, &str, &str)] = &[
    ("privacy.mode", "string", "privacy_mode", "Strictest content privacy mode in force: standard, encrypted or sealed."),
    ("keys.health", "string", "key_management", "Key setup health: ok, local, no_key, disabled, revoked or unreachable."),
    ("audit.rows_30d", "number", "cc_audit_log", "Audit log entries written in the last 30 days."),
    ("access.reviews_closed_90d", "number", "access_review_store", "Access review campaigns closed in the last 90 days (shared installs)."),
    ("access.sso_configured", "bool", "idp_store", "Whether single sign-on with an identity provider is configured."),
    ("access.token_enforcement", "string", "instance_settings", "How a request without a workspace token is handled: attribute_only or require_token."),
    ("egress.strict", "bool", "embedded_egress", "Whether outbound calls from embedded code are limited to an allowlist."),
    ("moderation.enabled", "bool", "trace", "Whether response moderation is on."),
    ("dsr.available", "bool", "privacy_requests", "Whether the data-subject request tooling (export, erase) is present."),
    ("telemetry.export_enabled", "bool", "telemetry", "Whether telemetry leaves this install."),
    ("guard.secret_scan", "bool", "cc-safety", "Whether the secret guard is part of the request path."),
    ("guard.pii_redaction", "bool", "cc-safety", "Whether the PII redaction guard is part of the request path."),
    ("retention.days", "number", "privacy_stage", "Retention period of stored content in days: the workspace's own, or the shortest any workspace sets (90 when none is set)."),
    ("models.third_party_content", "string", "models_store", "The most content any enabled third-party model connection may receive: none, redacted or full."),
    ("residency.unknown_location_connections", "number", "models_store", "Enabled third-party model connections whose processing region the install cannot see."),
    ("monitoring.anomaly_enabled", "bool", "instance_settings", "Whether the incident detector is on."),
    ("guard.injection_scan", "bool", "cc-safety", "Whether the prompt-injection guardrail engine is part of the request path."),
    ("tools.unregistered_policy", "string", "tool_access_store", "What happens to a tool that is not in the registry: allow (passed through) or withhold (kept from the model)."),
    ("identity.agents_with_owner_pct", "number", "application_store", "Share of registered agents that have a named owner, 0 to 100 (left out when there are no agents)."),
    ("gateways.quarantined_count", "number", "mcp_store", "Tool servers and agents quarantined because they changed after approval."),
    ("a2a.agents_without_credential", "number", "a2a_store", "Agents behind the agent-to-agent gateway that are called without a stored credential (left out when there are none)."),
    ("budgets.configured_levels", "number", "cost_store", "How many budget levels (workspace, department, namespace) have at least one spend limit set."),
];

/// The catalogue as JSON, and which keys the packs read.
pub fn catalog() -> Value {
    let used: std::collections::BTreeSet<String> = crate::packs().iter().flat_map(|p| p.controls.iter()).filter_map(|c| c.evidence.clone())
        .chain(crate::posture::posture().criteria.iter().filter_map(|c| c.evidence.clone())).collect();
    json!({"keys": KEYS.iter().map(|(k, t, s, d)| json!({"key": k, "type": t, "source": s, "about": d, "used": used.contains(*k)})).collect::<Vec<_>>()})
}
