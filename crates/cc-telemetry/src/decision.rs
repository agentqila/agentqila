//! The canonical decision JSON of one request (plan G25): what AgentQila decided, with nothing about how
//! the caller was identified or how long anything took. The gateway corpus compares these bytes across the direct,
//! outbound and inbound paths, so the identity method, the chain link, timings, request ids, credential ids and
//! gateway ids are excluded by construction: only the fields listed here are ever read from a step.
//!
//! A step is `{"component", "action", "detail"?}`; any other key (durations, ids, decision text) is ignored.
//! Read from `detail`: identify -> `principal`, `workspace`, `project` (strings); tool_filter -> `allowed` (keys) and
//! `withheld` (`[{"key", "reason"}]`); budget -> `reason`; guard / moderation -> `rules` (ids); forward -> nothing.
//! A step of another component is ignored. A repeated component keeps the last action and, for rule ids and tools,
//! the union. The answer has sorted lists and a fixed key order, so equal decisions give equal bytes.
//!
//! [`decision_steps`] builds that input from what a placement knows about one request: its identity (ids only) and
//! its trace steps `[component, action, decision, tokens_before, tokens_after, duration_ms, detail?]`. Every
//! placement (the proxy, the embedded SDKs) calls this one function, so the summary input cannot drift between them.
use serde_json::{json, Map, Value};
use std::collections::BTreeSet;

const MAX_TEXT: usize = 256;
const MAX_STEPS: usize = 10_000;
/// Error code of a malformed input (never echoes the input).
pub const INVALID: &str = "invalid_request";

fn text(v: &Value) -> Result<String, &'static str> {
    match v.as_str() {
        Some(s) if s.len() <= MAX_TEXT => Ok(s.to_string()),
        _ => Err(INVALID),
    }
}

fn opt_text(d: &Value, key: &str) -> Result<Option<String>, &'static str> {
    match d.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => text(v).map(Some),
    }
}

fn texts(d: &Value, key: &str) -> Result<Vec<String>, &'static str> {
    match d.get(key) {
        None | Some(Value::Null) => Ok(vec![]),
        Some(Value::Array(a)) => a.iter().map(text).collect(),
        _ => Err(INVALID),
    }
}

#[derive(Default)]
struct Policy {
    action: Option<String>,
    rules: BTreeSet<String>,
}

/// The canonical decision JSON for `steps_json` (a JSON array of steps), or an error code.
pub fn decision_summary(steps_json: &str) -> Result<String, String> {
    decide(steps_json).map_err(str::to_string)
}

fn decide(steps_json: &str) -> Result<String, &'static str> {
    let steps: Value = serde_json::from_str(steps_json).map_err(|_| INVALID)?;
    let steps = steps.as_array().filter(|a| a.len() <= MAX_STEPS).ok_or(INVALID)?;
    let (mut ident, mut budget, mut forwarded) = (None::<(String, Map<String, Value>)>, None::<(String, Option<String>)>, false);
    let mut allowed: BTreeSet<String> = BTreeSet::new();
    let mut withheld: BTreeSet<(String, String)> = BTreeSet::new();
    let mut filtered = false;
    let (mut guard, mut moderation) = (Policy::default(), Policy::default());
    let (mut saw_guard, mut saw_mod) = (false, false);
    for s in steps {
        let o = s.as_object().ok_or(INVALID)?;
        let comp = o.get("component").and_then(Value::as_str).ok_or(INVALID)?;
        let action = text(o.get("action").unwrap_or(&Value::Null))?;
        let empty = json!({});
        let d = match o.get("detail") {
            None | Some(Value::Null) => &empty,
            Some(v) if v.is_object() => v,
            _ => return Err(INVALID),
        };
        match comp {
            "identify" => {
                let mut m = Map::new();
                for k in ["principal", "workspace", "project"] {
                    m.insert(k.into(), opt_text(d, k)?.map_or(Value::Null, Value::String));
                }
                ident = Some((action, m));
            }
            "tool_filter" => {
                filtered = true;
                allowed.extend(texts(d, "allowed")?);
                match d.get("withheld") {
                    None | Some(Value::Null) => {}
                    Some(Value::Array(a)) => {
                        for w in a {
                            withheld.insert((text(w.get("key").unwrap_or(&Value::Null))?, text(w.get("reason").unwrap_or(&Value::Null))?));
                        }
                    }
                    _ => return Err(INVALID),
                }
            }
            "budget" => budget = Some((action, opt_text(d, "reason")?)),
            "guard" | "moderation" => {
                let (p, saw) = if comp == "guard" { (&mut guard, &mut saw_guard) } else { (&mut moderation, &mut saw_mod) };
                *saw = true;
                p.action = Some(action);
                p.rules.extend(texts(d, "rules")?);
            }
            "forward" => forwarded = action == "forwarded",
            _ => {}
        }
    }
    let policy = |saw: bool, p: &Policy| -> Value {
        if saw {
            json!({"action": p.action, "rules": p.rules})
        } else {
            Value::Null
        }
    };
    let out = json!({
        "identify": ident.map_or(Value::Null, |(a, m)| {
            let mut o = Map::new();
            o.insert("outcome".into(), Value::String(a));
            o.extend(m);
            Value::Object(o)
        }),
        "tools": if filtered {
            json!({"allowed": allowed, "withheld": withheld.iter().map(|(k, r)| json!({"key": k, "reason": r})).collect::<Vec<_>>()})
        } else { Value::Null },
        "budget": budget.map_or(Value::Null, |(a, r)| json!({"action": a, "reason": r})),
        "guard": policy(saw_guard, &guard),
        "moderation": policy(saw_mod, &moderation),
        "forwarded": forwarded,
    });
    serde_json::to_string(&out).map_err(|_| INVALID)
}

/// Python truthiness of a JSON value (the normaliser's contract predates this port: null, false, 0, "", [] and {}
/// are false).
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// A name as text: a string as it is, an integer in decimal, a float as Python's `repr` (`1.5`, `2.0`, `1e+16`,
/// `1e-05`), a boolean as `True` / `False` (the Python normaliser's `str()`); a list or an object is not a name.
fn name(v: &Value) -> Result<String, &'static str> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Bool(b) => Ok(if *b { "True" } else { "False" }.to_string()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        Value::Number(n) => n.as_f64().filter(|f| f.is_finite()).map(py_float).ok_or(INVALID),
        _ => Err(INVALID),
    }
}

/// Python's `repr` of a finite float: Rust's shortest round-trip digits (the same switch to exponent form below 1e-4
/// and from 1e16), with Python's exponent spelling (a sign and at least two digits).
fn py_float(f: f64) -> String {
    let s = format!("{f:?}");
    match s.split_once('e') {
        None => s,
        Some((mant, exp)) => {
            let (sign, digits) = exp.strip_prefix('-').map_or(("+", exp), |d| ("-", d));
            format!("{mant}e{sign}{digits:0>2}")
        }
    }
}

/// The first truthy value of `keys` in `d`, as a name, or `-`.
fn first_name(d: &Map<String, Value>, keys: &[&str]) -> Result<String, &'static str> {
    keys.iter().filter_map(|k| d.get(*k)).find(|v| truthy(v)).map_or(Ok("-".to_string()), name)
}

/// The rule ids behind a guard or moderation step: an explicit `rules` (or, when that is empty or absent,
/// `rule_ids`) list wins; else the runaway guard names the rule or limit that acted in `kind` (none when it passed or
/// was skipped); else moderation gives one entry per category with its `rule` (`<id>@v<version>`, the version
/// dropped), sorted and unique.
fn policy_rules(comp: &str, action: &Value, d: &Map<String, Value>) -> Result<Vec<String>, &'static str> {
    let explicit = d.get("rules").filter(|v| truthy(v)).or_else(|| d.get("rule_ids"));
    if let Some(Value::Array(a)) = explicit {
        return a.iter().map(name).collect();
    }
    if comp == "runaway_guard" {
        let quiet = matches!(action.as_str(), Some("passed" | "skipped"));
        return Ok(match d.get("kind") {
            Some(Value::String(k)) if !k.is_empty() && !quiet => vec![k.clone()],
            _ => vec![],
        });
    }
    let mut out = BTreeSet::new();
    for v in d.values() {
        if let Some(Value::String(rule)) = v.get("rule") {
            if !rule.is_empty() {
                out.insert(rule.rsplit_once("@v").map_or(rule.as_str(), |(id, _)| id).to_string());
            }
        }
    }
    Ok(out.into_iter().collect())
}

/// The decision-summary input of one request (a JSON array of `{component, action, detail?}`), from its identity
/// (`identity_json`: an object with `principal`, `workspace`, `project`, `unattributed`; null or `{}` for none) and
/// its trace steps (`steps_json`: an array of `[component, action, decision, tokens_before, tokens_after,
/// duration_ms, detail?]`, or null). Only decision fields are carried: no method, chain, timing, request,
/// credential or gateway id. Components read: tool_filter, budget, runaway_guard (-> guard), content_moderation (->
/// moderation), forward; every other step is ignored. Error: [`INVALID`].
pub fn decision_steps(identity_json: &str, steps_json: &str) -> Result<String, String> {
    let identity: Value = serde_json::from_str(identity_json).map_err(|_| INVALID.to_string())?;
    let steps: Value = serde_json::from_str(steps_json).map_err(|_| INVALID.to_string())?;
    let out = steps_value(&identity, &steps).map_err(str::to_string)?;
    serde_json::to_string(&out).map_err(|_| INVALID.to_string())
}

/// [`decision_steps`] over parsed values.
pub fn steps_value(identity: &Value, steps: &Value) -> Result<Value, &'static str> {
    let mut out = vec![];
    if truthy(identity) {
        let id = identity.as_object().ok_or(INVALID)?;
        let get = |k: &str| id.get(k).cloned().unwrap_or(Value::Null);
        let outcome = if id.get("unattributed").is_some_and(truthy) { "unattributed" } else { "identified" };
        out.push(json!({"component": "identify", "action": outcome,
                        "detail": {"principal": get("principal"), "workspace": get("workspace"), "project": get("project")}}));
    }
    let empty = Map::new();
    let steps: &[Value] = match steps {
        Value::Null => &[],
        Value::Array(a) if a.len() <= MAX_STEPS => a,
        _ => return Err(INVALID),
    };
    for s in steps {
        let s = s.as_array().filter(|a| a.len() >= 2).ok_or(INVALID)?;
        let (comp, action) = (s[0].as_str().unwrap_or(""), &s[1]);
        let d = s.get(6).and_then(Value::as_object).unwrap_or(&empty);
        match comp {
            "tool_filter" => {
                let mut withheld = vec![];
                match d.get("withheld") {
                    Some(Value::Array(a)) => {
                        for w in a.iter().filter_map(Value::as_object) {
                            withheld.push(json!({"key": first_name(w, &["tool", "key"])?, "reason": first_name(w, &["reason"])?}));
                        }
                    }
                    // falsy, or an object / string (iterated by key or character: nothing that is a withheld entry)
                    Some(v) if truthy(v) && !v.is_object() && !v.is_string() => return Err(INVALID),
                    _ => {}
                }
                let allowed = match d.get("allowed") {
                    Some(Value::Array(a)) => a.iter().map(name).collect::<Result<Vec<_>, _>>()?,
                    _ => vec![],
                };
                out.push(json!({"component": "tool_filter", "action": action,
                                "detail": {"allowed": allowed, "withheld": withheld}}));
            }
            "budget" => {
                let reason = d.get("reason").filter(|v| v.is_string()).cloned().unwrap_or(Value::Null);
                out.push(json!({"component": "budget", "action": action, "detail": {"reason": reason}}));
            }
            "runaway_guard" | "content_moderation" => {
                let to = if comp == "runaway_guard" { "guard" } else { "moderation" };
                out.push(json!({"component": to, "action": action, "detail": {"rules": policy_rules(comp, action, d)?}}));
            }
            "forward" => {
                let forwarded = matches!(action.as_str(), Some("passed" | "warned"));
                let action = if forwarded { json!("forwarded") } else { action.clone() };
                out.push(json!({"component": "forward", "action": action}));
            }
            _ => {}
        }
    }
    Ok(Value::Array(out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numeric_tool_entries_are_named_as_python_str_did() {
        let w = r#"[["tool_filter","applied","",0,0,1.0,{"allowed":[7,2.0,1e16,0.00001,-0.5],"withheld":[{"tool":1.5,"reason":3}]}]]"#;
        let out: Value = serde_json::from_str(&decision_steps("null", w).unwrap()).unwrap();
        assert_eq!(out[0]["detail"]["allowed"], json!(["7", "2.0", "1e+16", "1e-05", "-0.5"]));
        assert_eq!(out[0]["detail"]["withheld"], json!([{"key": "1.5", "reason": "3"}]));
        assert_eq!(py_float(1e15), "1000000000000000.0");
        assert_eq!(py_float(1.5e300), "1.5e+300");
        assert_eq!(py_float(0.0001), "0.0001");
    }

    #[test]
    fn rejects_bad_input() {
        for bad in ["", "{}", "[1]", r#"[{"component":"budget"}]"#, r#"[{"component":"budget","action":"x","detail":3}]"#] {
            assert_eq!(decision_summary(bad), Err(INVALID.to_string()), "{bad}");
        }
    }

    #[test]
    fn steps_refuse_what_is_not_a_name_or_a_step() {
        let w = r#"[["tool_filter","applied","",0,0,1.0,{"withheld":[{"tool":[1]}]}]]"#;
        assert_eq!(decision_steps("null", w), Err(INVALID.to_string()));
        assert_eq!(decision_steps("null", r#"[["forward"]]"#), Err(INVALID.to_string()));
        assert_eq!(decision_steps("\"fin\"", "[]"), Err(INVALID.to_string()));
        assert_eq!(decision_steps("{}", "null").as_deref(), Ok("[]"));
    }
}
