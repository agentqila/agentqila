//! Condition evaluation. Never panics: a missing metric or a type mismatch makes a leaf false.
use crate::rule::{Cond, Op, Re};
use regex::{Regex, RegexBuilder};
use serde_json::{Map, Value};
use std::collections::HashMap;

/// Supplies metric values for one event.
pub trait MetricSource {
    /// The current value of a metric, or `None` if unknown for this event.
    fn get(&self, metric: &str) -> Option<Value>;
}

impl MetricSource for Map<String, Value> {
    fn get(&self, metric: &str) -> Option<Value> {
        Map::get(self, metric).cloned()
    }
}

impl MetricSource for HashMap<String, Value> {
    fn get(&self, metric: &str) -> Option<Value> {
        HashMap::get(self, metric).cloned()
    }
}

/// Compiles a `matches` pattern with the engine's size limit.
pub fn compile_regex(pattern: &str) -> Result<Regex, String> {
    RegexBuilder::new(pattern).size_limit(1 << 20).build().map_err(|e| e.to_string())
}

/// Evaluates a condition with three-valued logic: a missing metric is unknown, `not` of unknown
/// is unknown, and an unknown result at the top level counts as false (fail open).
pub fn eval(cond: &Cond, src: &dyn MetricSource) -> bool {
    tri(cond, src).unwrap_or(false)
}

fn tri(cond: &Cond, src: &dyn MetricSource) -> Option<bool> {
    match cond {
        Cond::All { all } => {
            let mut unknown = false;
            for c in all {
                match tri(c, src) {
                    Some(false) => return Some(false),
                    None => unknown = true,
                    Some(true) => {}
                }
            }
            if unknown {
                None
            } else {
                Some(true)
            }
        }
        Cond::Any { any } => {
            let mut unknown = false;
            for c in any {
                match tri(c, src) {
                    Some(true) => return Some(true),
                    None => unknown = true,
                    Some(false) => {}
                }
            }
            if unknown {
                None
            } else {
                Some(false)
            }
        }
        Cond::Not { not } => tri(not, src).map(|b| !b),
        Cond::Leaf { metric, op, value, re } => src.get(metric).map(|actual| compare(*op, &actual, value, re.as_ref())),
    }
}

/// The metric names a condition reads, in order of appearance (duplicates removed).
pub fn metrics_used(cond: &Cond) -> Vec<&str> {
    fn walk<'a>(c: &'a Cond, out: &mut Vec<&'a str>) {
        match c {
            Cond::All { all: v } | Cond::Any { any: v } => v.iter().for_each(|c| walk(c, out)),
            Cond::Not { not } => walk(not, out),
            Cond::Leaf { metric, .. } => {
                if !out.contains(&metric.as_str()) {
                    out.push(metric);
                }
            }
        }
    }
    let mut out = Vec::new();
    walk(cond, &mut out);
    out
}

fn same_kind(a: &Value, b: &Value) -> bool {
    matches!(
        (a, b),
        (Value::Number(_), Value::Number(_)) | (Value::String(_), Value::String(_)) | (Value::Bool(_), Value::Bool(_))
    )
}

fn equal(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => x.as_f64() == y.as_f64(),
        (Value::String(x), Value::String(y)) => x == y,
        (Value::Bool(x), Value::Bool(y)) => x == y,
        _ => false,
    }
}

fn compare(op: Op, actual: &Value, expected: &Value, re: Option<&Re>) -> bool {
    let nums = || Some((actual.as_f64()?, expected.as_f64()?));
    match op {
        Op::Gt => nums().is_some_and(|(a, b)| a > b),
        Op::Ge => nums().is_some_and(|(a, b)| a >= b),
        Op::Lt => nums().is_some_and(|(a, b)| a < b),
        Op::Le => nums().is_some_and(|(a, b)| a <= b),
        Op::Eq => equal(actual, expected),
        Op::Ne => same_kind(actual, expected) && !equal(actual, expected),
        Op::In => expected.as_array().is_some_and(|items| items.iter().any(|i| equal(actual, i))),
        Op::StartsWith => match (actual.as_str(), expected.as_str()) {
            (Some(a), Some(b)) => a.starts_with(b),
            _ => false,
        },
        Op::Contains => match (actual.as_str(), expected.as_str()) {
            (Some(a), Some(b)) => a.contains(b),
            _ => false,
        },
        Op::Matches => {
            let Some(text) = actual.as_str() else { return false };
            match re {
                Some(r) => r.0.is_match(text),
                None => expected
                    .as_str()
                    .and_then(|p| compile_regex(p).ok())
                    .is_some_and(|r| r.is_match(text)),
            }
        }
    }
}
