//! The typed connector contract: kind, family, direction, scope, failure mode, and the config schema of each kind.
//! `schema_json` is the ONE definition the Admin form renders from (fixed-set fields are `choice` fields with their
//! options, so the UI shows dropdowns).
use cc_telemetry::catalog::LEVELS;
use serde_json::{json, Value};

/// Where a connector sits in the Integrations page (one tab per family).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Family {
    /// OpenTelemetry and observability export.
    Telemetry,
    /// Alerts and notifications (webhook, Slack, Teams).
    Alerts,
    /// Audit and SIEM sinks.
    AuditSiem,
    /// Identity providers.
    Identity,
    /// Secret stores and KMS.
    Secrets,
    /// FinOps and billing.
    Finops,
}

impl Family {
    /// Every family, in tab order.
    pub const ALL: [Family; 6] = [Family::Telemetry, Family::Alerts, Family::AuditSiem, Family::Identity, Family::Secrets, Family::Finops];

    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            Family::Telemetry => "telemetry",
            Family::Alerts => "alerts",
            Family::AuditSiem => "audit_siem",
            Family::Identity => "identity",
            Family::Secrets => "secrets",
            Family::Finops => "finops",
        }
    }

    /// Tab label.
    pub fn label(self) -> &'static str {
        match self {
            Family::Telemetry => "Telemetry sinks",
            Family::Alerts => "Alerts and notifications",
            Family::AuditSiem => "Audit and SIEM",
            Family::Identity => "Identity",
            Family::Secrets => "Secrets and KMS",
            Family::Finops => "FinOps and billing",
        }
    }
}

/// Data direction: `In` ingests (OTLP receive, billing import), `Out` is a sink.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Direction {
    /// Ingest.
    In,
    /// Sink.
    Out,
    /// Both.
    Both,
}

impl Direction {
    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            Direction::In => "in",
            Direction::Out => "out",
            Direction::Both => "both",
        }
    }
}

/// Who owns a connector instance.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Scope {
    /// The organisation.
    Org,
    /// One department (its workspaces inherit it; a workspace's own connector wins).
    Department,
    /// One workspace.
    Workspace,
}

impl Scope {
    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            Scope::Org => "org",
            Scope::Department => "department",
            Scope::Workspace => "workspace",
        }
    }

    /// Parse an id.
    pub fn parse(s: &str) -> Option<Scope> {
        match s {
            "org" => Some(Scope::Org),
            "department" => Some(Scope::Department),
            "workspace" => Some(Scope::Workspace),
            _ => None,
        }
    }
}

/// What a full buffer does. `FailClosed` is only allowed on audit sinks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailureMode {
    /// Drop and count; the request path is never blocked.
    FailOpen,
    /// Refuse the audited action when the event cannot be made durable.
    FailClosed,
}

impl FailureMode {
    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            FailureMode::FailOpen => "fail_open",
            FailureMode::FailClosed => "fail_closed",
        }
    }

    /// Parse an id.
    pub fn parse(s: &str) -> Option<FailureMode> {
        match s {
            "fail_open" => Some(FailureMode::FailOpen),
            "fail_closed" => Some(FailureMode::FailClosed),
            _ => None,
        }
    }
}

/// What a config field holds. Fixed sets are `Choice` so a form renders a dropdown.
#[derive(Debug, Clone, Copy)]
pub enum FieldKind {
    /// Free text up to `max` characters.
    Text {
        /// Longest accepted.
        max: usize,
    },
    /// An http(s) URL; checked by the egress rules.
    Url,
    /// A whole number in a range.
    Int {
        /// Smallest.
        min: i64,
        /// Largest.
        max: i64,
    },
    /// One of a fixed set.
    Choice(&'static [&'static str]),
    /// A secret REFERENCE (`env:NAME`, `file:/path`); a value is refused.
    SecretRef,
    /// An object of header name to secret reference.
    HeaderRefs,
    /// A lower-case slug (`a-z0-9_-`, up to 64).
    Slug,
}

/// One config field.
#[derive(Debug, Clone, Copy)]
pub struct Field {
    /// Key in the config object.
    pub name: &'static str,
    /// Label on the form.
    pub label: &'static str,
    /// One sentence of help.
    pub help: &'static str,
    /// Value kind.
    pub kind: FieldKind,
    /// Must be present.
    pub required: bool,
}

impl Field {
    /// True when the field holds a secret reference (the value behind it never reaches a config row).
    pub fn is_secret(&self) -> bool {
        matches!(self.kind, FieldKind::SecretRef | FieldKind::HeaderRefs)
    }
}

/// How far a kind is built.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Maturity {
    /// Built and tested against a stub.
    Built,
    /// Partly built.
    Partial,
}

/// One connector kind.
#[derive(Debug, Clone, Copy)]
pub struct ConnectorKind {
    /// Stable id.
    pub id: &'static str,
    /// Name on the form.
    pub title: &'static str,
    /// One sentence.
    pub description: &'static str,
    /// Tab.
    pub family: Family,
    /// Direction.
    pub direction: Direction,
    /// Scopes an instance may have.
    pub scopes: &'static [Scope],
    /// Event classes it carries.
    pub event_classes: &'static [&'static str],
    /// Config fields.
    pub fields: &'static [Field],
    /// The failure mode when none is chosen.
    pub default_failure_mode: FailureMode,
    /// True when fail-closed may be selected.
    pub audit_sink: bool,
    /// `free` (open core) or `enterprise`.
    pub tier: &'static str,
    /// Maturity tag shown in the docs.
    pub maturity: Maturity,
}

const HEADERS: Field = Field {
    name: "headers", label: "Headers", required: false, kind: FieldKind::HeaderRefs,
    help: "Extra request headers; each value is a reference such as env:NAME, never the value.",
};

static ALERT_WEBHOOK: [Field; 3] = [
    Field { name: "url", label: "URL", required: true, kind: FieldKind::Url, help: "Where alert messages are posted (https in a shared install)." },
    Field { name: "format", label: "Body format", required: false, kind: FieldKind::Choice(&["json", "slack", "teams"]), help: "The shape of the posted body." },
    HEADERS,
];
static ALERT_SLACK: [Field; 1] = [Field {
    name: "webhook_url", label: "Slack webhook", required: true, kind: FieldKind::SecretRef,
    help: "A reference to the incoming-webhook URL, such as env:SLACK_WEBHOOK_URL. The URL itself is a secret.",
}];
static ALERT_TEAMS: [Field; 1] = [Field {
    name: "webhook_url", label: "Teams webhook", required: true, kind: FieldKind::SecretRef,
    help: "A reference to the incoming-webhook URL, such as env:TEAMS_WEBHOOK_URL. The URL itself is a secret.",
}];
static OTLP: [Field; 6] = [
    Field { name: "endpoint", label: "Endpoint", required: true, kind: FieldKind::Url, help: "The OTLP receiver (collector or backend)." },
    Field { name: "protocol", label: "Protocol", required: false, kind: FieldKind::Choice(&["http/protobuf", "grpc"]), help: "Transport." },
    Field { name: "level", label: "Level", required: false, kind: FieldKind::Choice(&LEVELS), help: "The most detailed level exported." },
    Field { name: "service_name", label: "Service name", required: false, kind: FieldKind::Slug, help: "The service.name resource attribute." },
    Field { name: "environment", label: "Environment", required: false, kind: FieldKind::Text { max: 64 }, help: "The deployment environment label." },
    HEADERS,
];

const SOURCES: Field = Field {
    name: "sources", label: "Events", required: false, kind: FieldKind::Choice(&["both", "audit", "guard"]),
    help: "Which events to export: audit events, guard decisions, or both.",
};
const START_FROM: Field = Field {
    name: "start_from", label: "Start from", required: false, kind: FieldKind::Choice(&["now", "beginning"]),
    help: "Where a new sink starts: after the newest event (now) or from the oldest (beginning). The cursor then persists, so a sink that was off catches up when it is back.",
};
const SIGNING: Field = Field {
    name: "signing_secret", label: "Signing secret", required: false, kind: FieldKind::SecretRef,
    help: "A reference to a shared secret. When set, each request carries X-CC-Signature: sha256=<HMAC-SHA256 of the body>.",
};

static SIEM_WEBHOOK: [Field; 8] = [
    Field { name: "url", label: "URL", required: false, kind: FieldKind::Url, help: "The HTTPS endpoint that receives batches (use this, or the secret URL below)." },
    Field { name: "webhook_url", label: "Secret URL", required: false, kind: FieldKind::SecretRef, help: "A reference to an endpoint URL that carries a token, such as env:SUMO_COLLECTOR_URL." },
    Field { name: "format", label: "Body format", required: false, kind: FieldKind::Choice(&crate::siem::FORMATS), help: "NDJSON, CEF lines, a JSON array, or an Elastic _bulk body." },
    SOURCES, START_FROM, SIGNING, HEADERS,
    Field { name: "batch", label: "Batch size", required: false, kind: FieldKind::Int { min: 1, max: 100 }, help: "Events per request (default 100)." },
];
static SIEM_HEC: [Field; 6] = [
    Field { name: "url", label: "HEC URL", required: true, kind: FieldKind::Url, help: "The collector endpoint, such as https://splunk.example.com:8088/services/collector/event." },
    Field { name: "token", label: "HEC token", required: true, kind: FieldKind::SecretRef, help: "A reference to the HEC token, such as env:SPLUNK_HEC_TOKEN." },
    Field { name: "index", label: "Index", required: false, kind: FieldKind::Slug, help: "The Splunk index (the token's default when empty)." },
    Field { name: "sourcetype", label: "Source type", required: false, kind: FieldKind::Slug, help: "The sourcetype to tag events with (default cc_audit)." },
    SOURCES, START_FROM,
];
static SIEM_FILE: [Field; 5] = [
    Field { name: "path", label: "File path", required: true, kind: FieldKind::Text { max: 500 }, help: "An absolute path on this machine; a shipper (Filebeat, Fluent Bit, a cloud sync) takes it from there." },
    Field { name: "format", label: "Format", required: false, kind: FieldKind::Choice(&["ndjson", "cef"]), help: "NDJSON or CEF lines." },
    Field { name: "max_mb", label: "Rotate at (MB)", required: false, kind: FieldKind::Int { min: 1, max: 1024 }, help: "The file is renamed to <path>.1 when it passes this size (default 100)." },
    SOURCES, START_FROM,
];
static ALERT_PAGERDUTY: [Field; 3] = [
    Field { name: "routing_key", label: "Routing key", required: true, kind: FieldKind::SecretRef, help: "A reference to the Events API v2 integration key, such as env:PAGERDUTY_ROUTING_KEY." },
    Field { name: "severity", label: "Severity", required: false, kind: FieldKind::Choice(&["critical", "error", "warning", "info"]), help: "The PagerDuty severity of every alert (default warning)." },
    Field { name: "url", label: "Events URL", required: false, kind: FieldKind::Url, help: "Only to point at a different Events API endpoint (default https://events.pagerduty.com/v2/enqueue)." },
];
static ALERT_OPSGENIE: [Field; 4] = [
    Field { name: "api_key", label: "API key", required: true, kind: FieldKind::SecretRef, help: "A reference to the Opsgenie API integration key, such as env:OPSGENIE_API_KEY." },
    Field { name: "region", label: "Region", required: false, kind: FieldKind::Choice(&["us", "eu"]), help: "Which Opsgenie region hosts the account (default us)." },
    Field { name: "priority", label: "Priority", required: false, kind: FieldKind::Choice(&["P1", "P2", "P3", "P4", "P5"]), help: "The alert priority (default P3)." },
    Field { name: "url", label: "Alerts URL", required: false, kind: FieldKind::Url, help: "Only to point at a different alerts endpoint." },
];
static ALERT_EMAIL: [Field; 7] = [
    Field { name: "smtp_host", label: "SMTP host", required: true, kind: FieldKind::Text { max: 253 }, help: "The mail server name." },
    Field { name: "smtp_port", label: "SMTP port", required: false, kind: FieldKind::Int { min: 1, max: 65535 }, help: "Default 587 (STARTTLS) or 465 (SSL)." },
    Field { name: "security", label: "Security", required: false, kind: FieldKind::Choice(&["starttls", "ssl", "none"]), help: "Encryption. none is allowed only on a local install." },
    Field { name: "username", label: "Username", required: false, kind: FieldKind::SecretRef, help: "A reference to the SMTP user name, such as env:SMTP_USER." },
    Field { name: "password", label: "Password", required: false, kind: FieldKind::SecretRef, help: "A reference to the SMTP password, such as env:SMTP_PASSWORD." },
    Field { name: "from", label: "From", required: true, kind: FieldKind::Text { max: 254 }, help: "The sender address." },
    Field { name: "to", label: "To", required: true, kind: FieldKind::Text { max: 1000 }, help: "Recipient addresses, comma separated (up to 10)." },
];

static BOTH_SCOPES: [Scope; 3] = [Scope::Org, Scope::Department, Scope::Workspace];

static USAGE_PULL: [Field; 5] = [
    Field { name: "admin_key", label: "Admin or billing key", required: true, kind: FieldKind::SecretRef, help: "A reference to the provider's admin key that can read usage, such as env:PROVIDER_ADMIN_KEY. Use a read-only or usage-only key where the provider offers one." },
    Field { name: "schedule", label: "Schedule", required: false, kind: FieldKind::Choice(&["daily", "every_6h"]), help: "How often to pull (default daily). Only complete UTC days are read." },
    Field { name: "lookback_days", label: "Re-read days", required: false, kind: FieldKind::Int { min: 1, max: 31 }, help: "Recent days are read again each run because providers revise them (default 3). Rows are replaced, never added twice." },
    Field { name: "backfill_days", label: "First-run history (days)", required: false, kind: FieldKind::Int { min: 1, max: 90 }, help: "How far back the first pull reads (default 30)." },
    Field { name: "base_url", label: "API address", required: false, kind: FieldKind::Url, help: "Only to point at a gateway or a local stand-in; the provider's own address is used when empty. Must be the provider's host (a local install may also use a loopback address)." },
];

static ORG_ONLY: [Scope; 1] = [Scope::Org];

static KINDS: [ConnectorKind; 12] = [
    ConnectorKind { id: "usage_pull_openai", title: "OpenAI usage pull", description: "Pulls daily token counts per model from the OpenAI organization usage API so reconciliation can run without a file.", family: Family::Finops, direction: Direction::In, scopes: &ORG_ONLY, event_classes: &["usage_pull"], fields: &USAGE_PULL, default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built },
    ConnectorKind { id: "usage_pull_anthropic", title: "Anthropic usage and cost pull", description: "Pulls daily token counts and cost per model from the Anthropic Admin API usage and cost reports so reconciliation can run without a file.", family: Family::Finops, direction: Direction::In, scopes: &ORG_ONLY, event_classes: &["usage_pull"], fields: &USAGE_PULL, default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built },
    ConnectorKind {
        id: "siem_webhook", title: "Audit export (HTTPS)", description: "Ships audit events and guard decisions to an HTTPS endpoint as NDJSON, CEF, a JSON array or an Elastic _bulk body.",
        family: Family::AuditSiem, direction: Direction::Out, scopes: &[Scope::Org], event_classes: &["audit", "guard", "test"], fields: &SIEM_WEBHOOK,
        default_failure_mode: FailureMode::FailOpen, audit_sink: true, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "siem_splunk_hec", title: "Splunk HEC", description: "Ships audit events and guard decisions to a Splunk HTTP Event Collector.",
        family: Family::AuditSiem, direction: Direction::Out, scopes: &[Scope::Org], event_classes: &["audit", "guard", "test"], fields: &SIEM_HEC,
        default_failure_mode: FailureMode::FailOpen, audit_sink: true, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "siem_file", title: "Audit export (file)", description: "Appends audit events and guard decisions to a file for a log shipper to pick up.",
        family: Family::AuditSiem, direction: Direction::Out, scopes: &[Scope::Org], event_classes: &["audit", "guard", "test"], fields: &SIEM_FILE,
        default_failure_mode: FailureMode::FailOpen, audit_sink: true, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_pagerduty", title: "PagerDuty", description: "Opens PagerDuty incidents for alerts (Events API v2).",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_PAGERDUTY,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_opsgenie", title: "Opsgenie", description: "Creates Opsgenie alerts for alerts (Alert API).",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_OPSGENIE,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_email", title: "Email (SMTP)", description: "Sends alert and test messages by email through your SMTP server.",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_EMAIL,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_webhook", title: "Webhook", description: "Posts alert and test messages to an HTTP endpoint (JSON, Slack or Teams body).",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_WEBHOOK,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_slack", title: "Slack", description: "Posts alert and test messages to a Slack incoming webhook.",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_SLACK,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "alert_teams", title: "Microsoft Teams", description: "Posts alert and test messages to a Teams incoming webhook.",
        family: Family::Alerts, direction: Direction::Out, scopes: &BOTH_SCOPES, event_classes: &["alert", "test"], fields: &ALERT_TEAMS,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Built,
    },
    ConnectorKind {
        id: "otlp_export", title: "OpenTelemetry export", description: "Sends governed run telemetry (traces, metrics, logs) to an OTLP receiver.",
        family: Family::Telemetry, direction: Direction::Out, scopes: &[Scope::Org], event_classes: &["trace", "metric", "log"], fields: &OTLP,
        default_failure_mode: FailureMode::FailOpen, audit_sink: false, tier: "free", maturity: Maturity::Partial,
    },
];

/// Every kind, in page order.
pub fn kinds() -> &'static [ConnectorKind] {
    &KINDS
}

/// One kind by id.
pub fn find(id: &str) -> Option<&'static ConnectorKind> {
    KINDS.iter().find(|k| k.id == id)
}

fn field_json(f: &Field) -> Value {
    let mut o = json!({"name": f.name, "label": f.label, "help": f.help, "required": f.required, "secret": f.is_secret()});
    let m = o.as_object_mut().expect("object");
    match f.kind {
        FieldKind::Text { max } => {
            m.insert("type".into(), json!("text"));
            m.insert("max".into(), json!(max));
        }
        FieldKind::Url => {
            m.insert("type".into(), json!("url"));
        }
        FieldKind::Int { min, max } => {
            m.insert("type".into(), json!("int"));
            m.insert("min".into(), json!(min));
            m.insert("max".into(), json!(max));
        }
        FieldKind::Choice(o) => {
            m.insert("type".into(), json!("choice"));
            m.insert("options".into(), json!(o));
        }
        FieldKind::SecretRef => {
            m.insert("type".into(), json!("secret_ref"));
        }
        FieldKind::HeaderRefs => {
            m.insert("type".into(), json!("header_refs"));
        }
        FieldKind::Slug => {
            m.insert("type".into(), json!("slug"));
        }
    }
    o
}

/// The whole schema, served as `GET /api/connectors/schema`.
pub fn schema_json() -> Value {
    let kinds: Vec<Value> = KINDS
        .iter()
        .map(|k| {
            let modes: Vec<&str> = if k.audit_sink { vec!["fail_open", "fail_closed"] } else { vec!["fail_open"] };
            json!({
                "id": k.id, "title": k.title, "description": k.description, "family": k.family.id(), "direction": k.direction.id(),
                "scopes": k.scopes.iter().map(|s| s.id()).collect::<Vec<_>>(), "event_classes": k.event_classes,
                "fields": k.fields.iter().map(field_json).collect::<Vec<_>>(),
                "default_failure_mode": k.default_failure_mode.id(), "failure_modes": modes, "audit_sink": k.audit_sink,
                "tier": k.tier, "maturity": match k.maturity { Maturity::Built => "built", Maturity::Partial => "partial" },
            })
        })
        .collect();
    json!({
        "contract": crate::CONNECTOR_CONTRACT,
        "purposes": [
            {"id": "telemetry", "label": "Send telemetry", "blurb": "Run counts, models, costs and outcomes to your observability stack (OpenTelemetry).", "empty": ""},
            {"id": "audit", "label": "Send audit and SIEM events", "blurb": "Audit events and guard decisions to your SIEM or log archive.", "empty": ""},
            {"id": "alerts", "label": "Alerts and tickets", "blurb": "Alert messages to chat, paging, email and ticketing tools.", "empty": ""},
            {"id": "pull", "label": "Pull usage and billing", "blurb": "Read usage and cost totals from a provider on a schedule, so Reconciliation can compare them with what was recorded. Off until you turn it on; only totals are read, never prompts or responses.", "empty": "No usage pull is available yet."}
        ],
        "coming": crate::usage_pull::coming(),
        "families": Family::ALL.iter().map(|f| json!({"id": f.id(), "label": f.label()})).collect::<Vec<_>>(),
        "reference_schemes": ["env", "file"],
        "kinds": kinds,
        "presets": crate::presets::presets_json(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_kind_has_a_family_tab_and_unique_id() {
        let mut ids = std::collections::HashSet::new();
        for k in kinds() {
            assert!(ids.insert(k.id));
            assert!(Family::ALL.contains(&k.family));
            assert!(!k.scopes.is_empty() && !k.fields.is_empty());
        }
    }

    #[test]
    fn fixed_sets_are_choices_with_options() {
        let s = schema_json();
        let otlp = s["kinds"].as_array().unwrap().iter().find(|k| k["id"] == "otlp_export").unwrap();
        let level = otlp["fields"].as_array().unwrap().iter().find(|f| f["name"] == "level").unwrap();
        assert_eq!(level["type"], "choice");
        assert_eq!(level["options"], json!(["error", "warn", "info", "debug"]));
        let proto = otlp["fields"].as_array().unwrap().iter().find(|f| f["name"] == "protocol").unwrap();
        assert_eq!(proto["options"], json!(["http/protobuf", "grpc"]));
    }

    #[test]
    fn secret_fields_are_flagged_and_only_audit_sinks_may_fail_closed() {
        assert!(find("alert_slack").unwrap().fields[0].is_secret());
        let sinks: Vec<_> = kinds().iter().filter(|k| k.audit_sink).map(|k| k.id).collect();
        assert_eq!(sinks, ["siem_webhook", "siem_splunk_hec", "siem_file"]);
        assert!(kinds().iter().filter(|k| k.family == Family::Alerts).all(|k| !k.audit_sink));
    }
}
