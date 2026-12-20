//! Compare two runs: the one place that decides what differs, by how much, and which side is better.
//!
//! Python reads both runs (each through the caller's access checks) and hands over plain facts; this module decides
//! everything the page shows: the headline rows and their deltas, the pipeline stages side by side, the span lists
//! aligned by order with the differences named, and the text diff of the conversation. The page only draws it.
//!
//! Decisions (docs/superpowers/specs/2026-11-21-compare-runs.md):
//!
//! - Every numeric row has a polarity: lower is better (cost, duration, cache misses, warnings, blocks, errors),
//!   higher is better (tokens saved, cache hits, quality score) or neutral (tokens in/out, requests: a different
//!   size is not better or worse). `better` is `a`, `b`, `same` or `none` (neutral, or a figure one side lacks).
//! - A figure missing on a side is `null` and never zero: the delta is then `n/a`.
//! - Spans are aligned by position, not by id (two runs share no ids). A pair differs when the kind, name or status
//!   differs, or the duration differs by more than [`SLOW_RATIO`] and [`SLOW_MIN_MS`], or the tokens differ.
//! - Conversation text is compared only when the caller says it may be shown (`content.visible`). Otherwise the
//!   answer carries the caller's sentence and no text at all.
//!
//! No content is read here unless the caller passed it in `content_turns`.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// The binding surface version the Python side checks.
pub const COMPARE_CONTRACT: u32 = 1;
/// Spans compared per run; the rest are counted, not listed.
pub const MAX_SPANS: usize = 400;
/// Lines of conversation text compared per side.
pub const MAX_TEXT_LINES: usize = 300;
/// A duration pair differs when the slower is this many times the faster ...
pub const SLOW_RATIO: f64 = 1.5;
/// ... and the gap is at least this many milliseconds.
pub const SLOW_MIN_MS: f64 = 100.0;

/// One run's facts, as read by the caller.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RunFacts {
    /// The run id.
    pub run_id: String,
    /// Headline facts (text rows).
    pub headline: Headline,
    /// Figures; a missing one is `null`.
    pub metrics: Metrics,
    /// Pipeline stages of the run (cc_trace_steps grouped by component).
    pub stages: Vec<Stage>,
    /// Spans in time order.
    pub spans: Vec<Span>,
    /// Conversation turns (text only when the caller may show it).
    pub turns: Vec<Turn>,
}

/// Text facts of a run.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Headline {
    /// done, running, failed, blocked ...
    pub status: Option<String>,
    /// Title (only when the viewer may read text).
    pub title: Option<String>,
    /// Models used.
    pub models: Vec<String>,
    /// Agent name.
    pub agent: Option<String>,
    /// Application name.
    pub application: Option<String>,
    /// Workspace id.
    pub workspace: Option<String>,
    /// Client.
    pub client: Option<String>,
    /// Origin (human, subagent ...).
    pub origin: Option<String>,
    /// How the run came in.
    pub path: Option<String>,
    /// Start time (ISO-8601).
    pub started_at: Option<String>,
}

/// Figures of a run.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Metrics {
    /// Wall-clock seconds.
    pub duration_s: Option<f64>,
    /// Lifetime cost.
    pub cost_usd: Option<f64>,
    /// The cost is an estimate.
    pub cost_approximate: bool,
    /// Tokens in.
    pub input_tokens: Option<f64>,
    /// Tokens out.
    pub output_tokens: Option<f64>,
    /// Cache read tokens.
    pub cache_read_tokens: Option<f64>,
    /// Tokens saved by compression.
    pub tokens_saved: Option<f64>,
    /// Cache misses.
    pub cache_misses: Option<f64>,
    /// Model requests.
    pub requests: Option<f64>,
    /// Guard warnings.
    pub guard_warned: Option<f64>,
    /// Guard blocks.
    pub guard_blocked: Option<f64>,
    /// Quality score (0..1), when evaluated.
    pub quality_score: Option<f64>,
}

/// One pipeline stage of a run.
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct Stage {
    /// Component id.
    pub component: String,
    /// Requests that reached the stage.
    pub requests: f64,
    /// Requests where it ran (not skipped).
    pub ran: f64,
    /// Requests where it applied, warned or blocked.
    pub acted: f64,
    /// Requests where it errored.
    pub errors: f64,
    /// Tokens before, over applied steps.
    pub tokens_before: f64,
    /// Tokens after, over applied steps.
    pub tokens_after: f64,
}

/// One span of a run.
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct Span {
    /// Kind: request, tool, agent.
    pub kind: String,
    /// Category: model, retrieval, tool ...
    pub category: String,
    /// Name.
    pub name: String,
    /// Duration.
    pub duration_ms: Option<f64>,
    /// ok / error ...
    pub status: String,
    /// Tokens in.
    pub input_tokens: f64,
    /// Tokens out.
    pub output_tokens: f64,
    /// Cost.
    pub cost_usd: Option<f64>,
}

/// One conversation turn.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Turn {
    /// Turn number.
    pub turn_seq: i64,
    /// The prompt text of the turn.
    pub text: String,
}

/// May the conversation text be shown.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Content {
    /// The caller's decision.
    pub visible: bool,
    /// Why not (storage_off, role, sealed, encrypted).
    pub code: String,
    /// The sentence to show when not visible.
    pub message: String,
}

/// The input of [`compare`].
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct CompareIn {
    /// Run A.
    pub a: RunFacts,
    /// Run B.
    pub b: RunFacts,
    /// Whether text may be shown.
    pub content: Content,
}

#[derive(Clone, Copy, PartialEq)]
enum Polarity {
    Lower,
    Higher,
    Neutral,
}

fn num_row(key: &str, label: &str, unit: &str, pol: Polarity, a: Option<f64>, b: Option<f64>, approx: bool) -> Value {
    let (abs, pct) = match (a, b) {
        (Some(x), Some(y)) => (Some(y - x), if x.abs() > f64::EPSILON { Some((y - x) / x.abs() * 100.0) } else { None }),
        _ => (None, None),
    };
    let same = match (a, b) {
        (Some(x), Some(y)) => (x - y).abs() < 1e-9,
        (None, None) => true,
        _ => false,
    };
    let better = match (a, b, pol) {
        (Some(x), Some(y), p) if p != Polarity::Neutral && (x - y).abs() >= 1e-9 => {
            let a_wins = if p == Polarity::Lower { x < y } else { x > y };
            if a_wins { "a" } else { "b" }
        }
        (Some(_), Some(_), Polarity::Neutral) => "none",
        (Some(_), Some(_), _) => "same",
        _ => "none",
    };
    json!({"key": key, "label": label, "kind": "number", "unit": unit, "a": a, "b": b, "same": same,
           "abs": abs, "pct": pct, "better": better, "approximate": approx})
}

fn text_row(key: &str, label: &str, a: &Option<String>, b: &Option<String>) -> Value {
    let na = a.as_deref().filter(|s| !s.is_empty());
    let nb = b.as_deref().filter(|s| !s.is_empty());
    json!({"key": key, "label": label, "kind": "text", "a": na, "b": nb, "same": na == nb})
}

fn list_row(key: &str, label: &str, a: &[String], b: &[String]) -> Value {
    let (mut sa, mut sb) = (a.to_vec(), b.to_vec());
    sa.sort();
    sb.sort();
    json!({"key": key, "label": label, "kind": "list", "a": a, "b": b, "same": sa == sb})
}

fn stage_view(s: &Stage) -> Value {
    json!({"requests": s.requests, "ran": s.ran, "acted": s.acted, "errors": s.errors,
           "tokens_before": s.tokens_before, "tokens_after": s.tokens_after,
           "tokens_saved": (s.tokens_before - s.tokens_after).max(0.0)})
}

fn stages(a: &[Stage], b: &[Stage]) -> Vec<Value> {
    let mut order: Vec<&str> = Vec::new();
    for s in a.iter().chain(b.iter()) {
        if !order.contains(&s.component.as_str()) {
            order.push(&s.component);
        }
    }
    order
        .into_iter()
        .map(|c| {
            let sa = a.iter().find(|s| s.component == c);
            let sb = b.iter().find(|s| s.component == c);
            let state = match (sa, sb) {
                (Some(_), None) => "only_a",
                (None, Some(_)) => "only_b",
                (Some(x), Some(y)) => {
                    if x.ran == y.ran && x.acted == y.acted && x.errors == y.errors
                        && (x.tokens_before - y.tokens_before).abs() < 0.5 && (x.tokens_after - y.tokens_after).abs() < 0.5 {
                        "same"
                    } else {
                        "changed"
                    }
                }
                _ => "same",
            };
            let delta = match (sa, sb) {
                (Some(x), Some(y)) => json!({"ran": y.ran - x.ran, "acted": y.acted - x.acted, "errors": y.errors - x.errors,
                    "tokens_saved": (y.tokens_before - y.tokens_after).max(0.0) - (x.tokens_before - x.tokens_after).max(0.0)}),
                _ => Value::Null,
            };
            json!({"component": c, "a": sa.map(stage_view), "b": sb.map(stage_view), "state": state, "delta": delta})
        })
        .collect()
}

fn dur_differs(x: Option<f64>, y: Option<f64>) -> bool {
    match (x, y) {
        (Some(p), Some(q)) => {
            let (lo, hi) = if p < q { (p, q) } else { (q, p) };
            hi - lo >= SLOW_MIN_MS && hi > lo * SLOW_RATIO
        }
        (None, None) => false,
        _ => true,
    }
}

fn spans(a: &[Span], b: &[Span]) -> Value {
    let n = a.len().max(b.len());
    let shown = n.min(MAX_SPANS);
    let (mut same, mut differs, mut only_a, mut only_b) = (0, 0, 0, 0);
    let mut rows = Vec::with_capacity(shown);
    for i in 0..n {
        let (sa, sb) = (a.get(i), b.get(i));
        let (state, diffs): (&str, Vec<&str>) = match (sa, sb) {
            (Some(_), None) => ("only_a", vec![]),
            (None, Some(_)) => ("only_b", vec![]),
            (Some(x), Some(y)) => {
                let mut d = Vec::new();
                if x.kind != y.kind { d.push("kind"); }
                if x.name != y.name { d.push("name"); }
                if x.status != y.status { d.push("status"); }
                if dur_differs(x.duration_ms, y.duration_ms) { d.push("duration"); }
                if (x.input_tokens - y.input_tokens).abs() >= 1.0 || (x.output_tokens - y.output_tokens).abs() >= 1.0 { d.push("tokens"); }
                (if d.is_empty() { "same" } else { "differs" }, d)
            }
            _ => ("same", vec![]),
        };
        match state {
            "same" => same += 1,
            "differs" => differs += 1,
            "only_a" => only_a += 1,
            _ => only_b += 1,
        }
        if i < shown {
            rows.push(json!({"index": i + 1, "a": sa, "b": sb, "state": state, "diffs": diffs}));
        }
    }
    json!({"rows": rows, "total": n, "truncated": n > shown,
           "summary": {"same": same, "differs": differs, "only_a": only_a, "only_b": only_b}})
}

/// Line diff by longest common subsequence: `[{op: same|del|add, text}]`.
pub fn line_diff(a: &[String], b: &[String]) -> Vec<Value> {
    let (n, m) = (a.len(), b.len());
    let mut t = vec![vec![0u16; m + 1]; n + 1];
    for i in (0..n).rev() {
        for j in (0..m).rev() {
            t[i][j] = if a[i] == b[j] { t[i + 1][j + 1] + 1 } else { t[i + 1][j].max(t[i][j + 1]) };
        }
    }
    let (mut i, mut j, mut out) = (0, 0, Vec::new());
    while i < n && j < m {
        if a[i] == b[j] {
            out.push(json!({"op": "same", "text": a[i]}));
            i += 1;
            j += 1;
        } else if t[i + 1][j] >= t[i][j + 1] {
            out.push(json!({"op": "del", "text": a[i]}));
            i += 1;
        } else {
            out.push(json!({"op": "add", "text": b[j]}));
            j += 1;
        }
    }
    while i < n {
        out.push(json!({"op": "del", "text": a[i]}));
        i += 1;
    }
    while j < m {
        out.push(json!({"op": "add", "text": b[j]}));
        j += 1;
    }
    out
}

fn lines_of(turns: &[Turn]) -> (Vec<String>, bool) {
    let mut out = Vec::new();
    for t in turns {
        for (k, l) in t.text.lines().enumerate() {
            out.push(if k == 0 { format!("[turn {}] {}", t.turn_seq, l) } else { l.to_string() });
        }
        if t.text.is_empty() {
            out.push(format!("[turn {}]", t.turn_seq));
        }
    }
    let cut = out.len() > MAX_TEXT_LINES;
    out.truncate(MAX_TEXT_LINES);
    (out, cut)
}

fn content(c: &Content, a: &[Turn], b: &[Turn]) -> Value {
    if !c.visible {
        return json!({"available": false, "code": c.code, "message": c.message});
    }
    let (la, ca) = lines_of(a);
    let (lb, cb) = lines_of(b);
    let ops = line_diff(&la, &lb);
    let changed = ops.iter().filter(|o| o["op"] != "same").count();
    json!({"available": true, "code": "", "message": "", "ops": ops, "changed": changed, "truncated": ca || cb})
}

/// Compare two runs. The answer is JSON-shaped; see the module comment.
pub fn compare(i: &CompareIn) -> Value {
    use Polarity::*;
    let (a, b) = (&i.a, &i.b);
    let (ma, mb) = (&a.metrics, &b.metrics);
    let approx = ma.cost_approximate || mb.cost_approximate;
    let facts = vec![
        text_row("status", "Status", &a.headline.status, &b.headline.status),
        num_row("duration_s", "Duration", "s", Lower, ma.duration_s, mb.duration_s, false),
        list_row("models", "Models", &a.headline.models, &b.headline.models),
        text_row("agent", "Agent", &a.headline.agent, &b.headline.agent),
        text_row("application", "Application", &a.headline.application, &b.headline.application),
        text_row("workspace", "Workspace", &a.headline.workspace, &b.headline.workspace),
        text_row("client", "Client", &a.headline.client, &b.headline.client),
        text_row("path", "Path", &a.headline.path, &b.headline.path),
        num_row("cost_usd", "Cost", "usd", Lower, ma.cost_usd, mb.cost_usd, approx),
        num_row("requests", "Requests", "count", Neutral, ma.requests, mb.requests, false),
        num_row("input_tokens", "Tokens in", "tokens", Neutral, ma.input_tokens, mb.input_tokens, false),
        num_row("output_tokens", "Tokens out", "tokens", Neutral, ma.output_tokens, mb.output_tokens, false),
        num_row("tokens_saved", "Tokens saved", "tokens", Higher, ma.tokens_saved, mb.tokens_saved, false),
        num_row("cache_read_tokens", "Cache hits (tokens read)", "tokens", Higher, ma.cache_read_tokens, mb.cache_read_tokens, false),
        num_row("cache_misses", "Cache misses", "count", Lower, ma.cache_misses, mb.cache_misses, false),
        num_row("guard_warned", "Guard warned", "count", Lower, ma.guard_warned, mb.guard_warned, false),
        num_row("guard_blocked", "Guard blocked", "count", Lower, ma.guard_blocked, mb.guard_blocked, false),
        num_row("quality_score", "Quality score", "score", Higher, ma.quality_score, mb.quality_score, false),
    ];
    let differing = facts.iter().filter(|f| f["same"] == false).count();
    let stage_rows = stages(&a.stages, &b.stages);
    let stage_changed = stage_rows.iter().filter(|s| s["state"] != "same").count();
    let span_part = spans(&a.spans, &b.spans);
    json!({
        "contract": COMPARE_CONTRACT,
        "a": {"run_id": a.run_id, "title": a.headline.title, "started_at": a.headline.started_at},
        "b": {"run_id": b.run_id, "title": b.headline.title, "started_at": b.headline.started_at},
        "identical_runs": !a.run_id.is_empty() && a.run_id == b.run_id,
        "facts": facts,
        "stages": stage_rows,
        "spans": span_part,
        "content": content(&i.content, &a.turns, &b.turns),
        "summary": {"differing_facts": differing, "changed_stages": stage_changed,
                    "differing_spans": span_part["summary"]["differs"].as_u64().unwrap_or(0)
                        + span_part["summary"]["only_a"].as_u64().unwrap_or(0)
                        + span_part["summary"]["only_b"].as_u64().unwrap_or(0)},
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(id: &str, cost: f64, saved: f64, spans: Vec<(&str, f64)>) -> RunFacts {
        RunFacts {
            run_id: id.into(),
            metrics: Metrics { cost_usd: Some(cost), tokens_saved: Some(saved), guard_blocked: Some(0.0), ..Default::default() },
            spans: spans.into_iter().map(|(n, d)| Span { kind: "tool".into(), name: n.into(), duration_ms: Some(d), status: "ok".into(), ..Default::default() }).collect(),
            ..Default::default()
        }
    }

    fn fact<'a>(v: &'a Value, key: &str) -> &'a Value {
        v["facts"].as_array().unwrap().iter().find(|f| f["key"] == key).unwrap()
    }

    #[test]
    fn lower_cost_and_higher_saved_are_better() {
        let v = compare(&CompareIn { a: run("a", 2.0, 10.0, vec![]), b: run("b", 1.0, 50.0, vec![]), content: Content::default() });
        assert_eq!(fact(&v, "cost_usd")["better"], "b");
        assert_eq!(fact(&v, "cost_usd")["pct"], -50.0);
        assert_eq!(fact(&v, "tokens_saved")["better"], "b");
        assert_eq!(fact(&v, "guard_blocked")["better"], "same");
    }

    #[test]
    fn a_missing_figure_is_not_zero() {
        let v = compare(&CompareIn { a: run("a", 2.0, 10.0, vec![]), b: RunFacts::default(), content: Content::default() });
        let q = fact(&v, "quality_score");
        assert!(q["a"].is_null() && q["b"].is_null() && q["same"] == true);
        let c = fact(&v, "cost_usd");
        assert!(c["b"].is_null() && c["abs"].is_null() && c["better"] == "none" && c["same"] == false);
    }

    #[test]
    fn neutral_rows_are_never_better() {
        let mut a = run("a", 1.0, 0.0, vec![]);
        let mut b = run("b", 1.0, 0.0, vec![]);
        a.metrics.input_tokens = Some(10.0);
        b.metrics.input_tokens = Some(90.0);
        assert_eq!(fact(&compare(&CompareIn { a, b, content: Content::default() }), "input_tokens")["better"], "none");
    }

    #[test]
    fn spans_align_by_position_and_name_the_difference() {
        let a = run("a", 1.0, 0.0, vec![("grep", 100.0), ("read", 200.0), ("edit", 50.0)]);
        let b = run("b", 1.0, 0.0, vec![("grep", 110.0), ("read", 900.0)]);
        let v = compare(&CompareIn { a, b, content: Content::default() });
        let s = &v["spans"];
        assert_eq!(s["summary"], json!({"same": 1, "differs": 1, "only_a": 1, "only_b": 0}));
        assert_eq!(s["rows"][1]["diffs"], json!(["duration"]));
        assert_eq!(s["rows"][2]["state"], "only_a");
        assert_eq!(v["summary"]["differing_spans"], 2);
    }

    #[test]
    fn stages_pair_by_component_and_flag_one_sided_ones() {
        let st = |c: &str, ran: f64, tb: f64, ta: f64| Stage { component: c.into(), requests: 5.0, ran, acted: ran, tokens_before: tb, tokens_after: ta, ..Default::default() };
        let mut a = run("a", 1.0, 0.0, vec![]);
        let mut b = run("b", 1.0, 0.0, vec![]);
        a.stages = vec![st("dedup", 5.0, 100.0, 80.0), st("cache", 5.0, 0.0, 0.0)];
        b.stages = vec![st("dedup", 5.0, 100.0, 40.0), st("guard", 5.0, 0.0, 0.0)];
        let v = compare(&CompareIn { a, b, content: Content::default() });
        let by = |c: &str| v["stages"].as_array().unwrap().iter().find(|s| s["component"] == c).unwrap().clone();
        assert_eq!(by("dedup")["state"], "changed");
        assert_eq!(by("dedup")["delta"]["tokens_saved"], 40.0);
        assert_eq!(by("cache")["state"], "only_a");
        assert_eq!(by("guard")["state"], "only_b");
        assert_eq!(v["summary"]["changed_stages"], 3);
    }

    #[test]
    fn text_is_withheld_unless_visible_and_then_diffed() {
        let turns = |t: &[&str]| t.iter().enumerate().map(|(i, x)| Turn { turn_seq: i as i64 + 1, text: x.to_string() }).collect::<Vec<_>>();
        let mut a = run("a", 1.0, 0.0, vec![]);
        let mut b = run("b", 1.0, 0.0, vec![]);
        a.turns = turns(&["fix the bug", "run tests"]);
        b.turns = turns(&["fix the bug", "run the linter"]);
        let hidden = compare(&CompareIn { a: a.clone(), b: b.clone(), content: Content { visible: false, code: "storage_off".into(), message: "Content storage is off.".into() } });
        assert_eq!(hidden["content"]["available"], false);
        assert_eq!(hidden["content"]["message"], "Content storage is off.");
        assert!(!hidden.to_string().contains("run the linter") && !hidden.to_string().contains("fix the bug"));
        let shown = compare(&CompareIn { a, b, content: Content { visible: true, ..Default::default() } });
        assert_eq!(shown["content"]["available"], true);
        assert_eq!(shown["content"]["changed"], 2);
        assert_eq!(shown["content"]["ops"][0]["op"], "same");
    }

    #[test]
    fn same_run_twice_is_flagged() {
        let v = compare(&CompareIn { a: run("x", 1.0, 0.0, vec![]), b: run("x", 1.0, 0.0, vec![]), content: Content::default() });
        assert_eq!(v["identical_runs"], true);
        assert_eq!(v["summary"]["differing_facts"], 0);
    }
}
