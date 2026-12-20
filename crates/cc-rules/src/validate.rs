//! Loading and validating rule sets. All errors are collected, not just the first.
use crate::catalogue::{self, ValueType};
use crate::condition::compile_regex;
use crate::repeat::{self, Repeat, Step};
use crate::rule::{Action, Cond, Op, Re, Rule, Scope, Trigger, ACTION_NAMES, OP_NAMES};
use serde::Serialize;
use serde_json::Value;
use std::collections::HashSet;

/// Most rules in one set.
pub const MAX_RULES: usize = 200;
/// Deepest nesting of all/any/not groups.
pub const MAX_DEPTH: usize = 8;
/// Longest `matches` pattern.
pub const MAX_REGEX_LEN: usize = 256;
/// Longest `add_note` text.
pub const MAX_NOTE_CHARS: usize = 500;
/// Longest wait of any throttle action.
pub const MAX_WAIT_S: u32 = 60;

/// One validation problem.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RuleError {
    /// The rule's id (`#<index>` if it has none).
    pub rule_id: String,
    /// JSON-pointer-like path, e.g. `when.all[1].metric`; empty for the rule or set as a whole.
    pub field: String,
    /// What is wrong.
    pub message: String,
}

/// A validated rule set.
#[derive(Debug, Clone, PartialEq)]
pub struct RuleSet {
    /// The rules in file order, regexes compiled.
    pub rules: Vec<Rule>,
}

struct Errs<'a> {
    id: &'a str,
    out: &'a mut Vec<RuleError>,
}

impl Errs<'_> {
    fn add(&mut self, field: impl Into<String>, message: impl Into<String>) {
        self.out.push(RuleError { rule_id: self.id.to_string(), field: field.into(), message: message.into() });
    }
}

/// Parses and validates a rule set (a JSON array of rules, or `{"rules": [...]}`).
pub fn load(json: &str) -> Result<RuleSet, Vec<RuleError>> {
    let mut errs: Vec<RuleError> = Vec::new();
    let top: Value = serde_json::from_str(json).map_err(|e| {
        vec![RuleError { rule_id: String::new(), field: String::new(), message: format!("invalid JSON: {e}") }]
    })?;
    let items = match &top {
        Value::Array(a) => a.as_slice(),
        Value::Object(o) => match o.get("rules").and_then(Value::as_array) {
            Some(a) => a.as_slice(),
            None => {
                return Err(vec![RuleError {
                    rule_id: String::new(),
                    field: "rules".into(),
                    message: "expected an array of rules or {\"rules\": [...]}".into(),
                }])
            }
        },
        _ => {
            return Err(vec![RuleError {
                rule_id: String::new(),
                field: String::new(),
                message: "expected an array of rules".into(),
            }])
        }
    };
    if items.len() > MAX_RULES {
        errs.push(RuleError {
            rule_id: String::new(),
            field: String::new(),
            message: format!("too many rules: {} (max {MAX_RULES})", items.len()),
        });
    }
    let mut rules = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for (i, raw) in items.iter().enumerate() {
        let id = raw.get("id").and_then(Value::as_str).map(str::to_string).unwrap_or_else(|| format!("#{i}"));
        let dup = raw.get("id").and_then(Value::as_str).is_some() && !seen.insert(id.clone());
        if dup {
            errs.push(RuleError { rule_id: id.clone(), field: "id".into(), message: format!("duplicate rule id '{id}'") });
        }
        let start = errs.len();
        // Shape checks always run: serde would also accept sequences for structs.
        raw_diagnostics(raw, &mut Errs { id: &id, out: &mut errs });
        match serde_json::from_value::<Rule>(raw.clone()) {
            Ok(mut rule) => {
                check_rule(&mut rule, &mut Errs { id: &id, out: &mut errs });
                if errs.len() == start && !dup {
                    rules.push(rule);
                }
            }
            Err(err) => {
                errs.push(RuleError { rule_id: id, field: String::new(), message: format!("parse error: {err}") });
            }
        }
        // The raw pass and the semantic pass can report the same problem.
        let mut kept: Vec<RuleError> = Vec::new();
        for e in errs.drain(start..) {
            if !kept.contains(&e) {
                kept.push(e);
            }
        }
        errs.extend(kept);
    }
    if errs.is_empty() {
        Ok(RuleSet { rules })
    } else {
        Err(errs)
    }
}

const RULE_KEYS: [&str; 15] = [
    "id", "name", "enabled", "mode", "on", "scope", "filters", "when", "then", "cooldown_s", "once", "repeat", "priority", "builtin",
    "version",
];

fn raw_diagnostics(raw: &Value, e: &mut Errs) {
    let Some(obj) = raw.as_object() else {
        e.add("", "a rule must be a JSON object");
        return;
    };
    for key in obj.keys() {
        if !RULE_KEYS.contains(&key.as_str()) {
            e.add(key, format!("unknown field '{key}'"));
        }
    }
    for key in ["id", "name"] {
        if obj.get(key).is_some_and(|v| !v.is_string()) {
            e.add(key, format!("'{key}' must be a string"));
        }
    }
    for key in ["enabled", "once", "builtin"] {
        if obj.get(key).is_some_and(|v| !v.is_boolean()) {
            e.add(key, format!("'{key}' must be true or false"));
        }
    }
    for key in ["cooldown_s", "version"] {
        if obj.get(key).is_some_and(|v| v.as_u64().and_then(|n| u32::try_from(n).ok()).is_none()) {
            e.add(key, format!("'{key}' must be a non-negative integer"));
        }
    }
    if let Some(v) = obj.get("repeat") {
        if let Err(err) = serde_json::from_value::<Repeat>(v.clone()) {
            e.add("repeat", format!("bad repeat {v}: {err}"));
        }
    }
    if obj.get("priority").is_some_and(|v| v.as_i64().and_then(|n| i32::try_from(n).ok()).is_none()) {
        e.add("priority", "'priority' must be an integer");
    }
    if let Some(f) = obj.get("filters") {
        match f.as_object() {
            None => e.add("filters", "'filters' must be an object"),
            Some(fo) => {
                for (k, v) in fo {
                    if !["client", "model", "subagent_type"].contains(&k.as_str()) {
                        e.add(format!("filters.{k}"), format!("unknown filter '{k}'"));
                    } else if !v.as_array().is_some_and(|a| a.iter().all(Value::is_string)) {
                        e.add(format!("filters.{k}"), format!("'{k}' must be an array of strings"));
                    }
                }
            }
        }
    }
    for (key, names) in [
        ("on", Trigger::ALL.map(Trigger::as_str).to_vec()),
        ("scope", Scope::ALL.map(Scope::as_str).to_vec()),
        ("mode", vec!["enforce", "shadow"]),
    ] {
        if let Some(v) = obj.get(key) {
            if !v.as_str().is_some_and(|s| names.contains(&s)) {
                e.add(key, format!("unknown {key} {v}; expected one of {}", names.join(", ")));
            }
        }
    }
    if !obj.contains_key("on") {
        e.add("on", "missing trigger 'on'");
    }
    match obj.get("then") {
        None => e.add("then", "missing 'then'"),
        Some(Value::Array(actions)) => {
            for (i, a) in actions.iter().enumerate() {
                match a.get("action").and_then(Value::as_str) {
                    None => e.add(format!("then[{i}].action"), "missing action name"),
                    Some(n) if !ACTION_NAMES.contains(&n) => e.add(format!("then[{i}].action"), format!("unknown action '{n}'")),
                    Some(n) => {
                        if let Err(err) = serde_json::from_value::<Action>(a.clone()) {
                            e.add(format!("then[{i}]"), format!("bad parameters for '{n}': {err}"));
                        }
                    }
                }
            }
        }
        Some(_) => e.add("then", "'then' must be an array"),
    }
    match obj.get("when") {
        None => e.add("when", "missing 'when'"),
        Some(w) => raw_cond(w, "when", e),
    }
}

fn raw_cond(v: &Value, path: &str, e: &mut Errs) {
    let Some(o) = v.as_object() else {
        e.add(path, "a condition must be an object");
        return;
    };
    let groups: Vec<&str> = ["all", "any", "not"].into_iter().filter(|k| o.contains_key(*k)).collect();
    let is_leaf = ["metric", "op", "value"].iter().any(|k| o.contains_key(*k));
    if groups.len() + usize::from(is_leaf) != 1 {
        e.add(path, "a condition must have exactly one of all, any, not or metric/op/value");
        return;
    }
    let allowed: &[&str] = match groups.first() {
        Some(&"all") => &["all"],
        Some(&"any") => &["any"],
        Some(_) => &["not"],
        None => &["metric", "op", "value"],
    };
    for k in o.keys() {
        if !allowed.contains(&k.as_str()) {
            e.add(format!("{path}.{k}"), format!("unknown key '{k}' in condition"));
        }
    }
    match groups.first().copied() {
        Some("not") => raw_cond(&o["not"], &format!("{path}.not"), e),
        Some(key) => match o[key].as_array() {
            Some(items) => items.iter().enumerate().for_each(|(i, c)| raw_cond(c, &format!("{path}.{key}[{i}]"), e)),
            None => e.add(format!("{path}.{key}"), format!("'{key}' must be an array")),
        },
        None => {
            for k in ["metric", "op", "value"] {
                if !o.contains_key(k) {
                    e.add(format!("{path}.{k}"), format!("missing '{k}'"));
                }
            }
            if let Some(m) = o.get("metric") {
                match m.as_str() {
                    None => e.add(format!("{path}.metric"), "metric must be a string"),
                    Some(m) if catalogue::metric(m).is_none() => e.add(format!("{path}.metric"), format!("unknown metric '{m}'")),
                    _ => {}
                }
            }
            if let Some(op) = o.get("op") {
                if !op.as_str().is_some_and(|s| OP_NAMES.contains(&s)) {
                    e.add(format!("{path}.op"), format!("unknown operator {op}; expected one of {}", OP_NAMES.join(", ")));
                }
            }
        }
    }
}

fn check_rule(rule: &mut Rule, e: &mut Errs) {
    if rule.id.trim().is_empty() || rule.id.len() > 128 {
        e.add("id", "id must be 1-128 characters");
    }
    // a user rule's findings and events carry its id as their kind: the built-in kinds stay unambiguous
    if crate::builtin::KINDS.contains(&rule.id.as_str()) || rule.id == "stopped" {
        e.add("id", format!("'{}' is reserved: it names a built-in guard check", rule.id));
    }
    rule.builtin = rule.id.starts_with("builtin.");
    if rule.then.is_empty() {
        e.add("then", "a rule needs at least one action");
    }
    let trigger = rule.on;
    check_cond(&mut rule.when, "when", 0, trigger, e);
    let moderation = crate::moderation::is_moderation_id(&rule.id);
    if !moderation && crate::condition::metrics_used(&rule.when).iter().any(|m| m.starts_with("moderation.")) {
        e.add("when", "moderation metrics are read by the built-in moderation rules only; edit builtin.moderation.<category>");
    }
    let quota_fact = |m: &&str| *m == crate::builtin::QUOTA_RPM_METRIC || *m == crate::builtin::QUOTA_STREAMS_METRIC;
    if rule.id != crate::builtin::QUOTA_ID && crate::condition::metrics_used(&rule.when).iter().any(quota_fact) {
        e.add("when", "the workspace quota facts are read by the built-in quota rule only; edit builtin.workspace_quota");
    }
    check_repeat(rule, e);
    for (i, a) in rule.then.iter().enumerate() {
        if !moderation && matches!(a, Action::Redact {}) {
            e.add(format!("then[{i}].action"), "'redact' acts on moderation matches; use it in a builtin.moderation.<category> rule");
        }
        check_action(a, i, trigger, e);
        if trigger == Trigger::Tick && rule.scope == Scope::Request && a.is_block() {
            e.add(
                format!("then[{i}].action"),
                format!("'{}' on a tick rule with scope 'request' can never apply (a tick has no request); use scope session, subagent, day or global", a.name()),
            );
        }
    }
}

fn check_repeat(rule: &Rule, e: &mut Errs) {
    if rule.scope == Scope::Request && matches!(rule.repeat, Some(Repeat::Crossing(_) | Repeat::PerTurn)) {
        e.add(
            "repeat",
            "repeat 'crossing' and 'per_turn' need a scope that outlives one request (session, subagent, day or global); \
with scope 'request' every request is a new scope instance, so use every_request",
        );
        return;
    }
    match rule.repeat {
        Some(Repeat::Crossing(step)) => match repeat::watched(&rule.when) {
            None => e.add(
                "repeat",
                "repeat 'crossing' watches a number metric compared with >= or > to a number (the condition itself or one \
of its top-level 'all' items), and this condition has none; use per_turn or every_request",
            ),
            Some((_, Some(t))) if step == Step::Double && t <= 0.0 => {
                e.add("repeat.step", "step 'double' needs a threshold above 0; use a fixed step such as \"+5\"")
            }
            _ => {}
        },
        Some(Repeat::PerTurn) if rule.on == Trigger::Tick && !matches!(rule.scope, Scope::Session | Scope::Subagent) => e.add(
            "repeat",
            "per_turn on a tick rule needs scope session or subagent (a tick knows the turn only of a session)",
        ),
        _ => {}
    }
}

fn check_cond(c: &mut Cond, path: &str, depth: usize, trigger: Trigger, e: &mut Errs) {
    let key = if matches!(c, Cond::All { .. }) { "all" } else { "any" };
    match c {
        Cond::All { all: kids } | Cond::Any { any: kids } => {
            if depth + 1 > MAX_DEPTH {
                e.add(path, format!("conditions are nested deeper than {MAX_DEPTH}"));
                return;
            }
            if kids.is_empty() {
                e.add(format!("{path}.{key}"), "group must not be empty");
            }
            for (i, k) in kids.iter_mut().enumerate() {
                check_cond(k, &format!("{path}.{key}[{i}]"), depth + 1, trigger, e);
            }
        }
        Cond::Not { not } => {
            if depth + 1 > MAX_DEPTH {
                e.add(path, format!("conditions are nested deeper than {MAX_DEPTH}"));
                return;
            }
            check_cond(not, &format!("{path}.not"), depth + 1, trigger, e);
        }
        Cond::Leaf { metric, op, value, re } => {
            let Some(def) = catalogue::metric(metric) else {
                e.add(format!("{path}.metric"), format!("unknown metric '{metric}'"));
                return;
            };
            if !def.triggers.contains(&trigger) {
                e.add(format!("{path}.metric"), format!("metric '{metric}' is not available on trigger '{}'", trigger.as_str()));
            }
            if !catalogue::ops_for(def.ty).contains(op) {
                e.add(format!("{path}.op"), format!("operator '{}' does not apply to {} metric '{metric}'", op.as_str(), def.ty.as_str()));
                return;
            }
            let fits = |v: &Value| match def.ty {
                ValueType::Number => v.is_number(),
                ValueType::String => v.is_string(),
                ValueType::Bool => v.is_boolean(),
            };
            if *op == Op::In {
                match value.as_array() {
                    Some(items) if !items.is_empty() && items.iter().all(fits) => {}
                    _ => e.add(format!("{path}.value"), format!("'in' needs a non-empty array of {} values", def.ty.as_str())),
                }
            } else if !fits(value) && !(value.is_null() && *op == Op::Ge && e.id.starts_with("builtin.")) {
                // (a built-in's `>= null` is its "no level set" marker: never true)
                e.add(format!("{path}.value"), format!("value must be a {} for metric '{metric}'", def.ty.as_str()));
            } else if *op == Op::Matches {
                let pattern = value.as_str().unwrap_or_default();
                if pattern.chars().count() > MAX_REGEX_LEN {
                    e.add(format!("{path}.value"), format!("regex is longer than {MAX_REGEX_LEN} characters"));
                } else {
                    match compile_regex(pattern) {
                        Ok(r) => *re = Some(Re(r)),
                        Err(err) => e.add(format!("{path}.value"), format!("invalid regex: {err}")),
                    }
                }
            }
        }
    }
}

fn check_action(a: &Action, i: usize, trigger: Trigger, e: &mut Errs) {
    let p = format!("then[{i}]");
    if (a.changes_request() || a.is_throttle()) && trigger != Trigger::BeforeRequest {
        e.add(
            format!("{p}.action"),
            format!("'{}' changes or delays the request and is only allowed on before_request", a.name()),
        );
    }
    let mut need = |ok: bool, field: &str, msg: &str| {
        if !ok {
            e.add(format!("{p}.{field}"), msg);
        }
    };
    match a {
        Action::SwitchModel { to } => need(!to.trim().is_empty(), "to", "model name must not be empty"),
        Action::CapMaxTokens { max } => need(*max >= 1, "max", "max must be at least 1"),
        Action::SetEffort { effort } => need(!effort.trim().is_empty(), "effort", "effort must not be empty"),
        Action::CompressMore { level } => need((1..=3).contains(level), "level", "level must be 1, 2 or 3"),
        Action::AddNote { text } => {
            need(!text.trim().is_empty(), "text", "note must not be empty");
            need(text.chars().count() <= MAX_NOTE_CHARS, "text", "note is longer than 500 characters");
        }
        Action::Notify { channel, .. } => need(!channel.trim().is_empty(), "channel", "channel must not be empty"),
        Action::Delay { seconds } => need((1..=MAX_WAIT_S).contains(seconds), "seconds", "seconds must be 1-60"),
        Action::RateLimit { per_min, max_wait_s, .. } => {
            need(*per_min >= 1, "per_min", "per_min must be at least 1");
            need(*max_wait_s <= MAX_WAIT_S, "max_wait_s", "max_wait_s must be at most 60");
        }
        Action::MaxConcurrentSubagents { n, max_wait_s, .. } => {
            need(*n >= 1, "n", "n must be at least 1");
            need(*max_wait_s <= MAX_WAIT_S, "max_wait_s", "max_wait_s must be at most 60");
        }
        Action::Tag { label } => need(!label.trim().is_empty() && label.chars().count() <= 100, "label", "label must be 1-100 characters"),
        Action::AdvisorNote { text } => need(!text.trim().is_empty(), "text", "note must not be empty"),
        _ => {}
    }
}
