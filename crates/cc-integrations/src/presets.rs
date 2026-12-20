//! The preset gallery: vendor-specific templates over the generic connector kinds. A preset pre-fills everything that is
//! knowable (endpoint template, auth header style, payload format, failure mode, docs page) so the user supplies only the
//! few missing values, usually a secret REFERENCE (`env:NAME`, `file:/path`) plus a region, site or URL. `build` turns a
//! preset and those values into `{kind, config, failure_mode}`; the result then goes through the ordinary `validate`,
//! so egress and secret rules apply to a templated endpoint exactly as to a hand-written one.
//!
//! To add a preset: add one `Preset` to `PRESETS` (id, family, kind, template, inputs, tested), then run
//! `cargo test -p cc-integrations` and refresh the schema golden in `presets::tests` (see guides/build-a-connector.md).
use crate::kind::find;
use serde_json::{json, Map, Value};

/// What an input holds.
#[derive(Debug, Clone, Copy)]
pub enum Input {
    /// A secret reference (`env:NAME` or `file:/path`).
    SecretRef,
    /// A full http(s) URL (validated by the egress rules after substitution).
    Url,
    /// A short token of `[A-Za-z0-9._-]` (an id placed in a path).
    Token,
    /// Free text without control characters (addresses, host names).
    Text,
    /// One of a fixed set (a dropdown).
    Choice(&'static [&'static str]),
}

/// One thing the user supplies.
#[derive(Debug, Clone, Copy)]
pub struct Ask {
    /// Placeholder name in the template.
    pub name: &'static str,
    /// Form label.
    pub label: &'static str,
    /// One sentence of help.
    pub help: &'static str,
    /// Value kind.
    pub input: Input,
    /// Must be given.
    pub required: bool,
    /// Used when not given (empty = none).
    pub default: &'static str,
}

/// One preset.
#[derive(Debug, Clone, Copy)]
pub struct Preset {
    /// Stable id.
    pub id: &'static str,
    /// Name in the gallery.
    pub title: &'static str,
    /// Family tab (matches `Family::id`).
    pub family: &'static str,
    /// Logo-free icon key.
    pub icon: &'static str,
    /// What it sends, one sentence.
    pub sends: &'static str,
    /// Data handling note.
    pub data_note: &'static str,
    /// The generic kind it configures.
    pub kind: &'static str,
    /// The config template as JSON text; `{name}` is replaced by the input's value.
    pub template: &'static str,
    /// The failure mode it recommends.
    pub failure_mode: &'static str,
    /// Docs page slug under docs-site/docs.
    pub docs: &'static str,
    /// `stub` (delivery tested against a local stub) or `untested_live` (shape per vendor docs, never called live).
    pub tested: &'static str,
    /// What the user supplies.
    pub asks: &'static [Ask],
}

const META: &str = "Metadata only: audit events and guard decisions without prompts, responses or guard messages.";
const ALERTS: &str = "Alert text (rule name, rule id, run id, the rule's message). No prompts or responses.";
const OTLP: &str = "Governed telemetry only (the telemetry data sheet): counts, models, costs, outcomes. No prompts or responses.";

const fn ask(name: &'static str, label: &'static str, help: &'static str, input: Input, required: bool, default: &'static str) -> Ask {
    Ask { name, label, help, input, required, default }
}

const SITES: &[&str] = &["datadoghq.com", "datadoghq.eu", "us3.datadoghq.com", "us5.datadoghq.com", "ap1.datadoghq.com"];
const NR: &[&str] = &["https://otlp.nr-data.net", "https://otlp.eu01.nr-data.net"];
const HC: &[&str] = &["https://api.honeycomb.io", "https://api.eu1.honeycomb.io"];

const PULL: &str = "Read only: provider usage and cost totals (day, model, token counts, dollars). Nothing is sent out and no prompt, response or file content is involved.";

static PRESETS: [Preset; 22] = [
    Preset { id: "splunk_hec", title: "Splunk", family: "audit_siem", icon: "splunk", sends: "Audit events and guard decisions to a Splunk HTTP Event Collector.", data_note: META,
             kind: "siem_splunk_hec", template: r#"{"url":"{url}","token":"{token}","index":"{index}","sourcetype":"cc_audit","start_from":"now"}"#,
             failure_mode: "fail_open", docs: "recipes/splunk", tested: "stub", asks: &[
                 ask("url", "HEC URL", "Your collector, such as https://splunk.example.com:8088/services/collector/event.", Input::Url, true, ""),
                 ask("token", "HEC token", "A reference to the token, such as env:SPLUNK_HEC_TOKEN.", Input::SecretRef, true, ""),
                 ask("index", "Index", "Optional; the token's default index when empty.", Input::Token, false, "")] },
    Preset { id: "datadog_logs", title: "Datadog logs", family: "audit_siem", icon: "datadog", sends: "Audit events and guard decisions to the Datadog logs intake as a JSON array.", data_note: META,
             kind: "siem_webhook", template: r#"{"url":"https://http-intake.logs.{site}/api/v2/logs","format":"json_array","headers":{"DD-API-KEY":"{api_key}"}}"#,
             failure_mode: "fail_open", docs: "recipes/datadog", tested: "untested_live", asks: &[
                 ask("site", "Datadog site", "The site your account lives on.", Input::Choice(SITES), true, "datadoghq.com"),
                 ask("api_key", "API key", "A reference to your Datadog API key, such as env:DD_API_KEY.", Input::SecretRef, true, "")] },
    Preset { id: "datadog_otlp", title: "Datadog (OpenTelemetry)", family: "telemetry", icon: "datadog", sends: "Governed run telemetry to a Datadog Agent or OTel Collector that forwards to Datadog.", data_note: OTLP,
             kind: "otlp_export", template: r#"{"endpoint":"{endpoint}","protocol":"http/protobuf"}"#, failure_mode: "fail_open", docs: "recipes/datadog", tested: "untested_live", asks: &[
                 ask("endpoint", "Agent or Collector URL", "The OTLP/HTTP receiver, such as http://localhost:4318.", Input::Url, true, "")] },
    Preset { id: "grafana_otlp", title: "Grafana Cloud", family: "telemetry", icon: "grafana", sends: "Governed run telemetry to the Grafana Cloud OTLP gateway.", data_note: OTLP,
             kind: "otlp_export", template: r#"{"endpoint":"https://otlp-gateway-{region}.grafana.net/otlp","protocol":"http/protobuf","headers":{"Authorization":"{auth}"}}"#,
             failure_mode: "fail_open", docs: "recipes/grafana", tested: "untested_live", asks: &[
                 ask("region", "Stack region", "Your stack's region id, such as prod-us-central-0.", Input::Token, true, ""),
                 ask("auth", "Authorization", "A reference to a value like \"Basic <base64 instance:token>\", such as env:GRAFANA_OTLP_AUTH.", Input::SecretRef, true, "")] },
    Preset { id: "otel_collector", title: "OpenTelemetry Collector", family: "telemetry", icon: "otel", sends: "Governed run telemetry to any OTLP receiver (a Collector, Tempo, Jaeger, a vendor).", data_note: OTLP,
             kind: "otlp_export", template: r#"{"endpoint":"{endpoint}","protocol":"{protocol}"}"#, failure_mode: "fail_open", docs: "recipes/otel-collector", tested: "stub", asks: &[
                 ask("endpoint", "Endpoint", "The receiver, such as http://localhost:4318.", Input::Url, true, ""),
                 ask("protocol", "Protocol", "OTLP over HTTP or gRPC.", Input::Choice(&["http/protobuf", "grpc"]), false, "http/protobuf")] },
    Preset { id: "elastic_bulk", title: "Elastic", family: "audit_siem", icon: "elastic", sends: "Audit events and guard decisions to an Elasticsearch index through the _bulk API.", data_note: META,
             kind: "siem_webhook", template: r#"{"url":"{url}/{index}/_bulk","format":"es_bulk","headers":{"Authorization":"{auth}"}}"#, failure_mode: "fail_open", docs: "recipes/elastic", tested: "untested_live", asks: &[
                 ask("url", "Elasticsearch URL", "The cluster endpoint, such as https://my-deployment.es.example.com.", Input::Url, true, ""),
                 ask("index", "Index or data stream", "Where events are written.", Input::Token, false, "cc-audit"),
                 ask("auth", "Authorization", "A reference to a value like \"ApiKey <key>\", such as env:ELASTIC_AUTH.", Input::SecretRef, true, "")] },
    Preset { id: "newrelic_otlp", title: "New Relic", family: "telemetry", icon: "newrelic", sends: "Governed run telemetry to the New Relic OTLP endpoint.", data_note: OTLP,
             kind: "otlp_export", template: r#"{"endpoint":"{endpoint}","protocol":"http/protobuf","headers":{"api-key":"{license_key}"}}"#, failure_mode: "fail_open", docs: "recipes/otel-collector", tested: "untested_live", asks: &[
                 ask("endpoint", "Region endpoint", "US or EU.", Input::Choice(NR), true, "https://otlp.nr-data.net"),
                 ask("license_key", "License key", "A reference to your ingest license key, such as env:NEW_RELIC_LICENSE_KEY.", Input::SecretRef, true, "")] },
    Preset { id: "honeycomb_otlp", title: "Honeycomb", family: "telemetry", icon: "honeycomb", sends: "Governed run telemetry to Honeycomb over OTLP.", data_note: OTLP,
             kind: "otlp_export", template: r#"{"endpoint":"{endpoint}","protocol":"http/protobuf","headers":{"x-honeycomb-team":"{api_key}"}}"#, failure_mode: "fail_open", docs: "recipes/otel-collector", tested: "untested_live", asks: &[
                 ask("endpoint", "Region endpoint", "US or EU.", Input::Choice(HC), true, "https://api.honeycomb.io"),
                 ask("api_key", "Ingest key", "A reference to your Honeycomb ingest key, such as env:HONEYCOMB_API_KEY.", Input::SecretRef, true, "")] },
    Preset { id: "sentinel_https", title: "Microsoft Sentinel / Azure Monitor", family: "audit_siem", icon: "azure", sends: "Audit events and guard decisions to an Azure Monitor Logs Ingestion endpoint as a JSON array.", data_note: META,
             kind: "siem_webhook", template: r#"{"url":"{dce_url}/dataCollectionRules/{dcr_id}/streams/{stream}?api-version=2023-01-01","format":"json_array","headers":{"Authorization":"{bearer}"}}"#,
             failure_mode: "fail_open", docs: "recipes/sentinel", tested: "untested_live", asks: &[
                 ask("dce_url", "Data collection endpoint", "The DCE URL (https://<name>.<region>.ingest.monitor.azure.com).", Input::Url, true, ""),
                 ask("dcr_id", "Rule id", "The immutable id of the data collection rule (dcr-...).", Input::Token, true, ""),
                 ask("stream", "Stream name", "The stream declared in the rule, such as Custom-ContextCompiler_CL.", Input::Token, true, ""),
                 ask("bearer", "Bearer token", "A reference to a value like \"Bearer <token>\", such as env:AZURE_MONITOR_AUTH.", Input::SecretRef, true, "")] },
    Preset { id: "sumo_logic", title: "Sumo Logic", family: "audit_siem", icon: "sumo", sends: "Audit events and guard decisions to a Sumo Logic HTTP source as NDJSON.", data_note: META,
             kind: "siem_webhook", template: r#"{"webhook_url":"{collector_url}","format":"ndjson"}"#, failure_mode: "fail_open", docs: "recipes/splunk", tested: "stub", asks: &[
                 ask("collector_url", "Collector URL", "A reference to the HTTP source URL (it carries a token), such as env:SUMO_COLLECTOR_URL.", Input::SecretRef, true, "")] },
    Preset { id: "cef_https", title: "CEF over HTTPS", family: "audit_siem", icon: "siem", sends: "Audit events and guard decisions as CEF lines posted to an HTTPS endpoint (a syslog gateway, a SIEM collector).", data_note: META,
             kind: "siem_webhook", template: r#"{"url":"{url}","format":"cef"}"#, failure_mode: "fail_open", docs: "recipes/splunk", tested: "stub", asks: &[
                 ask("url", "URL", "The HTTPS endpoint that accepts CEF text.", Input::Url, true, "")] },
    Preset { id: "signed_webhook", title: "Signed webhook", family: "audit_siem", icon: "webhook", sends: "Audit events and guard decisions as NDJSON, each request signed with HMAC-SHA256 in X-CC-Signature.", data_note: META,
             kind: "siem_webhook", template: r#"{"url":"{url}","format":"ndjson","signing_secret":"{secret}"}"#, failure_mode: "fail_open", docs: "recipes/splunk", tested: "stub", asks: &[
                 ask("url", "URL", "Where batches are posted.", Input::Url, true, ""),
                 ask("secret", "Signing secret", "A reference to the shared secret, such as env:WEBHOOK_SIGNING_SECRET.", Input::SecretRef, true, "")] },
    Preset { id: "archive_file", title: "Archive to a file (S3, GCS, Azure Blob)", family: "audit_siem", icon: "archive", sends: "Audit events and guard decisions appended to a local NDJSON file; sync it to object storage with your own tool.", data_note: META,
             kind: "siem_file", template: r#"{"path":"{path}","format":"ndjson"}"#, failure_mode: "fail_open", docs: "recipes/elastic", tested: "stub", asks: &[
                 ask("path", "File path", "An absolute path on this machine. Object-store upload is not built in: point rclone, azcopy or a Filebeat at this file.", Input::Text, true, "")] },
    Preset { id: "slack", title: "Slack", family: "alerts", icon: "slack", sends: "Alert messages to a Slack channel.", data_note: ALERTS,
             kind: "alert_slack", template: r#"{"webhook_url":"{webhook_url}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("webhook_url", "Incoming webhook", "A reference to the webhook URL, such as env:SLACK_WEBHOOK_URL.", Input::SecretRef, true, "")] },
    Preset { id: "teams", title: "Microsoft Teams", family: "alerts", icon: "teams", sends: "Alert messages to a Teams channel.", data_note: ALERTS,
             kind: "alert_teams", template: r#"{"webhook_url":"{webhook_url}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("webhook_url", "Incoming webhook", "A reference to the webhook URL, such as env:TEAMS_WEBHOOK_URL.", Input::SecretRef, true, "")] },
    Preset { id: "pagerduty", title: "PagerDuty", family: "alerts", icon: "pagerduty", sends: "A PagerDuty incident per alert (Events API v2).", data_note: ALERTS,
             kind: "alert_pagerduty", template: r#"{"routing_key":"{routing_key}","severity":"{severity}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("routing_key", "Integration key", "A reference to the Events API v2 key, such as env:PAGERDUTY_ROUTING_KEY.", Input::SecretRef, true, ""),
                 ask("severity", "Severity", "The severity of every incident.", Input::Choice(&["critical", "error", "warning", "info"]), false, "warning")] },
    Preset { id: "opsgenie", title: "Opsgenie", family: "alerts", icon: "opsgenie", sends: "An Opsgenie alert per alert.", data_note: ALERTS,
             kind: "alert_opsgenie", template: r#"{"api_key":"{api_key}","region":"{region}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("api_key", "API key", "A reference to the integration key, such as env:OPSGENIE_API_KEY.", Input::SecretRef, true, ""),
                 ask("region", "Region", "us or eu.", Input::Choice(&["us", "eu"]), false, "us")] },
    Preset { id: "email_smtp", title: "Email (SMTP)", family: "alerts", icon: "mail", sends: "Alert messages by email through your SMTP server.", data_note: ALERTS,
             kind: "alert_email", template: r#"{"smtp_host":"{host}","smtp_port":"{port}","security":"{security}","username":"{username}","password":"{password}","from":"{from}","to":"{to}"}"#,
             failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("host", "SMTP host", "The mail server name.", Input::Text, true, ""),
                 ask("port", "SMTP port", "587 for STARTTLS, 465 for SSL.", Input::Token, false, "587"),
                 ask("security", "Security", "Encryption.", Input::Choice(&["starttls", "ssl", "none"]), false, "starttls"),
                 ask("username", "Username", "A reference, such as env:SMTP_USER.", Input::SecretRef, false, ""),
                 ask("password", "Password", "A reference, such as env:SMTP_PASSWORD.", Input::SecretRef, false, ""),
                 ask("from", "From", "The sender address.", Input::Text, true, ""),
                 ask("to", "To", "Recipients, comma separated.", Input::Text, true, "")] },
    Preset { id: "jira_webhook", title: "Jira (automation webhook)", family: "alerts", icon: "jira", sends: "Alert messages as JSON to a Jira automation incoming webhook, which creates the issue.", data_note: ALERTS,
             kind: "alert_webhook", template: r#"{"url":"{url}","format":"json"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("url", "Webhook URL", "The automation rule's incoming-webhook URL.", Input::Url, true, "")] },
    Preset { id: "servicenow_webhook", title: "ServiceNow (webhook)", family: "alerts", icon: "servicenow", sends: "Alert messages as JSON to a ServiceNow scripted REST endpoint that creates the ticket.", data_note: ALERTS,
             kind: "alert_webhook", template: r#"{"url":"{url}","format":"json","headers":{"Authorization":"{auth}"}}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("url", "Endpoint URL", "Your scripted REST API URL.", Input::Url, true, ""),
                 ask("auth", "Authorization", "A reference to a value like \"Basic ...\" or \"Bearer ...\", such as env:SERVICENOW_AUTH.", Input::SecretRef, true, "")] },
    Preset { id: "openai_usage_pull", title: "OpenAI usage (pull)", family: "finops", icon: "openai", sends: "Reads daily token counts per model from your OpenAI organization usage report on a schedule, for Reconciliation.", data_note: PULL,
             kind: "usage_pull_openai", template: r#"{"admin_key":"{admin_key}","schedule":"{schedule}","lookback_days":"{lookback}","backfill_days":"{backfill}","base_url":"{base_url}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "untested_live", asks: &[
                 ask("admin_key", "Admin key", "A reference to an OpenAI organization Admin key, such as env:OPENAI_ADMIN_KEY. A read-only key is best; never paste the key itself.", Input::SecretRef, true, ""),
                 ask("schedule", "Schedule", "How often to pull. Only complete UTC days are read.", Input::Choice(&["daily", "every_6h"]), false, "daily"),
                 ask("lookback", "Re-read days", "Recent days are read again each run because providers revise them.", Input::Choice(&["1", "3", "7", "14"]), false, "3"),
                 ask("backfill", "First-run history (days)", "How far back the first pull reads.", Input::Choice(&["7", "30", "60", "90"]), false, "30"),
                 ask("base_url", "API address", "Leave empty. Only to point at a gateway or a local stand-in on the provider's host.", Input::Url, false, "")] },
    Preset { id: "anthropic_usage_pull", title: "Anthropic usage and cost (pull)", family: "finops", icon: "anthropic", sends: "Reads daily token counts and cost per model from the Anthropic usage and cost reports on a schedule, for Reconciliation.", data_note: PULL,
             kind: "usage_pull_anthropic", template: r#"{"admin_key":"{admin_key}","schedule":"{schedule}","lookback_days":"{lookback}","backfill_days":"{backfill}","base_url":"{base_url}"}"#, failure_mode: "fail_open", docs: "concepts/connectors", tested: "stub", asks: &[
                 ask("admin_key", "Admin API key", "A reference to an Anthropic Admin API key, such as env:ANTHROPIC_ADMIN_KEY. Never paste the key itself.", Input::SecretRef, true, ""),
                 ask("schedule", "Schedule", "How often to pull. Only complete UTC days are read.", Input::Choice(&["daily", "every_6h"]), false, "daily"),
                 ask("lookback", "Re-read days", "Recent days are read again each run because providers revise them.", Input::Choice(&["1", "3", "7", "14"]), false, "3"),
                 ask("backfill", "First-run history (days)", "How far back the first pull reads.", Input::Choice(&["7", "30", "60", "90"]), false, "30"),
                 ask("base_url", "API address", "Leave empty. Only to point at a gateway or a local stand-in on the provider's host.", Input::Url, false, "")] },
];

/// Every preset, in gallery order.
pub fn presets() -> &'static [Preset] {
    &PRESETS
}

/// One preset by id.
pub fn find_preset(id: &str) -> Option<&'static Preset> {
    PRESETS.iter().find(|p| p.id == id)
}

fn ask_json(a: &Ask) -> Value {
    let mut o = json!({"name": a.name, "label": a.label, "help": a.help, "required": a.required, "default": a.default});
    let (t, opts) = match a.input {
        Input::SecretRef => ("secret_ref", None),
        Input::Url => ("url", None),
        Input::Token => ("token", None),
        Input::Text => ("text", None),
        Input::Choice(c) => ("choice", Some(c)),
    };
    o["type"] = json!(t);
    if let Some(c) = opts {
        o["options"] = json!(c);
    }
    o
}

/// The gallery as JSON (part of `schema`).
pub fn presets_json() -> Value {
    Value::Array(PRESETS.iter().map(|p| json!({"id": p.id, "title": p.title, "family": p.family, "icon": p.icon, "sends": p.sends, "data_note": p.data_note,
        "kind": p.kind, "failure_mode": p.failure_mode, "docs": p.docs, "tested": p.tested, "asks": p.asks.iter().map(ask_json).collect::<Vec<_>>(),
        "purpose": purpose_of(p.family), "leaves": leaves_of(p), "fail_note": fail_note(p), "egress": egress_of(p),
        "pull": crate::usage_pull::facts(p.kind),
        "secret_refs": p.asks.iter().filter(|a| matches!(a.input, Input::SecretRef)).map(|a| a.name).collect::<Vec<_>>()})).collect())
}

/// The gallery group a family belongs to: what the admin is trying to do.
pub fn purpose_of(family: &str) -> &'static str {
    match family {
        "telemetry" => "telemetry",
        "audit_siem" => "audit",
        "alerts" => "alerts",
        "finops" => "pull",
        _ => "other",
    }
}

/// What leaves the machine, in one word: `metadata` (counts, ids, outcomes) or `alert_text` (the rule's message).
/// No preset ever sends prompts or responses.
fn leaves_of(p: &Preset) -> &'static str {
    if p.data_note == ALERTS { "alert_text" } else if p.data_note == PULL { "usage_read" } else { "metadata" }
}

fn fail_note(p: &Preset) -> &'static str {
    match (p.failure_mode, p.family) {
        (_, "finops") => "If the provider cannot be reached, the pull is retried with backoff (a 429 waits as long as the provider asks), then the run is recorded as failed and tried again on the next schedule. Nothing else is affected.",
        ("fail_closed", _) => "Fail closed: if this destination is down, the audited action is refused.",
        (_, "audit_siem") => "Fail open: if the destination is down, events wait in a bounded buffer, then are dropped and counted. Work is never blocked.",
        _ => "Fail open: if the destination is down, messages are retried, then dropped and counted. Work is never blocked.",
    }
}

/// How the target is checked: a file sink writes locally; an email goes to an SMTP host; everything else goes through the egress
/// check (private, loopback and metadata addresses are refused in a shared install).
fn egress_of(p: &Preset) -> &'static str {
    if p.kind == "siem_file" { "local_file" } else if p.kind == "alert_email" { "smtp_host" } else if crate::usage_pull::is_pull_kind(p.kind) { "provider_host" } else { "checked" }
}

/// Draft check for the guided drawer: build the preset's config from the given values, then run the ordinary validation (same
/// rules as create). Answers `{ok, errors, kind, config, failure_mode, secrets: [{name, label, reference}]}`; a value is never
/// echoed in an error, and `secrets` carries references only (a reference is not a secret).
pub fn draft(id: &str, values: &Value, shared: bool) -> Value {
    let mut b = build(id, values);
    if b["ok"] != true {
        return b;
    }
    let Some(p) = find_preset(id) else { return b };
    let v = crate::validate::validate(p.kind, &b["config"], "org", shared, Some(p.failure_mode));
    let secrets: Vec<Value> = p.asks.iter().filter(|a| matches!(a.input, Input::SecretRef)).filter_map(|a| {
        let r = values.get(a.name).and_then(Value::as_str).map(str::trim).unwrap_or("");
        if r.is_empty() { None } else { Some(json!({"name": a.name, "label": a.label, "reference": r})) }
    }).collect();
    if v.problems.is_empty() {
        b["config"] = v.config;
    } else {
        b["ok"] = json!(false);
        b["errors"] = Value::Array(v.problems.iter().map(|e| json!({"field": e.field, "code": e.code, "message": e.message})).collect());
    }
    b["secrets"] = json!(secrets);
    b
}

fn token_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 120 && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

fn subst(v: &Value, vals: &Map<String, Value>) -> Value {
    match v {
        Value::String(s) => {
            let mut out = s.clone();
            for (k, val) in vals {
                out = out.replace(&format!("{{{k}}}"), val.as_str().unwrap_or(""));
            }
            Value::String(out)
        }
        Value::Object(m) => Value::Object(m.iter().map(|(k, x)| (k.clone(), subst(x, vals))).collect()),
        other => other.clone(),
    }
}

/// Drop what an optional, empty input left behind: empty strings, and objects that hold only such strings.
fn prune(v: Value) -> Option<Value> {
    match v {
        Value::String(s) if s.is_empty() => None,
        Value::Object(m) => {
            let m: Map<String, Value> = m.into_iter().filter_map(|(k, x)| prune(x).map(|x| (k, x))).collect();
            if m.is_empty() { None } else { Some(Value::Object(m)) }
        }
        other => Some(other),
    }
}

/// Build a config from a preset and the user's values: `{ok, kind, config, failure_mode, errors[{field,code,message}]}`.
/// Values are checked for their input kind here; the config is then ready for `validate` (which the caller runs).
pub fn build(id: &str, values: &Value) -> Value {
    let Some(p) = find_preset(id) else { return json!({"ok": false, "errors": [{"field": "preset", "code": "unknown_preset", "message": "no such preset"}]}) };
    let mut errors = Vec::new();
    let mut vals = Map::new();
    for a in p.asks {
        let given = values.get(a.name).and_then(Value::as_str).map(str::trim).filter(|s| !s.is_empty()).unwrap_or(a.default);
        if given.is_empty() {
            if a.required {
                errors.push(json!({"field": a.name, "code": "missing", "message": "this value is required"}));
            }
            vals.insert(a.name.into(), json!(""));
            continue;
        }
        let ok = match a.input {
            Input::SecretRef => crate::secret::parse_ref(given).is_ok(),
            Input::Url => given.len() <= 2000 && !given.chars().any(|c| c.is_control() || c.is_whitespace()),
            Input::Token => token_ok(given),
            Input::Text => given.len() <= 300 && !given.chars().any(|c| c.is_control()) && !given.contains(['{', '}']),
            Input::Choice(o) => o.contains(&given),
        };
        if !ok {
            let (code, msg) = if matches!(a.input, Input::SecretRef) { ("secret_value", "give a reference such as env:NAME or file:/path, never the value") } else { ("bad_value", "this value is not acceptable here") };
            errors.push(json!({"field": a.name, "code": code, "message": msg}));
        }
        vals.insert(a.name.into(), json!(given));
    }
    let tpl: Value = serde_json::from_str(p.template).unwrap_or(Value::Null);
    let mut config = subst(&tpl, &vals);
    // a trailing-slash URL input would double the slash in a template
    if let Some(m) = config.as_object_mut() {
        for k in ["url", "endpoint"] {
            if let Some(s) = m.get(k).and_then(Value::as_str) {
                let fixed = s.replace("://", "\u{0}").replace("//", "/").replace('\u{0}', "://");
                m.insert(k.into(), json!(fixed));
            }
        }
        for k in ["smtp_port", "lookback_days", "backfill_days"] {
            if let Some(n) = m.get(k).and_then(Value::as_str).and_then(|s| s.parse::<i64>().ok()) {
                m.insert(k.into(), json!(n));
            }
        }
    }
    let config = if errors.is_empty() { prune(config).unwrap_or(Value::Object(Map::new())) } else { Value::Null };
    json!({"ok": errors.is_empty(), "kind": p.kind, "config": config, "failure_mode": p.failure_mode, "errors": errors})
}

/// A placeholder value for each ask, for tests and docs.
pub fn placeholder(a: &Ask) -> String {
    match a.input {
        Input::SecretRef => "env:CC_PLACEHOLDER".into(),
        Input::Url if a.name == "base_url" => String::new(),
        Input::Url => "https://example.com".into(),
        Input::Token => if a.default.is_empty() { "placeholder".into() } else { a.default.into() },
        Input::Text => match a.name { "from" => "a@example.com".into(), "to" => "b@example.com".into(), "path" => "/tmp/cc-export.ndjson".into(), _ => "example.com".into() },
        Input::Choice(o) => o[0].into(),
    }
}

#[doc(hidden)]
pub fn kind_exists(id: &str) -> bool {
    find(id).is_some()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::validate::validate;

    fn placeholders(p: &Preset) -> Value {
        Value::Object(p.asks.iter().map(|a| (a.name.to_string(), json!(placeholder(a)))).collect())
    }

    #[test]
    fn ids_are_unique_and_kinds_and_families_exist() {
        let mut seen = std::collections::HashSet::new();
        for p in presets() {
            assert!(seen.insert(p.id), "{}", p.id);
            let k = find(p.kind).unwrap_or_else(|| panic!("{} kind", p.id));
            assert_eq!(k.family.id(), p.family, "{}", p.id);
            assert!(["stub", "untested_live"].contains(&p.tested));
            assert!(k.default_failure_mode.id() == "fail_open" && p.failure_mode == "fail_open");
        }
    }

    #[test]
    fn every_preset_validates_against_its_kind_with_placeholders() {
        for p in presets() {
            for shared in [false, true] {
                let b = build(p.id, &placeholders(p));
                assert_eq!(b["ok"], true, "{} {b}", p.id);
                // file sinks are local-only and an email without TLS is local-only; skip those in shared mode
                if shared && p.kind == "siem_file" {
                    continue;
                }
                let v = validate(p.kind, &b["config"], "org", shared, Some(p.failure_mode));
                assert!(v.problems.is_empty(), "{} shared={shared}: {:?} {}", p.id, v.problems, b["config"]);
            }
        }
    }

    #[test]
    fn no_preset_holds_a_secret_value_and_values_are_refused() {
        for p in presets() {
            // the template holds placeholders and fixed text only, never a key-like value
            for needle in ["sk-", "xoxb-", "Bearer ", "Basic ", "ApiKey ", "Splunk "] {
                assert!(!p.template.contains(needle), "{} template holds {needle}", p.id);
            }
            for a in p.asks.iter().filter(|a| matches!(a.input, Input::SecretRef)) {
                assert!(a.default.is_empty());
                let mut vals = placeholders(p);
                vals[a.name] = json!("xoxb-123-REALSECRET");
                let b = build(p.id, &vals);
                assert_eq!(b["ok"], false, "{}.{}", p.id, a.name);
                assert!(!b.to_string().contains("REALSECRET"), "the value is never echoed");
            }
        }
    }

    #[test]
    fn a_templated_endpoint_is_still_egress_checked() {
        for (id, field, bad) in [("splunk_hec", "url", "http://169.254.169.254/x"), ("elastic_bulk", "url", "https://10.0.0.5"), ("sentinel_https", "dce_url", "https://127.0.0.1")] {
            let p = find_preset(id).unwrap();
            let mut vals = placeholders(p);
            vals[field] = json!(bad);
            let b = build(id, &vals);
            let v = validate(p.kind, &b["config"], "org", true, None);
            assert!(v.problems.iter().any(|e| e.code == "egress_refused"), "{id}: {:?}", v.problems);
        }
        // a path token cannot smuggle a host
        let mut vals = placeholders(find_preset("sentinel_https").unwrap());
        vals["dcr_id"] = json!("x@evil.example.com/");
        assert_eq!(build("sentinel_https", &vals)["ok"], false);
    }

    #[test]
    fn optional_empty_inputs_leave_no_empty_fields() {
        let b = build("splunk_hec", &json!({"url": "https://s.example.com/h", "token": "env:T"}));
        assert_eq!(b["config"], json!({"url": "https://s.example.com/h", "token": "env:T", "sourcetype": "cc_audit", "start_from": "now"}));
        let m = build("elastic_bulk", &json!({"url": "https://es.example.com/", "auth": "env:A"}));
        assert_eq!(m["config"]["url"], "https://es.example.com/cc-audit/_bulk");
        assert_eq!(build("nope", &json!({}))["ok"], false);
        assert_eq!(build("slack", &json!({}))["errors"][0]["code"], "missing");
    }

    #[test]
    fn every_preset_has_a_purpose_leaves_and_a_fail_note() {
        let j = presets_json();
        for e in j.as_array().unwrap() {
            assert!(["telemetry", "audit", "alerts", "pull"].contains(&e["purpose"].as_str().unwrap()), "{}", e["id"]);
            assert!(["metadata", "alert_text", "usage_read"].contains(&e["leaves"].as_str().unwrap()), "{}", e["id"]);
            assert!(!e["fail_note"].as_str().unwrap().is_empty());
        }
    }

    #[test]
    fn draft_validates_like_create_lists_references_and_never_echoes_values() {
        let ok = draft("slack", &json!({"webhook_url": "env:SLACK_HOOK"}), false);
        assert_eq!(ok["ok"], true, "{ok}");
        assert_eq!(ok["secrets"][0]["reference"], "env:SLACK_HOOK");
        let bad = draft("slack", &json!({"webhook_url": "https://hooks.slack.com/services/T0/B0/REALSECRET"}), false);
        assert_eq!(bad["ok"], false);
        assert!(!bad.to_string().contains("REALSECRET"));
        let egress = draft("splunk_hec", &json!({"url": "http://169.254.169.254/x", "token": "env:T"}), true);
        assert_eq!(egress["ok"], false);
        assert!(egress["errors"].as_array().unwrap().iter().any(|e| e["code"] == "egress_refused"));
        assert_eq!(draft("nope", &json!({}), false)["ok"], false);
    }

    #[test]
    fn usage_pull_presets_build_numbers_validate_and_stay_on_the_provider_host() {
        let b = build("anthropic_usage_pull", &json!({"admin_key": "env:ANTHROPIC_ADMIN_KEY"}));
        assert_eq!(b["config"], json!({"admin_key": "env:ANTHROPIC_ADMIN_KEY", "schedule": "daily", "lookback_days": 3, "backfill_days": 30}));
        assert_eq!(draft("openai_usage_pull", &json!({"admin_key": "env:K"}), true)["ok"], true);
        // a key value is refused and never echoed
        let bad = draft("openai_usage_pull", &json!({"admin_key": "sk-admin-REALSECRET"}), false);
        assert_eq!(bad["ok"], false);
        assert!(!bad.to_string().contains("REALSECRET"));
        // another host is refused in both modes; a loopback stand-in only on a local install
        for shared in [false, true] {
            let d = draft("openai_usage_pull", &json!({"admin_key": "env:K", "base_url": "https://evil.example.com"}), shared);
            assert!(d["errors"].as_array().unwrap().iter().any(|e| e["code"] == "host_not_allowed"), "{d}");
        }
        assert_eq!(draft("anthropic_usage_pull", &json!({"admin_key": "env:K", "base_url": "http://127.0.0.1:9"}), false)["ok"], true);
        assert_eq!(draft("anthropic_usage_pull", &json!({"admin_key": "env:K", "base_url": "http://127.0.0.1:9"}), true)["ok"], false);
        // the card facts: purpose pull, what is read, the permission, the host list
        let j = presets_json();
        let a = j.as_array().unwrap().iter().find(|p| p["id"] == "anthropic_usage_pull").unwrap();
        assert_eq!((a["purpose"].as_str(), a["leaves"].as_str(), a["egress"].as_str()), (Some("pull"), Some("usage_read"), Some("provider_host")));
        assert_eq!(a["pull"]["hosts"], json!(["api.anthropic.com"]));
        assert!(a["pull"]["permission"].as_str().unwrap().contains("Admin"));
        assert!(a["pull"]["key_advice"].as_str().unwrap().contains("read-only"));
    }

    #[test]
    fn coming_connectors_are_listed_with_a_reason_and_are_not_presets() {
        let s = crate::kind::schema_json();
        let c = s["coming"].as_array().unwrap();
        assert_eq!(c.len(), 3);
        for e in c {
            assert!(!e["reason"].as_str().unwrap().is_empty());
            assert!(find_preset(e["id"].as_str().unwrap()).is_none());
        }
    }

    #[test]
    fn gallery_schema_golden() {
        let j = presets_json();
        let ids: Vec<&str> = j.as_array().unwrap().iter().map(|p| p["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["splunk_hec", "datadog_logs", "datadog_otlp", "grafana_otlp", "otel_collector", "elastic_bulk", "newrelic_otlp", "honeycomb_otlp", "sentinel_https",
                         "sumo_logic", "cef_https", "signed_webhook", "archive_file", "slack", "teams", "pagerduty", "opsgenie", "email_smtp", "jira_webhook", "servicenow_webhook", "openai_usage_pull", "anthropic_usage_pull"]);
        let dd = &j[1];
        assert_eq!((dd["kind"].as_str(), dd["tested"].as_str(), dd["asks"][0]["type"].as_str(), dd["asks"][1]["type"].as_str()), (Some("siem_webhook"), Some("untested_live"), Some("choice"), Some("secret_ref")));
        assert_eq!(dd["asks"][0]["options"][0], "datadoghq.com");
    }
}
