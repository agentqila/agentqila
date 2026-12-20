//! The data sources panel and the header chip: what each source's state is, and what colour the chip shows.
//!
//! The host (Python) gathers facts: whether the proxy answers, when each source was last heard from, what the proxy's
//! status says about the gateways, OpenTelemetry export and debug mode, how many embedded hosts uploaded. This module
//! decides what they mean. Nothing here does I/O, reads a clock (the host passes `now`) or panics on any input.
//!
//! States: `ok` (reporting), `idle` (up, nothing recent, inside its silent-after limit), `silent` (it has reported
//! before and nothing has arrived for longer than its limit), `down` (it should answer and does not), `off`
//! (switched off), `not_configured` (never heard from, or not available in this install: not a fault).
//! A source never heard from is never `down`, and an unknown fact never turns a source red.
//!
//! Chip: `red` when any source is down; `amber` when any source is silent or a warning applies; `green` when at least
//! one source is reporting and none of that holds; `grey` when nothing has reported at all.
use serde_json::{json, Map, Value};

/// A source that reported within this many seconds is `ok` (the proxy).
pub const OK_WINDOW_S: f64 = 900.0;
/// An embedded host that uploaded within this many seconds is `ok`.
pub const EMBEDDED_OK_S: f64 = 3600.0;
/// Default silent-after for the proxy (6 hours).
pub const DEFAULT_PROXY_SILENT_S: f64 = 6.0 * 3600.0;
/// Default silent-after for embedded hosts (24 hours).
pub const DEFAULT_EMBEDDED_SILENT_S: f64 = 24.0 * 3600.0;
/// Default silent-after for the gateways (7 days).
pub const DEFAULT_GATEWAY_SILENT_S: f64 = 7.0 * 86400.0;
/// The smallest silent-after setting.
pub const MIN_SILENT_S: f64 = 60.0;
/// The largest silent-after setting (90 days).
pub const MAX_SILENT_S: f64 = 90.0 * 86400.0;

fn num(v: &Value, key: &str) -> Option<f64> {
    v.get(key).and_then(Value::as_f64).filter(|x| x.is_finite())
}

fn flag(v: &Value, key: &str) -> Option<bool> {
    v.get(key).and_then(Value::as_bool)
}

fn count(v: &Value, key: &str) -> u64 {
    num(v, key).filter(|x| *x > 0.0).map_or(0, |x| x as u64)
}

/// A silent-after setting: the given seconds clamped to the allowed range, or the default when absent or invalid.
pub fn silent_after(settings: &Value, key: &str, default: f64) -> f64 {
    num(settings, key).map_or(default, |s| s.clamp(MIN_SILENT_S, MAX_SILENT_S))
}

/// "5 min", "3 h", "2 d": a duration in the largest sensible unit.
pub fn span(secs: f64) -> String {
    let s = if secs.is_finite() { secs.max(0.0) } else { 0.0 };
    if s < 90.0 {
        "under 2 min".to_string()
    } else if s < 5400.0 {
        format!("{} min", (s / 60.0).round() as u64)
    } else if s < 129_600.0 {
        format!("{} h", (s / 3600.0).round() as u64)
    } else {
        format!("{} d", (s / 86400.0).round() as u64)
    }
}

fn age(now: f64, t: Option<f64>) -> Option<f64> {
    t.map(|t| (now - t).max(0.0))
}

fn source(id: &str, label: &str, state: &str, reason: &str, text: String, since: Option<f64>, last: Option<f64>) -> Value {
    json!({"id": id, "label": label, "state": state, "reason": reason, "text": text, "since": since, "last_at": last})
}

fn code_word(s: &str) -> String {
    s.chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.')).take(60).collect()
}

fn proxy(p: &Value, now: f64, silent: f64) -> Value {
    let reachable = flag(p, "reachable").unwrap_or(false);
    let ever = flag(p, "ever_seen").unwrap_or(false);
    let last = num(p, "last_request_at");
    let ago = age(now, last);
    if !reachable {
        return if ever {
            let text = match ago {
                Some(a) => format!("The proxy is not answering. It last served a request {} ago.", span(a)),
                None => "The proxy is not answering.".to_string(),
            };
            source("proxy", "Proxy", "down", "proxy_not_answering", text, last, last)
        } else {
            source("proxy", "Proxy", "not_configured", "never_seen",
                "No request has reached a proxy of this install yet, and none answers now.".to_string(), None, None)
        };
    }
    if flag(p, "live") == Some(false) {
        return source("proxy", "Proxy", "down", "proxy_not_live", "The proxy process answers but reports it is not live.".to_string(), None, last);
    }
    if flag(p, "ready") == Some(false) {
        let checks: Vec<String> = p.get("ready_checks").and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).map(code_word).take(6).collect()).unwrap_or_default();
        let text = if checks.is_empty() { "The proxy is up but not ready.".to_string() } else { format!("The proxy is up but not ready: {}.", checks.join(", ")) };
        return source("proxy", "Proxy", "down", "proxy_not_ready", text, None, last);
    }
    match ago {
        None => source("proxy", "Proxy", "idle", "no_requests_yet", "The proxy is up. It has not served a request yet.".to_string(), None, None),
        Some(a) if a <= OK_WINDOW_S => source("proxy", "Proxy", "ok", "serving", "The proxy is up and serving requests.".to_string(), None, last),
        Some(a) if a > silent => source("proxy", "Proxy", "silent", "proxy_silent",
            format!("The proxy is up but has served no request for {} (the limit is {}).", span(a), span(silent)), last, last),
        Some(a) => source("proxy", "Proxy", "idle", "quiet", format!("The proxy is up. Its last request was {} ago.", span(a)), None, last),
    }
}

fn embedded(e: &Value, now: f64, silent: f64) -> Value {
    if flag(e, "supported") == Some(false) {
        return source("embedded", "Embedded SDK", "not_configured", "shared_mode_only",
            "Embedded SDK hosts connect in shared mode only.".to_string(), None, None);
    }
    let ever = count(e, "hosts_ever");
    let calls = count(e, "calls_24h");
    if ever == 0 && calls == 0 {
        return source("embedded", "Embedded SDK", "not_configured", "never_seen", "No embedded SDK host has been seen.".to_string(), None, None);
    }
    let last = num(e, "last_upload_at");
    match age(now, last) {
        Some(a) if a > silent => source("embedded", "Embedded SDK", "silent", "embedded_silent",
            format!("No embedded host has uploaded for {} (the limit is {}).", span(a), span(silent)), last, last),
        Some(a) if a <= EMBEDDED_OK_S => source("embedded", "Embedded SDK", "ok", "uploading",
            format!("{} host(s) seen in the last 24 hours; the last upload was {} ago.", count(e, "hosts_24h"), span(a)), None, last),
        Some(a) => source("embedded", "Embedded SDK", "idle", "quiet", format!("The last upload was {} ago.", span(a)), None, last),
        None => source("embedded", "Embedded SDK", "idle", "no_upload_time", "Hosts are known but none has a recorded upload time.".to_string(), None, None),
    }
}

fn gateway(id: &str, label: &str, g: &Value, now: f64, silent: f64) -> Value {
    if flag(g, "start_failed") == Some(true) {
        return source(id, label, "down", "gateway_start_failed", format!("The {label} was set up but failed to start."), None, None);
    }
    match flag(g, "enabled") {
        None => source(id, label, "not_configured", "status_unavailable",
            format!("The {label} state is unknown while the proxy status cannot be read."), None, None),
        Some(false) => source(id, label, "off", "off", format!("The {label} is off."), None, None),
        Some(true) => {
            let calls = num(g, "calls_24h").filter(|c| *c > 0.0).map(|c| c as u64);
            let last = num(g, "last_call_at");
            match (calls, age(now, last)) {
                (Some(n), _) => source(id, label, "ok", "calls", format!("{n} call(s) in the last 24 hours."), None, last),
                (None, Some(a)) if a > silent => source(id, label, "silent", "gateway_silent",
                    format!("The {label} is on but has had no call for {} (the limit is {}).", span(a), span(silent)), last, last),
                (None, Some(a)) => source(id, label, "idle", "quiet", format!("On. The last call was {} ago.", span(a)), None, last),
                (None, None) => source(id, label, "idle", "no_calls_yet", format!("The {label} is on. No call has been recorded yet."), None, None),
            }
        }
    }
}

fn otel(o: &Value) -> Value {
    if flag(o, "known") != Some(true) {
        return source("otel", "OpenTelemetry export", "not_configured", "status_unavailable",
            "OpenTelemetry export state is unknown while the proxy status cannot be read.".to_string(), None, None);
    }
    if flag(o, "configured") != Some(true) {
        return source("otel", "OpenTelemetry export", "not_configured", "not_set", "OpenTelemetry export is not set up.".to_string(), None, None);
    }
    if flag(o, "available") == Some(true) {
        return source("otel", "OpenTelemetry export", "ok", "exporting", "OpenTelemetry export is on.".to_string(), None, None);
    }
    let why = o.get("reason").and_then(Value::as_str).map(code_word).filter(|s| !s.is_empty());
    let text = match why {
        Some(w) => format!("OpenTelemetry export is set up but cannot run ({w})."),
        None => "OpenTelemetry export is set up but cannot run.".to_string(),
    };
    source("otel", "OpenTelemetry export", "down", "otel_unavailable", text, None, None)
}

fn debug(d: &Value) -> Value {
    if flag(d, "known") != Some(true) {
        return source("debug", "Debug mode", "not_configured", "status_unavailable",
            "Debug mode state is unknown while the proxy status cannot be read.".to_string(), None, None);
    }
    if flag(d, "enabled") == Some(true) {
        source("debug", "Debug mode", "ok", "on", "Debug mode is on: requests that match a breakpoint are held until released.".to_string(), None, None)
    } else {
        source("debug", "Debug mode", "off", "off", "Debug mode is off.".to_string(), None, None)
    }
}

fn warning(code: &str, src: &str, severity: &str, text: String) -> Value {
    json!({"code": code, "source": src, "severity": severity, "text": text})
}

fn warnings(f: &Value) -> Vec<Value> {
    let mut w = Vec::new();
    let null = Value::Null;
    let p = f.get("proxy").unwrap_or(&null);
    let e = f.get("embedded").unwrap_or(&null);
    let d = f.get("debug").unwrap_or(&null);
    if flag(p, "reachable") == Some(true) {
        let n = count(p, "loader_failures");
        if n > 0 {
            w.push(warning("loader_failures", "proxy", "warn", format!("The proxy's settings loader has failed {n} time(s) since it started.")));
        }
        if flag(p, "core_match") == Some(false) {
            w.push(warning("core_mismatch", "proxy", "warn", "The native core the proxy loaded does not match the application build.".to_string()));
        }
        let total = count(p, "replicas_total");
        let ready = count(p, "replicas_ready");
        if total > 0 && ready < total {
            w.push(warning("replica_not_ready", "proxy", "warn", format!("{} of {total} proxy replica(s) are not ready.", total - ready)));
        }
    }
    if flag(e, "supported") != Some(false) {
        let placement = e.get("placement").and_then(Value::as_str).unwrap_or("");
        let seen = count(e, "calls_24h") > 0 || count(e, "hosts_24h") > 0;
        if placement == "proxy_only" && seen {
            w.push(warning("placement_mismatch", "embedded", "warn",
                "This workspace's placement is proxy only, but embedded SDK calls were seen in the last 24 hours.".to_string()));
        }
        if placement == "proxy_or_embedded" && count(e, "hosts_ever") == 0 {
            w.push(warning("placement_unused", "embedded", "note",
                "This workspace allows embedded SDK hosts, but none has connected yet.".to_string()));
        }
    }
    if flag(d, "known") == Some(true) && flag(d, "enabled") == Some(true) {
        w.push(warning("debug_on", "debug", "warn", "Debug mode is on, so requests can be held until released.".to_string()));
    }
    w
}

fn chip(sources: &[Value], warns: &[Value]) -> Value {
    let state = |s: &Value| s.get("state").and_then(Value::as_str).unwrap_or("").to_string();
    let pick = |want: &str| sources.iter().find(|s| state(s) == want);
    let pack = |colour: &str, label: &str, s: Option<&Value>, text: String| {
        json!({"colour": colour, "label": label, "source": s.and_then(|s| s.get("id")).cloned().unwrap_or(Value::Null),
               "text": text, "since": s.and_then(|s| s.get("since")).cloned().unwrap_or(Value::Null)})
    };
    let text_of = |s: &Value| s.get("text").and_then(Value::as_str).unwrap_or("").to_string();
    if let Some(s) = pick("down") {
        return pack("red", "Source down", Some(s), text_of(s));
    }
    if let Some(s) = pick("silent") {
        return pack("amber", "Source silent", Some(s), text_of(s));
    }
    if let Some(w) = warns.iter().find(|w| w.get("severity").and_then(Value::as_str) == Some("warn")) {
        let src = sources.iter().find(|s| s.get("id") == w.get("source"));
        let t = w.get("text").and_then(Value::as_str).unwrap_or("").to_string();
        return pack("amber", "Check sources", src, t);
    }
    if sources.iter().any(|s| matches!(state(s).as_str(), "ok" | "idle")) {
        return pack("green", "Sources ok", None, "Every source that is set up is reporting.".to_string());
    }
    pack("grey", "No sources", None, "No data source has reported yet.".to_string())
}

/// The verdict over a facts object:
/// `{now, settings: {proxy_silent_s, embedded_silent_s, gateway_silent_s}, proxy, embedded, mcp, a2a, otel, debug}`
/// (see the tests for the fields of each) -> `{sources: [..], warnings: [..], chip: {..}, settings: {..}}`.
/// A facts value that is not an object answers a grey chip and no sources.
pub fn verdict(facts: &Value) -> Value {
    if !facts.is_object() {
        return json!({"sources": [], "warnings": [], "settings": {}, "chip": {"colour": "grey", "label": "No sources", "source": null,
                      "text": "No data source has reported yet.", "since": null}, "error": "bad_facts"});
    }
    let null = Value::Null;
    let now = num(facts, "now").unwrap_or(0.0);
    let st = facts.get("settings").unwrap_or(&null);
    let ps = silent_after(st, "proxy_silent_s", DEFAULT_PROXY_SILENT_S);
    let es = silent_after(st, "embedded_silent_s", DEFAULT_EMBEDDED_SILENT_S);
    let gs = silent_after(st, "gateway_silent_s", DEFAULT_GATEWAY_SILENT_S);
    let get = |k: &str| facts.get(k).unwrap_or(&null);
    let sources = vec![
        proxy(get("proxy"), now, ps),
        embedded(get("embedded"), now, es),
        gateway("mcp", "MCP gateway", get("mcp"), now, gs),
        gateway("a2a", "A2A gateway", get("a2a"), now, gs),
        otel(get("otel")),
        debug(get("debug")),
    ];
    // a source the capability switchboard has excluded (`facts.excluded.<id> == true`) is "excluded": never down, silent
    // or warned about, and it does not colour the chip
    let is_excluded = |id: &str| facts.get("excluded").and_then(|e| e.get(id)).and_then(Value::as_bool) == Some(true);
    let sources: Vec<Value> = sources.into_iter().map(|s| {
        let id = s.get("id").and_then(Value::as_str).unwrap_or("").to_string();
        if is_excluded(&id) {
            let label = s.get("label").and_then(Value::as_str).unwrap_or("").to_string();
            source(&id, &label, "excluded", "excluded_by_policy", "Excluded by policy (capabilities).".to_string(), None, None)
        } else {
            s
        }
    }).collect();
    let warns: Vec<Value> = warnings(facts).into_iter()
        .filter(|w| !is_excluded(w.get("source").and_then(Value::as_str).unwrap_or(""))).collect();
    let chip = if sources.iter().all(|s| s.get("state").and_then(Value::as_str) == Some("excluded")) {
        json!({"colour": "grey", "label": "Sources excluded", "source": null,
               "text": "Every source is excluded by policy.", "since": null})
    } else {
        chip(&sources, &warns)
    };
    let mut settings = Map::new();
    settings.insert("proxy_silent_s".into(), json!(ps));
    settings.insert("embedded_silent_s".into(), json!(es));
    settings.insert("gateway_silent_s".into(), json!(gs));
    json!({"sources": sources, "warnings": warns, "chip": chip, "settings": Value::Object(settings)})
}

/// [`verdict`] over JSON text; text that is not JSON is treated like a facts value that is not an object.
pub fn verdict_text(facts_json: &str) -> String {
    let v: Value = serde_json::from_str(facts_json).unwrap_or(Value::Null);
    verdict(&v).to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: f64 = 1_000_000.0;

    fn run(f: Value) -> Value {
        let mut f = f;
        f["now"] = json!(NOW);
        verdict(&f)
    }

    fn state<'a>(v: &'a Value, id: &str) -> &'a str {
        v["sources"].as_array().unwrap().iter().find(|s| s["id"] == id).unwrap()["state"].as_str().unwrap()
    }

    #[test]
    fn an_excluded_source_is_never_red_or_amber() {
        // a proxy that was seen and is gone would be red; a silent gateway amber; excluded, neither
        let facts = json!({"proxy": {"reachable": false, "ever_seen": true, "last_request_at": NOW - 7200.0},
                           "mcp": {"seen": true, "last_call_at": NOW - 99999.0}});
        assert_eq!(run(facts.clone())["chip"]["colour"], "red");
        let mut f = facts.clone();
        f["excluded"] = json!({"proxy": true});
        let v = run(f);
        assert_eq!(state(&v, "proxy"), "excluded");
        assert_ne!(v["chip"]["colour"], "red");
        assert_ne!(v["chip"]["colour"], "amber");
        assert!(v["warnings"].as_array().unwrap().iter().all(|w| w["source"] != "proxy"));
        let mut f = facts;
        f["excluded"] = json!({"proxy": true, "embedded": true, "mcp": true, "a2a": true, "otel": true, "debug": true});
        let v = run(f);
        assert_eq!((v["chip"]["colour"].as_str(), v["chip"]["label"].as_str()), (Some("grey"), Some("Sources excluded")));
        assert!(v["sources"].as_array().unwrap().iter().all(|s| s["state"] == "excluded"));
        // not excluded -> unchanged
        let v = run(json!({"excluded": {"proxy": false}}));
        assert_eq!(state(&v, "proxy"), "not_configured");
    }

    #[test]
    fn nothing_known_is_not_configured_and_grey_never_broken() {
        let v = run(json!({}));
        for id in ["proxy", "embedded", "mcp", "a2a", "otel", "debug"] {
            assert_eq!(state(&v, id), "not_configured", "{id}");
        }
        assert_eq!(v["chip"]["colour"], "grey");
    }

    #[test]
    fn proxy_never_seen_and_not_answering_is_not_down() {
        let v = run(json!({"proxy": {"reachable": false, "ever_seen": false}}));
        assert_eq!(state(&v, "proxy"), "not_configured");
        assert_eq!(v["chip"]["colour"], "grey");
    }

    #[test]
    fn proxy_seen_before_and_not_answering_is_down_and_red_since_its_last_request() {
        let v = run(json!({"proxy": {"reachable": false, "ever_seen": true, "last_request_at": NOW - 7200.0}}));
        assert_eq!(state(&v, "proxy"), "down");
        assert_eq!(v["chip"]["colour"], "red");
        assert_eq!(v["chip"]["source"], "proxy");
        assert_eq!(v["chip"]["since"], json!(NOW - 7200.0));
        assert!(v["chip"]["text"].as_str().unwrap().contains("2 h"));
    }

    #[test]
    fn proxy_states_by_age_and_the_silent_setting() {
        let p = |ago: f64| json!({"proxy": {"reachable": true, "live": true, "ready": true, "ever_seen": true, "last_request_at": NOW - ago}});
        assert_eq!(state(&run(p(60.0)), "proxy"), "ok");
        assert_eq!(state(&run(p(3600.0)), "proxy"), "idle");
        assert_eq!(state(&run(p(7.0 * 3600.0)), "proxy"), "silent");
        assert_eq!(run(p(7.0 * 3600.0))["chip"]["colour"], "amber");
        let mut f = p(7.0 * 3600.0);
        f["settings"] = json!({"proxy_silent_s": 86400});
        assert_eq!(state(&run(f), "proxy"), "idle");
        assert_eq!(state(&run(json!({"proxy": {"reachable": true, "live": true, "ready": true}})), "proxy"), "idle");
    }

    #[test]
    fn proxy_up_but_not_ready_is_down_with_the_check_codes() {
        let v = run(json!({"proxy": {"reachable": true, "live": true, "ready": false, "ready_checks": ["db_down"]}}));
        assert_eq!(state(&v, "proxy"), "down");
        assert!(v["sources"][0]["text"].as_str().unwrap().contains("db_down"));
    }

    #[test]
    fn silent_setting_is_clamped_and_a_bad_value_falls_back() {
        assert_eq!(silent_after(&json!({"k": 1}), "k", 5.0), MIN_SILENT_S);
        assert_eq!(silent_after(&json!({"k": 1e12}), "k", 5.0), MAX_SILENT_S);
        assert_eq!(silent_after(&json!({"k": "x"}), "k", 5.0), 5.0);
        assert_eq!(silent_after(&json!({}), "k", 5.0), 5.0);
    }

    #[test]
    fn embedded_states() {
        let e = |extra: Value| {
            let mut b = json!({"embedded": {"supported": true, "placement": "proxy_or_embedded"}});
            for (k, v) in extra.as_object().unwrap() {
                b["embedded"][k] = v.clone();
            }
            b
        };
        assert_eq!(state(&run(e(json!({}))), "embedded"), "not_configured");
        assert_eq!(state(&run(e(json!({"hosts_ever": 2, "hosts_24h": 2, "last_upload_at": NOW - 120.0}))), "embedded"), "ok");
        assert_eq!(state(&run(e(json!({"hosts_ever": 2, "hosts_24h": 0, "last_upload_at": NOW - 2.0 * 86400.0}))), "embedded"), "silent");
        assert_eq!(state(&run(json!({"embedded": {"supported": false}})), "embedded"), "not_configured");
    }

    #[test]
    fn placement_mismatch_warns_and_the_reverse_is_only_a_note() {
        let mismatch = run(json!({"embedded": {"supported": true, "placement": "proxy_only", "hosts_ever": 1, "hosts_24h": 1, "calls_24h": 3, "last_upload_at": NOW - 10.0}}));
        let w = mismatch["warnings"].as_array().unwrap();
        assert!(w.iter().any(|x| x["code"] == "placement_mismatch" && x["severity"] == "warn"));
        assert_eq!(mismatch["chip"]["colour"], "amber");
        let unused = run(json!({"embedded": {"supported": true, "placement": "proxy_or_embedded"}}));
        let w = unused["warnings"].as_array().unwrap();
        assert!(w.iter().any(|x| x["code"] == "placement_unused" && x["severity"] == "note"));
        assert_eq!(unused["chip"]["colour"], "grey");
    }

    #[test]
    fn gateways_off_unknown_and_silent() {
        assert_eq!(state(&run(json!({"mcp": {"enabled": false}})), "mcp"), "off");
        assert_eq!(state(&run(json!({"mcp": {}})), "mcp"), "not_configured");
        assert_eq!(state(&run(json!({"mcp": {"enabled": true}})), "mcp"), "idle");
        assert_eq!(state(&run(json!({"mcp": {"enabled": true, "calls_24h": 4}})), "mcp"), "ok");
        assert_eq!(state(&run(json!({"a2a": {"enabled": true, "calls_24h": 0, "last_call_at": NOW - 9.0 * 86400.0}})), "a2a"), "silent");
        assert_eq!(state(&run(json!({"a2a": {"enabled": false, "start_failed": true}})), "a2a"), "down");
    }

    #[test]
    fn otel_and_debug() {
        assert_eq!(state(&run(json!({"otel": {"known": true, "configured": false}})), "otel"), "not_configured");
        assert_eq!(state(&run(json!({"otel": {"known": true, "configured": true, "available": true}})), "otel"), "ok");
        let bell = char::from(7u8);
        let bad = run(json!({"otel": {"known": true, "configured": true, "available": false, "reason": format!("no sdk{bell}")}}));
        assert_eq!(state(&bad, "otel"), "down");
        assert!(!bad["sources"][4]["text"].as_str().unwrap().contains(bell));
        assert_eq!(state(&run(json!({"debug": {"known": true, "enabled": false}})), "debug"), "off");
        let on = run(json!({"debug": {"known": true, "enabled": true}}));
        assert_eq!(state(&on, "debug"), "ok");
        assert!(on["warnings"].as_array().unwrap().iter().any(|w| w["code"] == "debug_on"));
        assert_eq!(on["chip"]["colour"], "amber");
    }

    #[test]
    fn loader_failures_core_mismatch_and_replicas_are_amber() {
        let v = run(json!({"proxy": {"reachable": true, "live": true, "ready": true, "last_request_at": NOW - 5.0, "loader_failures": 2,
                                     "core_match": false, "replicas_total": 3, "replicas_ready": 2}}));
        let codes: Vec<&str> = v["warnings"].as_array().unwrap().iter().map(|w| w["code"].as_str().unwrap()).collect();
        assert_eq!(codes, ["loader_failures", "core_mismatch", "replica_not_ready"]);
        assert_eq!(v["chip"]["colour"], "amber");
    }

    #[test]
    fn green_when_something_reports_and_nothing_is_wrong_red_beats_amber() {
        let ok = run(json!({"proxy": {"reachable": true, "live": true, "ready": true, "last_request_at": NOW - 5.0}}));
        assert_eq!(ok["chip"]["colour"], "green");
        let both = run(json!({"proxy": {"reachable": true, "live": true, "ready": true, "last_request_at": NOW - 5.0},
                              "otel": {"known": true, "configured": true, "available": false},
                              "debug": {"known": true, "enabled": true}}));
        assert_eq!(both["chip"]["colour"], "red");
        assert_eq!(both["chip"]["source"], "otel");
    }

    #[test]
    fn bad_input_is_a_grey_chip() {
        for t in ["", "nope", "[]", "3"] {
            let v: Value = serde_json::from_str(&verdict_text(t)).unwrap();
            assert_eq!(v["chip"]["colour"], "grey");
        }
    }

    #[test]
    fn span_units() {
        assert_eq!(span(30.0), "under 2 min");
        assert_eq!(span(600.0), "10 min");
        assert_eq!(span(7200.0), "2 h");
        assert_eq!(span(3.0 * 86400.0), "3 d");
        assert_eq!(span(f64::NAN), "under 2 min");
    }
}
