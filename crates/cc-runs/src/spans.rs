//! Tool-span classification and lifecycle of the proxy's legacy span tracker (`demo/cc_runs.RunTracker`).
//!
//! A tool span opens when the proxy first sees a `tool_use` and closes when its `tool_result` arrives. The
//! span starts when the model issued the call (`mark_issued`) when that is known. Timestamps come from the
//! caller (wall seconds and a monotonic nanosecond counter), so the host's clock is used and tests inject one.
//! Arithmetic matches the Python it replaced bit for bit (parity golden, plan M13).

use serde_json::Value;
use std::collections::{HashMap, HashSet};

/// Claude Code starts sub-agents through these tool names; their spans have source type "agent".
pub const SUBAGENT_TOOLS: [&str; 2] = ["Task", "Agent"];
/// A tracked map that grows past this many entries is cleared (the Python `_trim`).
pub const MAX_TRACKED: usize = 10_000;

/// (display name, source type) of a tool_use from its parts. Empty strings count as absent. A sub-agent is
/// named by `subagent_type`, else `description`, else the tool name.
pub fn classify_parts<'a>(name: Option<&'a str>, subagent_type: Option<&'a str>, description: Option<&'a str>) -> (String, &'static str) {
    let name = name.unwrap_or("tool");
    if SUBAGENT_TOOLS.contains(&name) {
        let pick = |v: Option<&'a str>| v.filter(|s| !s.is_empty());
        let label = pick(subagent_type).or(pick(description)).unwrap_or(name);
        return (label.to_string(), "agent");
    }
    (name.to_string(), "tool")
}

/// (display name, source type) of a tool_use block. Non-string fields count as absent.
pub fn classify(block: &Value) -> (String, &'static str) {
    let inp = block.get("input");
    let field = |k: &str| inp.and_then(|i| i.get(k)).and_then(Value::as_str);
    classify_parts(block.get("name").and_then(Value::as_str), field("subagent_type"), field("description"))
}

/// An open tool span.
#[derive(Debug, Clone, PartialEq)]
pub struct OpenSpan {
    /// Span id.
    pub span_id: String,
    /// Display name.
    pub name: String,
    /// "tool" or "agent".
    pub source: String,
    /// Parent run span id.
    pub run: String,
    /// Start, wall seconds.
    pub start: f64,
}

/// A closed tool span: what the summary row carries.
#[derive(Debug, Clone, PartialEq)]
pub struct ClosedSpan {
    /// Span id.
    pub span_id: String,
    /// Display name.
    pub name: String,
    /// Start, wall seconds.
    pub start: f64,
    /// Elapsed seconds: issue-to-result when the issue time is known, else since the span start.
    pub elapsed: f64,
}

fn trim<K, V>(m: &mut HashMap<K, V>) {
    if m.len() > MAX_TRACKED {
        m.clear();
    }
}

/// Open, issued and closed tool spans, keyed by tool_use id.
#[derive(Debug, Default)]
pub struct SpanBook {
    open: HashMap<String, OpenSpan>,
    done: HashSet<String>,
    issued: HashMap<String, i64>,
    // TODO: `names` and `sources` are never trimmed (unbounded, as in the Python tracker this replaced; kept
    // for parity). Bound them together with the open map in a later change.
    names: HashMap<String, String>,
    sources: HashMap<String, String>,
}

impl SpanBook {
    /// An empty book.
    pub fn new() -> Self {
        Self::default()
    }

    /// True when the id is open or already closed (it must not open again).
    pub fn known(&self, tool_use_id: &str) -> bool {
        self.open.contains_key(tool_use_id) || self.done.contains(tool_use_id)
    }

    /// Record `now_ns` as the issue time of a tool_use; the first mark wins. Empty ids are ignored.
    pub fn mark_issued(&mut self, tool_use_id: &str, now_ns: i64) {
        if tool_use_id.is_empty() {
            return;
        }
        self.issued.entry(tool_use_id.to_string()).or_insert(now_ns);
        trim(&mut self.issued);
    }

    /// Open a span (no-op returning None for an empty or known id). Returns its start: the issue time mapped
    /// to wall seconds when known, else `now`.
    #[allow(clippy::too_many_arguments)]
    pub fn open(&mut self, tool_use_id: &str, span_id: &str, name: &str, source: &str, run: &str, now: f64,
                now_ns: i64) -> Option<f64> {
        if tool_use_id.is_empty() || self.known(tool_use_id) {
            return None;
        }
        let start = match self.issued.get(tool_use_id) {
            Some(&i) => now - now_ns.saturating_sub(i) as f64 / 1e9,
            None => now,
        };
        self.open.insert(tool_use_id.to_string(), OpenSpan {
            span_id: span_id.to_string(), name: name.to_string(), source: source.to_string(),
            run: run.to_string(), start,
        });
        trim(&mut self.open);
        self.names.insert(tool_use_id.to_string(), name.to_string());
        self.sources.insert(tool_use_id.to_string(), source.to_string());
        Some(start)
    }

    /// Display name of a tool_use ("tool" when unknown).
    pub fn tool_name(&self, tool_use_id: &str) -> &str {
        self.names.get(tool_use_id).map(String::as_str).unwrap_or("tool")
    }

    /// Source type of a tool_use ("tool" when unknown).
    pub fn tool_source(&self, tool_use_id: &str) -> &str {
        self.sources.get(tool_use_id).map(String::as_str).unwrap_or("tool")
    }

    /// Span id of an open tool_use.
    pub fn result_span(&self, tool_use_id: &str) -> Option<&str> {
        self.open.get(tool_use_id).map(|s| s.span_id.as_str())
    }

    /// Issue-to-now in milliseconds, None when the issue time is not known.
    pub fn tool_duration_ms(&self, tool_use_id: &str, now_ns: i64) -> Option<f64> {
        self.issued.get(tool_use_id).map(|&i| now_ns.saturating_sub(i) as f64 / 1_000_000.0)
    }

    /// Close the span when its result arrives. Unknown or already closed ids return None (the issue time is
    /// still forgotten).
    pub fn finish_result(&mut self, tool_use_id: &str, now: f64, now_ns: i64) -> Option<ClosedSpan> {
        let duration_ms = self.tool_duration_ms(tool_use_id, now_ns);
        self.issued.remove(tool_use_id);
        let info = self.open.remove(tool_use_id)?;
        self.done.insert(tool_use_id.to_string());
        if self.done.len() > MAX_TRACKED {
            self.done.clear();
        }
        let elapsed = match duration_ms {
            Some(ms) => ms / 1000.0,
            None => now - info.start,
        };
        Some(ClosedSpan { span_id: info.span_id, name: info.name, start: info.start, elapsed })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn spans_classify_subagent_type_description_and_plain() {
        let b = json!({"name": "Task", "input": {"subagent_type": "reviewer", "description": "d"}});
        assert_eq!(classify(&b), ("reviewer".into(), "agent"));
        assert_eq!(classify(&json!({"name": "Agent", "input": {"description": "explore"}})), ("explore".into(), "agent"));
        assert_eq!(classify(&json!({"name": "Agent", "input": {"subagent_type": ""}})), ("Agent".into(), "agent"));
        assert_eq!(classify(&json!({"name": "Task"})), ("Task".into(), "agent"));
        assert_eq!(classify(&json!({"name": "Bash", "input": {"subagent_type": "x"}})), ("Bash".into(), "tool"));
        assert_eq!(classify(&json!({"input": {}})), ("tool".into(), "tool"));
        assert_eq!(classify(&json!({"name": "task"})), ("task".into(), "tool"));
    }

    #[test]
    fn spans_book_open_close_with_error_and_duration() {
        let mut b = SpanBook::new();
        b.mark_issued("t1", 1_000_000_000);
        b.mark_issued("t1", 2_000_000_000); // first mark wins
        let start = b.open("t1", "s1", "Bash", "tool", "r", 100.0, 1_500_000_000).unwrap();
        assert_eq!(start, 99.5);
        assert!(b.open("t1", "s2", "Bash", "tool", "r", 100.0, 0).is_none());
        assert_eq!(b.result_span("t1"), Some("s1"));
        assert_eq!(b.tool_duration_ms("t1", 1_250_000_000), Some(250.0));
        let c = b.finish_result("t1", 101.0, 1_750_000_000).unwrap();
        assert_eq!((c.span_id.as_str(), c.start, c.elapsed), ("s1", 99.5, 0.75));
        assert!(b.finish_result("t1", 102.0, 0).is_none()); // duplicate close
        assert!(b.known("t1") && b.open("t1", "s3", "Bash", "tool", "r", 1.0, 0).is_none());
        assert_eq!((b.tool_name("t1"), b.tool_source("t1")), ("Bash", "tool"));
    }

    #[test]
    fn spans_book_extreme_clock_values_do_not_panic() {
        let mut b = SpanBook::new();
        b.mark_issued("x", i64::MIN);
        assert!(b.tool_duration_ms("x", i64::MAX).unwrap().is_finite());
        assert!(b.open("x", "s", "n", "tool", "r", 0.0, i64::MAX).unwrap().is_finite());
        assert!(b.finish_result("x", 0.0, i64::MAX).unwrap().elapsed.is_finite());
        b.mark_issued("y", i64::MAX);
        assert!(b.tool_duration_ms("y", i64::MIN).unwrap().is_finite());
    }

    #[test]
    fn spans_book_unknown_id_ignored_and_unissued_elapsed() {
        let mut b = SpanBook::new();
        b.mark_issued("ghost", 5);
        assert!(b.finish_result("ghost", 1.0, 10).is_none());
        assert_eq!(b.tool_duration_ms("ghost", 10), None); // issue time forgotten
        assert_eq!((b.tool_name("zz"), b.tool_source("zz"), b.result_span("zz")), ("tool", "tool", None));
        b.open("a", "sa", "reviewer", "agent", "r", 10.0, 0).unwrap();
        let c = b.finish_result("a", 12.5, 0).unwrap();
        assert_eq!((c.start, c.elapsed), (10.0, 2.5));
        assert_eq!(b.tool_source("a"), "agent");
    }
}
