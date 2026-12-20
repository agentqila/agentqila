//! Audit and SIEM export: the canonical event, and its wire formats (NDJSON, CEF, a JSON array, an Elastic `_bulk` body
//! and Splunk HEC envelopes). Rust decides every byte; the host reads rows and sends the result.
//!
//! The event is METADATA ONLY, built from an allow-list of columns: an audit row (action, actor, resource id, source
//! address, detail) or a guard decision (kind, action, USD, run ids). A guard message can quote user content, so it is
//! never read. Event ids are stable (`cc:audit:<row id>`, `cc:guard:<row id>`): a re-delivery after a crash carries the
//! same id, so a receiver can de-duplicate (delivery is at-least-once).
use serde_json::{json, Map, Value};

/// The product name in CEF headers and HEC sources.
pub const PRODUCT: &str = "ContextCompiler";
/// Detail text is cut here (audit detail is content-free by design; this is a second bound).
pub const DETAIL_MAX: usize = 512;
/// The wire formats of a SIEM sink.
pub const FORMATS: [&str; 4] = ["ndjson", "cef", "json_array", "es_bulk"];

/// `YYYY-MM-DDTHH:MM:SS.mmmZ` for epoch milliseconds (civil-from-days, no clock).
pub fn rfc3339(ms: i64) -> String {
    let secs = ms.div_euclid(1000);
    let milli = ms.rem_euclid(1000);
    let days = secs.div_euclid(86_400);
    let tod = secs.rem_euclid(86_400);
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}.{milli:03}Z", tod / 3600, tod % 3600 / 60, tod % 60)
}

fn clean(s: &str, max: usize) -> String {
    s.chars().filter(|c| !c.is_control() || *c == ' ').take(max).collect()
}

fn text(row: &Value, k: &str, max: usize) -> String {
    match row.get(k) {
        Some(Value::String(s)) => clean(s, max),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

fn id_of(row: &Value) -> Option<i64> {
    row.get("id").and_then(Value::as_i64).filter(|n| *n >= 0)
}

/// The canonical event of one row. `source` is `audit` or `guard`; a row without a numeric id is refused.
pub fn event_from_row(source: &str, row: &Value) -> Option<Value> {
    let id = id_of(row)?;
    let at = row.get("ts_ms").and_then(Value::as_i64).unwrap_or(0);
    let mut m = Map::new();
    m.insert("schema".into(), json!("cc.event.v1"));
    m.insert("event_id".into(), json!(format!("cc:{source}:{id}")));
    m.insert("class".into(), json!(source));
    m.insert("time_ms".into(), json!(at));
    m.insert("time".into(), json!(rfc3339(at)));
    match source {
        "audit" => {
            m.insert("action".into(), json!(text(row, "action", 64)));
            m.insert("actor".into(), json!(text(row, "actor", 128)));
            m.insert("resource_id".into(), json!(text(row, "resource_id", 255)));
            m.insert("src_ip".into(), json!(text(row, "ip", 45)));
            m.insert("detail".into(), json!(text(row, "detail", DETAIL_MAX)));
        }
        "guard" => {
            m.insert("kind".into(), json!(text(row, "kind", 32)));
            m.insert("action".into(), json!(text(row, "action", 8)));
            m.insert("usd".into(), json!(row.get("usd").and_then(Value::as_f64).unwrap_or(0.0)));
            for k in ["run_id", "root_run_id", "request_id"] {
                m.insert(k.into(), json!(text(row, k, 64)));
            }
        }
        _ => return None,
    }
    Some(Value::Object(m))
}

/// The synthetic Test event (no data of the install in it).
pub fn test_event(marker: &str, now_ms: i64) -> Value {
    let marker: String = marker.chars().filter(|c| c.is_ascii_alphanumeric() || *c == '-').take(40).collect();
    json!({"schema": "cc.event.v1", "event_id": format!("cc:test:{marker}"), "class": "test", "time_ms": now_ms, "time": rfc3339(now_ms),
           "action": "connector.test", "actor": "context-compiler", "resource_id": "", "src_ip": "", "detail": "connector test"})
}

fn cef_header(s: &str) -> String {
    s.replace('\\', "\\\\").replace('|', "\\|")
}

fn cef_ext(s: &str) -> String {
    s.replace('\\', "\\\\").replace('=', "\\=").replace('\r', " ").replace('\n', " ")
}

fn s<'a>(e: &'a Value, k: &str) -> &'a str {
    e.get(k).and_then(Value::as_str).unwrap_or("")
}

/// One CEF line: `CEF:0|ContextCompiler|ContextCompiler|<version>|<signature>|<name>|<severity>|<extension>`.
pub fn cef(e: &Value, version: &str) -> String {
    let class = s(e, "class");
    let (sig, name, sev) = match class {
        "guard" => {
            let sev = match s(e, "action") {
                "block" => 8,
                "warn" => 5,
                _ => 3,
            };
            (format!("guard.{}", s(e, "kind")), format!("Guard {}", s(e, "action")), sev)
        }
        "test" => ("connector.test".to_string(), "Connector test".to_string(), 1),
        _ => (s(e, "action").to_string(), "Audit event".to_string(), 3),
    };
    let mut ext: Vec<String> = vec![format!("rt={}", e.get("time_ms").and_then(Value::as_i64).unwrap_or(0)), format!("externalId={}", cef_ext(s(e, "event_id")))];
    let mut push = |k: &str, v: &str| {
        if !v.is_empty() {
            ext.push(format!("{k}={}", cef_ext(v)));
        }
    };
    if class == "guard" {
        push("act", s(e, "action"));
        push("cs1Label", "kind");
        push("cs1", s(e, "kind"));
        push("cs2Label", "run_id");
        push("cs2", s(e, "run_id"));
        push("cs3Label", "request_id");
        push("cs3", s(e, "request_id"));
        ext.push(format!("cfp1Label=usd cfp1={}", e.get("usd").and_then(Value::as_f64).unwrap_or(0.0)));
    } else {
        push("act", s(e, "action"));
        push("suser", s(e, "actor"));
        push("src", s(e, "src_ip"));
        push("cs1Label", "resource_id");
        push("cs1", s(e, "resource_id"));
        push("msg", s(e, "detail"));
    }
    format!("CEF:0|{PRODUCT}|{PRODUCT}|{}|{}|{}|{sev}|{}", cef_header(version), cef_header(&sig), cef_header(&name), ext.join(" "))
}

/// A Splunk HEC envelope for one event.
pub fn hec(e: &Value, sourcetype: &str, index: &str) -> Value {
    let mut m = json!({"time": e.get("time_ms").and_then(Value::as_i64).unwrap_or(0) as f64 / 1000.0, "source": "context-compiler",
                       "sourcetype": sourcetype, "event": e});
    if !index.is_empty() {
        m["index"] = json!(index);
    }
    m
}

/// The body of one batch and its content type. `format`: one of [`FORMATS`]. `None` for an unknown format.
pub fn render(format: &str, events: &[Value], version: &str) -> Option<(String, &'static str)> {
    let lines = |f: &dyn Fn(&Value) -> String| events.iter().map(f).collect::<Vec<_>>().join("\n");
    Some(match format {
        "ndjson" => (lines(&|e| e.to_string()), "application/x-ndjson"),
        "cef" => (lines(&|e| cef(e, version)), "text/plain"),
        "json_array" => (Value::Array(events.to_vec()).to_string(), "application/json"),
        "es_bulk" => (events.iter().map(|e| format!("{{\"create\":{{}}}}\n{e}")).collect::<Vec<_>>().join("\n") + "\n", "application/x-ndjson"),
        _ => return None,
    })
}

/// The HEC body: envelopes back to back (newline separated).
pub fn render_hec(events: &[Value], sourcetype: &str, index: &str) -> (String, &'static str) {
    (events.iter().map(|e| hec(e, sourcetype, index).to_string()).collect::<Vec<_>>().join("\n"), "application/json")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn audit() -> Value {
        json!({"id": 42, "ts_ms": 1_700_000_000_123i64, "action": "connector.create", "actor": "alice", "resource_id": "cn_1", "ip": "10.0.0.7",
               "detail": "{\"kind\":\"siem_file\"}", "password": "hunter2", "user_agent": "curl"})
    }

    fn guard() -> Value {
        json!({"id": 7, "ts_ms": 1_700_000_001_000i64, "kind": "loop", "action": "block", "usd": 1.5, "run_id": "r1", "root_run_id": "r0",
               "request_id": "q1", "message": "the user said: my password is hunter2"})
    }

    #[test]
    fn rfc3339_golden() {
        assert_eq!(rfc3339(0), "1970-01-01T00:00:00.000Z");
        assert_eq!(rfc3339(1_700_000_000_123), "2023-11-14T22:13:20.123Z");
        assert_eq!(rfc3339(951_782_400_000), "2000-02-29T00:00:00.000Z");
    }

    #[test]
    fn ndjson_golden_and_allow_list() {
        let e = event_from_row("audit", &audit()).unwrap();
        let (body, ct) = render("ndjson", &[e], "1").unwrap();
        assert_eq!(ct, "application/x-ndjson");
        assert_eq!(body, "{\"action\":\"connector.create\",\"actor\":\"alice\",\"class\":\"audit\",\"detail\":\"{\\\"kind\\\":\\\"siem_file\\\"}\",\"event_id\":\"cc:audit:42\",\"resource_id\":\"cn_1\",\"schema\":\"cc.event.v1\",\"src_ip\":\"10.0.0.7\",\"time\":\"2023-11-14T22:13:20.123Z\",\"time_ms\":1700000000123}");
        assert!(!body.contains("hunter2") && !body.contains("curl"));
        let g = event_from_row("guard", &guard()).unwrap().to_string();
        assert!(!g.contains("hunter2") && !g.contains("message"), "a guard message is never read: {g}");
        assert!(g.contains("\"event_id\":\"cc:guard:7\"") && g.contains("\"usd\":1.5"));
    }

    #[test]
    fn cef_golden_and_escaping() {
        let (body, _) = render("cef", &[event_from_row("audit", &audit()).unwrap()], "0.2.0").unwrap();
        assert_eq!(body, "CEF:0|ContextCompiler|ContextCompiler|0.2.0|connector.create|Audit event|3|rt=1700000000123 externalId=cc:audit:42 act=connector.create suser=alice src=10.0.0.7 cs1Label=resource_id cs1=cn_1 msg={\"kind\":\"siem_file\"}");
        let g = cef(&event_from_row("guard", &guard()).unwrap(), "0.2.0");
        assert!(g.starts_with("CEF:0|ContextCompiler|ContextCompiler|0.2.0|guard.loop|Guard block|8|"), "{g}");
        assert!(g.ends_with("cfp1Label=usd cfp1=1.5"));
        let nasty = json!({"id": 1, "ts_ms": 0, "action": "a|b\\c", "actor": "x=y\nz", "resource_id": "", "ip": "", "detail": "k=v"});
        let l = cef(&event_from_row("audit", &nasty).unwrap(), "1");
        assert!(l.contains("|a\\|b\\\\c|") && l.contains("suser=x\\=yz") && l.contains("msg=k\\=v"), "{l}");
        assert_eq!(l.lines().count(), 1);
    }

    #[test]
    fn hec_array_and_bulk_shapes() {
        let e = event_from_row("audit", &audit()).unwrap();
        let (h, _) = render_hec(&[e.clone(), e.clone()], "cc:audit", "main");
        let first: Value = serde_json::from_str(h.lines().next().unwrap()).unwrap();
        assert_eq!(first["time"], 1_700_000_000.123);
        assert_eq!((first["sourcetype"].as_str(), first["index"].as_str(), first["event"]["event_id"].as_str()), (Some("cc:audit"), Some("main"), Some("cc:audit:42")));
        assert_eq!(h.lines().count(), 2);
        let (a, ct) = render("json_array", &[e.clone()], "1").unwrap();
        assert_eq!((ct, serde_json::from_str::<Value>(&a).unwrap().as_array().unwrap().len()), ("application/json", 1));
        let (b, _) = render("es_bulk", &[e], "1").unwrap();
        assert!(b.starts_with("{\"create\":{}}\n{") && b.ends_with("}\n"));
        assert!(render("xml", &[], "1").is_none());
    }

    #[test]
    fn bad_rows_are_refused() {
        assert!(event_from_row("audit", &json!({"action": "x"})).is_none());
        assert!(event_from_row("nope", &json!({"id": 1})).is_none());
    }
}
