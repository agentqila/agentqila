//! Notification text and webhook bodies for `notify` actions — the same in every host (port of the Python
//! `rule_actions.message_fields` / `render` / `webhook_payload`, checked against vectors recorded from it in
//! `python/tests/fixtures/notify_vectors.json`). Hosts only deliver what this returns.
use crate::pyfmt::fixed;
use cc_runs::redact::redact_secrets;
use regex::{Captures, Regex};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard, OnceLock};

/// The message when a notify action has no template.
pub const DEFAULT_TEMPLATE: &str = "AgentQila: {rule} — {message} (session {session}, ${cost_usd})";
/// Link to a run on the dashboard (`{run_id}` is the session).
pub const DEFAULT_RUN_URL: &str = "http://localhost:8741/runs/{run_id}";
const TEXT_MAX: usize = 500;
const MESSAGE_MAX: usize = 1000;
const TITLE_MAX: usize = 100;
const VALUES_MAX: usize = 10;

/// One notification to format.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct NotifyInput {
    /// The rule's id.
    pub rule_id: String,
    /// The rule's name (empty: the id is shown).
    pub rule_name: String,
    /// The firing's matched metric values.
    pub matched: Map<String, Value>,
    /// The run the firing belongs to.
    pub run_id: String,
    /// Its root run (the session); empty for a root.
    pub root_run_id: String,
    /// The guard message of the firing.
    pub message: String,
    /// The action's template (`{rule}`, `{session}`, `{cost_usd}`, `{turns}`, `{metric_values}`, `{run_url}`,
    /// `{message}`); empty or absent: [`DEFAULT_TEMPLATE`].
    pub template: Option<String>,
    /// Webhook format: `slack`, `teams`, or anything else for the generic JSON body.
    pub format: String,
    /// Run link template; absent: [`DEFAULT_RUN_URL`].
    pub run_url: Option<String>,
    /// When (epoch seconds), for the JSON body.
    pub at: f64,
}

/// Secrets redacted, cut to 500 characters (Python `redact_secrets(s)[:500]`).
fn clean(s: &str) -> String {
    redact_secrets(s).chars().take(TEXT_MAX).collect()
}

/// Python's `repr(float)`: shortest round-trip digits, exponent form below 1e-4 and from 1e16, two-digit signed
/// exponent.
fn py_float(x: f64) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf" } else { "-inf" }.into();
    }
    let s = format!("{x:?}");
    match s.split_once('e') {
        Some((m, e)) => {
            let (sign, digits) = match e.strip_prefix('-') {
                Some(d) => ('-', d),
                None => ('+', e),
            };
            format!("{m}e{sign}{digits:0>2}")
        }
        None => s,
    }
}

/// Python's `str()` of a scalar JSON value as the engine hands it to hosts (metric values are scalars; an array or
/// object is shown as JSON, where Python would show its repr).
fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::Number(n) if n.is_f64() => py_float(n.as_f64().unwrap_or(0.0)),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

/// The first matched value whose metric name ends with `suffix` and that is a number (a bool counts, as in Python).
fn metric<'a>(matched: &'a Map<String, Value>, suffix: &str) -> Option<&'a Value> {
    matched.iter().find_map(|(k, v)| (k.ends_with(suffix) && matches!(v, Value::Number(_) | Value::Bool(_))).then_some(v))
}

fn as_f64(v: &Value) -> f64 {
    match v {
        Value::Bool(b) => f64::from(u8::from(*b)),
        v => v.as_f64().unwrap_or(0.0),
    }
}

/// Python `int(v)`: integers exactly, floats truncated (saturating outside the i64 range).
fn py_int(v: &Value) -> Value {
    match v {
        Value::Bool(b) => json!(u8::from(*b)),
        Value::Number(n) if !n.is_f64() => v.clone(),
        v => json!(as_f64(v).trunc() as i64),
    }
}

fn field_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\{(\w+)\}").expect("static regex"))
}

/// Fills `{name}` fields; an unknown `{name}` stays as written. Plain substitution, one pass.
pub fn render(template: &str, fields: &Map<String, Value>) -> String {
    field_re()
        .replace_all(template, |c: &Captures| match fields.get(&c[1]) {
            Some(Value::String(s)) => s.clone(),
            Some(v) => py_str(v),
            None => c[0].to_string(),
        })
        .into_owned()
}

/// The text and the webhook body of one notification: `{"text", "payload"}`.
pub fn notify_message(input: &NotifyInput) -> Value {
    let name = if input.rule_name.is_empty() { &input.rule_id } else { &input.rule_name };
    let session = if input.root_run_id.is_empty() { &input.run_id } else { &input.root_run_id };
    // Python formats an int with `.2f` through float too, so every number goes through f64 here.
    let cost = metric(&input.matched, "cost_usd").map_or_else(|| "0.00".to_string(), |c| fixed(as_f64(c), 2));
    let turns = metric(&input.matched, "turns").map_or(json!(0), py_int);
    let values: Vec<String> =
        input.matched.iter().take(VALUES_MAX).map(|(k, v)| format!("{k}={}", py_str(v))).collect();
    let run_url = input.run_url.as_deref().unwrap_or(DEFAULT_RUN_URL).replace("{run_id}", session);
    let rule = clean(name);
    let session = clean(session);
    let cost = clean(&cost);
    let metric_values = clean(&values.join(", "));
    let run_url = clean(&run_url);
    let message = clean(&clean(&input.message));
    let mut f = Map::new();
    f.insert("rule".into(), json!(rule));
    f.insert("session".into(), json!(session));
    f.insert("cost_usd".into(), json!(cost));
    f.insert("turns".into(), turns.clone());
    f.insert("metric_values".into(), json!(metric_values));
    f.insert("run_url".into(), json!(run_url));
    f.insert("message".into(), json!(message));
    let template = input.template.as_deref().filter(|t| !t.is_empty()).unwrap_or(DEFAULT_TEMPLATE);
    let text: String = render(template, &f).chars().take(MESSAGE_MAX).collect();
    let payload = match input.format.as_str() {
        "slack" => json!({"text": text}),
        "teams" => json!({"@type": "MessageCard", "@context": "http://schema.org/extensions",
                          "summary": rule.chars().take(TITLE_MAX).collect::<String>(), "themeColor": "D9534F",
                          "title": "AgentQila", "text": text}),
        _ => json!({"rule": rule, "rule_id": input.rule_id, "message": message, "text": text, "session": session,
                    "cost_usd": cost, "turns": turns, "metric_values": metric_values, "run_url": run_url,
                    "at": input.at}),
    };
    json!({"text": text, "payload": payload})
}

/// [`notify_message`] over JSON text (an object; anything else is an error).
pub fn notify_message_json(input_json: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input_json).map_err(|e| format!("invalid notify input: {e}"))?;
    if !v.is_object() {
        return Err("invalid notify input: expected a JSON object".into());
    }
    let input: NotifyInput = serde_json::from_value(v).map_err(|e| format!("invalid notify input: {e}"))?;
    Ok(notify_message(&input).to_string())
}

/// At most one notification per (rule, channel, scope instance) in this many seconds (Python `RATE_WINDOW_S`).
pub const RATE_WINDOW_S: f64 = 60.0;
/// After a failed send, that (rule, channel, scope) slot re-opens after this many seconds instead of the full window.
pub const FAILURE_COOLDOWN_S: f64 = 10.0;
/// Past this many keys, the ones whose window has passed are dropped.
pub const RATE_KEYS_MAX: usize = 2000;
/// The action outcome of a notification the gate refused.
pub const RATE_SKIPPED: &str = "skipped: rate";

type GateKey = (String, String, String);

/// The notification rate gate: one send per (rule, channel, scope instance) per [`RATE_WINDOW_S`]; a failed send
/// shortens its slot to [`FAILURE_COOLDOWN_S`], so a dead channel is not retried on every firing. Hosts call
/// [`NotifyGate::take`] before sending and, when the send fails, [`NotifyGate::failed`] with the same `now`.
#[derive(Debug, Default)]
pub struct NotifyGate {
    last: Mutex<HashMap<GateKey, f64>>,
}

fn key(rule_id: &str, channel: &str, scope_key: &str) -> GateKey {
    (rule_id.to_string(), channel.to_string(), scope_key.to_string())
}

impl NotifyGate {
    /// An empty gate.
    pub fn new() -> NotifyGate {
        NotifyGate::default()
    }

    fn map(&self) -> MutexGuard<'_, HashMap<GateKey, f64>> {
        self.last.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Takes the slot at `now` and returns true, or returns false (outcome [`RATE_SKIPPED`]) when the slot was taken
    /// less than [`RATE_WINDOW_S`] ago.
    pub fn take(&self, rule_id: &str, channel: &str, scope_key: &str, now: f64) -> bool {
        let mut m = self.map();
        let k = key(rule_id, channel, scope_key);
        if let Some(&last) = m.get(&k) {
            if now - last < RATE_WINDOW_S {
                return false;
            }
        }
        m.insert(k, now);
        if m.len() > RATE_KEYS_MAX {
            m.retain(|_, t| now - *t < RATE_WINDOW_S);
        }
        true
    }

    /// The send that took the slot at `at` failed: the slot re-opens [`FAILURE_COOLDOWN_S`] after `at` (unless a
    /// later send took it since).
    pub fn failed(&self, rule_id: &str, channel: &str, scope_key: &str, at: f64) {
        let mut m = self.map();
        if let Some(t) = m.get_mut(&key(rule_id, channel, scope_key)) {
            if *t == at {
                *t = at - RATE_WINDOW_S + FAILURE_COOLDOWN_S;
            }
        }
    }

    /// Keys held (tests and bounds checks).
    pub fn len(&self) -> usize {
        self.map().len()
    }

    /// No key held.
    pub fn is_empty(&self) -> bool {
        self.map().is_empty()
    }
}

#[cfg(test)]
mod gate_tests {
    use super::*;

    #[test]
    fn one_send_per_window() {
        let g = NotifyGate::new();
        assert!(g.take("r", "ops", "s", 1000.0));
        assert!(!g.take("r", "ops", "s", 1001.0));
        assert!(!g.take("r", "ops", "s", 1059.9));
        assert!(g.take("r", "ops", "s", 1060.0));
    }

    #[test]
    fn a_failed_send_reopens_after_the_cooldown() {
        let g = NotifyGate::new();
        assert!(g.take("r", "ops", "s", 1000.0));
        g.failed("r", "ops", "s", 1000.0);
        assert!(!g.take("r", "ops", "s", 1009.9));
        assert!(g.take("r", "ops", "s", 1010.0));
        // a failure reported for an older send does not shorten the newer slot
        g.failed("r", "ops", "s", 1000.0);
        assert!(!g.take("r", "ops", "s", 1021.0));
    }

    #[test]
    fn keys_are_independent() {
        let g = NotifyGate::new();
        assert!(g.take("r", "ops", "s", 1000.0));
        assert!(g.take("r2", "ops", "s", 1000.0));
        assert!(g.take("r", "sl", "s", 1000.0));
        assert!(g.take("r", "ops", "other", 1000.0));
        assert!(!g.take("r", "ops", "s", 1000.0));
    }

    #[test]
    fn expired_keys_are_dropped_past_the_cap() {
        let g = NotifyGate::new();
        for i in 0..RATE_KEYS_MAX {
            assert!(g.take(&format!("r{i}"), "c", "", 0.0));
        }
        assert!(g.take("late", "c", "", 100.0));
        assert_eq!(g.len(), 1);
    }
}
