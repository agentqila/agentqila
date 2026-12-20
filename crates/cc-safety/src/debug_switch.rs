//! The console switch for debug mode (holds live model requests at breakpoints): validation of a switch request, the
//! typed confirmation, the automatic off time, and what the proxy should do with the stored record.
//!
//! Every decision is here; Python stores the record (`cc_instance_settings`, name [`KEY`], not an editable registry
//! setting) and the proxy applies the answer of [`resolve`]. `CC_PROXY_DEBUG` set in the environment still decides
//! (`EnvRole::Lock`): the console cannot change it and the record is ignored.

use serde_json::{json, Value};

/// The name the record is stored under in `cc_instance_settings` (not in the editable registry).
pub const KEY: &str = "CC_PROXY_DEBUG_SWITCH";
/// What the admin types to turn debug mode on.
pub const CONFIRM: &str = "DEBUG";
/// The automatic-off choices in minutes (the default is the middle one).
pub const MINUTES: [i64; 3] = [15, 60, 240];
/// Default minutes before debug mode turns itself off.
pub const DEFAULT_MINUTES: i64 = 60;
/// Seconds a request is held before the timer rule applies: `MIN_TIMEOUT_S..=MAX_TIMEOUT_S`.
pub const MIN_TIMEOUT_S: f64 = 5.0;
/// Longest hold timer.
pub const MAX_TIMEOUT_S: f64 = 3600.0;
/// Most requests held at once: `1..=MAX_PAUSED`.
pub const MAX_PAUSED: i64 = 64;

fn err(code: &str, message: &str) -> String {
    json!({"ok": false, "error": code, "message": message}).to_string()
}

fn flag_on(s: &str) -> bool {
    matches!(s.trim().to_ascii_lowercase().as_str(), "on" | "1" | "true" | "yes")
}

fn env_set(env: Option<&str>) -> Option<&str> {
    env.map(str::trim).filter(|s| !s.is_empty())
}

/// The settings of a stored or requested record, checked: `(timeout_s, on_timeout, max_paused)`.
fn settings_ok(timeout_s: f64, on_timeout: &str, max_paused: i64) -> Result<(), (&'static str, &'static str)> {
    if !(timeout_s.is_finite() && (MIN_TIMEOUT_S..=MAX_TIMEOUT_S).contains(&timeout_s)) {
        return Err(("bad_timeout", "The hold timer must be between 5 and 3600 seconds."));
    }
    if on_timeout != "reject" && on_timeout != "release" {
        return Err(("bad_on_timeout", "The action at the timer must be reject or release."));
    }
    if !(1..=MAX_PAUSED).contains(&max_paused) {
        return Err(("bad_max_paused", "Most held at once must be between 1 and 64."));
    }
    Ok(())
}

fn record_of(v: &Value) -> Option<(bool, f64, f64, String, i64)> {
    let o = v.as_object()?;
    Some((
        o.get("enabled")?.as_bool()?,
        o.get("until").and_then(Value::as_f64).unwrap_or(0.0),
        o.get("timeout_s").and_then(Value::as_f64).unwrap_or(120.0),
        o.get("on_timeout").and_then(Value::as_str).unwrap_or("reject").to_string(),
        o.get("max_paused").and_then(Value::as_i64).unwrap_or(8),
    ))
}

/// Plans a switch. `request_json`: `{enabled, confirm?, minutes?, timeout_s?, on_timeout?, max_paused?}`; `env` the
/// installation's `CC_PROXY_DEBUG`; `current_json` the stored record, if any (an off request keeps its settings);
/// `now` epoch seconds. `{"ok": true, "record": {...}}` (the record to store, with `until` = now + minutes when on),
/// or `{"ok": false, "error": code, "message"}` with `locked`, `confirmation_required`, `bad_minutes`, `bad_timeout`,
/// `bad_on_timeout`, `bad_max_paused` or `invalid_request`.
pub fn plan(request_json: &str, env: Option<&str>, current_json: Option<&str>, now: f64, actor: &str) -> String {
    if env_set(env).is_some() {
        return err("locked", "CC_PROXY_DEBUG is set in the environment, so the console cannot change debug mode.");
    }
    let Ok(req) = serde_json::from_str::<Value>(request_json) else { return err("invalid_request", "Send a JSON object.") };
    let Some(o) = req.as_object() else { return err("invalid_request", "Send a JSON object.") };
    let Some(enabled) = o.get("enabled").and_then(Value::as_bool) else {
        return err("invalid_request", "enabled must be true or false.");
    };
    let cur = current_json.and_then(|s| serde_json::from_str::<Value>(s).ok()).as_ref().and_then(record_of);
    let (d_t, d_o, d_m) = cur.as_ref().map_or((120.0, "reject".to_string(), 8), |c| (c.2, c.3.clone(), c.4));
    let timeout_s = match o.get("timeout_s") {
        None | Some(Value::Null) => d_t,
        Some(v) => match v.as_f64() { Some(n) => n, None => return err("bad_timeout", "The hold timer must be a number.") },
    };
    let on_timeout = match o.get("on_timeout") {
        None | Some(Value::Null) => d_o,
        Some(v) => match v.as_str() { Some(s) => s.to_string(), None => return err("bad_on_timeout", "The action at the timer must be reject or release.") },
    };
    let max_paused = match o.get("max_paused") {
        None | Some(Value::Null) => d_m,
        Some(v) => match v.as_i64() { Some(n) => n, None => return err("bad_max_paused", "Most held at once must be a whole number.") },
    };
    if let Err((c, m)) = settings_ok(timeout_s, &on_timeout, max_paused) {
        return err(c, m);
    }
    let mut until = 0.0;
    if enabled {
        if o.get("confirm").and_then(Value::as_str) != Some(CONFIRM) {
            return err("confirmation_required", "Type DEBUG to turn debug mode on.");
        }
        let minutes = match o.get("minutes") {
            None | Some(Value::Null) => DEFAULT_MINUTES,
            Some(v) => v.as_i64().unwrap_or(-1),
        };
        if !MINUTES.contains(&minutes) {
            return err("bad_minutes", "Choose 15, 60 or 240 minutes.");
        }
        until = now + (minutes * 60) as f64;
    }
    json!({"ok": true, "record": {"v": 1, "enabled": enabled, "until": until, "timeout_s": timeout_s,
        "on_timeout": on_timeout, "max_paused": max_paused, "by": actor, "at": now}})
    .to_string()
}

/// What the proxy does with the stored record now. `{"state": "on"|"off"|"expired"|"env_on"|"env_off", "locked",
/// "settings": {timeout_s, on_timeout, max_paused} (only for `on`), "until", "by", "at"}`. An absent, unreadable or
/// invalid record is `off` (fail closed); an `on` record past its `until` is `expired` (off). A set `env` decides:
/// `env_on` (the proxy starts from the environment as before) or `env_off`; the record is ignored.
pub fn resolve(stored_json: Option<&str>, env: Option<&str>, now: f64) -> String {
    if let Some(e) = env_set(env) {
        return json!({"state": if flag_on(e) { "env_on" } else { "env_off" }, "locked": true}).to_string();
    }
    let rec = stored_json.and_then(|s| serde_json::from_str::<Value>(s).ok());
    let Some((enabled, until, timeout_s, on_timeout, max_paused)) = rec.as_ref().and_then(record_of) else {
        return json!({"state": "off", "locked": false}).to_string();
    };
    let by = rec.as_ref().and_then(|r| r.get("by")).and_then(Value::as_str).unwrap_or("");
    let at = rec.as_ref().and_then(|r| r.get("at")).and_then(Value::as_f64);
    let mut out = json!({"state": "off", "locked": false, "until": if enabled { Some(until) } else { None }, "by": by, "at": at});
    if !enabled || settings_ok(timeout_s, &on_timeout, max_paused).is_err() {
        return out.to_string();
    }
    if until > now {
        out["state"] = json!("on");
        out["settings"] = json!({"timeout_s": timeout_s, "on_timeout": on_timeout, "max_paused": max_paused});
    } else {
        out["state"] = json!("expired");
    }
    out.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(req: Value, env: Option<&str>, cur: Option<&str>) -> Value {
        serde_json::from_str(&plan(&req.to_string(), env, cur, 1000.0, "alice")).unwrap()
    }
    fn r(stored: Option<&str>, env: Option<&str>, now: f64) -> Value {
        serde_json::from_str(&resolve(stored, env, now)).unwrap()
    }

    #[test]
    fn on_needs_the_typed_word() {
        assert_eq!(p(json!({"enabled": true}), None, None)["error"], "confirmation_required");
        assert_eq!(p(json!({"enabled": true, "confirm": "debug"}), None, None)["error"], "confirmation_required");
        assert_eq!(p(json!({"enabled": true, "confirm": " DEBUG"}), None, None)["error"], "confirmation_required");
        assert_eq!(p(json!({"enabled": true, "confirm": "DEBUG"}), None, None)["ok"], true);
    }

    #[test]
    fn on_sets_expiry_from_minutes_with_a_default_of_sixty() {
        let d = p(json!({"enabled": true, "confirm": "DEBUG"}), None, None);
        assert_eq!(d["record"]["until"], 1000.0 + 3600.0);
        assert_eq!(d["record"]["by"], "alice");
        let d = p(json!({"enabled": true, "confirm": "DEBUG", "minutes": 15}), None, None);
        assert_eq!(d["record"]["until"], 1000.0 + 900.0);
        assert_eq!(p(json!({"enabled": true, "confirm": "DEBUG", "minutes": 61}), None, None)["error"], "bad_minutes");
        assert_eq!(p(json!({"enabled": true, "confirm": "DEBUG", "minutes": "60"}), None, None)["error"], "bad_minutes");
    }

    #[test]
    fn off_needs_no_confirmation_and_keeps_settings() {
        let cur = r#"{"enabled":true,"until":5000,"timeout_s":30,"on_timeout":"release","max_paused":3}"#;
        let d = p(json!({"enabled": false}), None, Some(cur));
        assert_eq!(d["ok"], true);
        assert_eq!(d["record"]["enabled"], false);
        assert_eq!(d["record"]["timeout_s"], 30.0);
        assert_eq!(d["record"]["on_timeout"], "release");
        assert_eq!(d["record"]["max_paused"], 3);
    }

    #[test]
    fn settings_are_validated() {
        let base = |k: &str, v: Value| { let mut m = json!({"enabled": true, "confirm": "DEBUG"}); m[k] = v; m };
        assert_eq!(p(base("timeout_s", json!(1)), None, None)["error"], "bad_timeout");
        assert_eq!(p(base("timeout_s", json!(99999)), None, None)["error"], "bad_timeout");
        assert_eq!(p(base("timeout_s", json!("x")), None, None)["error"], "bad_timeout");
        assert_eq!(p(base("on_timeout", json!("forward")), None, None)["error"], "bad_on_timeout");
        assert_eq!(p(base("max_paused", json!(0)), None, None)["error"], "bad_max_paused");
        assert_eq!(p(base("max_paused", json!(65)), None, None)["error"], "bad_max_paused");
        assert_eq!(p(base("max_paused", json!(4)), None, None)["record"]["max_paused"], 4);
    }

    #[test]
    fn a_set_environment_variable_locks_the_switch() {
        assert_eq!(p(json!({"enabled": false}), Some("1"), None)["error"], "locked");
        assert_eq!(p(json!({"enabled": true, "confirm": "DEBUG"}), Some("0"), None)["error"], "locked");
        assert_eq!(p(json!({"enabled": true, "confirm": "DEBUG"}), Some("  "), None)["ok"], true); // blank is unset
    }

    #[test]
    fn malformed_requests_are_refused() {
        assert_eq!(p(json!({}), None, None)["error"], "invalid_request");
        assert_eq!(p(json!({"enabled": "yes"}), None, None)["error"], "invalid_request");
        let bad: Value = serde_json::from_str(&plan("[1]", None, None, 0.0, "a")).unwrap();
        assert_eq!(bad["error"], "invalid_request");
    }

    #[test]
    fn resolve_on_until_the_expiry_then_off() {
        let rec = r#"{"enabled":true,"until":2000,"timeout_s":30,"on_timeout":"release","max_paused":3,"by":"alice","at":1000}"#;
        let on = r(Some(rec), None, 1999.0);
        assert_eq!(on["state"], "on");
        assert_eq!(on["settings"]["timeout_s"], 30.0);
        assert_eq!(on["settings"]["on_timeout"], "release");
        assert_eq!(on["by"], "alice");
        assert_eq!(r(Some(rec), None, 2000.0)["state"], "expired");
        assert_eq!(r(Some(rec), None, 9999.0)["state"], "expired");
        assert!(r(Some(rec), None, 9999.0).get("settings").is_none());
    }

    #[test]
    fn resolve_fails_closed() {
        assert_eq!(r(None, None, 0.0)["state"], "off");
        assert_eq!(r(Some("not json"), None, 0.0)["state"], "off");
        assert_eq!(r(Some(r#"{"enabled":true}"#), None, 0.0)["state"], "expired"); // no expiry: never on
        assert_eq!(r(Some(r#"{"enabled":false,"until":9e9}"#), None, 0.0)["state"], "off");
        let bad = r#"{"enabled":true,"until":9e9,"timeout_s":1,"on_timeout":"reject","max_paused":8}"#;
        assert_eq!(r(Some(bad), None, 0.0)["state"], "off"); // invalid stored settings never hold
    }

    #[test]
    fn resolve_env_wins_over_the_record() {
        let rec = r#"{"enabled":true,"until":9e9,"timeout_s":30,"on_timeout":"reject","max_paused":3}"#;
        assert_eq!(r(Some(rec), Some("1"), 0.0)["state"], "env_on");
        assert_eq!(r(Some(rec), Some("true"), 0.0)["locked"], true);
        assert_eq!(r(Some(rec), Some("0"), 0.0)["state"], "env_off");
        assert_eq!(r(Some(rec), Some(""), 0.0)["state"], "on");
    }
}
