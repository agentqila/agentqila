//! Thin Python bindings over `cc-analytics`. All logic lives in Rust; these
//! functions only decode JSON, call the core, and re-encode the result.

use cc_analytics::{ChartSpec, SpanRecord, ToolCall};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn decode<T: serde::de::DeserializeOwned>(json: &str, what: &str) -> PyResult<T> {
    serde_json::from_str(json).map_err(|e| PyValueError::new_err(format!("invalid {what} JSON: {e}")))
}

fn encode<T: serde::Serialize>(value: &T) -> PyResult<String> {
    serde_json::to_string(value).map_err(|e| PyValueError::new_err(e.to_string()))
}

/// Per-tool latency summary. `calls_json` is a JSON array of tool calls.
#[pyfunction]
pub fn analytics_tool_stats(calls_json: &str) -> PyResult<String> {
    let calls: Vec<ToolCall> = decode(calls_json, "tool call")?;
    encode(&cc_analytics::tool_latency_stats(&calls))
}

/// Per-tool latency in time buckets of `bucket_ms` milliseconds.
#[pyfunction]
pub fn analytics_latency_series(calls_json: &str, bucket_ms: i64) -> PyResult<String> {
    let calls: Vec<ToolCall> = decode(calls_json, "tool call")?;
    encode(&cc_analytics::latency_series(&calls, bucket_ms))
}

/// Session → conversation → run → tool tree. `spans_json` is a JSON array of spans.
#[pyfunction]
pub fn analytics_lineage(spans_json: &str) -> PyResult<String> {
    let spans: Vec<SpanRecord> = decode(spans_json, "span")?;
    encode(&cc_analytics::build_lineage(&spans))
}

/// Ancestor path and depth per span (`cc_analytics::span_tree::placements`). `rows_json` is the upward walk rows.
#[pyfunction]
pub fn span_placements(rows_json: &str, max_depth: usize) -> PyResult<String> {
    let rows: Vec<cc_analytics::span_tree::AncestorRow> = decode(rows_json, "ancestor row")?;
    encode(&cc_analytics::span_tree::placements(&rows, max_depth))
}

/// The capped subtree of `root` (`cc_analytics::span_tree::subtree`); `null` when the root is not in the rows.
#[pyfunction]
pub fn span_subtree(root: &str, rows_json: &str, counts_json: &str, max_depth: usize, limit: usize) -> PyResult<String> {
    let rows: Vec<cc_analytics::span_tree::NodeRow> = decode(rows_json, "span row")?;
    let counts: std::collections::HashMap<String, usize> = decode(counts_json, "child counts")?;
    encode(&cc_analytics::span_tree::subtree(root, &rows, &counts, max_depth, limit))
}

/// Evaluate one chart spec over tool calls.
#[pyfunction]
pub fn analytics_chart(spec_json: &str, calls_json: &str) -> PyResult<String> {
    let spec: ChartSpec = decode(spec_json, "chart spec")?;
    let calls: Vec<ToolCall> = decode(calls_json, "tool call")?;
    encode(&cc_analytics::evaluate_chart(&spec, &calls))
}

/// The run Context tab report (`cc_analytics::context`). `input_json` is a `ContextInput`: rows the database
/// already grouped (distinct pieces, the selected request's pieces, the run's LLM requests, strategies).
#[pyfunction]
pub fn analytics_context_report(input_json: &str) -> PyResult<String> {
    let input: cc_analytics::context::ContextInput = decode(input_json, "context input")?;
    encode(&cc_analytics::context::context_report(&input))
}

/// Read-cache key (`cc_analytics::readcache::cache_key`): the key string, or None when it cannot be built (bypass).
#[pyfunction]
pub fn readcache_key(parts_json: &str) -> PyResult<Option<String>> {
    let parts: cc_analytics::readcache::KeyParts = decode(parts_json, "cache key parts")?;
    Ok(cc_analytics::readcache::cache_key(&parts))
}

/// The key prefix of a route (for invalidation).
#[pyfunction]
pub fn readcache_route_prefix(route: &str) -> String {
    cc_analytics::readcache::route_prefix(route)
}

/// Freshness class of an entry: fresh | stale | failed | expired.
#[pyfunction]
pub fn readcache_classify(age_ms: u64, failed: bool, ttl_ms: u64, swr_ms: u64, stale_max_ms: u64, fail_ttl_ms: u64) -> String {
    let r = cc_analytics::readcache::Rules { ttl_ms, swr_ms, stale_max_ms, fail_ttl_ms };
    cc_analytics::readcache::classify(age_ms, failed, &r).name().to_string()
}

/// May the last good value be served (marked stale)?
#[pyfunction]
pub fn readcache_may_serve_last_good(age_ms: u64, stale_max_ms: u64) -> bool {
    age_ms < stale_max_ms
}

/// ISO-8601 UTC stamp of Unix milliseconds.
#[pyfunction]
pub fn readcache_as_of(ms: i64) -> String {
    cc_analytics::readcache::as_of_iso(ms)
}

/// Where each part of a window is read from (`cc_analytics::rollup::rollup_plan`). `input_json` is a `PlanInput`.
#[pyfunction]
pub fn rollup_plan(input_json: &str) -> PyResult<String> {
    let input: cc_analytics::rollup::PlanInput = decode(input_json, "rollup plan input")?;
    encode(&cc_analytics::rollup::rollup_plan(&input))
}

/// Hours the refresh job rolls now (start instants, Unix ms).
#[pyfunction]
#[pyo3(signature = (now_ms, watermark_ms, reroll, grace_ms))]
pub fn rollup_pending_hours(now_ms: i64, watermark_ms: Option<i64>, reroll: u32, grace_ms: i64) -> Vec<i64> {
    cc_analytics::rollup::pending_hours(now_ms, watermark_ms, reroll, grace_ms)
}

/// Backfill chunks `[(from, to)]` in Unix ms.
#[pyfunction]
pub fn rollup_chunks(from_ms: i64, to_ms: i64, hours: u32) -> Vec<(i64, i64)> {
    cc_analytics::rollup::chunks(from_ms, to_ms, hours)
}

/// The histogram's constants: `{"min", "ratio", "buckets"}` (the SQL bucket expression is built from them).
#[pyfunction]
pub fn rollup_hist_spec() -> String {
    format!(
        "{{\"min\":{},\"ratio\":{},\"buckets\":{}}}",
        cc_analytics::rollup::HIST_MIN,
        cc_analytics::rollup::HIST_RATIO,
        cc_analytics::rollup::HIST_BUCKETS
    )
}

/// Quantiles of a histogram. `hist_json` is `{"bucket": count}`; `qs_json` a list of quantiles; returns a JSON list
/// (null for an empty histogram).
#[pyfunction]
pub fn rollup_hist_quantiles(hist_json: &str, qs_json: &str) -> PyResult<String> {
    let m: std::collections::BTreeMap<String, u64> = decode(hist_json, "histogram")?;
    let qs: Vec<f64> = decode(qs_json, "quantiles")?;
    let h: Vec<(usize, u64)> = m.iter().filter_map(|(k, c)| k.parse::<usize>().ok().map(|b| (b, *c))).collect();
    let out: Vec<Option<f64>> = qs.iter().map(|q| cc_analytics::rollup::hist_quantile(&h, *q)).collect();
    encode(&out)
}

/// The page id for a route pattern (`/w/<ws>` dropped), or None when it is not one (`cc_analytics::pageviews`).
#[pyfunction]
pub fn page_views_normalize(raw: &str) -> Option<String> {
    cc_analytics::pageviews::normalize_page_id(raw)
}

/// What to do with one page-open report: `{"action":"count","page_id":..}` or `{"action":"refuse","reason":"off"|"invalid"}`.
#[pyfunction]
pub fn page_views_decide(enabled: bool, raw: &str) -> PyResult<String> {
    encode(&cc_analytics::pageviews::record_decision(enabled, raw))
}

/// The first day to keep (`YYYY-MM-DD`): rows before it are deleted. None for a bad `today`.
#[pyfunction]
pub fn page_views_cutoff(today: &str, retention_days: u32) -> Option<String> {
    cc_analytics::pageviews::cutoff_day(today, retention_days)
}

/// The retention in days (90).
#[pyfunction]
pub fn page_views_retention_days() -> u32 {
    cc_analytics::pageviews::RETENTION_DAYS
}

/// The window summed up (`rows_json`: `[{"page_id","day","count"}]`); None for a bad `today`.
#[pyfunction]
pub fn page_views_summarize(rows_json: &str, today: &str, days: u32) -> PyResult<Option<String>> {
    let rows: Vec<cc_analytics::pageviews::ViewRow> = decode(rows_json, "page view row")?;
    match cc_analytics::pageviews::summarize(&rows, today, days) {
        Some(s) => encode(&s).map(Some),
        None => Ok(None),
    }
}

/// The pages table of the same window as CSV; None for a bad `today`.
#[pyfunction]
pub fn page_views_csv(rows_json: &str, today: &str, days: u32) -> PyResult<Option<String>> {
    let rows: Vec<cc_analytics::pageviews::ViewRow> = decode(rows_json, "page view row")?;
    Ok(cc_analytics::pageviews::summarize(&rows, today, days).map(|s| cc_analytics::pageviews::pages_csv(&s)))
}

/// Structure of one plan-tool call (`cc_rules::plan_shape`): JSON `{tool, kind, items, pending, in_progress, completed,
/// other, statuses}` of counts only, or None for an unknown tool or input that is not that tool's shape.
#[pyfunction]
pub fn plan_snapshot(tool_name: &str, input_json: &str) -> Option<String> {
    // The proxy calls this for every tool call: a tool that is not a plan tool costs a name comparison, not a parse.
    if !cc_rules::plan_shape::PLAN_TOOLS.contains(&tool_name) {
        return None;
    }
    let input: serde_json::Value = serde_json::from_str(input_json).ok()?;
    let snap = cc_rules::plan_shape::snapshot_of(tool_name, &input)?;
    serde_json::to_string(&snap).ok()
}

/// Item titles of one plan-tool call (`cc_rules::plan_shape::item_titles`), credential values scrubbed, as a JSON array of strings, or None for an
/// unknown tool or malformed input. For the opt-in plan-text capture only: the caller stores them only when the setting
/// is on and after the secret guard (`context_compiler.plan_text_capture`).
#[pyfunction]
pub fn plan_titles(tool_name: &str, input_json: &str) -> Option<String> {
    let input: serde_json::Value = serde_json::from_str(input_json).ok()?;
    // Each raw title goes through the Rust credential scrubber (the one the command capture uses) BEFORE it is cut.
    let t: Vec<String> = cc_rules::plan_shape::item_titles_with(tool_name, &input, &|x| {
        cc_safety::command_head::redact_command_secrets(x)
    })?;
    serde_json::to_string(&t).ok()
}

/// Per-model derived figures for the LLM usage table (`cc_rules::model_stats`). `rows_json` is a JSON array of
/// model rows the host aggregated; returns a JSON array of stats in the same order.
#[pyfunction]
pub fn model_stats(rows_json: &str) -> PyResult<String> {
    let rows: Vec<cc_rules::model_stats::ModelRow> = decode(rows_json, "model row")?;
    encode(&cc_rules::model_stats::model_stats(&rows))
}

/// One run's inputs to [`time_use`]: the run window, its model calls and tool spans.
#[derive(serde::Deserialize)]
struct TimeUseRun {
    run: cc_analytics::time_use::Interval,
    #[serde(default)]
    calls: Vec<cc_analytics::time_use::ModelCall>,
    #[serde(default)]
    tools: Vec<cc_analytics::time_use::ToolSpan>,
}

/// `{"run", "calls", "tools", "ttl_5m_s"?}` for `time_use`.
#[derive(serde::Deserialize)]
struct TimeUseIn {
    #[serde(flatten)]
    one: TimeUseRun,
    #[serde(default = "default_ttl_5m_s")]
    ttl_5m_s: i64,
}

/// `{"runs": [{"day", "run", "calls", "tools"}], "ttl_5m_s"?}` for `time_use_days`.
#[derive(serde::Deserialize)]
struct TimeUseDaysIn {
    runs: Vec<TimeUseDayRun>,
    #[serde(default = "default_ttl_5m_s")]
    ttl_5m_s: i64,
}

#[derive(serde::Deserialize)]
struct TimeUseDayRun {
    day: String,
    #[serde(flatten)]
    one: TimeUseRun,
}

fn default_ttl_5m_s() -> i64 {
    300
}

/// Where one run's wall-clock went (`cc_analytics::time_use::time_use`). In: JSON `{run: {start_ms, end_ms},
/// calls: [{iv: {start_ms, end_ms} | null, recache_if_expired_usd, prior_1h}], tools: [{iv, label}], ttl_5m_s?}`; out: the
/// `TimeUse` as JSON.
#[pyfunction]
pub fn time_use(input_json: &str) -> PyResult<String> {
    let i: TimeUseIn = decode(input_json, "time use input")?;
    encode(&cc_analytics::time_use::time_use(i.one.run, &i.one.calls, &i.one.tools, i.ttl_5m_s))
}

/// Time use per day (`time_use` of each run, summed by `day` with `day_rollup`). In: JSON `{runs: [{day, run, calls,
/// tools}], ttl_5m_s?}`; out: a JSON array of `TimeUse` objects with a `day` field, days in order.
#[pyfunction]
pub fn time_use_days(input_json: &str) -> PyResult<String> {
    let i: TimeUseDaysIn = decode(input_json, "time use input")?;
    let per_run: Vec<(String, cc_analytics::time_use::TimeUse)> = i
        .runs
        .into_iter()
        .map(|r| (r.day, cc_analytics::time_use::time_use(r.one.run, &r.one.calls, &r.one.tools, i.ttl_5m_s)))
        .collect();
    let days: Vec<serde_json::Value> = cc_analytics::time_use::day_rollup(&per_run)
        .into_iter()
        .map(|(day, t)| {
            let mut v = serde_json::to_value(&t).unwrap_or(serde_json::Value::Null);
            if let Some(o) = v.as_object_mut() {
                o.insert("day".to_string(), serde_json::Value::String(day));
            }
            v
        })
        .collect();
    encode(&days)
}

/// Parse a `clients=` value (`cc_rules::client_filter::parse_clients`). Returns JSON `{"all":true}`,
/// `{"clients":[...]}` (names as stored, `""` = unknown) or `{"error":"..."}`.
#[pyfunction]
pub fn parse_clients(csv: &str) -> PyResult<String> {
    use cc_rules::client_filter::{parse_clients as parse, ClientSel};
    let v = match parse(csv) {
        Ok(ClientSel::All) => serde_json::json!({"all": true}),
        Ok(ClientSel::Only(c)) => serde_json::json!({"clients": c}),
        Err(e) => serde_json::json!({"error": e.to_string()}),
    };
    encode(&v)
}

/// The `GET /api/clients` list (`cc_rules::client_filter::client_rows`). In: JSON `{"rows": [{client, runs,
/// calls}], "no_run_calls": n}`; out: a JSON array of `{client, label, runs, calls}`.
#[pyfunction]
pub fn client_rows(input_json: &str) -> PyResult<String> {
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        rows: Vec<cc_rules::client_filter::ClientCount>,
        #[serde(default)]
        no_run_calls: u64,
    }
    let i: In = decode(input_json, "client rows")?;
    encode(&cc_rules::client_filter::client_rows(&i.rows, i.no_run_calls))
}

/// One call's inputs to [`output_timing`].
#[derive(serde::Deserialize)]
struct TimingRow {
    /// Times measured at the proxy (all three), or absent.
    #[serde(default)]
    measured: Option<TimingMeasured>,
    /// The stored token split, or absent (no split).
    #[serde(default)]
    split: Option<TimingSplit>,
    /// Measured median output speed, or absent (the model family's default is used).
    #[serde(default)]
    tokens_per_s: Option<f64>,
    /// The model id, for the default speed.
    #[serde(default)]
    model: String,
}

#[derive(serde::Deserialize)]
struct TimingMeasured {
    thinking_ms: u64,
    answer_ms: u64,
    tool_request_ms: u64,
}

#[derive(serde::Deserialize)]
struct TimingSplit {
    thinking: u64,
    text: u64,
    tool: u64,
}

#[derive(serde::Serialize)]
struct TimingOut {
    thinking_ms: Option<u64>,
    answer_ms: Option<u64>,
    tool_request_ms: Option<u64>,
    basis: &'static str,
}

/// Thinking, answering and tool-request time per call (`cc_rules::output_timing`). `rows_json` is a JSON array of
/// `{"measured": {thinking_ms, answer_ms, tool_request_ms} | null, "split": {thinking, text, tool} | null,
/// "tokens_per_s": float | null, "model": str}`; returns a JSON array of `{thinking_ms, answer_ms, tool_request_ms, basis}` in order.
#[pyfunction]
pub fn output_timing(rows_json: &str) -> PyResult<String> {
    use cc_rules::output_split::{Basis, OutputSplit};
    use cc_rules::output_timing::{output_timing as timing, Measured};
    let rows: Vec<TimingRow> = decode(rows_json, "timing row")?;
    let out: Vec<TimingOut> = rows
        .iter()
        .map(|r| {
            let m = r.measured.as_ref().map(|m| Measured {
                thinking_ms: m.thinking_ms,
                answer_ms: m.answer_ms,
                tool_request_ms: m.tool_request_ms,
            });
            let s = r.split.as_ref().map(|s| OutputSplit { thinking: s.thinking, text: s.text, tool: s.tool, basis: Basis::Estimated });
            let t = timing(m, s.as_ref(), r.tokens_per_s, &r.model);
            TimingOut { thinking_ms: t.thinking_ms, answer_ms: t.answer_ms, tool_request_ms: t.tool_request_ms, basis: t.basis.as_str() }
        })
        .collect();
    encode(&out)
}

/// Median output speed (tokens per second) over `samples_json` (`[[output_tokens, gen_ms], ...]`); None below
/// `min_n` usable samples.
#[pyfunction]
pub fn median_speed(samples_json: &str, min_n: usize) -> PyResult<Option<f64>> {
    let s: Vec<(u64, f64)> = decode(samples_json, "speed sample")?;
    Ok(cc_rules::output_timing::median_speed(&s, min_n))
}

/// `{"root_id", "runs": [RunNode]}` for [`delegation_tree`].
#[derive(serde::Deserialize)]
struct DelegationIn {
    root_id: String,
    #[serde(default)]
    runs: Vec<cc_analytics::delegation::RunNode>,
}

/// Attach each input run's own figures (`self_calls`, `tool_errors`, `redone`, `self_time`) to its tree node.
fn enrich_node(v: &mut serde_json::Value, by_id: &std::collections::HashMap<&str, &cc_analytics::delegation::RunNode>) {
    let Some(o) = v.as_object_mut() else { return };
    if let Some(r) = o.get("run_id").and_then(|x| x.as_str()).and_then(|id| by_id.get(id).copied()) {
        o.insert("self_calls".into(), serde_json::json!(r.self_calls));
        o.insert("tool_errors".into(), serde_json::json!(r.tool_errors));
        o.insert("redone".into(), serde_json::json!(r.redone));
        o.insert("self_time".into(), r.self_time.clone().unwrap_or(serde_json::Value::Null));
    }
    if let Some(serde_json::Value::Array(kids)) = o.get_mut("children") {
        for k in kids {
            enrich_node(k, by_id);
        }
    }
}

/// The delegation tree of a run family (`cc_analytics::delegation::delegation_tree`). In: JSON `{root_id, runs}`;
/// out: the `Delegation` JSON, each node also carrying its run's `self_calls`, `tool_errors`, `redone` and
/// `self_time` (passed through untouched; null when absent).
#[pyfunction]
pub fn delegation_tree(input_json: &str) -> PyResult<String> {
    let i: DelegationIn = decode(input_json, "delegation input")?;
    let d = cc_analytics::delegation::delegation_tree(&i.root_id, &i.runs);
    let mut v = serde_json::to_value(&d).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let mut by_id = std::collections::HashMap::new();
    for r in &i.runs {
        by_id.entry(r.run_id.as_str()).or_insert(r); // duplicates keep the first row, as the tree does
    }
    if let Some(root) = v.get_mut("root") {
        enrich_node(root, &by_id);
    }
    encode(&v)
}

/// `{"events", "usage", "decisions"}` for [`exec_tree`].
#[derive(serde::Deserialize)]
struct ExecTreeIn {
    #[serde(default)]
    events: Vec<cc_analytics::exec_tree::Event>,
    #[serde(default)]
    usage: Vec<cc_analytics::exec_tree::Usage>,
    #[serde(default)]
    decisions: Vec<cc_analytics::exec_tree::Decision>,
}

/// The execution tree of one run (`cc_analytics::exec_tree::exec_tree`). In: JSON `{events, usage, decisions}`
/// (stored `exec` rows, `usage` rows with `exec_id`/`cost_usd`/`cost_basis`, `tool_decision` rows); out: the `ExecTree` JSON.
#[pyfunction]
pub fn exec_tree(input_json: &str) -> PyResult<String> {
    let i: ExecTreeIn = decode(input_json, "exec tree input")?;
    encode(&cc_analytics::exec_tree::exec_tree(&i.events, &i.usage, &i.decisions))
}

fn default_min_runs() -> u64 {
    cc_analytics::delegation::MIN_RUNS_FOR_VERDICT
}

/// Per sub-agent type statistics (`cc_analytics::delegation::type_stats`). In: JSON `{children: [RunNode],
/// min_runs?}` (default `MIN_RUNS_FOR_VERDICT`); out: a JSON array of `TypeStats`.
#[pyfunction]
pub fn delegation_types(input_json: &str) -> PyResult<String> {
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        children: Vec<cc_analytics::delegation::RunNode>,
        #[serde(default = "default_min_runs")]
        min_runs: u64,
    }
    let i: In = decode(input_json, "delegation types input")?;
    encode(&cc_analytics::delegation::type_stats(&i.children, i.min_runs))
}

/// One stored plan snapshot (a `cc_plan_snapshots` row) with the run's model calls and cost when it was taken.
#[derive(serde::Deserialize)]
struct StoredSnapshot {
    tool: String,
    kind: String,
    #[serde(default)]
    items: u32,
    #[serde(default)]
    pending: u32,
    #[serde(default)]
    in_progress: u32,
    #[serde(default)]
    completed: u32,
    #[serde(default)]
    other: u32,
    #[serde(default)]
    statuses: Vec<u8>,
    #[serde(default)]
    calls_at: u64,
    #[serde(default)]
    cost_at: f64,
}

fn to_snapshot(s: &StoredSnapshot) -> Option<cc_rules::plan_shape::PlanSnapshot> {
    use cc_rules::plan_shape::{PlanKind, PlanSnapshot, OTHER, PLAN_TOOLS};
    let tool = *PLAN_TOOLS.iter().find(|t| **t == s.tool)?;
    let kind = match s.kind.as_str() {
        "todo" => PlanKind::Todo,
        "proposed" => PlanKind::Proposed,
        "steps" => PlanKind::Steps,
        _ => return None,
    };
    Some(PlanSnapshot {
        tool,
        kind,
        items: s.items,
        pending: s.pending,
        in_progress: s.in_progress,
        completed: s.completed,
        other: s.other,
        statuses: s.statuses.iter().map(|c| (*c).min(OTHER)).collect(),
        truncated: false,
    })
}

/// Plan metrics and plan-versus-actual findings of one run (`cc_rules::plan_shape`). In: JSON `{snapshots: [{tool,
/// kind, items, pending, in_progress, completed, other, statuses, calls_at, cost_at}], run_calls, run_cost, ended,
/// ask_no_plan}`; out: `{metrics, divergence}`. Rows of an unknown tool or kind are skipped. `no_plan` is reported
/// only when `ask_no_plan` (the caller's gate: a root run whose client's recorder is live).
#[pyfunction]
pub fn plan_metrics(input_json: &str) -> PyResult<String> {
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        snapshots: Vec<StoredSnapshot>,
        #[serde(default)]
        run_calls: u64,
        #[serde(default)]
        run_cost: f64,
        #[serde(default)]
        ended: bool,
        #[serde(default)]
        ask_no_plan: bool,
    }
    let i: In = decode(input_json, "plan input")?;
    let with: Vec<(cc_rules::plan_shape::PlanSnapshot, u64, f64)> =
        i.snapshots.iter().filter_map(|s| to_snapshot(s).map(|p| (p, s.calls_at, s.cost_at))).collect();
    let snaps: Vec<cc_rules::plan_shape::PlanSnapshot> = with.iter().map(|x| x.0.clone()).collect();
    let m = cc_rules::plan_shape::plan_metrics(&snaps);
    let mut div = cc_rules::plan_shape::divergence(&m, &with, i.run_calls, i.run_cost, i.ended);
    if !i.ask_no_plan {
        div.retain(|d| d.code != "no_plan");
    }
    encode(&serde_json::json!({"metrics": m, "divergence": div}))
}

#[derive(serde::Deserialize, Default)]
#[serde(default)]
struct PTurn {
    turn_seq: u32,
    kind: String,
    start_ms: i64,
    last_reply_ms: Option<i64>,
    cost_usd: f64,
    calls: u64,
    tool_errors: u64,
    repeated_calls: u64,
    retried: bool,
    cache_miss_usd: f64,
    idle_ms: Option<i64>,
    asked_first: bool,
}

#[derive(serde::Deserialize, Default)]
#[serde(default)]
struct PSpawn {
    started_ms: i64,
    subtree_cost_usd: f64,
    calls: u64,
    redone: bool,
}

#[derive(serde::Deserialize, Default)]
#[serde(default)]
struct PRun {
    run_id: String,
    run_end_ms: Option<i64>,
    turns: Vec<PTurn>,
    spawns: Vec<PSpawn>,
    /// `[turn_seq, clarity score]` of the run's scored human prompts.
    scores: Vec<(u32, i16)>,
}

/// Per-prompt outcome segments, waste index and headline figures of ONE client's root runs
/// (`cc_analytics::prompt_outcome`). In: `{client, runs: [{run_id, run_end_ms, turns, spawns, scores}], worst?}`;
/// out: `{summary, segments_total, waste_available, reason, worst: [Segment + waste_index], index, scores, costs,
/// rework}` where `worst` is the `worst` (default 50) highest waste-index segments (cost, run, turn break ties) and
/// `index`, `scores`, `costs`, `rework` are per segment in input order (`index` null without a waste index). No text
/// goes in or out.
#[pyfunction]
pub fn prompt_segments(input_json: &str) -> PyResult<String> {
    use cc_analytics::prompt_outcome as po;
    #[derive(serde::Deserialize)]
    struct In {
        client: String,
        #[serde(default)]
        runs: Vec<PRun>,
        #[serde(default = "default_worst")]
        worst: usize,
    }
    fn default_worst() -> usize {
        50
    }
    let i: In = decode(input_json, "prompt segments input")?;
    let mut segs: Vec<po::Segment> = Vec::new();
    for r in &i.runs {
        let turns: Vec<po::Turn> = r
            .turns
            .iter()
            .map(|t| po::Turn {
                turn_seq: t.turn_seq,
                kind: t.kind.clone(),
                start_ms: t.start_ms,
                last_reply_ms: t.last_reply_ms,
                cost_usd: t.cost_usd,
                calls: t.calls,
                tool_errors: t.tool_errors,
                repeated_calls: t.repeated_calls,
                retried: t.retried,
                cache_miss_usd: t.cache_miss_usd,
                idle_ms: t.idle_ms,
                asked_first: t.asked_first,
            })
            .collect();
        let spawns: Vec<po::Spawn> = r
            .spawns
            .iter()
            .map(|s| po::Spawn { started_ms: s.started_ms, subtree_cost_usd: s.subtree_cost_usd, calls: s.calls, redone: s.redone })
            .collect();
        let mut part = po::segments(&r.run_id, &i.client, &turns, &spawns, r.run_end_ms);
        for s in &mut part {
            s.score = r.scores.iter().find(|(t, _)| *t == s.turn_seq).map(|(_, v)| *v);
        }
        segs.extend(part);
    }
    let index = po::waste_index(&mut segs);
    let summary = po::summarize(&segs, index.as_deref());
    let mut order: Vec<usize> = Vec::new();
    if let Some(ix) = &index {
        order = (0..segs.len()).collect();
        order.sort_by(|&a, &b| {
            ix[b].partial_cmp(&ix[a])
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(segs[b].cost_usd.partial_cmp(&segs[a].cost_usd).unwrap_or(std::cmp::Ordering::Equal))
                .then(segs[a].run_id.cmp(&segs[b].run_id))
                .then(segs[a].turn_seq.cmp(&segs[b].turn_seq))
        });
    }
    let worst: Vec<serde_json::Value> = order
        .into_iter()
        .take(i.worst)
        .map(|k| {
            let mut v = serde_json::to_value(&segs[k]).unwrap_or(serde_json::Value::Null);
            if let Some(o) = v.as_object_mut() {
                o.insert("waste_index".into(), serde_json::json!(index.as_ref().map(|x| x[k])));
            }
            v
        })
        .collect();
    encode(&serde_json::json!({
        "summary": summary,
        "segments_total": segs.len(),
        "waste_available": index.is_some(),
        "reason": if index.is_some() { serde_json::Value::Null } else { serde_json::json!(po::REASON_TOO_FEW_SEGMENTS) },
        "worst": worst,
        "index": index,
        "scores": segs.iter().map(|s| s.score).collect::<Vec<_>>(),
        "costs": segs.iter().map(|s| s.cost_usd).collect::<Vec<_>>(),
        "rework": segs.iter().map(|s| s.rework_suspected).collect::<Vec<_>>(),
        "keys": segs.iter().map(|s| (s.run_id.clone(), s.turn_seq)).collect::<Vec<_>>(),
    }))
}

/// Score versus waste relation of one client (`cc_analytics::prompt_outcome::score_relation`). In: the `scores`,
/// `costs`, `rework` and `index` arrays `prompt_segments` returned (same order) and `min_n` (default 20); out: the
/// `ScoreRelation` JSON (`buckets` as `[name, count, median_cost, rework_rate]`). Without an index (or with arrays
/// of different lengths) nothing is correlated: "not enough scored prompts".
#[pyfunction]
pub fn prompt_relation(input_json: &str) -> PyResult<String> {
    use cc_analytics::prompt_outcome as po;
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        scores: Vec<Option<i16>>,
        #[serde(default)]
        costs: Vec<f64>,
        #[serde(default)]
        rework: Vec<bool>,
        #[serde(default)]
        index: Option<Vec<f64>>,
        #[serde(default = "default_min")]
        min_n: u64,
    }
    fn default_min() -> u64 {
        po::MIN_SCORED_PROMPTS
    }
    let i: In = decode(input_json, "prompt relation input")?;
    let n = i.scores.len();
    let Some(index) = i.index.filter(|x| x.len() == n && i.costs.len() == n && i.rework.len() == n) else {
        return encode(&po::score_relation(&[], &[], i.min_n));
    };
    let segs: Vec<po::Segment> = (0..n)
        .map(|k| po::Segment {
            run_id: String::new(),
            turn_seq: 0,
            client: String::new(),
            cost_usd: i.costs[k],
            model_calls: 0,
            turns: 0,
            wall_ms: 0,
            idle_ms: None,
            tool_errors: 0,
            repeated_tool_calls: 0,
            retried_turns: 0,
            cache_miss_usd: 0.0,
            subagents: 0,
            redone_subagents: 0,
            next_human_gap_s: None,
            rework_suspected: i.rework[k],
            asked_first: false,
            score: i.scores[k],
        })
        .collect();
    encode(&po::score_relation(&segs, &index, i.min_n))
}

/// Run Advisor signals of one run family (`cc_analytics::delegation::serial_groups`, `prompt_outcome::advisor_signals`).
/// In: `{runs: [RunNode], segments: [{turn_seq, score, rework_suspected}], index?: [f64]}` (`index` per segment);
/// out: `{serial: [SerialGroup], rework_turns, low_score_waste_turns, waste_index_known}`. Turn numbers and ids only.
#[pyfunction]
pub fn advisor_signals(input_json: &str) -> PyResult<String> {
    use cc_analytics::prompt_outcome as po;
    #[derive(serde::Deserialize)]
    struct Seg {
        #[serde(default)]
        turn_seq: u32,
        #[serde(default)]
        score: Option<i16>,
        #[serde(default)]
        rework_suspected: bool,
    }
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        runs: Vec<cc_analytics::delegation::RunNode>,
        #[serde(default)]
        segments: Vec<Seg>,
        #[serde(default)]
        index: Option<Vec<f64>>,
    }
    let i: In = decode(input_json, "advisor signals input")?;
    let segs: Vec<po::Segment> = i
        .segments
        .iter()
        .map(|s| po::Segment {
            run_id: String::new(),
            turn_seq: s.turn_seq,
            client: String::new(),
            cost_usd: 0.0,
            model_calls: 0,
            turns: 0,
            wall_ms: 0,
            idle_ms: None,
            tool_errors: 0,
            repeated_tool_calls: 0,
            retried_turns: 0,
            cache_miss_usd: 0.0,
            subagents: 0,
            redone_subagents: 0,
            next_human_gap_s: None,
            rework_suspected: s.rework_suspected,
            asked_first: false,
            score: s.score,
        })
        .collect();
    let sig = po::advisor_signals(&segs, i.index.as_deref());
    encode(&serde_json::json!({
        "serial": cc_analytics::delegation::serial_groups(&i.runs),
        "rework_turns": sig.rework_turns,
        "low_score_waste_turns": sig.low_score_waste_turns,
        "low_clarity_turns": sig.low_clarity_turns,
        "waste_index_known": sig.waste_index_known,
    }))
}

/// One root run's figures for [`delegation_summary`].
#[derive(serde::Deserialize)]
struct SummaryRun {
    client: String,
    #[serde(default)]
    depth: u32,
    #[serde(default)]
    max_fan_out: u32,
    #[serde(default)]
    subagents: u64,
    #[serde(default)]
    serial_share: Option<f64>,
    #[serde(default)]
    orchestrator_share: Option<f64>,
    #[serde(default)]
    planned: bool,
    #[serde(default)]
    completion: Option<f64>,
    #[serde(default)]
    replans: u32,
}

fn median_of(mut v: Vec<f64>) -> Option<f64> {
    v.retain(|x| x.is_finite());
    if v.is_empty() {
        return None;
    }
    v.sort_by(|a, b| a.total_cmp(b));
    let n = v.len();
    Some(if n % 2 == 1 { v[n / 2] } else { (v[n / 2 - 1] + v[n / 2]) / 2.0 })
}

/// Per client summary of root runs. In: JSON `{runs: [{client, depth, max_fan_out, subagents, serial_share,
/// orchestrator_share, planned, completion, replans}]}`; out: `{client: {runs, delegating_runs, median_depth,
/// median_fan_out, serial_share, orchestrator_share, planned_share, plan_recorded_runs, median_completion,
/// replans_per_run, planned_share_note}}` (`recorder_live` false: planned_share null, note "not recorded"). Depth, fan-out, serial and orchestrator shares are medians over the client's DELEGATING runs
/// (at least one sub-agent; null when there is none); planned_share = runs with a recorded plan / runs;
/// median_completion and replans_per_run are over the runs with a recorded plan (null when none).
#[pyfunction]
pub fn delegation_summary(input_json: &str) -> PyResult<String> {
    #[derive(serde::Deserialize)]
    struct In {
        #[serde(default)]
        runs: Vec<SummaryRun>,
        #[serde(default)]
        recorder_live: bool,
    }
    let i: In = decode(input_json, "delegation summary input")?;
    let mut by: std::collections::BTreeMap<&str, Vec<&SummaryRun>> = std::collections::BTreeMap::new();
    for r in &i.runs {
        by.entry(r.client.as_str()).or_default().push(r);
    }
    let mut out = serde_json::Map::new();
    for (client, runs) in by {
        let deleg: Vec<&SummaryRun> = runs.iter().copied().filter(|r| r.subagents > 0).collect();
        let planned: Vec<&SummaryRun> = runs.iter().copied().filter(|r| r.planned).collect();
        let n = runs.len();
        let replans = if planned.is_empty() {
            None
        } else {
            Some(planned.iter().map(|r| r.replans as f64).sum::<f64>() / planned.len() as f64)
        };
        out.insert(
            client.to_string(),
            serde_json::json!({
                "runs": n,
                "delegating_runs": deleg.len(),
                "median_depth": median_of(deleg.iter().map(|r| r.depth as f64).collect()),
                "median_fan_out": median_of(deleg.iter().map(|r| r.max_fan_out as f64).collect()),
                "serial_share": median_of(deleg.iter().filter_map(|r| r.serial_share).collect()),
                "orchestrator_share": median_of(deleg.iter().filter_map(|r| r.orchestrator_share).collect()),
                "planned_share": if !i.recorder_live { None } else if n > 0 { Some(planned.len() as f64 / n as f64) } else { Some(0.0) },
                "planned_share_note": if i.recorder_live { None } else { Some("not recorded") },
                "plan_recorded_runs": planned.len(),
                "median_completion": median_of(planned.iter().filter_map(|r| r.completion).collect()),
                "replans_per_run": replans,
            }),
        );
    }
    encode(&serde_json::Value::Object(out))
}

#[cfg(test)]
mod delegation_binding_tests {
    use super::*;

    #[test]
    fn summary_medians_over_delegating_runs_and_planned_share() {
        let s = delegation_summary(
            r#"{"runs":[
            {"client":"a","depth":2,"max_fan_out":3,"subagents":4,"serial_share":0.0},
            {"client":"a","depth":1,"max_fan_out":1,"subagents":1,"planned":true,"completion":0.5,"replans":2},
            {"client":"a"},
            {"client":"b"}],"recorder_live":true}"#,
        )
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&s).unwrap();
        assert_eq!(v["a"]["runs"], 3);
        assert_eq!(v["a"]["delegating_runs"], 2);
        assert_eq!(v["a"]["median_depth"], 1.5);
        assert_eq!(v["a"]["serial_share"], 0.0);
        assert!((v["a"]["planned_share"].as_f64().unwrap() - 1.0 / 3.0).abs() < 1e-12);
        assert_eq!(v["a"]["replans_per_run"], 2.0);
        assert!(v["b"]["median_depth"].is_null() && v["b"]["median_completion"].is_null());
    }

    #[test]
    fn planned_share_is_null_while_the_recorder_is_not_live() {
        let s = delegation_summary(r#"{"runs":[{"client":"a","planned":true}]}"#).unwrap();
        let v: serde_json::Value = serde_json::from_str(&s).unwrap();
        assert!(v["a"]["planned_share"].is_null());
        assert_eq!(v["a"]["planned_share_note"], "not recorded");
        assert_eq!(v["a"]["plan_recorded_runs"], 1);
    }

    #[test]
    fn plan_metrics_gates_no_plan_and_skips_unknown_rows() {
        let none = plan_metrics(r#"{"snapshots":[],"run_calls":12,"run_cost":1.0,"ended":true}"#).unwrap();
        assert!(!none.contains("no_plan"));
        let asked =
            plan_metrics(r#"{"snapshots":[],"run_calls":12,"run_cost":1.0,"ended":true,"ask_no_plan":true}"#).unwrap();
        assert!(asked.contains("no_plan"));
        let s = plan_metrics(
            r#"{"snapshots":[{"tool":"Nope","kind":"todo","items":1},
            {"tool":"update_plan","kind":"steps","items":2,"pending":1,"completed":1,"statuses":[2,0]}],
            "run_calls":3,"run_cost":1.0,"ended":true}"#,
        )
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&s).unwrap();
        assert_eq!(v["metrics"]["snapshots"], 1);
        assert_eq!(v["divergence"][0]["code"], "abandoned");
    }

    #[test]
    fn tree_nodes_carry_their_runs_own_figures() {
        let s = delegation_tree(
            r#"{"root_id":"r","runs":[
            {"run_id":"r","parent_run_id":null,"agent_label":"main","client":"codex","started_ms":0,"ended_ms":10,
             "self_cost_usd":1.0,"self_calls":2,"tool_errors":0,"redone":false,"self_time":{"wall_ms":10}},
            {"run_id":"c","parent_run_id":"r","agent_label":"x","client":"codex","started_ms":1,"ended_ms":5,
             "self_cost_usd":0.5,"self_calls":1,"tool_errors":1,"redone":true}]}"#,
        )
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&s).unwrap();
        assert_eq!(v["root"]["self_time"]["wall_ms"], 10);
        assert_eq!(v["root"]["children"][0]["tool_errors"], 1);
        assert!(v["root"]["children"][0]["self_time"].is_null());
        assert_eq!(v["root"]["subtree_cost_usd"], 1.5);
    }
}

/// `{"install": SettingsIn, "workspace"?: SettingsIn}` for `stuck_settings`.
#[derive(serde::Deserialize)]
struct StuckSettingsIn {
    #[serde(default)]
    install: cc_analytics::stuck::SettingsIn,
    #[serde(default)]
    workspace: Option<cc_analytics::stuck::SettingsIn>,
}

/// Stuck-alert settings (`cc_analytics::stuck`). In: JSON `{install: {...}, workspace?: {...}}`; out: JSON
/// `{ok: true, install, effective, limits}` or `{ok: false, errors: [..], install, limits}` (a workspace override may
/// only tighten). An unknown field is a ValueError.
#[pyfunction]
pub fn stuck_settings(input_json: &str) -> PyResult<String> {
    use cc_analytics::stuck as st;
    let i: StuckSettingsIn = decode(input_json, "stuck settings")?;
    let install = st::install_settings(&i.install);
    let limits = serde_json::json!({"min": st::MIN_MIN, "max": st::HARD_MAX_MIN, "critical_factor": st::CRITICAL_FACTOR,
                                     "max_entries": st::MAX_ENTRIES});
    let v = match i.workspace.as_ref().map(|w| st::resolve_settings(&install, w)) {
        None => serde_json::json!({"ok": true, "install": install, "effective": install, "limits": limits}),
        Some(Ok(e)) => serde_json::json!({"ok": true, "install": install, "effective": e, "limits": limits}),
        Some(Err(errors)) => serde_json::json!({"ok": false, "errors": errors, "install": install, "limits": limits}),
    };
    encode(&v)
}

/// One tick of the stuck-alert state machine (`cc_analytics::stuck::evaluate`). In: JSON `TickIn`; out: JSON
/// `{raise, update, resolve, deferred}`.
#[pyfunction]
pub fn stuck_evaluate(input_json: &str) -> PyResult<String> {
    let i: cc_analytics::stuck::TickIn = decode(input_json, "stuck tick")?;
    encode(&cc_analytics::stuck::evaluate(&i))
}

/// Findings workflow state (`cc_analytics::findings::op`): `{"op": "transition" | "merge_view" | "parse_key", ...}` in,
/// `{"ok": ..., ...}` out. Never raises on bad input (the refusal says why).
#[pyfunction]
pub fn findings_op(input_json: &str) -> String {
    cc_analytics::findings::op(input_json)
}

/// Action Center (`cc_analytics::actions::op`): `{"op": "rank" | "transition" | "verify" | "weights", ...}` in,
/// `{"ok": ..., ...}` out. Never raises on bad input (the refusal says why).
#[pyfunction]
pub fn actions_op(input_json: &str) -> String {
    cc_analytics::actions::op(input_json)
}

/// Preview before acting (`cc_analytics::preview::op`): `{"op": "simulate" | "fixes" | "fix_for_action", ...}` in,
/// `{"ok": ..., ...}` out. Never raises on bad input (the refusal says why).
#[pyfunction]
pub fn preview_op(input_json: &str) -> String {
    cc_analytics::preview::op(input_json)
}

/// `{"rows", "min"}` for [`privacy_group_floor`].
#[derive(serde::Deserialize)]
struct GroupFloorIn {
    #[serde(default)]
    rows: Vec<cc_analytics::group_floor::GroupRow>,
    #[serde(default)]
    min: u32,
    /// Optional caller-counted distinct people behind the hidden groups.
    #[serde(default)]
    remainder_people: Option<u32>,
}

/// Minimum group size reducer (`cc_analytics::group_floor::apply_floor`). In: JSON `{rows:[{key,people,values,parent}], min, remainder_people?}`;
/// out: `{rows, suppressed_all, hidden_keys}`.
#[pyfunction]
pub fn privacy_group_floor(input_json: &str) -> PyResult<String> {
    let i: GroupFloorIn = decode(input_json, "group floor input")?;
    encode(&cc_analytics::group_floor::apply_floor_with(&i.rows, i.min, i.remainder_people))
}

/// Compare two runs (`cc_analytics::run_compare`). In: JSON `{a, b, content}` (the two runs' facts the caller already
/// read under its access checks, and whether stored text may be shown); out: JSON with the fact rows and their deltas,
/// the stages side by side, the aligned spans and the conversation diff. Bad input is a ValueError.
#[pyfunction]
pub fn run_compare(input_json: &str) -> PyResult<String> {
    let i: cc_analytics::run_compare::CompareIn = decode(input_json, "run compare")?;
    encode(&cc_analytics::run_compare::compare(&i))
}

/// `{"metrics": [{metric, value, n, reason}], "mode": "off|metadata|content"}` for `agentic_assess`.
#[derive(serde::Deserialize)]
struct AgenticAssessIn {
    metrics: Vec<cc_analytics::agentic_quality::MetricIn>,
    #[serde(default)]
    mode: String,
}

/// Groups, tones, bars, definitions and drill-downs of the Agentic quality panel (`cc_analytics::agentic_quality`).
#[pyfunction]
pub fn agentic_assess(input_json: &str) -> PyResult<String> {
    let i: AgenticAssessIn = decode(input_json, "agentic assess")?;
    encode(&cc_analytics::agentic_quality::assess(&i.metrics, &i.mode))
}

/// The six signals on every node of a run's timeline tree (`cc_analytics::run_signals`). In: JSON of raw per-cell facts
/// (`SignalsIn`); out: JSON `{run_id, nodes, reconciliation, definitions}`. Bad input is a ValueError.
#[pyfunction]
pub fn run_signals(input_json: &str) -> PyResult<String> {
    let i: cc_analytics::run_signals::SignalsIn = decode(input_json, "run signals")?;
    encode(&cc_analytics::run_signals::signals(&i))
}
