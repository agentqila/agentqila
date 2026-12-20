//! `repeat`: how often a warning rule speaks again while its condition keeps holding.
//!
//! - `crossing`: when the watched value (the rule's `metric >= threshold` / `>` leaf) first crosses the threshold,
//!   then each time it crosses the next step (`step: "double"`: 2×, 4×, 8× the threshold; `"+N"`: every N above it),
//!   never again at a level already warned about, and at most once per turn (a crossing in a turn that already
//!   warned waits for the next turn). The level reached is remembered per rule and scope instance.
//! - `per_turn`: at most once per turn (the root run's turn: subagent requests belong to the turn that spawned them).
//! - `every_request`: every request the condition holds on (the behaviour before `repeat` existed).
//!
//! A rule that blocks, stops, changes or throttles requests always acts on every match: `repeat` never suppresses
//! those ([`applies`]). `warn`, `notify`, `tag` and `advisor_note` follow the repeat; `audit` is exempt: it records
//! every match, also while the rest of the rule is held back.
//!
//! A host that sends no turn (turn 0) gets no per-turn hold: `per_turn` acts on every request and `crossing` still
//! warns once per level. Rules without `repeat` keep `every_request`, except the built-in spend and turn warnings
//! (`builtin.session_usd`, `builtin.subagent_usd`, `builtin.day_usd`, `builtin.session_turns`), whose default is
//! `crossing` with `double`.
//!
//! The state lives in the engine's bounded tables, in memory: after a proxy restart a crossing already warned about
//! may warn once more (the first request above it), then the levels are tracked again.
use crate::builtin::{self, kind};
use crate::catalogue::{self, ValueType};
use crate::pyfmt::{fixed, g};
use crate::rule::{Action, Cond, Op, Rule};
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// The next level of a `crossing` repeat.
#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub enum Step {
    /// 2×, 4×, 8× ... the threshold.
    #[default]
    Double,
    /// Every `N` above the threshold (`"+N"`, N > 0).
    Add(f64),
}

/// Highest level index tracked (2^62 × the threshold is far past any real value).
const MAX_LEVEL: i64 = 62;

impl Step {
    /// Parses `"double"` or `"+N"` (N a finite number above 0).
    pub fn parse(s: &str) -> Result<Step, String> {
        let s = s.trim();
        if s == "double" {
            return Ok(Step::Double);
        }
        let bad = || format!("step must be \"double\" or \"+<amount>\" (e.g. \"+20\"), got {s:?}");
        let n: f64 = s.strip_prefix('+').ok_or_else(bad)?.trim().parse().map_err(|_| bad())?;
        if !n.is_finite() || n <= 0.0 {
            return Err(format!("a step's amount must be above 0, got {s:?}"));
        }
        Ok(Step::Add(n))
    }
    /// The JSON text: `"double"` or `"+N"`.
    pub fn text(&self) -> String {
        match self {
            Step::Double => "double".into(),
            Step::Add(n) => format!("+{}", g(*n)),
        }
    }
    /// The value of level `n` (0 = the threshold itself). `double` stops at level 62; `+N` levels are not capped
    /// (f64 arithmetic: no overflow), so the next level is always above the value that reached the current one.
    pub fn level_value(&self, t: f64, n: i64) -> f64 {
        match self {
            Step::Double => t * 2f64.powi(n.clamp(0, MAX_LEVEL) as i32),
            Step::Add(a) => t + a * n.max(0) as f64,
        }
    }
    /// The highest level `x` has reached (-1 below the threshold). With `double` and a threshold at or below 0
    /// there is only level 0.
    pub fn level_of(&self, t: f64, x: f64) -> i64 {
        if x.is_nan() || x < t {
            return -1;
        }
        match self {
            Step::Double if t <= 0.0 => 0,
            Step::Double => {
                let mut n = 0;
                while n < MAX_LEVEL && self.level_value(t, n + 1) <= x * (1.0 + 1e-12) {
                    n += 1;
                }
                n
            }
            Step::Add(a) => (((x - t) / a) + 1e-9).floor().clamp(0.0, 9.0e15) as i64,
        }
    }
}

/// How often a warning rule speaks again (see the module docs).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(try_from = "RepeatIn", into = "RepeatJson")]
pub enum Repeat {
    /// On crossing the threshold, then each next step.
    Crossing(Step),
    /// At most once per turn.
    PerTurn,
    /// Every request (no repeat limit).
    EveryRequest,
}

/// The repeat mode names.
pub const MODES: [&str; 3] = ["crossing", "per_turn", "every_request"];

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct RepeatJson {
    mode: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    step: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum RepeatIn {
    Mode(String),
    Full(RepeatJson),
}

impl TryFrom<RepeatIn> for Repeat {
    type Error = String;
    fn try_from(v: RepeatIn) -> Result<Repeat, String> {
        let (mode, step) = match v {
            RepeatIn::Mode(m) => (m, None),
            RepeatIn::Full(j) => (j.mode, j.step),
        };
        match (mode.as_str(), step) {
            ("crossing", s) => Ok(Repeat::Crossing(s.as_deref().map(Step::parse).transpose()?.unwrap_or_default())),
            ("per_turn" | "every_request", Some(_)) => Err(format!("'step' only applies to repeat 'crossing', not '{mode}'")),
            ("per_turn", None) => Ok(Repeat::PerTurn),
            ("every_request", None) => Ok(Repeat::EveryRequest),
            (m, _) => Err(format!("unknown repeat mode '{m}'; expected one of {}", MODES.join(", "))),
        }
    }
}

impl From<Repeat> for RepeatJson {
    fn from(r: Repeat) -> RepeatJson {
        match r {
            Repeat::Crossing(s) => RepeatJson { mode: "crossing".into(), step: Some(s.text()) },
            Repeat::PerTurn => RepeatJson { mode: "per_turn".into(), step: None },
            Repeat::EveryRequest => RepeatJson { mode: "every_request".into(), step: None },
        }
    }
}

impl Repeat {
    /// The mode name.
    pub fn mode(&self) -> &'static str {
        match self {
            Repeat::Crossing(_) => "crossing",
            Repeat::PerTurn => "per_turn",
            Repeat::EveryRequest => "every_request",
        }
    }
    /// The JSON value (`{"mode": ..., "step": ...}`).
    pub fn to_json(&self) -> Value {
        serde_json::to_value(self).unwrap_or(Value::Null)
    }
}

/// The built-in warn kinds whose default repeat is `crossing` / `double` (spend, and turns per session).
pub const CROSSING_KINDS: [usize; 4] = [kind::SESSION_USD, kind::SUBAGENT_USD, kind::DAY_USD, kind::SESSION_TURNS];

/// The built-in rule ids whose default changed from every request to `crossing` / `double`.
pub fn crossing_default_ids() -> Vec<String> {
    CROSSING_KINDS.iter().map(|k| builtin::warn_id(*k)).collect()
}

/// The repeat a rule without `repeat` gets.
pub fn default_for(rule: &Rule) -> Repeat {
    match builtin::parse_id(&rule.id) {
        Some((k, false)) if rule.builtin && CROSSING_KINDS.contains(&k) => Repeat::Crossing(Step::Double),
        _ => Repeat::EveryRequest,
    }
}

/// Never held back: a rule with one of these acts on every match, whatever its `repeat` (a block must stop every
/// request; an edit or throttle is part of the request; a moderation redact changes what is sent).
pub fn never_held(a: &Action) -> bool {
    a.is_block() || a.changes_request() || a.is_throttle() || matches!(a, Action::Redact {})
}

/// Exempt: runs on every match even while the rule's other actions are held back (`audit` is a record of matches).
pub fn exempt(a: &Action) -> bool {
    matches!(a, Action::Audit {})
}

/// Follows `repeat`: held back with the warning (`warn`, `notify`, `tag`, `advisor_note`).
pub fn follows(a: &Action) -> bool {
    !never_held(a) && !exempt(a)
}

/// Whether `repeat` can hold a rule back: never for a rule that blocks, stops, changes or throttles requests.
pub fn applies(rule: &Rule) -> bool {
    !rule.then.iter().any(never_held)
}

/// The repeat the engine uses for a rule.
pub fn effective(rule: &Rule) -> Repeat {
    if !applies(rule) {
        return Repeat::EveryRequest;
    }
    rule.repeat.unwrap_or_else(|| default_for(rule))
}

/// The leaf a `crossing` repeat watches: the condition itself or a child of its top-level `all`, a number metric
/// compared with `>=` or `>` to a number (`null`: a built-in with no level set). (metric, threshold).
pub fn watched(c: &Cond) -> Option<(&str, Option<f64>)> {
    fn leaf(c: &Cond) -> Option<(&str, Option<f64>)> {
        match c {
        Cond::Leaf { metric, op: Op::Ge | Op::Gt, value, .. }
            if catalogue::metric(metric).is_some_and(|d| d.ty == ValueType::Number) =>
        {
            match value {
                Value::Null => Some((metric.as_str(), None)),
                v => v.as_f64().map(|t| (metric.as_str(), Some(t))),
            }
        }
        _ => None,
        }
    }
    match c {
        Cond::All { all } => all.iter().find_map(leaf),
        other => leaf(other),
    }
}

/// A value of `metric` as people read it (`$40.00` for USD metrics).
pub fn show(metric: &str, x: f64) -> String {
    if metric.ends_with("_usd") {
        format!("${}", fixed(x, 2))
    } else {
        g(x)
    }
}

/// What a firing's message says about the repeat: `will warn again at $40.00` (crossing; `level` reached),
/// `warns at most once per turn` (per_turn); none for every_request.
pub fn note(rep: Repeat, metric: &str, t: f64, level: i64) -> Option<String> {
    match rep {
        Repeat::Crossing(step) => {
            let next = step.level_value(t, level.max(0) + 1);
            if matches!(step, Step::Double) && t <= 0.0 {
                return Some("warns once".into());
            }
            Some(format!("will warn again at {}", show(metric, next)))
        }
        Repeat::PerTurn => Some("warns at most once per turn".into()),
        Repeat::EveryRequest => None,
    }
}

/// `msg` with `; <note>` added to its reason (before ` — <how>`).
pub fn with_note(msg: String, note: Option<&str>) -> String {
    let Some(n) = note else { return msg };
    match msg.find(" — ") {
        Some(i) => format!("{}; {n}{}", &msg[..i], &msg[i..]),
        None => format!("{msg}; {n}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn steps_parse_and_print() {
        assert_eq!(Step::parse("double"), Ok(Step::Double));
        assert_eq!(Step::parse("+20"), Ok(Step::Add(20.0)));
        assert_eq!(Step::parse("+2.5").unwrap().text(), "+2.5");
        assert!(Step::parse("+0").is_err());
        assert!(Step::parse("20").is_err());
        assert!(Step::parse("+x").is_err());
    }

    #[test]
    fn levels_double_and_add() {
        let d = Step::Double;
        assert_eq!(d.level_of(20.0, 19.9), -1);
        assert_eq!(d.level_of(20.0, 20.0), 0);
        assert_eq!(d.level_of(20.0, 39.99), 0);
        assert_eq!(d.level_of(20.0, 40.0), 1);
        assert_eq!(d.level_of(20.0, 500.0), 4); // 320 <= 500 < 640
        assert_eq!(d.level_value(20.0, 5), 640.0);
        assert_eq!(d.level_of(0.0, 9.0), 0);
        let a = Step::Add(20.0);
        assert_eq!(a.level_of(20.0, 59.9), 1);
        assert_eq!(a.level_of(20.0, 60.0), 2);
        assert_eq!(a.level_value(20.0, 3), 80.0);
    }

    #[test]
    fn repeat_json_forms() {
        let r: Repeat = serde_json::from_str(r#"{"mode": "crossing"}"#).unwrap();
        assert_eq!(r, Repeat::Crossing(Step::Double));
        let r: Repeat = serde_json::from_str(r#""per_turn""#).unwrap();
        assert_eq!(r, Repeat::PerTurn);
        let r: Repeat = serde_json::from_str(r#"{"mode": "crossing", "step": "+5"}"#).unwrap();
        assert_eq!(serde_json::to_string(&r).unwrap(), r#"{"mode":"crossing","step":"+5"}"#);
        assert!(serde_json::from_str::<Repeat>(r#"{"mode": "per_turn", "step": "double"}"#).is_err());
        assert!(serde_json::from_str::<Repeat>(r#"{"mode": "sometimes"}"#).is_err());
        assert!(serde_json::from_str::<Repeat>(r#"{"mode": "crossing", "every": 2}"#).is_err());
    }

    #[test]
    fn notes_go_before_the_how() {
        let m = with_note("P: reason — how".into(), Some("will warn again at $40.00"));
        assert_eq!(m, "P: reason; will warn again at $40.00 — how");
        assert_eq!(note(Repeat::Crossing(Step::Double), "session.cost_usd", 20.0, 0).unwrap(), "will warn again at $40.00");
        assert_eq!(note(Repeat::Crossing(Step::Add(5.0)), "session.turns", 200.0, 1).unwrap(), "will warn again at 210");
    }
}
