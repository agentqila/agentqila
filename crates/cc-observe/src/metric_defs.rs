//! The one definition of each headline figure the Overview, Control Tower, Cost and Application views show.
//!
//! Before this module each view counted "runs", "failures", "blocked" and "spend" its own way (different window
//! anchor, root runs vs every run, run counters vs the budget ledger), so the same window showed different numbers.
//! Python/SQL only read these definitions: the unit, the window anchor and whether sub-agent (child) runs roll up
//! into the root's figure. The SQL a view builds is derived from [`Anchor`], never chosen per view.
//!
//! Each figure also declares how a widget may use it: the kind of number, the dimensions it can be split by, the keys
//! a filter may narrow on and the chart types that follow from its dimensions. That matrix is explicit data, so a
//! stored dashboard can never ask for a split the SQL cannot compute.

use serde::Serialize;

/// What one counted thing is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Unit {
    /// One top-level run (a session); its sub-agent runs are part of it.
    RootRun,
    /// One event (a request, a blocked step); events of the whole run family count.
    Event,
    /// Money, priced from the usage rows.
    Usd,
    /// Money metered by the budget ledger (a different thing from priced spend).
    BudgetUsd,
    /// Tokens.
    Tokens,
    /// A share between 0 and 1.
    Ratio,
    /// Milliseconds.
    Millis,
    /// A score or agreement figure that is neither a share nor a count (an agreement coefficient).
    Score,
}

/// The timestamp a figure's window is measured on.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Anchor {
    /// `cc_runs.started_at` of the ROOT run; a family belongs to the window its root started in.
    RootStartedAt,
    /// `cc_llm_usage.created_at` of the usage row.
    UsageCreatedAt,
    /// `cc_trace_steps.created_at` of the step.
    StepCreatedAt,
    /// `cc_budget_ledger.period` (calendar month).
    LedgerPeriod,
    /// `cc_eval_scores.created_at` of a judge-scored row.
    EvalScoreCreatedAt,
    /// `cc_judge_executions.created_at` of a judge execution.
    JudgeExecCreatedAt,
}

/// How a widget formats the number. State and badge outputs (guard state, score bands) are not metrics.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ValueKind {
    /// A count or a plain measurement (tokens, requests, milliseconds).
    Number,
    /// A share between 0 and 1.
    Ratio,
    /// Money in US dollars.
    Usd,
}

/// What a figure may be split by (a widget's `dimension`, and the keys a `filter` may narrow on).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Dimension {
    /// One total (no split).
    None,
    /// UTC day.
    Day,
    /// UTC hour.
    Hour,
    /// The root run's workspace.
    Workspace,
    /// The root run's application.
    Application,
    /// The calling agent id (usage and trace rows only).
    Agent,
    /// The priced model (usage rows only).
    Model,
    /// The client (a run's client, or a usage row's harness).
    Client,
    /// The root run's catalog namespace.
    Namespace,
    /// The judge (judge id) that scored or was executed.
    Judge,
    /// The judge version.
    JudgeVersion,
    /// The rule that queued the execution.
    Rule,
    /// The metric collection the execution ran under.
    Collection,
    /// The execution state.
    State,
    /// The code of a skipped execution.
    SkipCode,
}

impl Dimension {
    /// The wire word.
    pub fn word(self) -> &'static str {
        match self {
            Dimension::None => "none",
            Dimension::Day => "day",
            Dimension::Hour => "hour",
            Dimension::Workspace => "workspace",
            Dimension::Application => "application",
            Dimension::Agent => "agent",
            Dimension::Model => "model",
            Dimension::Client => "client",
            Dimension::Namespace => "namespace",
            Dimension::Judge => "judge",
            Dimension::JudgeVersion => "judge_version",
            Dimension::Rule => "rule",
            Dimension::Collection => "collection",
            Dimension::State => "state",
            Dimension::SkipCode => "skip_code",
        }
    }

    /// The dimension named by a wire word.
    pub fn parse(word: &str) -> Option<Dimension> {
        ALL_DIMENSIONS.iter().copied().find(|d| d.word() == word)
    }

    /// A time bucket (a series).
    pub fn is_time(self) -> bool {
        matches!(self, Dimension::Day | Dimension::Hour)
    }
}

/// Every dimension, in the order the editor lists them.
pub const ALL_DIMENSIONS: [Dimension; 15] = [
    Dimension::None, Dimension::Day, Dimension::Hour, Dimension::Workspace, Dimension::Application, Dimension::Agent,
    Dimension::Model, Dimension::Client, Dimension::Namespace, Dimension::Judge, Dimension::JudgeVersion, Dimension::Rule,
    Dimension::Collection, Dimension::State, Dimension::SkipCode,
];

/// How a figure may be drawn.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ChartType {
    /// One big number.
    Number,
    /// Line over time.
    Line,
    /// Area over time.
    Area,
    /// Bars (over time or by category).
    Bar,
    /// Stacked bars (over time, needs a breakdown).
    StackedBar,
    /// A table of rows.
    Table,
}

impl ChartType {
    /// The wire word.
    pub fn word(self) -> &'static str {
        match self {
            ChartType::Number => "number",
            ChartType::Line => "line",
            ChartType::Area => "area",
            ChartType::Bar => "bar",
            ChartType::StackedBar => "stacked_bar",
            ChartType::Table => "table",
        }
    }

    /// The chart type named by a wire word.
    pub fn parse(word: &str) -> Option<ChartType> {
        ALL_CHART_TYPES.iter().copied().find(|c| c.word() == word)
    }
}

/// Every chart type, in the order the editor lists them.
pub const ALL_CHART_TYPES: [ChartType; 6] = [
    ChartType::Number, ChartType::Line, ChartType::Area, ChartType::Bar, ChartType::StackedBar, ChartType::Table,
];

/// The chart types a dimension can be drawn with (the compatibility rule widgets validate against).
pub fn chart_types_for(d: Dimension) -> &'static [ChartType] {
    match d {
        Dimension::None => &[ChartType::Number],
        Dimension::Day | Dimension::Hour => {
            &[ChartType::Line, ChartType::Area, ChartType::Bar, ChartType::StackedBar, ChartType::Table]
        }
        _ => &[ChartType::Bar, ChartType::Table],
    }
}

use ChartType as C;
use Dimension as D;

/// Run-family figures (anchored on the root run): split by what the root run carries.
const RUN_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::Workspace, D::Application, D::Client, D::Namespace];
/// Priced usage rows.
const USAGE_DIMS: &[Dimension] =
    &[D::None, D::Day, D::Hour, D::Workspace, D::Application, D::Agent, D::Model, D::Client];
/// Usage rows with no run: no workspace, application or namespace exists for them.
const UNATTRIBUTED_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::Agent, D::Model, D::Client];
/// Per-request trace facts that belong to a run.
const STEP_RUN_DIMS: &[Dimension] =
    &[D::None, D::Day, D::Hour, D::Workspace, D::Application, D::Agent, D::Namespace];
/// Pipeline errors: every traced request, with or without a run.
const STEP_ALL_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::Agent];
/// The budget ledger: one row per workspace and month.
const LEDGER_DIMS: &[Dimension] = &[D::None, D::Workspace];

/// Judge-scored rows (`cc_eval_scores` with a judge id): split by who judged, under which rule and collection.
const JUDGE_SCORE_DIMS: &[Dimension] = &[
    D::None, D::Day, D::Hour, D::Judge, D::JudgeVersion, D::Rule, D::Collection, D::Agent, D::Application, D::Workspace, D::Client,
];
const JUDGE_SCORE_FILTERS: &[Dimension] =
    &[D::Judge, D::JudgeVersion, D::Rule, D::Collection, D::Agent, D::Application, D::Workspace, D::Client];
/// Scored share of eligible runs.
const JUDGE_COVERAGE_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::Agent, D::Application, D::Workspace, D::Rule];
const JUDGE_COVERAGE_FILTERS: &[Dimension] = &[D::Agent, D::Application, D::Workspace, D::Rule];
/// Judge spend: executions carry the model id the provider returned.
const JUDGE_SPEND_DIMS: &[Dimension] =
    &[D::None, D::Day, D::Hour, D::Judge, D::Rule, D::Collection, D::Workspace, D::Application, D::Agent, D::Model];
const JUDGE_SPEND_FILTERS: &[Dimension] = &[D::Judge, D::Rule, D::Collection, D::Workspace, D::Application, D::Agent, D::Model];
const JUDGE_EXEC_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::State, D::SkipCode, D::Judge, D::Rule];
const JUDGE_EXEC_FILTERS: &[Dimension] = &[D::State, D::SkipCode, D::Judge, D::Rule];
const JUDGE_ERROR_DIMS: &[Dimension] = &[D::None, D::Day, D::Hour, D::Judge, D::Rule];
const JUDGE_ERROR_FILTERS: &[Dimension] = &[D::Judge, D::Rule];
/// Agreement with human labels: a per-judge, per-version figure with no time bucket.
const JUDGE_KAPPA_DIMS: &[Dimension] = &[D::None, D::Judge, D::JudgeVersion];
const JUDGE_KAPPA_FILTERS: &[Dimension] = &[D::Judge, D::JudgeVersion];

const RUN_FILTERS: &[Dimension] = &[D::Workspace, D::Application, D::Client, D::Namespace];
const USAGE_FILTERS: &[Dimension] = &[D::Workspace, D::Application, D::Agent, D::Model, D::Client];
const UNATTRIBUTED_FILTERS: &[Dimension] = &[D::Agent, D::Model, D::Client];
const STEP_RUN_FILTERS: &[Dimension] = &[D::Workspace, D::Application, D::Agent, D::Namespace];
const STEP_ALL_FILTERS: &[Dimension] = &[D::Agent];
const LEDGER_FILTERS: &[Dimension] = &[D::Workspace];

/// Chart types of a metric whose dimensions include a time bucket and categories (the union of their sets).
const CHARTS_FULL: &[ChartType] = &[C::Number, C::Line, C::Area, C::Bar, C::StackedBar, C::Table];
/// A figure that exists only as one total (a share of two sources).
const ONLY_TOTAL: &[Dimension] = &[D::None];
const NO_FILTERS: &[Dimension] = &[];
/// Chart types of a total-only metric.
const CHARTS_NUMBER: &[ChartType] = &[C::Number];
/// Chart types of the ledger metric (no time bucket).
const CHARTS_CATEGORY: &[ChartType] = &[C::Number, C::Bar, C::Table];

/// One headline figure.
#[derive(Debug, Clone, Serialize)]
pub struct MetricDef {
    /// Stable key.
    pub key: &'static str,
    /// Short label the UI shows next to the number.
    pub label: &'static str,
    /// What is counted.
    pub unit: Unit,
    /// The window anchor.
    pub anchor: Anchor,
    /// Whether sub-agent runs are included (rolled up into their root's row).
    pub includes_children: bool,
    /// One sentence for the tile tooltip.
    pub tooltip: &'static str,
    /// How a widget formats the number.
    pub value_kind: ValueKind,
    /// What the figure may be split by (the matrix is data: a widget never gets a split the SQL cannot compute).
    pub dimensions: &'static [Dimension],
    /// The keys a widget filter may narrow on.
    pub filters: &'static [Dimension],
    /// The chart types its dimensions allow.
    pub chart_types: &'static [ChartType],
}

macro_rules! def {
    ($key:expr, $label:expr, $unit:expr, $anchor:expr, $children:expr, $tip:expr, $kind:expr, $dims:expr, $filters:expr,
     $charts:expr) => {
        MetricDef { key: $key, label: $label, unit: $unit, anchor: $anchor, includes_children: $children,
            tooltip: $tip, value_kind: $kind, dimensions: $dims, filters: $filters, chart_types: $charts }
    };
}

const DEFS: [MetricDef; 32] = [
    def!("runs", "runs (top-level)", Unit::RootRun, Anchor::RootStartedAt, false,
        "Top-level runs that started in the window. Sub-agent runs are not counted separately.",
        ValueKind::Number, RUN_DIMS, RUN_FILTERS, CHARTS_FULL),
    def!("failed_runs", "failed runs (top-level)", Unit::RootRun, Anchor::RootStartedAt, true,
        "Top-level runs that started in the window where the run or any of its sub-agents recorded an error.",
        ValueKind::Number, RUN_DIMS, RUN_FILTERS, CHARTS_FULL),
    def!("blocked", "blocked requests (all agents)", Unit::Event, Anchor::RootStartedAt, true,
        "Requests blocked or denied in runs that started in the window, sub-agents included.",
        ValueKind::Number, RUN_DIMS, RUN_FILTERS, CHARTS_FULL),
    def!("requests", "requests (all agents)", Unit::Event, Anchor::UsageCreatedAt, true,
        "LLM calls made in the window, by the usage timestamp, sub-agents and unattributed calls included.",
        ValueKind::Number, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("tokens_saved", "tokens saved (all agents)", Unit::Tokens, Anchor::StepCreatedAt, true,
        "Tokens removed by compression on requests in the window, sub-agents included.",
        ValueKind::Number, STEP_RUN_DIMS, STEP_RUN_FILTERS, CHARTS_FULL),
    def!("spend", "spend (priced usage)", Unit::Usd, Anchor::UsageCreatedAt, true,
        "Priced LLM usage in the window, sub-agents and unattributed calls included. Same as the Cost view.",
        ValueKind::Usd, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("budget_metered", "budget metered", Unit::BudgetUsd, Anchor::LedgerPeriod, true,
        "What budget enforcement metered this month. Only written when a budget is enforced; not the spend.",
        ValueKind::Usd, LEDGER_DIMS, LEDGER_FILTERS, CHARTS_CATEGORY),
    def!("cache_hit_rate", "cache hit rate", Unit::Ratio, Anchor::UsageCreatedAt, true,
        "Share of input tokens served from the provider cache in the window, over all priced calls.",
        ValueKind::Ratio, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("pipeline_errors", "pipeline errors", Unit::Event, Anchor::StepCreatedAt, true,
        "Traced requests in the window where an AgentQila stage failed (the request itself continued unchanged).",
        ValueKind::Number, STEP_ALL_DIMS, STEP_ALL_FILTERS, CHARTS_FULL),
    def!("unattributed_calls", "unattributed calls", Unit::Event, Anchor::UsageCreatedAt, false,
        "LLM calls in the window that are tied to no run. They have no workspace, so this is an install-wide figure: a workspace view shows it only to someone who may see the whole organization.",
        ValueKind::Number, UNATTRIBUTED_DIMS, UNATTRIBUTED_FILTERS, CHARTS_FULL),
    def!("cache_savings_usd", "provider cache savings", Unit::Usd, Anchor::UsageCreatedAt, true,
        "What the provider cache saved in the window: the cost without cache minus the priced cost.",
        ValueKind::Usd, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("compression_savings_usd", "compression savings", Unit::Usd, Anchor::StepCreatedAt, true,
        "Dollars the proxy priced as saved by compression on requests in the window, sub-agents included.",
        ValueKind::Usd, STEP_RUN_DIMS, STEP_RUN_FILTERS, CHARTS_FULL),
    def!("latency_p95_ms", "latency P95 (ms)", Unit::Millis, Anchor::UsageCreatedAt, true,
        "95th percentile of call latency in the window, over calls that recorded a latency.",
        ValueKind::Number, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("guard_warnings", "guard warnings", Unit::Event, Anchor::StepCreatedAt, true,
        "Requests in the window that a protective stage warned about, sub-agents included.",
        ValueKind::Number, STEP_RUN_DIMS, STEP_RUN_FILTERS, CHARTS_FULL),
    def!("cache_misses", "cache misses", Unit::Event, Anchor::UsageCreatedAt, true,
        "Calls in the window that re-paid a prefix the provider cache could have served (the cache-miss rule of the spend rules).",
        ValueKind::Number, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("cache_miss_cost_usd", "cost of cache misses", Unit::Usd, Anchor::UsageCreatedAt, true,
        "What the cache misses of the window cost over a cache hit, priced like the spend.",
        ValueKind::Usd, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("requests_in_runs", "requests in runs", Unit::Event, Anchor::UsageCreatedAt, true,
        "LLM calls in the window that belong to a run (the unattributed calls are not counted).",
        ValueKind::Number, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("subagent_runs", "sub-agent runs", Unit::Event, Anchor::RootStartedAt, true,
        "Sub-agent runs of the top-level runs that started in the window.",
        ValueKind::Number, RUN_DIMS, RUN_FILTERS, CHARTS_FULL),
    def!("unattributed_cost_usd", "unattributed cost", Unit::Usd, Anchor::UsageCreatedAt, false,
        "Priced cost of the LLM calls in the window that are tied to no run. Install-wide, like the unattributed call count.",
        ValueKind::Usd, UNATTRIBUTED_DIMS, UNATTRIBUTED_FILTERS, CHARTS_FULL),
    def!("compression_share_of_input", "compression share of input", Unit::Ratio, Anchor::StepCreatedAt, true,
        "Tokens saved by compression in the window as a share of all input tokens the priced calls of the window carried.",
        ValueKind::Ratio, ONLY_TOTAL, NO_FILTERS, CHARTS_NUMBER),
    def!("spend_in_runs", "spend in runs", Unit::Usd, Anchor::UsageCreatedAt, true,
        "Priced cost of the LLM calls in the window that belong to a run (the unattributed calls are not counted): the roll-up of the workspaces, the Overview's In runs figure.",
        ValueKind::Usd, USAGE_DIMS, USAGE_FILTERS, CHARTS_FULL),
    def!("side_calls", "side calls", Unit::Event, Anchor::RootStartedAt, true,
        "Child runs of the top-level runs that started in the window that no tool call started (a side call of the session).",
        ValueKind::Number, RUN_DIMS, RUN_FILTERS, CHARTS_FULL),
    def!("sent_requests", "sent to a provider", Unit::Event, Anchor::StepCreatedAt, true,
        "Requests of runs in the window that reached a provider (not stopped by a guard), sub-agents included.",
        ValueKind::Number, STEP_RUN_DIMS, STEP_RUN_FILTERS, CHARTS_FULL),
    def!("safety_events", "warned or blocked", Unit::Event, Anchor::StepCreatedAt, true,
        "Requests of the window a protective stage warned about, plus the requests blocked in runs that started in the window, sub-agents included: the Overview's Safety headline.",
        ValueKind::Number, ONLY_TOTAL, NO_FILTERS, CHARTS_NUMBER),
    def!("judge_score_mean", "judge score (mean)", Unit::Ratio, Anchor::EvalScoreCreatedAt, false,
        "Mean 0-1 score the judges gave to runs scored in the window. A judge estimate, shown with the number of scored runs.",
        ValueKind::Ratio, JUDGE_SCORE_DIMS, JUDGE_SCORE_FILTERS, CHARTS_FULL),
    def!("judge_pass_rate", "judge pass rate", Unit::Ratio, Anchor::EvalScoreCreatedAt, false,
        "Share of judge scores in the window at or above the pass bar of their collection member.",
        ValueKind::Ratio, JUDGE_SCORE_DIMS, JUDGE_SCORE_FILTERS, CHARTS_FULL),
    def!("judge_runs_scored", "runs judged", Unit::Event, Anchor::EvalScoreCreatedAt, false,
        "Judge scores written in the window (one per run and judge).",
        ValueKind::Number, JUDGE_SCORE_DIMS, JUDGE_SCORE_FILTERS, CHARTS_FULL),
    def!("judge_coverage", "judge coverage", Unit::Ratio, Anchor::JudgeExecCreatedAt, false,
        "Executions that produced a score as a share of those queued for judging in the window (skips for caps, privacy or errors lower it); read it beside any mean.",
        ValueKind::Ratio, JUDGE_COVERAGE_DIMS, JUDGE_COVERAGE_FILTERS, CHARTS_FULL),
    def!("judge_spend_usd", "judge spend", Unit::Usd, Anchor::JudgeExecCreatedAt, false,
        "What judge calls cost in the window, from the execution log. Equals the usage rows of the eval-judge harness.",
        ValueKind::Usd, JUDGE_SPEND_DIMS, JUDGE_SPEND_FILTERS, CHARTS_FULL),
    def!("judge_executions", "judge executions", Unit::Event, Anchor::JudgeExecCreatedAt, false,
        "Judge executions recorded in the window, by state and skip code.",
        ValueKind::Number, JUDGE_EXEC_DIMS, JUDGE_EXEC_FILTERS, CHARTS_FULL),
    def!("judge_error_rate", "judge error rate", Unit::Ratio, Anchor::JudgeExecCreatedAt, false,
        "Failed and dead executions as a share of the executions attempted in the window.",
        ValueKind::Ratio, JUDGE_ERROR_DIMS, JUDGE_ERROR_FILTERS, CHARTS_FULL),
    def!("judge_agreement_kappa", "judge agreement (kappa)", Unit::Score, Anchor::EvalScoreCreatedAt, false,
        "Agreement (Cohen kappa) between a judge version and human labels; needs at least 30 labels, otherwise it reads needs data.",
        ValueKind::Number, JUDGE_KAPPA_DIMS, JUDGE_KAPPA_FILTERS, CHARTS_CATEGORY),
];

/// Every definition.
pub fn all() -> &'static [MetricDef] {
    &DEFS
}

/// One definition by key.
pub fn get(key: &str) -> Option<&'static MetricDef> {
    DEFS.iter().find(|d| d.key == key)
}

/// The definitions as a JSON array.
pub fn all_json() -> String {
    serde_json::to_string(all()).unwrap_or_else(|_| "[]".into())
}

impl MetricDef {
    /// Whether the figure can be split by `d`.
    pub fn supports_dimension(&self, d: Dimension) -> bool {
        self.dimensions.contains(&d)
    }

    /// Whether a filter on `d` can narrow the figure.
    pub fn supports_filter(&self, d: Dimension) -> bool {
        self.filters.contains(&d)
    }

    /// Whether the figure can be drawn as `c` when split by `d` (both must be allowed, and the chart must suit `d`).
    pub fn supports_chart(&self, d: Dimension, c: ChartType) -> bool {
        self.supports_dimension(d) && chart_types_for(d).contains(&c)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_are_unique_and_found() {
        for d in all() {
            assert_eq!(all().iter().filter(|e| e.key == d.key).count(), 1);
            assert_eq!(get(d.key).unwrap().key, d.key);
        }
        assert!(get("nope").is_none());
    }

    #[test]
    fn counts_are_top_level_and_window_anchored_on_the_root() {
        let r = get("runs").unwrap();
        assert_eq!(r.unit, Unit::RootRun);
        assert_eq!(r.anchor, Anchor::RootStartedAt);
        assert!(!r.includes_children);
        assert_eq!(get("failed_runs").unwrap().unit, Unit::RootRun);
        assert!(get("failed_runs").unwrap().includes_children);
    }

    #[test]
    fn blocked_rolls_up_children_and_says_so() {
        let b = get("blocked").unwrap();
        assert!(b.includes_children);
        assert!(b.label.contains("all agents"));
    }

    #[test]
    fn spend_is_priced_usage_never_the_ledger() {
        let s = get("spend").unwrap();
        assert_eq!((s.unit, s.anchor), (Unit::Usd, Anchor::UsageCreatedAt));
        assert_ne!(s.unit, get("budget_metered").unwrap().unit);
        assert_eq!(get("requests").unwrap().anchor, Anchor::UsageCreatedAt);
    }

    #[test]
    fn json_lists_every_definition() {
        let v: serde_json::Value = serde_json::from_str(&all_json()).unwrap();
        assert_eq!(v.as_array().unwrap().len(), DEFS.len());
        assert_eq!(v[0]["unit"], "root_run");
        assert_eq!(v[0]["anchor"], "root_started_at");
        assert_eq!(v[0]["value_kind"], "number");
        assert!(v[0]["dimensions"].as_array().unwrap().iter().any(|d| d == "workspace"));
    }

    #[test]
    fn the_seven_original_metrics_keep_their_meaning() {
        for (key, unit, anchor) in [
            ("runs", Unit::RootRun, Anchor::RootStartedAt),
            ("failed_runs", Unit::RootRun, Anchor::RootStartedAt),
            ("blocked", Unit::Event, Anchor::RootStartedAt),
            ("requests", Unit::Event, Anchor::UsageCreatedAt),
            ("tokens_saved", Unit::Tokens, Anchor::StepCreatedAt),
            ("spend", Unit::Usd, Anchor::UsageCreatedAt),
            ("budget_metered", Unit::BudgetUsd, Anchor::LedgerPeriod),
        ] {
            let d = get(key).unwrap();
            assert_eq!((d.unit, d.anchor), (unit, anchor), "{key}");
        }
    }

    #[test]
    fn the_new_metrics_exist() {
        for key in ["cache_hit_rate", "pipeline_errors", "unattributed_calls", "cache_savings_usd",
                    "compression_savings_usd", "latency_p95_ms", "guard_warnings"] {
            assert!(get(key).is_some(), "{key}");
        }
    }

    #[test]
    fn every_metric_has_value_kind_label_tooltip_anchor() {
        for d in all() {
            assert!(!d.label.trim().is_empty(), "{} label", d.key);
            assert!(d.tooltip.trim().ends_with('.'), "{} tooltip is a sentence", d.key);
            // value kind follows the unit: money is usd, a share is a ratio, everything else a plain number
            let expect = match d.unit {
                Unit::Usd | Unit::BudgetUsd => ValueKind::Usd,
                Unit::Ratio => ValueKind::Ratio,
                _ => ValueKind::Number,
            };
            assert_eq!(d.value_kind, expect, "{} value kind", d.key);
        }
    }

    #[test]
    fn every_metric_declares_dimensions_and_chart_types() {
        for d in all() {
            assert!(d.dimensions.contains(&Dimension::None), "{} must offer the plain total", d.key);
            assert!(!d.chart_types.is_empty(), "{} chart types", d.key);
            // chart types are exactly the union of what its dimensions allow
            let mut union: Vec<ChartType> = d.dimensions.iter().flat_map(|x| chart_types_for(*x).iter().copied()).collect();
            union.sort_by_key(|c| c.word());
            union.dedup();
            let mut have: Vec<ChartType> = d.chart_types.to_vec();
            have.sort_by_key(|c| c.word());
            assert_eq!(have, union, "{} chart types", d.key);
            // every filter key is also a dimension of the metric (a filter narrows what it can split)
            for f in d.filters {
                assert!(d.dimensions.contains(f), "{} filter {} is not a dimension", d.key, f.word());
                assert!(!f.is_time() && *f != Dimension::None);
            }
            let mut ds: Vec<_> = d.dimensions.iter().map(|x| x.word()).collect();
            ds.sort_unstable();
            ds.dedup();
            assert_eq!(ds.len(), d.dimensions.len(), "{} duplicate dimension", d.key);
        }
    }

    /// The compute matrix, written out: a dimension is offered only where the metric's rows carry that column.
    /// Run-anchored rows carry the root run's workspace, application, client and namespace; usage rows carry agent,
    /// model and harness (and, through their run, workspace and application); trace steps carry agent and run;
    /// the ledger carries a workspace only; a call with no run has no workspace, application or namespace.
    #[test]
    fn no_metric_offers_a_dimension_it_cannot_compute() {
        use Dimension::*;
        let expect: &[(&str, &[Dimension])] = &[
            ("runs", &[None, Day, Hour, Workspace, Application, Client, Namespace]),
            ("failed_runs", &[None, Day, Hour, Workspace, Application, Client, Namespace]),
            ("blocked", &[None, Day, Hour, Workspace, Application, Client, Namespace]),
            ("requests", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("spend", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("cache_hit_rate", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("cache_savings_usd", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("latency_p95_ms", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("unattributed_calls", &[None, Day, Hour, Agent, Model, Client]),
            ("tokens_saved", &[None, Day, Hour, Workspace, Application, Agent, Namespace]),
            ("compression_savings_usd", &[None, Day, Hour, Workspace, Application, Agent, Namespace]),
            ("guard_warnings", &[None, Day, Hour, Workspace, Application, Agent, Namespace]),
            ("pipeline_errors", &[None, Day, Hour, Agent]),
            ("budget_metered", &[None, Workspace]),
            ("cache_misses", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("cache_miss_cost_usd", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("requests_in_runs", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("subagent_runs", &[None, Day, Hour, Workspace, Application, Client, Namespace]),
            ("unattributed_cost_usd", &[None, Day, Hour, Agent, Model, Client]),
            ("compression_share_of_input", &[None]),
            ("spend_in_runs", &[None, Day, Hour, Workspace, Application, Agent, Model, Client]),
            ("side_calls", &[None, Day, Hour, Workspace, Application, Client, Namespace]),
            ("sent_requests", &[None, Day, Hour, Workspace, Application, Agent, Namespace]),
            ("safety_events", &[None]),
            ("judge_score_mean", &[None, Day, Hour, Judge, JudgeVersion, Rule, Collection, Agent, Application, Workspace, Client]),
            ("judge_pass_rate", &[None, Day, Hour, Judge, JudgeVersion, Rule, Collection, Agent, Application, Workspace, Client]),
            ("judge_runs_scored", &[None, Day, Hour, Judge, JudgeVersion, Rule, Collection, Agent, Application, Workspace, Client]),
            ("judge_coverage", &[None, Day, Hour, Agent, Application, Workspace, Rule]),
            ("judge_spend_usd", &[None, Day, Hour, Judge, Rule, Collection, Workspace, Application, Agent, Model]),
            ("judge_executions", &[None, Day, Hour, State, SkipCode, Judge, Rule]),
            ("judge_error_rate", &[None, Day, Hour, Judge, Rule]),
            ("judge_agreement_kappa", &[None, Judge, JudgeVersion]),
        ];
        assert_eq!(expect.len(), all().len(), "every metric has a row in the matrix");
        for (key, dims) in expect {
            assert_eq!(get(key).unwrap().dimensions, *dims, "{key}");
        }
        // model only on usage-anchored metrics, and on the judge execution log (which records the model returned)
        for d in all().iter().filter(|d| d.supports_dimension(Dimension::Model)) {
            assert!(matches!(d.anchor, Anchor::UsageCreatedAt | Anchor::JudgeExecCreatedAt), "{}", d.key);
        }
    }

    #[test]
    fn the_unattributed_figures_say_they_are_install_wide() {
        for key in ["unattributed_calls", "unattributed_cost_usd"] {
            let d = get(key).unwrap();
            assert!(d.tooltip.contains("nstall-wide"), "{key}: the tooltip must say the figure is install-wide");
            assert!(!d.supports_filter(Dimension::Workspace) && !d.supports_dimension(Dimension::Workspace), "{key}");
        }
        assert!(get("unattributed_calls").unwrap().tooltip.contains("whole organization"));
    }

    #[test]
    fn the_sub_line_metrics_exist() {
        for key in ["cache_misses", "cache_miss_cost_usd", "requests_in_runs", "subagent_runs", "unattributed_cost_usd", "compression_share_of_input"] {
            assert!(get(key).is_some(), "{key}");
        }
    }

    #[test]
    fn the_parity_metrics_exist_and_the_safety_headline_is_one_total() {
        for key in ["spend_in_runs", "side_calls", "sent_requests", "safety_events"] {
            assert!(get(key).is_some(), "{key}");
        }
        let s = get("safety_events").unwrap();
        assert_eq!((s.unit, s.dimensions, s.filters), (Unit::Event, ONLY_TOTAL, NO_FILTERS));
        assert_eq!(get("spend_in_runs").unwrap().unit, get("spend").unwrap().unit, "a share of the spend is comparable");
    }

    #[test]
    fn the_eight_judge_metrics_exist_and_only_the_execution_log_has_state_and_skip_code() {
        let keys = ["judge_score_mean", "judge_pass_rate", "judge_runs_scored", "judge_coverage", "judge_spend_usd",
                    "judge_executions", "judge_error_rate", "judge_agreement_kappa"];
        for k in keys {
            assert!(get(k).is_some(), "{k}");
        }
        for d in all().iter().filter(|d| d.supports_dimension(Dimension::State) || d.supports_dimension(Dimension::SkipCode)) {
            assert_eq!(d.anchor, Anchor::JudgeExecCreatedAt, "{}", d.key);
        }
        assert_eq!(get("judge_spend_usd").unwrap().unit, Unit::Usd);
        assert_eq!(Dimension::parse("judge_version"), Some(Dimension::JudgeVersion));
        assert!(!get("judge_agreement_kappa").unwrap().supports_dimension(Dimension::Day), "kappa has no time series");
    }

    #[test]
    fn chart_compatibility_follows_the_dimension() {
        let s = get("spend").unwrap();
        assert!(s.supports_chart(Dimension::None, ChartType::Number));
        assert!(!s.supports_chart(Dimension::None, ChartType::Line));
        assert!(s.supports_chart(Dimension::Day, ChartType::StackedBar));
        assert!(!s.supports_chart(Dimension::Model, ChartType::Line));
        assert!(!get("pipeline_errors").unwrap().supports_dimension(Dimension::Model));
        assert_eq!(Dimension::parse("day"), Some(Dimension::Day));
        assert_eq!(ChartType::parse("stacked_bar"), Some(ChartType::StackedBar));
        assert_eq!(ChartType::parse("pie"), None);
    }
}
