#![deny(missing_docs)]
//! Analytics behind the dashboard: tool latency, span lineage, and
//! widget-driven charts, and the run Context tab ([`context`]).
//!
//! Everything here is a pure function over rows the dashboard has already
//! loaded, so it runs the same on every backend and is easy to test.

pub mod action_meta;
pub mod actions;
pub mod agentic_quality;
pub mod context;
pub mod delegation;
pub mod eta;
pub mod exec_tree;
pub mod findings;
pub mod group_floor;
pub mod pageviews;
pub mod preview;
pub mod prompt_outcome;
pub mod readcache;
pub mod rollup;
pub mod run_compare;
pub mod run_signals;
pub mod span_tree;
pub mod stuck;
pub mod time_use;

use serde::Serialize;
use std::collections::{BTreeMap, HashMap, HashSet};

/// One recorded tool call (a `cc_telemetry` row with `source_type = 'tool'`).
#[derive(Debug, Clone, PartialEq, serde::Deserialize)]
pub struct ToolCall {
    /// Tool name (`source_name`).
    pub tool: String,
    /// Wall-clock latency of the call in milliseconds.
    pub latency_ms: f64,
    /// Start time as Unix milliseconds.
    pub timestamp_ms: i64,
    /// Whether the call succeeded.
    pub ok: bool,
}

/// Per-tool latency summary.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ToolStats {
    /// Tool name.
    pub tool: String,
    /// Number of calls.
    pub calls: usize,
    /// Calls that failed.
    pub errors: usize,
    /// Mean latency in ms.
    pub mean_ms: f64,
    /// 50th percentile latency in ms.
    pub p50_ms: f64,
    /// 95th percentile latency in ms.
    pub p95_ms: f64,
    /// 99th percentile latency in ms.
    pub p99_ms: f64,
    /// Slowest call in ms.
    pub max_ms: f64,
}

/// Nearest-rank percentile of an already-sorted slice.
fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let rank = ((p / 100.0) * sorted.len() as f64).ceil() as usize;
    sorted[rank.clamp(1, sorted.len()) - 1]
}

fn summarize(tool: &str, calls: &[&ToolCall]) -> ToolStats {
    let mut lat: Vec<f64> = calls.iter().map(|c| c.latency_ms).collect();
    lat.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let mean = if lat.is_empty() { 0.0 } else { lat.iter().sum::<f64>() / lat.len() as f64 };
    ToolStats {
        tool: tool.to_string(),
        calls: calls.len(),
        errors: calls.iter().filter(|c| !c.ok).count(),
        mean_ms: round2(mean),
        p50_ms: round2(percentile(&lat, 50.0)),
        p95_ms: round2(percentile(&lat, 95.0)),
        p99_ms: round2(percentile(&lat, 99.0)),
        max_ms: round2(lat.last().copied().unwrap_or(0.0)),
    }
}

fn round2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

/// Latency summary per tool, busiest tool first.
pub fn tool_latency_stats(calls: &[ToolCall]) -> Vec<ToolStats> {
    let mut by_tool: BTreeMap<&str, Vec<&ToolCall>> = BTreeMap::new();
    for c in calls {
        by_tool.entry(c.tool.as_str()).or_default().push(c);
    }
    let mut stats: Vec<ToolStats> = by_tool.iter().map(|(t, v)| summarize(t, v)).collect();
    stats.sort_by(|a, b| b.calls.cmp(&a.calls).then_with(|| a.tool.cmp(&b.tool)));
    stats
}

/// One point of a latency time series.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SeriesPoint {
    /// Bucket start, Unix milliseconds.
    pub bucket_start_ms: i64,
    /// Tool name.
    pub tool: String,
    /// Calls in this bucket.
    pub calls: usize,
    /// 95th percentile latency in this bucket, ms.
    pub p95_ms: f64,
}

/// Per-tool latency in fixed time buckets, oldest bucket first.
///
/// Returns an empty list when `bucket_ms` is zero.
pub fn latency_series(calls: &[ToolCall], bucket_ms: i64) -> Vec<SeriesPoint> {
    if bucket_ms <= 0 {
        return Vec::new();
    }
    let mut grouped: BTreeMap<(i64, &str), Vec<f64>> = BTreeMap::new();
    for c in calls {
        let bucket = c.timestamp_ms.div_euclid(bucket_ms) * bucket_ms;
        grouped.entry((bucket, c.tool.as_str())).or_default().push(c.latency_ms);
    }
    grouped
        .into_iter()
        .map(|((bucket, tool), mut lat)| {
            lat.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
            SeriesPoint {
                bucket_start_ms: bucket,
                tool: tool.to_string(),
                calls: lat.len(),
                p95_ms: round2(percentile(&lat, 95.0)),
            }
        })
        .collect()
}

/// What a span represents in the agentic hierarchy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpanKind {
    /// A chat session (top level, one per user session).
    ChatSession,
    /// A conversation inside a session.
    Conversation,
    /// A single agent run.
    Run,
    /// One tool call inside a run.
    Tool,
}

/// A span row, with the links needed to rebuild its lineage.
#[derive(Debug, Clone, PartialEq, serde::Deserialize)]
pub struct SpanRecord {
    /// Unique span id.
    pub span_id: String,
    /// Parent span id, or `None` for a root.
    pub parent_id: Option<String>,
    /// Kind of span.
    pub kind: SpanKind,
    /// Human-readable name (agent id, tool name, ...).
    pub name: String,
    /// Start time, Unix milliseconds.
    pub start_ms: i64,
    /// End time, Unix milliseconds, if finished.
    pub end_ms: Option<i64>,
}

/// A span with its children, ready to render as a tree.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct LineageNode {
    /// Span id.
    pub span_id: String,
    /// Kind of span.
    pub kind: SpanKind,
    /// Name of the span.
    pub name: String,
    /// Start time, Unix milliseconds.
    pub start_ms: i64,
    /// Duration in ms, or `None` if still running.
    pub duration_ms: Option<i64>,
    /// Depth in the tree (roots are 0).
    pub depth: usize,
    /// Child spans, ordered by start time.
    pub children: Vec<LineageNode>,
}

/// Build the session → conversation → run → tool tree.
///
/// A span whose parent is missing becomes a root, and cycles are cut so
/// the function always terminates.
pub fn build_lineage(spans: &[SpanRecord]) -> Vec<LineageNode> {
    let known: HashSet<&str> = spans.iter().map(|s| s.span_id.as_str()).collect();
    let mut children: HashMap<&str, Vec<&SpanRecord>> = HashMap::new();
    let mut roots: Vec<&SpanRecord> = Vec::new();
    for s in spans {
        match s.parent_id.as_deref() {
            Some(p) if known.contains(p) && p != s.span_id => {
                children.entry(p).or_default().push(s);
            }
            _ => roots.push(s),
        }
    }
    roots.sort_by_key(|s| s.start_ms);
    let mut visited = HashSet::new();
    let mut out: Vec<LineageNode> = roots
        .into_iter()
        .map(|s| node(s, 0, &children, &mut visited))
        .collect();
    // Spans in a cycle are never reached from a root; each starts its own tree.
    let mut rest: Vec<&SpanRecord> = spans.iter().collect();
    rest.sort_by_key(|s| s.start_ms);
    for s in rest {
        if !visited.contains(s.span_id.as_str()) {
            out.push(node(s, 0, &children, &mut visited));
        }
    }
    out
}

fn node<'a>(
    span: &'a SpanRecord,
    depth: usize,
    children: &HashMap<&str, Vec<&'a SpanRecord>>,
    visited: &mut HashSet<&'a str>,
) -> LineageNode {
    visited.insert(span.span_id.as_str());
    let mut kids: Vec<&SpanRecord> = children
        .get(span.span_id.as_str())
        .map(|v| v.iter().copied().filter(|c| !visited.contains(c.span_id.as_str())).collect())
        .unwrap_or_default();
    kids.sort_by_key(|s| s.start_ms);
    let children = kids.into_iter().map(|c| node(c, depth + 1, children, visited)).collect();
    LineageNode {
        span_id: span.span_id.clone(),
        kind: span.kind,
        name: span.name.clone(),
        start_ms: span.start_ms,
        duration_ms: span.end_ms.map(|e| e - span.start_ms),
        depth,
        children,
    }
}

/// Which calls a chart counts or averages over.
#[derive(Debug, Clone, PartialEq, Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GroupBy {
    /// One point per tool.
    Tool,
    /// One point per time bucket.
    Time {
        /// Bucket width in milliseconds.
        bucket_ms: i64,
    },
}

/// What each chart point measures.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Metric {
    /// Number of calls.
    Calls,
    /// Failed calls.
    Errors,
    /// Mean latency in ms.
    MeanLatency,
    /// 95th percentile latency in ms.
    P95Latency,
}

/// A chart the dashboard widget builder can add.
#[derive(Debug, Clone, PartialEq, Serialize, serde::Deserialize)]
pub struct ChartSpec {
    /// Title shown on the widget.
    pub title: String,
    /// How to group the calls.
    pub group_by: GroupBy,
    /// What to measure per group.
    pub metric: Metric,
}

/// One value on a chart.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ChartPoint {
    /// Group label: tool name, or bucket start in ms as text.
    pub label: String,
    /// Measured value.
    pub value: f64,
}

/// Evaluate a chart spec over tool calls.
pub fn evaluate_chart(spec: &ChartSpec, calls: &[ToolCall]) -> Vec<ChartPoint> {
    let mut groups: BTreeMap<String, Vec<&ToolCall>> = BTreeMap::new();
    match spec.group_by {
        GroupBy::Tool => {
            for c in calls {
                groups.entry(c.tool.clone()).or_default().push(c);
            }
        }
        GroupBy::Time { bucket_ms } if bucket_ms > 0 => {
            for c in calls {
                let b = c.timestamp_ms.div_euclid(bucket_ms) * bucket_ms;
                groups.entry(format!("{b:020}")).or_default().push(c);
            }
        }
        GroupBy::Time { .. } => return Vec::new(),
    }
    groups
        .into_iter()
        .map(|(label, group)| {
            let stats = summarize(&label, &group);
            let value = match spec.metric {
                Metric::Calls => stats.calls as f64,
                Metric::Errors => stats.errors as f64,
                Metric::MeanLatency => stats.mean_ms,
                Metric::P95Latency => stats.p95_ms,
            };
            let label = match spec.group_by {
                GroupBy::Time { .. } => label.trim_start_matches('0').to_string(),
                GroupBy::Tool => label,
            };
            ChartPoint { label: if label.is_empty() { "0".into() } else { label }, value }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(tool: &str, lat: f64, ts: i64, ok: bool) -> ToolCall {
        ToolCall { tool: tool.into(), latency_ms: lat, timestamp_ms: ts, ok }
    }

    #[test]
    fn stats_count_percentiles_and_errors() {
        let calls: Vec<ToolCall> = (1..=100)
            .map(|i| call("search", i as f64, 0, i % 10 != 0))
            .chain([call("read", 5.0, 0, true)])
            .collect();
        let stats = tool_latency_stats(&calls);
        assert_eq!(stats[0].tool, "search");
        assert_eq!(stats[0].calls, 100);
        assert_eq!(stats[0].errors, 10);
        assert_eq!(stats[0].p50_ms, 50.0);
        assert_eq!(stats[0].p95_ms, 95.0);
        assert_eq!(stats[0].max_ms, 100.0);
        assert_eq!(stats[1].tool, "read");
    }

    #[test]
    fn series_buckets_by_time_and_tool() {
        let calls = vec![
            call("a", 10.0, 1_000, true),
            call("a", 30.0, 1_500, true),
            call("a", 99.0, 2_100, true),
        ];
        let series = latency_series(&calls, 1_000);
        assert_eq!(series.len(), 2);
        assert_eq!(series[0].bucket_start_ms, 1_000);
        assert_eq!(series[0].calls, 2);
        assert_eq!(series[1].bucket_start_ms, 2_000);
        assert!(latency_series(&calls, 0).is_empty());
    }

    fn span(id: &str, parent: Option<&str>, kind: SpanKind, start: i64) -> SpanRecord {
        SpanRecord {
            span_id: id.into(),
            parent_id: parent.map(String::from),
            kind,
            name: id.into(),
            start_ms: start,
            end_ms: Some(start + 100),
        }
    }

    #[test]
    fn lineage_nests_session_conversation_run_tool() {
        let spans = vec![
            span("tool1", Some("run1"), SpanKind::Tool, 30),
            span("run1", Some("conv1"), SpanKind::Run, 20),
            span("conv1", Some("sess1"), SpanKind::Conversation, 10),
            span("sess1", None, SpanKind::ChatSession, 0),
        ];
        let tree = build_lineage(&spans);
        assert_eq!(tree.len(), 1);
        let sess = &tree[0];
        assert_eq!(sess.kind, SpanKind::ChatSession);
        let conv = &sess.children[0];
        let run = &conv.children[0];
        assert_eq!(run.depth, 2);
        assert_eq!(run.children[0].kind, SpanKind::Tool);
        assert_eq!(run.children[0].depth, 3);
        assert_eq!(run.children[0].duration_ms, Some(100));
    }

    #[test]
    fn missing_parent_becomes_root_and_cycles_terminate() {
        let spans = vec![
            span("orphan", Some("gone"), SpanKind::Run, 0),
            span("a", Some("b"), SpanKind::Run, 0),
            span("b", Some("a"), SpanKind::Run, 0),
        ];
        let tree = build_lineage(&spans);
        let total: usize = tree.iter().map(count).sum();
        assert_eq!(total, 3);
    }

    fn count(n: &LineageNode) -> usize {
        1 + n.children.iter().map(count).sum::<usize>()
    }

    #[test]
    fn chart_by_tool_and_by_time() {
        let calls = vec![call("a", 10.0, 0, true), call("a", 20.0, 0, false), call("b", 7.0, 0, true)];
        let by_tool = ChartSpec { title: "t".into(), group_by: GroupBy::Tool, metric: Metric::Errors };
        let pts = evaluate_chart(&by_tool, &calls);
        assert_eq!(pts, vec![
            ChartPoint { label: "a".into(), value: 1.0 },
            ChartPoint { label: "b".into(), value: 0.0 },
        ]);

        let by_time = ChartSpec {
            title: "c".into(),
            group_by: GroupBy::Time { bucket_ms: 60_000 },
            metric: Metric::Calls,
        };
        let pts = evaluate_chart(&by_time, &calls);
        assert_eq!(pts.len(), 1);
        assert_eq!(pts[0].value, 3.0);
    }
}
