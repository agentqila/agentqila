//! `wire`: what one delivery looks like on the wire, per kind. Rust builds every body, header rule and target; the host
//! reads secrets, opens the socket (or file, or SMTP session) and reports the outcome. Secrets are named by field, never
//! carried: `auth` / `set_in_body` / `signing` tell the host which configured reference to read and where it goes.
use crate::envelope::envelope_value;
use crate::kind::find;
use crate::{delivery, siem};
use serde_json::{json, Value};

const PD_URL: &str = "https://events.pagerduty.com/v2/enqueue";

fn cfg_s<'a>(c: &'a Value, k: &str) -> &'a str {
    c.get(k).and_then(Value::as_str).unwrap_or("")
}

/// Build the delivery for `kind`. `input`: `{config, version, now_ms, test?: marker, event?: alert event, rows?: {audit:[..], guard:[..]}}`.
/// Answer: `{ok, transport: http|file|smtp, count, ...}` or `{ok:false, error}`.
pub fn wire_value(kind_id: &str, input: &Value) -> Value {
    let Some(kind) = find(kind_id) else { return json!({"ok": false, "error": "unknown_kind"}) };
    let null = Value::Null;
    let config = input.get("config").unwrap_or(&null);
    let version = input.get("version").and_then(Value::as_str).unwrap_or("0");
    let now = input.get("now_ms").and_then(Value::as_i64).unwrap_or(0);
    let test = input.get("test").and_then(Value::as_str);
    if kind.family == crate::kind::Family::AuditSiem {
        return siem_wire(kind_id, config, input, version, now, test);
    }
    let event = match test {
        Some(m) => json!({"class": "test", "marker": m, "at": now / 1000}),
        None => input.get("event").cloned().unwrap_or(Value::Null),
    };
    let alert_kind = match kind_id {
        "alert_pagerduty" | "alert_opsgenie" | "alert_email" => "alert_slack",
        other => other,
    };
    let env = match envelope_value(alert_kind, config, &event) {
        Ok(e) => e,
        Err(_) => return json!({"ok": false, "error": "no_envelope"}),
    };
    let text = env["text"].as_str().unwrap_or("").to_string();
    let rule = cfg_text(&event, "rule_id");
    let run = cfg_text(&event, "run_id");
    match kind_id {
        "alert_webhook" => json!({"ok": true, "transport": "http", "count": 1, "url_field": "url", "json": env["body"], "content_type": "application/json", "headers_field": "headers"}),
        "alert_slack" | "alert_teams" => json!({"ok": true, "transport": "http", "count": 1, "url_field": "webhook_url", "json": env["body"], "content_type": "application/json"}),
        "alert_pagerduty" => {
            let sev = match cfg_s(config, "severity") { "" => "warning", s => s };
            let dedup = if test.is_some() { "cc-test".to_string() } else { format!("cc:{rule}:{run}") };
            json!({"ok": true, "transport": "http", "count": 1, "url": if cfg_s(config, "url").is_empty() { PD_URL } else { cfg_s(config, "url") },
                   "content_type": "application/json", "set_in_body": [{"path": "routing_key", "field": "routing_key"}],
                   "json": {"event_action": "trigger", "dedup_key": dedup,
                            "payload": {"summary": text.chars().take(1024).collect::<String>(), "source": "context-compiler", "severity": sev,
                                        "custom_details": {"rule_id": rule, "run_id": run}}}})
        }
        "alert_opsgenie" => {
            let base = if cfg_s(config, "region") == "eu" { "https://api.eu.opsgenie.com/v2/alerts" } else { "https://api.opsgenie.com/v2/alerts" };
            let prio = match cfg_s(config, "priority") { "" => "P3", p => p };
            let alias = if test.is_some() { "cc-test".to_string() } else { format!("cc:{rule}:{run}") };
            json!({"ok": true, "transport": "http", "count": 1, "url": if cfg_s(config, "url").is_empty() { base } else { cfg_s(config, "url") },
                   "content_type": "application/json", "auth": {"header": "Authorization", "prefix": "GenieKey ", "field": "api_key"},
                   "json": {"message": text.chars().take(130).collect::<String>(), "alias": alias.chars().take(512).collect::<String>(),
                            "description": text.chars().take(15000).collect::<String>(), "priority": prio, "source": "context-compiler"}})
        }
        "alert_email" => {
            let port = config.get("smtp_port").and_then(Value::as_u64).unwrap_or(587);
            let subject: String = format!("[AgentQila] {}", text.lines().next().unwrap_or("alert")).chars().filter(|c| !c.is_control()).take(200).collect();
            json!({"ok": true, "transport": "smtp", "count": 1, "smtp": {"host": cfg_s(config, "smtp_host"), "port": port,
                   "security": match cfg_s(config, "security") { "" => "starttls", s => s }, "user_field": "username", "pass_field": "password",
                   "from": cfg_s(config, "from"), "to": crate::validate::recipients(cfg_s(config, "to")), "subject": subject, "text": text}})
        }
        _ => json!({"ok": false, "error": "no_wire"}),
    }
}

fn cfg_text(e: &Value, k: &str) -> String {
    e.get(k).and_then(Value::as_str).unwrap_or("").chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.')).take(64).collect()
}

fn siem_wire(kind_id: &str, config: &Value, input: &Value, version: &str, now: i64, test: Option<&str>) -> Value {
    let mut events: Vec<Value> = Vec::new();
    let mut max = json!({"audit": 0, "guard": 0});
    if let Some(m) = test {
        events.push(siem::test_event(m, now));
    } else if let Some(rows) = input.get("rows").and_then(Value::as_object) {
        for src in ["audit", "guard"] {
            for r in rows.get(src).and_then(Value::as_array).into_iter().flatten() {
                if let Some(e) = siem::event_from_row(src, r) {
                    let id = r.get("id").and_then(Value::as_i64).unwrap_or(0);
                    if id > max[src].as_i64().unwrap_or(0) {
                        max[src] = json!(id);
                    }
                    events.push(e);
                }
            }
        }
        events.sort_by_key(|e| e["time_ms"].as_i64().unwrap_or(0));
    }
    let n = events.len();
    let fmt = match cfg_s(config, "format") { "" => "ndjson", f => f };
    let sources = delivery::sources(cfg_s(config, "sources"));
    let base = json!({"ok": true, "count": n, "advance": max, "sources": sources});
    let mut out = base.clone();
    let m = out.as_object_mut().expect("object");
    match kind_id {
        "siem_file" => {
            let Some((body, _)) = siem::render(fmt, &events, version) else { return json!({"ok": false, "error": "bad_format"}) };
            let mb = config.get("max_mb").and_then(Value::as_u64).unwrap_or(100);
            m.insert("transport".into(), json!("file"));
            m.insert("file".into(), json!({"path": cfg_s(config, "path"), "max_bytes": mb * 1_048_576}));
            m.insert("text".into(), json!(if body.is_empty() { String::new() } else { body + "\n" }));
        }
        "siem_splunk_hec" => {
            let st = match cfg_s(config, "sourcetype") { "" => "cc_audit", s => s };
            let (body, ct) = siem::render_hec(&events, st, cfg_s(config, "index"));
            m.extend([("transport".into(), json!("http")), ("url_field".into(), json!("url")), ("content_type".into(), json!(ct)), ("text".into(), json!(body)),
                      ("auth".into(), json!({"header": "Authorization", "prefix": "Splunk ", "field": "token"}))]);
        }
        _ => {
            let Some((body, ct)) = siem::render(fmt, &events, version) else { return json!({"ok": false, "error": "bad_format"}) };
            m.extend([("transport".into(), json!("http")), ("content_type".into(), json!(ct)), ("text".into(), json!(body)), ("headers_field".into(), json!("headers"))]);
            m.insert("url_field".into(), json!(if config.get("url").is_some() { "url" } else { "webhook_url" }));
            if config.get("signing_secret").is_some() {
                m.insert("signing".into(), json!({"field": "signing_secret", "header": "X-CC-Signature"}));
            }
        }
    }
    out
}

/// `sign`: the `X-CC-Signature` value for a body: `sha256=<hex HMAC-SHA256>`.
pub fn sign(secret: &str, body: &str) -> String {
    use sha2::{Digest, Sha256};
    let mut block = [0u8; 64];
    if secret.len() > 64 {
        block[..32].copy_from_slice(&Sha256::digest(secret.as_bytes()));
    } else {
        block[..secret.len()].copy_from_slice(secret.as_bytes());
    }
    let mut inner = Sha256::new();
    inner.update(block.map(|b| b ^ 0x36));
    inner.update(body.as_bytes());
    let mut outer = Sha256::new();
    outer.update(block.map(|b| b ^ 0x5c));
    outer.update(inner.finalize());
    let mac: [u8; 32] = outer.finalize().into();
    format!("sha256={}", mac.iter().map(|b| format!("{b:02x}")).collect::<String>())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hmac_matches_rfc4231_case_2() {
        assert_eq!(sign("Jefe", "what do ya want for nothing?"), "sha256=5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    }

    fn alert() -> Value {
        json!({"rule_id": "r1", "rule_name": "Budget", "matched": {"cost_usd": 12.5}, "run_id": "run-1", "message": "over budget", "at": 100.0, "prompt": "SECRET"})
    }

    #[test]
    fn slack_teams_webhook_wire_is_the_formatter_body() {
        for (kind, cfg, field) in [("alert_slack", json!({"webhook_url": "env:X"}), "webhook_url"), ("alert_teams", json!({"webhook_url": "env:X"}), "webhook_url"),
                                   ("alert_webhook", json!({"url": "http://127.0.0.1:1/h", "format": "slack"}), "url")] {
            let w = wire_value(kind, &json!({"config": cfg, "event": alert()}));
            let e = envelope_value(kind, &cfg, &alert()).unwrap();
            assert_eq!(w["json"], e["body"], "{kind}");
            assert_eq!(w["url_field"], field);
        }
    }

    #[test]
    fn pagerduty_and_opsgenie_bodies() {
        let w = wire_value("alert_pagerduty", &json!({"config": {"routing_key": "env:K", "severity": "critical"}, "event": alert()}));
        assert_eq!(w["url"], PD_URL);
        assert_eq!(w["json"]["event_action"], "trigger");
        assert_eq!(w["json"]["dedup_key"], "cc:r1:run-1");
        assert_eq!(w["json"]["payload"]["severity"], "critical");
        assert_eq!(w["set_in_body"][0]["field"], "routing_key");
        assert!(w["json"].get("routing_key").is_none(), "the key is set by the host from its reference");
        assert!(!w.to_string().contains("SECRET"));
        let o = wire_value("alert_opsgenie", &json!({"config": {"api_key": "env:K", "region": "eu"}, "event": alert()}));
        assert_eq!(o["url"], "https://api.eu.opsgenie.com/v2/alerts");
        assert_eq!(o["auth"]["prefix"], "GenieKey ");
        assert_eq!(o["json"]["priority"], "P3");
    }

    #[test]
    fn email_wire() {
        let w = wire_value("alert_email", &json!({"config": {"smtp_host": "mail.example.com", "from": "cc@example.com", "to": "a@x.io, b@x.io"}, "event": alert()}));
        assert_eq!((w["transport"].as_str(), w["smtp"]["port"].as_u64(), w["smtp"]["security"].as_str()), (Some("smtp"), Some(587), Some("starttls")));
        assert_eq!(w["smtp"]["to"], json!(["a@x.io", "b@x.io"]));
        assert!(w["smtp"]["subject"].as_str().unwrap().starts_with("[AgentQila]"));
    }

    #[test]
    fn siem_wire_batches_and_cursor() {
        let rows = json!({"audit": [{"id": 5, "ts_ms": 2000, "action": "a"}, {"id": 6, "ts_ms": 3000, "action": "b"}], "guard": [{"id": 2, "ts_ms": 2500, "kind": "loop", "action": "warn", "usd": 0.5}]});
        let w = wire_value("siem_webhook", &json!({"config": {"url": "https://x.example.com/i", "format": "ndjson", "signing_secret": "env:S"}, "rows": rows, "version": "1"}));
        assert_eq!((w["count"].as_u64(), w["advance"]["audit"].as_i64(), w["advance"]["guard"].as_i64()), (Some(3), Some(6), Some(2)));
        assert_eq!(w["text"].as_str().unwrap().lines().count(), 3);
        assert_eq!(w["signing"]["header"], "X-CC-Signature");
        assert_eq!(w["url_field"], "url");
        let h = wire_value("siem_splunk_hec", &json!({"config": {"url": "https://s.example.com/h", "token": "env:T"}, "rows": rows}));
        assert_eq!((h["auth"]["prefix"].as_str(), h["count"].as_u64()), (Some("Splunk "), Some(3)));
        let f = wire_value("siem_file", &json!({"config": {"path": "/tmp/x.ndjson"}, "rows": rows}));
        assert!(f["text"].as_str().unwrap().ends_with('\n') && f["file"]["max_bytes"] == 100 * 1_048_576u64);
        let t = wire_value("siem_webhook", &json!({"config": {"webhook_url": "env:U", "format": "cef"}, "test": "m1", "now_ms": 5, "version": "1"}));
        assert!(t["text"].as_str().unwrap().contains("connector.test") && t["url_field"] == "webhook_url");
    }
}
