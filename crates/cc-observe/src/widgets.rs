//! Widget dashboards: the one definition of what a widget is, which combinations are valid, and the curated dashboards.
//!
//! A widget is a catalogue metric (`metric_defs`) drawn one of a few ways, or a named `panel` that wraps an existing
//! special visual unchanged. Python stores and queries; React renders; neither decides what is valid. A stored
//! dashboard can therefore never describe a metric, dimension, chart or filter this module would not accept.
//!
//! The curated dashboards (`overview`, `control_tower`, `cost`) are constants here, never database rows. They cover
//! every row of the parity tables in the design spec (sections 7.1-7.3): every figure, chart, table and panel the
//! Classic pages show is a widget or a named panel.

use crate::metric_defs::{self, ChartType, Dimension};
use serde_json::{json, Map, Value};

/// Columns of the dashboard grid.
pub const GRID_COLUMNS: i64 = 12;
/// Widget size bounds (grid units).
pub const MAX_WIDTH: i64 = 12;
/// Tallest widget (grid rows).
pub const MAX_HEIGHT: i64 = 8;
/// Furthest row a widget may start on.
pub const MAX_Y: i64 = 200;
/// Most widgets one dashboard may hold.
pub const MAX_WIDGETS: usize = 60;
/// Most values one filter list may hold.
pub const MAX_FILTER_VALUES: usize = 50;
/// Most sub-figures one tile may show under its number.
pub const MAX_SUBS: usize = 6;

/// The widget kinds.
pub const KINDS: [&str; 5] = ["stat", "series", "bar", "table", "panel"];
/// The widget sources.
pub const SOURCES: [&str; 3] = ["metrics", "runs", "panel"];
/// The pages a dashboard belongs to.
pub const PAGES: [&str; 3] = ["overview", "control_tower", "cost"];
/// Global filter bar controls a dashboard can offer.
pub const FILTER_BAR: [&str; 4] = ["window", "workspace", "application", "agent"];
/// Footer items a dashboard can show.
pub const FOOTER: [&str; 3] = ["as_of", "updated_ago", "spend_scope"];
/// Time ranges the global filter offers (`period`: the current budget month to date, as the Cost page).
pub const WINDOWS: [&str; 5] = ["24h", "7d", "30d", "90d", "period"];
/// The filter bar's label of each window id (same order as `WINDOWS`); the schema lists `{id, label}` pairs.
pub const WINDOW_LABELS: [&str; 5] = ["Last 24 hours", "Last 7 days", "Last 30 days", "Last 90 days", "This month"];
/// Compare options.
pub const COMPARES: [&str; 2] = ["none", "previous_window"];
/// Badges a tile or table may carry (the status comes from the Rust budget rules).
pub const BADGES: [&str; 1] = ["budget_status"];
/// Sort orders of a `runs` table.
pub const RUN_SORTS: [&str; 2] = ["cost_desc", "started_desc"];

const WIDGET_KEYS: [&str; 26] = [
    "id", "kind", "source", "metric", "dimension", "filter", "chart_type", "compare", "size", "pos", "panel", "title",
    "testid", "no_data", "window", "breakdown", "subs", "link", "limit", "sort", "region", "trend", "badge", "subtitle",
    "hint", "pinned",
];
const DASHBOARD_KEYS: [&str; 7] = ["widgets", "regions", "filter_bar", "footer", "fixed_panels", "guide", "default_window"];
const REGION_KEYS: [&str; 7] = ["id", "title", "testid", "collapsible", "collapsed", "guide", "anchor"];

/// One entry of the panel registry: an existing visual React renders unchanged.
pub struct Panel {
    /// Stable key a widget names.
    pub key: &'static str,
    /// Label the editor shows.
    pub label: &'static str,
    /// The React component (or inline block) the renderer mounts.
    pub component: &'static str,
    /// The pages it may appear on.
    pub pages: &'static [&'static str],
}

const OV: &[&str] = &["overview"];
const CO: &[&str] = &["cost"];

/// Every panel a widget may wrap.
pub const PANELS: [Panel; 31] = [
    Panel { key: "platform_strip", label: "Platform strip", component: "PlatformStrip", pages: OV },
    Panel { key: "needs_attention", label: "Needs attention", component: "NeedsAttention", pages: OV },
    Panel { key: "attention_count", label: "Decisions and findings", component: "Overview.AttentionOutcome", pages: OV },
    Panel { key: "running_now", label: "Running now and quiet runs", component: "RunningNowSection", pages: OV },
    Panel { key: "guard_tile", label: "Guard", component: "Overview.GuardTile", pages: OV },
    Panel { key: "evaluation_tile", label: "Evaluation", component: "Overview.InsightTile(evaluation)", pages: OV },
    Panel { key: "observability_tile", label: "Observability", component: "Overview.InsightTile(observability)", pages: OV },
    Panel { key: "origin_coverage", label: "Origin coverage", component: "PathSplit.CoverageTile", pages: OV },
    Panel { key: "path_split", label: "By path", component: "PathSplit", pages: OV },
    Panel { key: "llm_spend", label: "LLM spend", component: "LlmSpendPanel", pages: OV },
    Panel { key: "top_fixes", label: "Top fixes", component: "TopFixesPanel", pages: OV },
    Panel { key: "pipeline_graph", label: "Pipeline across runs", component: "TraceFlowGraph", pages: OV },
    Panel { key: "trend_overhead", label: "Added by AgentQila, P95", component: "Trend.TrendTile(overhead)", pages: OV },
    Panel { key: "trend_anomalies", label: "Anomalies per day", component: "Trend.TrendTile(anomalies)", pages: OV },
    Panel { key: "trend_held", label: "Held requests per day", component: "Trend.TrendTile(held)", pages: OV },
    Panel { key: "trend_card_overhead", label: "Added latency by AgentQila", component: "Trend.TrendCard(overhead)", pages: OV },
    Panel { key: "spend_forecast", label: "Forecast, this month", component: "account/Cost.ForecastTile", pages: CO },
    Panel { key: "comp_smaller_by", label: "Smaller by", component: "Compression.SmallerByTile", pages: CO },
    Panel { key: "comp_touched", label: "Requests touched", component: "Compression.TouchedTile", pages: CO },
    Panel { key: "comp_quality", label: "Quality change", component: "Compression.QualityTile", pages: CO },
    Panel { key: "comp_stages", label: "Stages acting", component: "Compression.StagesTile", pages: CO },
    Panel { key: "comp_stage_table", label: "Compression stages", component: "Compression.StageTable", pages: CO },
    Panel { key: "comp_reach", label: "What compression could touch", component: "Compression.Reach", pages: CO },
    Panel { key: "comp_shadow", label: "What compression would save", component: "Compression.Shadow", pages: CO },
    Panel { key: "comp_idle", label: "Where nothing was eligible", component: "Compression.Idle", pages: CO },
    Panel { key: "models_drill", label: "By model (drill-down)", component: "ModelsView", pages: CO },
    Panel { key: "comp_bands", label: "Did compression hurt quality?", component: "Compression.QualityBands", pages: CO },
    Panel { key: "comp_dictionary", label: "Dictionary and budget", component: "Compression.DictionaryBudget", pages: CO },
    Panel { key: "savings_story", label: "Savings story", component: "Compression.SavingsStory", pages: CO },
    Panel { key: "comp_actions", label: "Stage and level changes", component: "Compression.ActionsNote", pages: CO },
    Panel { key: "output_split", label: "Output split", component: "ds/OutputSplitPanel", pages: CO },
];

/// A readable validation error: the field and what is wrong.
fn err(field: &str, message: impl Into<String>) -> Value {
    json!({"field": field, "message": message.into()})
}

fn is_ident(s: &str, max: usize) -> bool {
    let mut cs = s.chars();
    matches!(cs.next(), Some(c) if c.is_ascii_lowercase() || c.is_ascii_digit())
        && s.len() <= max
        && cs.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-' || c == '.')
}

fn str_of<'a>(m: &'a Map<String, Value>, k: &str, errors: &mut Vec<Value>, field: &str) -> Option<&'a str> {
    match m.get(k) {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        Some(_) => {
            errors.push(err(field, format!("`{k}` must be text")));
            None
        }
    }
}

fn int_of(v: &Value) -> Option<i64> {
    v.as_i64()
}

fn default_chart(kind: &str) -> &'static str {
    match kind {
        "stat" => "number",
        "series" => "line",
        "bar" => "bar",
        _ => "table",
    }
}

fn default_size(kind: &str) -> (i64, i64) {
    match kind {
        "stat" => (3, 2),
        "series" | "bar" => (6, 4),
        _ => (12, 4),
    }
}

fn in_list(list: &[&str], s: &str) -> bool {
    list.contains(&s)
}

fn list_words(list: &[&str]) -> String {
    list.join(", ")
}

/// Validate one widget on `page` (None: any page). Returns the errors and the normalised widget.
pub fn validate_widget(v: &Value, page: Option<&str>) -> (Vec<Value>, Value) {
    let mut errors: Vec<Value> = Vec::new();
    let Some(m) = v.as_object() else {
        return (vec![err("widget", "a widget must be an object")], Value::Null);
    };
    let id = m.get("id").and_then(|x| x.as_str()).unwrap_or("");
    let f = |name: &str| if id.is_empty() { name.to_string() } else { format!("{id}.{name}") };
    for k in m.keys() {
        if !WIDGET_KEYS.contains(&k.as_str()) {
            errors.push(err(&f(k), format!("unknown key `{k}`")));
        }
    }
    if !is_ident(id, 48) || id.contains('.') {
        errors.push(err("id", "id must be 1-48 characters of a-z, 0-9, _ or -"));
    }
    let kind = str_of(m, "kind", &mut errors, &f("kind")).unwrap_or("");
    if !in_list(&KINDS, kind) {
        errors.push(err(&f("kind"), format!("kind must be one of {}", list_words(&KINDS))));
        return (errors, Value::Null);
    }
    let source = str_of(m, "source", &mut errors, &f("source"))
        .unwrap_or(if kind == "panel" { "panel" } else { "metrics" });
    let source_ok = match kind {
        "panel" => source == "panel",
        "table" => source == "metrics" || source == "runs",
        _ => source == "metrics",
    };
    if !in_list(&SOURCES, source) || !source_ok {
        errors.push(err(&f("source"), format!("a {kind} widget cannot use source `{source}`")));
    }

    let mut out = Map::new();
    out.insert("id".into(), json!(id));
    out.insert("kind".into(), json!(kind));
    out.insert("source".into(), json!(source));

    // text-like fields
    for (k, max) in [("title", 120usize), ("subtitle", 200), ("hint", 300)] {
        if let Some(s) = str_of(m, k, &mut errors, &f(k)) {
            if s.chars().count() > max {
                errors.push(err(&f(k), format!("`{k}` is at most {max} characters")));
            }
            out.insert(k.into(), json!(s));
        }
    }
    for k in ["testid", "no_data", "region"] {
        if let Some(s) = str_of(m, k, &mut errors, &f(k)) {
            if !is_ident(s, 64) {
                errors.push(err(&f(k), format!("`{k}` must be 1-64 characters of a-z, 0-9, _ - or .")));
            }
            out.insert(k.into(), json!(s));
        }
    }
    if let Some(s) = str_of(m, "link", &mut errors, &f("link")) {
        if !(s.starts_with('/') || s.starts_with('#')) || s.len() > 200 || s.contains("//") || s.contains(char::is_whitespace) {
            errors.push(err(&f("link"), "link must be a path starting with / or an anchor starting with #"));
        }
        out.insert("link".into(), json!(s));
    }

    if kind == "panel" {
        for k in ["metric", "dimension", "filter", "chart_type", "compare", "window", "breakdown", "subs", "limit", "sort", "trend", "badge", "pinned"] {
            if m.contains_key(k) {
                errors.push(err(&f(k), format!("a panel widget takes no `{k}`")));
            }
        }
        match str_of(m, "panel", &mut errors, &f("panel")) {
            None => errors.push(err(&f("panel"), "a panel widget names a panel from the registry")),
            Some(p) => match PANELS.iter().find(|x| x.key == p) {
                None => errors.push(err(&f("panel"), format!("unknown panel `{p}`"))),
                Some(entry) => {
                    if let Some(pg) = page {
                        if !entry.pages.contains(&pg) {
                            errors.push(err(&f("panel"), format!("panel `{p}` is not available on the {pg} page")));
                        }
                    }
                    out.insert("panel".into(), json!(p));
                }
            },
        }
    } else {
        if m.contains_key("panel") {
            errors.push(err(&f("panel"), format!("only a panel widget names a panel (this is a {kind})")));
        }
        validate_data_widget(m, kind, source, &f, &mut errors, &mut out);
    }

    // size and position
    let (dw, dh) = default_size(kind);
    let (mut w, mut h) = (dw, dh);
    match m.get("size") {
        None | Some(Value::Null) => {}
        Some(Value::Object(s)) => {
            for k in s.keys() {
                if k != "w" && k != "h" {
                    errors.push(err(&f("size"), format!("unknown key `{k}` in size")));
                }
            }
            match (s.get("w").and_then(int_of), s.get("h").and_then(int_of)) {
                (Some(a), Some(b)) if (1..=MAX_WIDTH).contains(&a) && (1..=MAX_HEIGHT).contains(&b) => {
                    w = a;
                    h = b;
                }
                _ => errors.push(err(&f("size"), format!("size needs whole w 1-{MAX_WIDTH} and h 1-{MAX_HEIGHT}"))),
            }
        }
        Some(_) => errors.push(err(&f("size"), "size must be {w, h}")),
    }
    let (mut x, mut y) = (0, 0);
    match m.get("pos") {
        None | Some(Value::Null) => {}
        Some(Value::Object(p)) => {
            for k in p.keys() {
                if k != "x" && k != "y" {
                    errors.push(err(&f("pos"), format!("unknown key `{k}` in pos")));
                }
            }
            match (p.get("x").and_then(int_of), p.get("y").and_then(int_of)) {
                (Some(a), Some(b)) if a >= 0 && (0..=MAX_Y).contains(&b) && a + w <= GRID_COLUMNS => {
                    x = a;
                    y = b;
                }
                _ => errors.push(err(&f("pos"), format!("pos needs x >= 0 with x + w <= {GRID_COLUMNS} and y 0-{MAX_Y}"))),
            }
        }
        Some(_) => errors.push(err(&f("pos"), "pos must be {x, y}")),
    }
    out.insert("size".into(), json!({"w": w, "h": h}));
    out.insert("pos".into(), json!({"x": x, "y": y}));
    (errors, Value::Object(out))
}

fn dimension_of(m: &Map<String, Value>, key: &str, errors: &mut Vec<Value>, field: &str) -> Option<Dimension> {
    let s = str_of(m, key, errors, field)?;
    match Dimension::parse(s) {
        Some(d) => Some(d),
        None => {
            errors.push(err(field, format!("unknown {key} `{s}`")));
            None
        }
    }
}

fn validate_data_widget(
    m: &Map<String, Value>,
    kind: &str,
    source: &str,
    f: &dyn Fn(&str) -> String,
    errors: &mut Vec<Value>,
    out: &mut Map<String, Value>,
) {
    if source == "runs" {
        // the runs table: no metric, a fixed table of runs
        for k in ["metric", "dimension", "filter", "chart_type", "compare", "breakdown", "subs", "window", "trend", "badge"] {
            if m.contains_key(k) {
                errors.push(err(&f(k), format!("a runs table takes no `{k}`")));
            }
        }
        let sort = str_of(m, "sort", errors, &f("sort")).unwrap_or("cost_desc");
        if !in_list(&RUN_SORTS, sort) {
            errors.push(err(&f("sort"), format!("sort must be one of {}", list_words(&RUN_SORTS))));
        }
        let limit = m.get("limit").map(|v| v.as_i64()).unwrap_or(Some(10));
        match limit {
            Some(l) if (1..=100).contains(&l) => {
                out.insert("limit".into(), json!(l));
            }
            _ => errors.push(err(&f("limit"), "limit must be a whole number 1-100")),
        }
        out.insert("sort".into(), json!(sort));
        return;
    }
    for k in ["limit", "sort"] {
        if m.contains_key(k) {
            errors.push(err(&f(k), format!("`{k}` is only for a runs table")));
        }
    }
    let key = str_of(m, "metric", errors, &f("metric")).unwrap_or("");
    let def = metric_defs::get(key);
    if def.is_none() {
        errors.push(err(&f("metric"), if key.is_empty() { "a metric is required".to_string() } else { format!("unknown metric `{key}`") }));
    } else {
        out.insert("metric".into(), json!(key));
    }
    let dim = dimension_of(m, "dimension", errors, &f("dimension")).unwrap_or(Dimension::None);
    out.insert("dimension".into(), json!(dim.word()));
    let kind_dim_ok = match kind {
        "stat" => dim == Dimension::None,
        "series" => dim.is_time(),
        "bar" => !dim.is_time() && dim != Dimension::None,
        _ => dim != Dimension::None,
    };
    if !kind_dim_ok {
        let want = match kind {
            "stat" => "no dimension (a single number)",
            "series" => "a time dimension (day or hour)",
            "bar" => "a category dimension (workspace, application, agent, model, client or namespace)",
            _ => "a dimension to list by",
        };
        errors.push(err(&f("dimension"), format!("a {kind} widget needs {want}, not `{}`", dim.word())));
    }
    if let Some(d) = def {
        if !d.supports_dimension(dim) {
            errors.push(err(&f("dimension"), format!("{} cannot be split by {}", d.key, dim.word())));
        }
    }
    // chart type
    let chart_word = str_of(m, "chart_type", errors, &f("chart_type")).unwrap_or(default_chart(kind));
    match ChartType::parse(chart_word) {
        None => errors.push(err(&f("chart_type"), format!("unknown chart type `{chart_word}`"))),
        Some(c) => {
            let kind_ok = match kind {
                "stat" => c == ChartType::Number,
                "series" => matches!(c, ChartType::Line | ChartType::Area | ChartType::Bar | ChartType::StackedBar),
                "bar" => c == ChartType::Bar,
                _ => c == ChartType::Table,
            };
            if !kind_ok {
                errors.push(err(&f("chart_type"), format!("a {kind} widget cannot be drawn as {chart_word}")));
            } else if def.is_some() && kind_dim_ok && !def.map(|d| d.supports_chart(dim, c)).unwrap_or(false) {
                errors.push(err(&f("chart_type"), format!("{chart_word} does not suit a split by {}", dim.word())));
            }
            if c == ChartType::StackedBar && !m.contains_key("breakdown") {
                errors.push(err(&f("breakdown"), "a stacked bar needs a breakdown"));
            }
        }
    }
    out.insert("chart_type".into(), json!(chart_word));
    // filter
    let mut filter = Map::new();
    match m.get("filter") {
        None | Some(Value::Null) => {}
        Some(Value::Object(fm)) => {
            for (k, vals) in fm {
                let fd = Dimension::parse(k);
                let allowed = fd.zip(def).map(|(d, md)| md.supports_filter(d)).unwrap_or(false);
                if !allowed {
                    errors.push(err(&f("filter"), format!("{} cannot be filtered by {k}", if key.is_empty() { "this metric" } else { key })));
                    continue;
                }
                match vals.as_array() {
                    Some(a) if a.len() <= MAX_FILTER_VALUES && a.iter().all(|s| s.as_str().map(|t| !t.is_empty() && t.len() <= 128).unwrap_or(false)) => {
                        if !a.is_empty() {
                            filter.insert(k.clone(), vals.clone());
                        }
                    }
                    _ => errors.push(err(&f("filter"), format!("filter `{k}` must be a list of up to {MAX_FILTER_VALUES} texts"))),
                }
            }
        }
        Some(_) => errors.push(err(&f("filter"), "filter must be an object of lists")),
    }
    out.insert("filter".into(), Value::Object(filter));
    // compare
    let compare = str_of(m, "compare", errors, &f("compare")).unwrap_or("none");
    if !in_list(&COMPARES, compare) {
        errors.push(err(&f("compare"), format!("compare must be one of {}", list_words(&COMPARES))));
    } else if compare != "none" && kind != "stat" {
        errors.push(err(&f("compare"), "only a stat can compare with the previous window"));
    }
    out.insert("compare".into(), json!(compare));
    // window pin
    match m.get("window") {
        None | Some(Value::Null) => {
            if def.map(|d| d.anchor == metric_defs::Anchor::LedgerPeriod).unwrap_or(false) {
                errors.push(err(&f("window"), format!("{key} is a monthly figure: set window to \"month\"")));
            }
        }
        Some(Value::String(w)) if w == "month" => {
            out.insert("window".into(), json!("month"));
        }
        Some(_) => errors.push(err(&f("window"), "window may only pin \"month\" (the time range comes from the filter bar)")),
    }
    // breakdown
    if let Some(bd) = dimension_of(m, "breakdown", errors, &f("breakdown")) {
        if kind != "series" {
            errors.push(err(&f("breakdown"), "only a series can break down by a second dimension"));
        } else if bd.is_time() || bd == Dimension::None || bd == dim {
            errors.push(err(&f("breakdown"), "breakdown must be a category dimension other than the series dimension"));
        } else if def.map(|d| !d.supports_dimension(bd)).unwrap_or(false) {
            errors.push(err(&f("breakdown"), format!("{key} cannot be split by {}", bd.word())));
        }
        out.insert("breakdown".into(), json!(bd.word()));
    }
    // subs
    match m.get("subs") {
        None | Some(Value::Null) => {}
        Some(Value::Array(a)) => {
            if kind != "stat" && kind != "table" {
                errors.push(err(&f("subs"), "only a stat or a table shows sub-figures"));
            }
            if a.len() > MAX_SUBS {
                errors.push(err(&f("subs"), format!("at most {MAX_SUBS} sub-figures")));
            }
            let mut ok = Vec::new();
            for s in a {
                match s.as_str().and_then(metric_defs::get) {
                    Some(sd) if sd.key != key => ok.push(json!(sd.key)),
                    Some(_) => errors.push(err(&f("subs"), "a sub-figure must differ from the metric")),
                    None => errors.push(err(&f("subs"), format!("unknown sub-figure metric {s}"))),
                }
            }
            out.insert("subs".into(), Value::Array(ok));
        }
        Some(_) => errors.push(err(&f("subs"), "subs must be a list of metric keys")),
    }
    // trend / pinned / badge
    for k in ["trend", "pinned"] {
        match m.get(k) {
            None | Some(Value::Null) => {}
            Some(Value::Bool(b)) => {
                if k == "trend" && kind != "stat" {
                    errors.push(err(&f(k), "only a stat can show a trend"));
                }
                out.insert(k.into(), json!(b));
            }
            Some(_) => errors.push(err(&f(k), format!("`{k}` must be true or false"))),
        }
    }
    if let Some(b) = str_of(m, "badge", errors, &f("badge")) {
        let fits = (kind == "stat" && key == "budget_metered") || (kind == "table" && dim == Dimension::Workspace);
        if !in_list(&BADGES, b) {
            errors.push(err(&f("badge"), format!("badge must be one of {}", list_words(&BADGES))));
        } else if !fits {
            errors.push(err(&f("badge"), "the budget badge fits the budget tile and a by-workspace table only"));
        }
        out.insert("badge".into(), json!(b));
    }
}

/// `{ok, errors, spec}` of one widget given as JSON text.
pub fn widget_validate_json(spec_json: &str, page: Option<&str>) -> String {
    let (errors, spec) = match serde_json::from_str::<Value>(spec_json) {
        Ok(v) => validate_widget(&v, page),
        Err(e) => (vec![err("widget", format!("not valid JSON: {e}"))], Value::Null),
    };
    json!({"ok": errors.is_empty(), "errors": errors, "spec": if errors.is_empty() { spec } else { Value::Null }}).to_string()
}

/// Validate a whole dashboard spec of `page`. `curated`: the Rust constants may carry `fixed_panels`.
pub fn validate_dashboard(v: &Value, page: &str, curated: bool) -> (Vec<Value>, Value) {
    let mut errors = Vec::new();
    if !in_list(&PAGES, page) {
        return (vec![err("page", format!("page must be one of {}", list_words(&PAGES)))], Value::Null);
    }
    let Some(m) = v.as_object() else {
        return (vec![err("dashboard", "a dashboard must be an object")], Value::Null);
    };
    for k in m.keys() {
        let meta = curated && matches!(k.as_str(), "key" | "page" | "name" | "version" | "read_only");
        if !meta && !DASHBOARD_KEYS.contains(&k.as_str()) {
            errors.push(err(k, format!("unknown key `{k}`")));
        }
    }
    if m.contains_key("fixed_panels") && !curated {
        errors.push(err("fixed_panels", "only a curated dashboard lists fixed panels"));
    }
    let mut out = Map::new();
    // regions
    let mut region_ids: Vec<String> = Vec::new();
    let mut regions = Vec::new();
    match m.get("regions") {
        None | Some(Value::Null) => {}
        Some(Value::Array(a)) => {
            for r in a {
                let Some(rm) = r.as_object() else {
                    errors.push(err("regions", "a region must be an object"));
                    continue;
                };
                for k in rm.keys() {
                    if !REGION_KEYS.contains(&k.as_str()) {
                        errors.push(err("regions", format!("unknown key `{k}` in a region")));
                    }
                }
                let id = rm.get("id").and_then(|x| x.as_str()).unwrap_or("");
                if !is_ident(id, 48) {
                    errors.push(err("regions", "a region id must be 1-48 characters of a-z, 0-9, _ - or ."));
                } else if region_ids.iter().any(|x| x == id) {
                    errors.push(err("regions", format!("duplicate region id `{id}`")));
                } else {
                    region_ids.push(id.to_string());
                }
                match rm.get("anchor") {
                    None | Some(Value::Null) => {}
                    Some(Value::String(a)) if is_ident(a, 48) => {}
                    Some(_) => errors.push(err("regions", "a region anchor is null (first) or the id of the widget it follows")),
                }
                regions.push(r.clone());
            }
        }
        Some(_) => errors.push(err("regions", "regions must be a list")),
    }
    out.insert("regions".into(), Value::Array(regions));
    // widgets
    let mut widgets = Vec::new();
    let mut ids: Vec<String> = Vec::new();
    match m.get("widgets") {
        Some(Value::Array(a)) => {
            if a.len() > MAX_WIDGETS {
                errors.push(err("widgets", format!("a dashboard holds at most {MAX_WIDGETS} widgets")));
            }
            for w in a {
                let (e, norm) = validate_widget(w, Some(page));
                errors.extend(e);
                if let Some(id) = norm.get("id").and_then(|x| x.as_str()) {
                    if ids.iter().any(|x| x == id) {
                        errors.push(err("widgets", format!("duplicate widget id `{id}`")));
                    }
                    ids.push(id.to_string());
                }
                if let Some(r) = norm.get("region").and_then(|x| x.as_str()) {
                    if !region_ids.iter().any(|x| x == r) {
                        errors.push(err("widgets", format!("widget {} names an unknown region `{r}`", norm["id"])));
                    }
                }
                widgets.push(norm);
            }
        }
        _ => errors.push(err("widgets", "widgets must be a list")),
    }
    out.insert("widgets".into(), Value::Array(widgets));
    for (k, allowed) in [("filter_bar", &FILTER_BAR[..]), ("footer", &FOOTER[..])] {
        match m.get(k) {
            None | Some(Value::Null) => {
                out.insert(k.into(), json!([]));
            }
            Some(Value::Array(a)) if a.iter().all(|x| x.as_str().map(|s| allowed.contains(&s)).unwrap_or(false)) => {
                out.insert(k.into(), Value::Array(a.clone()));
            }
            Some(_) => errors.push(err(k, format!("{k} may hold only: {}", list_words(allowed)))),
        }
    }
    match m.get("default_window") {
        None | Some(Value::Null) => {
            out.insert("default_window".into(), json!("7d"));
        }
        Some(Value::String(w)) if in_list(&WINDOWS, w) => {
            out.insert("default_window".into(), json!(w));
        }
        Some(_) => errors.push(err("default_window", format!("default_window must be one of {}", list_words(&WINDOWS)))),
    }
    if let Some(g) = m.get("guide") {
        out.insert("guide".into(), g.clone());
    }
    if let Some(fp) = m.get("fixed_panels") {
        out.insert("fixed_panels".into(), fp.clone());
    }
    (errors, Value::Object(out))
}

/// `{ok, errors, spec}` of a dashboard given as JSON text.
pub fn dashboard_validate_json(spec_json: &str, page: &str) -> String {
    let (errors, spec) = match serde_json::from_str::<Value>(spec_json) {
        Ok(v) => validate_dashboard(&v, page, false),
        Err(e) => (vec![err("dashboard", format!("not valid JSON: {e}"))], Value::Null),
    };
    json!({"ok": errors.is_empty(), "errors": errors, "spec": if errors.is_empty() { spec } else { Value::Null }}).to_string()
}

/// What the editor and the validator offer: metrics with their dimensions, filters and charts; sizes; panels.
pub fn schema_json() -> String {
    let metrics: Value = serde_json::from_str(&metric_defs::all_json()).unwrap_or(Value::Null);
    let dims: Vec<Value> = metric_defs::ALL_DIMENSIONS
        .iter()
        .map(|d| json!({"key": d.word(), "time": d.is_time(),
                        "chart_types": metric_defs::chart_types_for(*d).iter().map(|c| c.word()).collect::<Vec<_>>()}))
        .collect();
    let panels: Vec<Value> = PANELS
        .iter()
        .map(|p| json!({"key": p.key, "label": p.label, "component": p.component, "pages": p.pages}))
        .collect();
    json!({
        "metrics": metrics, "dimensions": dims,
        "chart_types": metric_defs::ALL_CHART_TYPES.iter().map(|c| c.word()).collect::<Vec<_>>(),
        "kinds": [
            {"key": "stat", "dimension": "none", "chart_types": ["number"], "default_size": {"w": 3, "h": 2}},
            {"key": "series", "dimension": "time", "chart_types": ["line", "area", "bar", "stacked_bar"], "default_size": {"w": 6, "h": 4}},
            {"key": "bar", "dimension": "category", "chart_types": ["bar"], "default_size": {"w": 6, "h": 4}},
            {"key": "table", "dimension": "any", "chart_types": ["table"], "default_size": {"w": 12, "h": 4}},
            {"key": "panel", "dimension": null, "chart_types": [], "default_size": {"w": 12, "h": 4}},
        ],
        "sources": SOURCES, "pages": PAGES, "windows": WINDOWS.iter().zip(WINDOW_LABELS).map(|(id, label)| json!({"id": id, "label": label})).collect::<Vec<_>>(), "compares": COMPARES, "badges": BADGES,
        "run_sorts": RUN_SORTS, "filter_bar": FILTER_BAR, "footer": FOOTER, "panels": panels,
        "pinned_windows": ["month"],
        "bounds": {"columns": GRID_COLUMNS, "max_w": MAX_WIDTH, "max_h": MAX_HEIGHT, "max_y": MAX_Y,
                   "max_widgets": MAX_WIDGETS, "max_filter_values": MAX_FILTER_VALUES, "max_subs": MAX_SUBS},
    })
    .to_string()
}

// --- the curated dashboards ---------------------------------------------------------------------------------------

/// Version of the curated set; a duplicate remembers it so "the original changed" can be told.
pub const CURATED_VERSION: i64 = 1;

struct W(Map<String, Value>);

impl W {
    fn new(id: &str, kind: &str) -> W {
        let mut m = Map::new();
        m.insert("id".into(), json!(id));
        m.insert("kind".into(), json!(kind));
        W(m)
    }
    fn set(mut self, k: &str, v: Value) -> W {
        self.0.insert(k.into(), v);
        self
    }
    fn t(self, testid: &str) -> W {
        self.set("testid", json!(testid))
    }
    fn title(self, title: &str) -> W {
        self.set("title", json!(title))
    }
    fn region(self, r: &str) -> W {
        self.set("region", json!(r))
    }
    fn no_data(self, id: &str) -> W {
        self.set("no_data", json!(id))
    }
    fn link(self, l: &str) -> W {
        self.set("link", json!(l))
    }
    fn size(self, w: i64, h: i64) -> W {
        self.set("size", json!({"w": w, "h": h}))
    }
    fn subs(self, s: &[&str]) -> W {
        self.set("subs", json!(s))
    }
}

fn stat(id: &str, metric: &str) -> W {
    W::new(id, "stat").set("metric", json!(metric))
}
fn series(id: &str, metric: &str, dim: &str, chart: &str) -> W {
    W::new(id, "series").set("metric", json!(metric)).set("dimension", json!(dim)).set("chart_type", json!(chart))
}
fn bar(id: &str, metric: &str, dim: &str) -> W {
    W::new(id, "bar").set("metric", json!(metric)).set("dimension", json!(dim)).set("chart_type", json!("bar"))
}
fn table(id: &str, metric: &str, dim: &str) -> W {
    W::new(id, "table").set("metric", json!(metric)).set("dimension", json!(dim)).set("chart_type", json!("table"))
}
fn panel(id: &str, key: &str) -> W {
    W::new(id, "panel").set("panel", json!(key))
}

/// Place widgets left to right, top to bottom, per container (a region or the page itself).
fn place(ws: Vec<W>) -> Vec<Value> {
    use std::collections::HashMap;
    let mut cursor: HashMap<String, (i64, i64, i64)> = HashMap::new(); // container -> (x, y, row height)
    let mut out = Vec::new();
    for mut w in ws {
        let kind = w.0.get("kind").and_then(|v| v.as_str()).unwrap_or("panel").to_string();
        let (dw, dh) = default_size(&kind);
        let (sw, sh) = match w.0.get("size") {
            Some(s) => (s["w"].as_i64().unwrap_or(dw), s["h"].as_i64().unwrap_or(dh)),
            None => (dw, dh),
        };
        let container = w.0.get("region").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let c = cursor.entry(container).or_insert((0, 0, 0));
        if c.0 + sw > GRID_COLUMNS {
            *c = (0, c.1 + c.2, 0);
        }
        w.0.insert("size".into(), json!({"w": sw, "h": sh}));
        w.0.insert("pos".into(), json!({"x": c.0, "y": c.1}));
        c.0 += sw;
        c.2 = c.2.max(sh);
        // served normalised (defaults filled), exactly as the validator would return it
        let raw = Value::Object(w.0);
        let (errors, norm) = validate_widget(&raw, None);
        out.push(if errors.is_empty() { norm } else { raw });
    }
    out
}

/// A region of a curated dashboard. `anchor`: where it sits among the region-less widgets (whose rows are global): the id
/// of the widget it follows, or null for before the first one. A region with no `anchor` goes last, in list order.
fn region(id: &str, title: &str, testid: &str, collapsible: bool, collapsed: bool, anchor: Option<&str>) -> Value {
    json!({"id": id, "title": title, "testid": testid, "collapsible": collapsible, "collapsed": collapsed, "anchor": anchor})
}

fn overview() -> Value {
    let ws = vec![
        panel("platform_strip", "platform_strip").t("platform-strip").size(12, 1),
        panel("needs_attention", "needs_attention").t("needs-attention").size(12, 3),
        stat("outcome_spend", "spend").t("overview-outcome-spend").region("outcomes").link("/cost").title("Spend in window"),
        stat("outcome_runs", "runs").t("overview-outcome-runs").region("outcomes").link("/runs").title("Runs in window"),
        stat("outcome_pipeline_errors", "pipeline_errors").t("overview-outcome-errors").region("outcomes").link("/guard")
            .title("Pipeline errors"),
        panel("outcome_decisions", "attention_count").t("overview-outcome-decisions").region("outcomes").size(3, 2),
        panel("running_now", "running_now").t("running-now").size(12, 3),
        stat("tile_spend", "spend").t("overview-tile-spend").region("tiles").link("/cost").subs(&["requests", "cache_savings_usd", "unattributed_cost_usd"])
            .title("Spend in window"),
        stat("tile_cache_hit", "cache_hit_rate").t("overview-tile-cache").region("tiles").set("trend", json!(true))
            .subs(&["cache_misses", "cache_miss_cost_usd"]).title("Cache hit rate"),
        stat("tile_compression", "tokens_saved").t("overview-tile-compression").region("tiles")
            .subs(&["compression_savings_usd", "compression_share_of_input"]).set("trend", json!(true)).title("Compression").link("/cost"),
        stat("tile_runs", "runs").t("overview-tile-runs").region("tiles").subs(&["failed_runs", "subagent_runs", "side_calls", "requests_in_runs", "sent_requests"]).link("/runs")
            .title("Runs"),
        stat("tile_safety", "safety_events").t("overview-tile-safety").region("tiles").subs(&["blocked", "pipeline_errors"])
            .link("/guard").title("Safety"),
        panel("tile_guard", "guard_tile").t("guard-tile").region("tiles").size(3, 2),
        panel("tile_evaluation", "evaluation_tile").t("evaluation-tile").region("tiles").size(3, 2),
        panel("tile_observability", "observability_tile").t("observability-tile").region("tiles").size(3, 2),
        stat("tile_unattributed", "unattributed_calls").t("overview-tile-unattributed").region("tiles").link("/runs")
            .subs(&["unattributed_cost_usd"]).title("Unattributed"),
        panel("tile_origin_coverage", "origin_coverage").t("origin-coverage").region("tiles").no_data("overview.origin-coverage")
            .size(3, 2),
        stat("tile_budget", "budget_metered").t("budget-tile").region("tiles").set("window", json!("month"))
            .set("badge", json!("budget_status")).no_data("overview.budget-share").title("Budget · this month"),
        panel("path_split", "path_split").t("path-split").size(12, 3),
        panel("llm_spend", "llm_spend").t("llm-spend-panel").size(12, 5),
        panel("top_fixes", "top_fixes").t("top-fixes").size(12, 3),
        W::new("top_runs", "table").set("source", json!("runs")).set("limit", json!(10)).set("sort", json!("cost_desc"))
            .t("overview-top-runs").link("/runs?sort=cost").title("Most expensive runs · lifetime cost").size(12, 5),
        series("trend_latency", "latency_p95_ms", "day", "line").t("trend-latency").region("trends")
            .title("Request latency, P95 (provider)").size(3, 2),
        panel("trend_overhead", "trend_overhead").t("trend-overhead").region("trends").no_data("overview.overhead-trend").size(3, 2),
        panel("trend_anomalies", "trend_anomalies").t("trend-anomalies").region("trends").no_data("overview.anomalies-trend")
            .size(3, 2),
        panel("trend_held", "trend_held").t("trend-held").region("trends").no_data("overview.held-trend").size(3, 2),
        series("trend_card_latency", "latency_p95_ms", "day", "area").t("trend-card-latency").region("trends")
            .title("Added latency, request latency").size(6, 4),
        panel("trend_card_overhead", "trend_card_overhead").t("trend-card-overhead").region("trends")
            .no_data("overview.overhead-trend").size(6, 4),
        panel("pipeline_graph", "pipeline_graph").t("pipeline-graph").size(12, 7),
    ];
    json!({
        "key": "overview", "page": "overview", "name": "Overview", "version": CURATED_VERSION, "read_only": true,
        "guide": {"answers": "How is the whole system doing today?", "watch": "cost or errors above yesterday"},
        "default_window": "7d",
        "filter_bar": ["window", "workspace", "application", "agent"],
        "footer": ["as_of", "updated_ago", "spend_scope"],
        "regions": [
            region("outcomes", "Operational outcomes", "overview-outcomes", false, false, Some("needs_attention")),
            region("tiles", "Detailed cost, cache, safety and coverage metrics", "overview-tiles", true, true, Some("running_now")),
            region("trends", "Trends", "overview-trends", false, false, Some("top_runs")),
        ],
        "widgets": place(ws),
    })
}

fn control_tower() -> Value {
    // Verdict, platform health, signals, alerts, access hygiene, the change feed and the cards stay fixed outside the
    // dashboard (design 15, call 1): only the four metric tiles and a time series are widgets.
    let ws = vec![
        stat("ct_tile_runs", "runs").t("ct-tile-runs").region("ct_tiles").set("compare", json!("previous_window"))
            .subs(&["failed_runs"]).link("/runs").title("Runs"),
        stat("ct_tile_denied", "blocked").t("ct-tile-denied").region("ct_tiles").set("compare", json!("previous_window"))
            .link("/guard").title("Denied calls"),
        stat("ct_tile_spend", "spend_in_runs").t("ct-tile-spend").region("ct_tiles").set("window", json!("month"))
            .subs(&["unattributed_cost_usd", "budget_metered"]).link("/cost").title("Spend · this month"),
        stat("ct_tile_savings", "tokens_saved").t("ct-tile-savings").region("ct_tiles").link("/cost").subs(&["compression_savings_usd"])
            .title("Saved by compression"),
        series("ct_trend_runs", "runs", "day", "bar").t("ct-trend-runs").region("ct_tiles").title("Runs per day").size(12, 3),
    ];
    let fixed = [
        ("verdict", "ct-verdict"), ("platform_health", "ct-platform"), ("signals_attention", "ct-attention"),
        ("signals_healthy", "ct-healthy"), ("signals_not_set_up", "ct-notsetup"), ("alerts", "ct-alerts"),
        ("access_hygiene", "ct-hygiene"), ("change_feed", "ct-changes"), ("cards_departments", "ct-cards-departments"),
        ("cards_workspaces", "ct-cards-workspaces"), ("cards_onboarding", "ct-cards-onboarding"),
        ("cards_conformance", "ct-cards-conformance"),
    ];
    json!({
        "key": "control_tower", "page": "control_tower", "name": "Control tower", "version": CURATED_VERSION,
        "read_only": true, "default_window": "7d",
        "filter_bar": ["window"], "footer": ["updated_ago"],
        "regions": [region("ct_tiles", "Metrics", "ct-tiles", false, false, None)],
        "widgets": place(ws),
        "fixed_panels": fixed.iter().map(|(p, t)| json!({"panel": p, "testid": t})).collect::<Vec<_>>(),
    })
}

fn cost() -> Value {
    let ws = vec![
        stat("cost_spend", "spend").t("tile-spend").region("cost_tiles").title("Spend").link("/cost"),
        panel("cost_forecast", "spend_forecast").t("tile-forecast").region("cost_tiles").size(3, 2),
        stat("cost_cache_savings", "cache_savings_usd").t("tile-cache").region("cost_tiles").title("Provider cache savings"),
        stat("cost_compression_savings", "compression_savings_usd").t("tile-compression").region("cost_tiles")
            .title("CC compression savings"),
        series("cost_daily", "spend", "day", "stacked_bar").set("breakdown", json!("workspace")).t("cost-daily-chart")
            .title("Spend per day, by workspace").size(12, 4),
        table("cost_by_workspace", "spend", "workspace").set("subs", json!(["budget_metered"])).set("badge", json!("budget_status"))
            .t("cost-table").title("Spend by workspace").size(12, 4),
        panel("savings_story", "savings_story").t("savings-story").region("comp_tiles").size(12, 1),
        stat("comp_tokens", "tokens_saved").t("comp-tokens").region("comp_tiles").title("Tokens saved"),
        stat("comp_usd", "compression_savings_usd").t("comp-usd").region("comp_tiles").title("Dollars saved · estimate"),
        panel("output_split", "output_split").t("tile-output-split").size(12, 4),
        panel("comp_pct", "comp_smaller_by").t("comp-pct").region("comp_tiles").size(3, 2),
        panel("comp_touched", "comp_touched").t("comp-touched").region("comp_tiles").no_data("comp.touched").size(3, 2),
        panel("comp_quality", "comp_quality").t("comp-quality").region("comp_tiles").no_data("comp.bands").size(3, 2),
        panel("comp_stages", "comp_stages").t("comp-stages").region("comp_tiles").size(3, 2),
        series("comp_trend", "tokens_saved", "day", "area").t("comp-trend").title("Tokens saved over time").size(12, 4),
        bar("comp_by_agent", "tokens_saved", "agent").t("comp-agents").title("Savings by agent").size(6, 4),
        bar("comp_by_namespace", "tokens_saved", "namespace").t("comp-namespaces").title("Savings by namespace").size(6, 4),
        panel("comp_stage_table", "comp_stage_table").t("comp-stage-table").size(12, 4),
        panel("comp_reach", "comp_reach").t("comp-reach").size(12, 3),
        panel("comp_shadow", "comp_shadow").t("comp-shadow").size(12, 3),
        panel("comp_actions", "comp_actions").t("comp-actions").no_data("comp.actions").size(12, 1),
        panel("comp_idle", "comp_idle").t("comp-idle").no_data("comp.idle").size(12, 3),
        panel("comp_bands", "comp_bands").t("comp-bands").no_data("comp.bands").size(12, 3),
        panel("comp_dictionary", "comp_dictionary").t("comp-dictionary").size(12, 3),
        table("model_table", "spend", "model").t("cost-by-model-table").title("Spend by model").size(6, 4),
        bar("model_bar", "spend", "model").t("cost-by-model-bar").title("Spend by model").size(6, 4),
        panel("models_drill", "models_drill").t("models-view").size(12, 4),
    ];
    json!({
        "key": "cost", "page": "cost", "name": "Cost", "version": CURATED_VERSION, "read_only": true,
        "default_window": "period",
        "filter_bar": ["window", "workspace", "application", "agent"], "footer": ["updated_ago"],
        "regions": [
            region("cost_tiles", "Cost", "cost-tiles", false, false, None),
            region("comp_tiles", "Savings", "comp-tiles", false, false, Some("output_split")),
        ],
        "widgets": place(ws),
    })
}

/// The curated dashboards as a JSON array of `{key, page, name, version, read_only, widgets, regions, ...}`.
pub fn curated_json() -> String {
    Value::Array(vec![overview(), control_tower(), cost()]).to_string()
}

/// The curated dashboards, parsed.
pub fn curated() -> Vec<Value> {
    vec![overview(), control_tower(), cost()]
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok(spec: Value) -> Value {
        let (e, s) = validate_widget(&spec, None);
        assert!(e.is_empty(), "{e:?}");
        s
    }

    fn bad(spec: Value) -> String {
        let (e, _) = validate_widget(&spec, None);
        assert!(!e.is_empty(), "expected an error for {spec}");
        e.iter().map(|x| x["message"].as_str().unwrap().to_string()).collect::<Vec<_>>().join(" | ")
    }

    #[test]
    fn a_plain_stat_and_a_series_validate_and_fill_defaults() {
        let s = ok(json!({"id": "a", "kind": "stat", "metric": "spend"}));
        assert_eq!(s["dimension"], "none");
        assert_eq!(s["chart_type"], "number");
        assert_eq!(s["size"], json!({"w": 3, "h": 2}));
        ok(json!({"id": "b", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "stacked_bar",
                  "breakdown": "model", "filter": {"workspace": ["ws_a"]}}));
        ok(json!({"id": "c", "kind": "panel", "panel": "path_split"}));
    }

    #[test]
    fn unknown_metric_dimension_or_chart_is_rejected() {
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "nope"})).contains("unknown metric"));
        assert!(bad(json!({"id": "a", "kind": "bar", "metric": "runs", "dimension": "model"})).contains("cannot be split by model"));
        assert!(bad(json!({"id": "a", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "pie"}))
            .contains("unknown chart type"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "spend", "chart_type": "line"})).contains("cannot be drawn as line"));
        assert!(bad(json!({"id": "a", "kind": "bar", "metric": "spend", "dimension": "model", "chart_type": "table"}))
            .contains("cannot be drawn as table"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "runs", "filter": {"model": ["m"]}})).contains("cannot be filtered by model"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "spend", "extra": 1})).contains("unknown key `extra`"));
        assert!(bad(json!({"id": "a", "kind": "panel", "panel": "nope"})).contains("unknown panel"));
        assert!(bad(json!({"id": "a", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "stacked_bar"}))
            .contains("needs a breakdown"));
    }

    #[test]
    fn sizes_and_positions_are_bounded() {
        let w = |size: Value, pos: Value| json!({"id": "a", "kind": "stat", "metric": "runs", "size": size, "pos": pos});
        assert!(bad(w(json!({"w": 13, "h": 2}), json!({"x": 0, "y": 0}))).contains("size needs"));
        assert!(bad(w(json!({"w": 3, "h": 9}), json!({"x": 0, "y": 0}))).contains("size needs"));
        assert!(bad(w(json!({"w": 3, "h": 2}), json!({"x": 10, "y": 0}))).contains("pos needs"));
        assert!(bad(w(json!({"w": 3, "h": 2}), json!({"x": 0, "y": 500}))).contains("pos needs"));
        ok(w(json!({"w": 12, "h": 8}), json!({"x": 0, "y": 200})));
    }

    #[test]
    fn pinned_window_month_allowed_only_for_catalogue_months() {
        ok(json!({"id": "a", "kind": "stat", "metric": "spend", "window": "month"}));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "spend", "window": "year"})).contains("may only pin"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "spend", "window": "7d"})).contains("may only pin"));
        // the ledger figure is monthly by definition: it must be pinned
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "budget_metered"})).contains("monthly figure"));
        ok(json!({"id": "a", "kind": "stat", "metric": "budget_metered", "window": "month", "badge": "budget_status"}));
    }

    #[test]
    fn runs_table_and_options_are_checked() {
        ok(json!({"id": "a", "kind": "table", "source": "runs", "limit": 10, "sort": "cost_desc"}));
        assert!(bad(json!({"id": "a", "kind": "table", "source": "runs", "metric": "spend"})).contains("takes no `metric`"));
        assert!(bad(json!({"id": "a", "kind": "table", "source": "runs", "limit": 1000})).contains("limit"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "runs", "limit": 5})).contains("only for a runs table"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "runs", "compare": "yesterday"})).contains("compare must be"));
        assert!(bad(json!({"id": "a", "kind": "series", "metric": "runs", "dimension": "day", "compare": "previous_window"}))
            .contains("only a stat"));
        assert!(bad(json!({"id": "a", "kind": "stat", "metric": "runs", "badge": "budget_status"})).contains("budget badge"));
    }

    fn page_of(d: &Value) -> String {
        d["page"].as_str().unwrap().to_string()
    }

    #[test]
    fn curated_dashboards_validate_and_have_unique_widget_ids() {
        let all = curated();
        assert_eq!(all.len(), 3);
        for d in &all {
            let (e, spec) = validate_dashboard(d, &page_of(d), true);
            assert!(e.is_empty(), "{}: {e:?}", d["key"]);
            let ids: Vec<&str> = spec["widgets"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap()).collect();
            let mut sorted = ids.clone();
            sorted.sort_unstable();
            sorted.dedup();
            assert_eq!(sorted.len(), ids.len(), "{} has duplicate widget ids", d["key"]);
            assert_eq!(d["read_only"], true);
            // a dashboard is served exactly as validated (no field the validator would drop or change)
            assert_eq!(spec["widgets"], d["widgets"], "{} widgets are already normalised", d["key"]);
            // testids are unique inside a dashboard
            let mut tids: Vec<&str> = d["widgets"].as_array().unwrap().iter().map(|w| w["testid"].as_str().unwrap()).collect();
            tids.sort_unstable();
            let n = tids.len();
            tids.dedup();
            assert_eq!(tids.len(), n, "{} has duplicate testids", d["key"]);
        }
    }

    fn widget_map(d: &Value) -> std::collections::HashMap<String, Value> {
        d["widgets"].as_array().unwrap().iter().map(|w| (w["id"].as_str().unwrap().to_string(), w.clone())).collect()
    }

    /// One row of a parity table: the widget id, its kind, its metric or panel, and the testid it carries today.
    struct Row(&'static str, &'static str, &'static str, &'static str);

    fn check_rows(page: &str, rows: &[Row]) {
        let all = curated();
        let d = all.iter().find(|d| d["page"] == page).unwrap();
        let ws = widget_map(d);
        for Row(id, kind, what, testid) in rows {
            let w = ws.get(*id).unwrap_or_else(|| panic!("{page}: parity row `{id}` is missing"));
            assert_eq!(w["kind"], *kind, "{page}/{id} kind");
            let have = if *kind == "panel" { w["panel"].as_str() } else { w["metric"].as_str() };
            if !what.is_empty() {
                assert_eq!(have, Some(*what), "{page}/{id}");
            }
            assert_eq!(w["testid"], *testid, "{page}/{id} testid");
        }
    }

    #[test]
    fn curated_covers_every_row_of_the_parity_table() {
        // 7.1 Overview
        check_rows("overview", &[
            Row("outcome_spend", "stat", "spend", "overview-outcome-spend"),
            Row("outcome_runs", "stat", "runs", "overview-outcome-runs"),
            Row("outcome_pipeline_errors", "stat", "pipeline_errors", "overview-outcome-errors"),
            Row("outcome_decisions", "panel", "attention_count", "overview-outcome-decisions"),
            Row("platform_strip", "panel", "platform_strip", "platform-strip"),
            Row("needs_attention", "panel", "needs_attention", "needs-attention"),
            Row("running_now", "panel", "running_now", "running-now"),
            Row("tile_budget", "stat", "budget_metered", "budget-tile"),
            Row("tile_spend", "stat", "spend", "overview-tile-spend"),
            Row("tile_cache_hit", "stat", "cache_hit_rate", "overview-tile-cache"),
            Row("tile_compression", "stat", "tokens_saved", "overview-tile-compression"),
            Row("tile_runs", "stat", "runs", "overview-tile-runs"),
            Row("tile_safety", "stat", "safety_events", "overview-tile-safety"),
            Row("tile_guard", "panel", "guard_tile", "guard-tile"),
            Row("tile_evaluation", "panel", "evaluation_tile", "evaluation-tile"),
            Row("tile_observability", "panel", "observability_tile", "observability-tile"),
            Row("tile_unattributed", "stat", "unattributed_calls", "overview-tile-unattributed"),
            Row("tile_origin_coverage", "panel", "origin_coverage", "origin-coverage"),
            Row("path_split", "panel", "path_split", "path-split"),
            Row("llm_spend", "panel", "llm_spend", "llm-spend-panel"),
            Row("top_fixes", "panel", "top_fixes", "top-fixes"),
            Row("top_runs", "table", "", "overview-top-runs"),
            Row("trend_latency", "series", "latency_p95_ms", "trend-latency"),
            Row("trend_overhead", "panel", "trend_overhead", "trend-overhead"),
            Row("trend_anomalies", "panel", "trend_anomalies", "trend-anomalies"),
            Row("trend_held", "panel", "trend_held", "trend-held"),
            Row("trend_card_latency", "series", "latency_p95_ms", "trend-card-latency"),
            Row("trend_card_overhead", "panel", "trend_card_overhead", "trend-card-overhead"),
            Row("pipeline_graph", "panel", "pipeline_graph", "pipeline-graph"),
        ]);
        // 7.2 Control tower: four tiles and a series are widgets; everything else stays fixed outside
        check_rows("control_tower", &[
            Row("ct_tile_runs", "stat", "runs", "ct-tile-runs"),
            Row("ct_tile_denied", "stat", "blocked", "ct-tile-denied"),
            Row("ct_tile_spend", "stat", "spend_in_runs", "ct-tile-spend"),
            Row("ct_tile_savings", "stat", "tokens_saved", "ct-tile-savings"),
            Row("ct_trend_runs", "series", "runs", "ct-trend-runs"),
        ]);
        // 7.3 Cost (account Cost page and the Savings tab)
        check_rows("cost", &[
            Row("cost_spend", "stat", "spend", "tile-spend"),
            Row("cost_forecast", "panel", "spend_forecast", "tile-forecast"),
            Row("cost_cache_savings", "stat", "cache_savings_usd", "tile-cache"),
            Row("cost_compression_savings", "stat", "compression_savings_usd", "tile-compression"),
            Row("cost_daily", "series", "spend", "cost-daily-chart"),
            Row("cost_by_workspace", "table", "spend", "cost-table"),
            Row("comp_tokens", "stat", "tokens_saved", "comp-tokens"),
            Row("comp_usd", "stat", "compression_savings_usd", "comp-usd"),
            Row("comp_pct", "panel", "comp_smaller_by", "comp-pct"),
            Row("comp_touched", "panel", "comp_touched", "comp-touched"),
            Row("comp_quality", "panel", "comp_quality", "comp-quality"),
            Row("comp_stages", "panel", "comp_stages", "comp-stages"),
            Row("comp_trend", "series", "tokens_saved", "comp-trend"),
            Row("comp_by_agent", "bar", "tokens_saved", "comp-agents"),
            Row("comp_by_namespace", "bar", "tokens_saved", "comp-namespaces"),
            Row("model_table", "table", "spend", "cost-by-model-table"),
            Row("model_bar", "bar", "spend", "cost-by-model-bar"),
            Row("models_drill", "panel", "models_drill", "models-view"),
            Row("comp_stage_table", "panel", "comp_stage_table", "comp-stage-table"),
            Row("comp_reach", "panel", "comp_reach", "comp-reach"),
            Row("comp_shadow", "panel", "comp_shadow", "comp-shadow"),
            Row("comp_idle", "panel", "comp_idle", "comp-idle"),
            Row("comp_bands", "panel", "comp_bands", "comp-bands"),
            Row("comp_dictionary", "panel", "comp_dictionary", "comp-dictionary"),
            Row("savings_story", "panel", "savings_story", "savings-story"),
            Row("comp_actions", "panel", "comp_actions", "comp-actions"),
            Row("output_split", "panel", "output_split", "tile-output-split"),
        ]);
    }

    #[test]
    fn the_capture_register_ids_and_options_of_today_are_carried() {
        let all = curated();
        let ov = widget_map(&all[0]);
        assert_eq!(ov["trend_overhead"]["no_data"], "overview.overhead-trend");
        assert_eq!(ov["trend_anomalies"]["no_data"], "overview.anomalies-trend");
        assert_eq!(ov["trend_held"]["no_data"], "overview.held-trend");
        assert_eq!(ov["tile_budget"]["no_data"], "overview.budget-share");
        assert_eq!(ov["top_runs"]["limit"], 10);
        let co = widget_map(&all[2]);
        assert_eq!(co["comp_touched"]["no_data"], "comp.touched");
        assert_eq!(co["comp_quality"]["no_data"], "comp.bands");
        assert_eq!(co["cost_daily"]["breakdown"], "workspace");
    }

    #[test]
    fn control_tower_has_only_the_tiles_and_a_series_as_widgets_and_keeps_its_panels_outside() {
        let all = curated();
        let ct = all.iter().find(|d| d["page"] == "control_tower").unwrap();
        for w in ct["widgets"].as_array().unwrap() {
            assert_ne!(w["kind"], "panel", "a Control Tower panel must stay outside the dashboard");
        }
        let kinds: Vec<&str> = ct["widgets"].as_array().unwrap().iter().map(|w| w["kind"].as_str().unwrap()).collect();
        assert_eq!(kinds.iter().filter(|k| **k == "stat").count(), 4);
        assert_eq!(kinds.iter().filter(|k| **k == "series").count(), 1);
        assert_eq!(kinds.len(), 5);
        let fixed: Vec<&str> = ct["fixed_panels"].as_array().unwrap().iter().map(|p| p["testid"].as_str().unwrap()).collect();
        for t in ["ct-verdict", "ct-platform", "ct-attention", "ct-healthy", "ct-notsetup", "ct-alerts", "ct-hygiene", "ct-changes"] {
            assert!(fixed.contains(&t), "fixed panel {t}");
        }
        // the tiles compare with the previous window and the spend tile is the pinned month
        let ws = widget_map(ct);
        assert_eq!(ws["ct_tile_runs"]["compare"], "previous_window");
        assert_eq!(ws["ct_tile_spend"]["window"], "month");
        assert!(ws["ct_tile_savings"].get("window").is_none(), "saved by compression follows the global range");
        // no registry panel is allowed on that page, so a user copy cannot add one
        let (e, _) = validate_dashboard(&json!({"widgets": [{"id": "p", "kind": "panel", "panel": "path_split"}]}), "control_tower", false);
        assert!(!e.is_empty());
    }

    #[test]
    fn every_curated_region_carries_its_anchor_and_it_names_a_real_widget() {
        for d in curated() {
            let ids: Vec<&str> = d["widgets"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap()).collect();
            for r in d["regions"].as_array().unwrap() {
                let a = r.get("anchor").unwrap_or_else(|| panic!("{}: region {} has no anchor", d["key"], r["id"]));
                if let Some(id) = a.as_str() {
                    assert!(ids.contains(&id), "{}: anchor {id} of region {} is not a widget", d["key"], r["id"]);
                    let w = d["widgets"].as_array().unwrap().iter().find(|w| w["id"] == id).unwrap();
                    assert!(w.get("region").is_none(), "an anchor is a region-less widget");
                } else {
                    assert!(a.is_null());
                }
            }
        }
        let all = curated();
        let region_of = |page: usize, id: &str| all[page]["regions"].as_array().unwrap().iter().find(|r| r["id"] == id).unwrap()["anchor"].clone();
        assert_eq!(region_of(0, "outcomes"), "needs_attention");
        assert_eq!(region_of(0, "tiles"), "running_now");
        assert_eq!(region_of(0, "trends"), "top_runs");
        assert_eq!(region_of(1, "ct_tiles"), Value::Null);
        assert_eq!(region_of(2, "cost_tiles"), Value::Null);
        assert_eq!(region_of(2, "comp_tiles"), "output_split");
        // a user's copy may carry an anchor; a malformed one is refused
        let (e, _) = validate_dashboard(&json!({"widgets": [], "regions": [{"id": "r", "anchor": null}]}), "overview", false);
        assert!(e.is_empty(), "{e:?}");
        let (e, _) = validate_dashboard(&json!({"widgets": [], "regions": [{"id": "r", "anchor": 3}]}), "overview", false);
        assert!(!e.is_empty());
    }

    #[test]
    fn the_curated_tiles_carry_the_sub_lines_classic_shows() {
        let all = curated();
        let subs = |page: usize, id: &str| -> Vec<String> {
            widget_map(&all[page])[id]["subs"].as_array().unwrap().iter().map(|v| v.as_str().unwrap().to_string()).collect()
        };
        assert_eq!(subs(0, "tile_spend"), ["requests", "cache_savings_usd", "unattributed_cost_usd"]);
        assert_eq!(subs(0, "tile_cache_hit"), ["cache_misses", "cache_miss_cost_usd"]);
        assert_eq!(subs(0, "tile_compression"), ["compression_savings_usd", "compression_share_of_input"]);
        assert_eq!(subs(0, "tile_runs"), ["failed_runs", "subagent_runs", "side_calls", "requests_in_runs", "sent_requests"]);
        assert_eq!(subs(0, "tile_safety"), ["blocked", "pipeline_errors"]);
        assert_eq!(subs(0, "tile_unattributed"), ["unattributed_cost_usd"]);
        assert_eq!(subs(1, "ct_tile_runs"), ["failed_runs"]);
        assert_eq!(subs(1, "ct_tile_savings"), ["compression_savings_usd"]);
        assert_eq!(subs(1, "ct_tile_spend"), ["unattributed_cost_usd", "budget_metered"]);
        for d in &all {
            for w in d["widgets"].as_array().unwrap() {
                for s in w.get("subs").and_then(|s| s.as_array()).into_iter().flatten() {
                    assert!(metric_defs::get(s.as_str().unwrap()).is_some(), "{} sub {s}", w["id"]);
                }
            }
        }
    }

    #[test]
    fn the_cost_page_carries_the_panels_the_classic_savings_tab_had_no_widget_for() {
        let all = curated();
        let ids = widget_map(&all[2]);
        for (id, panel) in [("comp_bands", "comp_bands"), ("comp_dictionary", "comp_dictionary"), ("savings_story", "savings_story"),
                            ("comp_actions", "comp_actions"), ("output_split", "output_split")] {
            assert_eq!(ids[id]["panel"], panel);
            assert!(PANELS.iter().any(|p| p.key == panel && p.pages == CO), "{panel} is a Cost-page panel");
        }
    }

    #[test]
    fn dashboard_level_rules() {
        let (e, _) = validate_dashboard(&json!({"widgets": [], "extra": 1}), "overview", false);
        assert!(e.iter().any(|x| x["message"].as_str().unwrap().contains("unknown key `extra`")));
        let dup = json!({"widgets": [{"id": "a", "kind": "stat", "metric": "runs"}, {"id": "a", "kind": "stat", "metric": "spend"}]});
        let (e, _) = validate_dashboard(&dup, "overview", false);
        assert!(e.iter().any(|x| x["message"].as_str().unwrap().contains("duplicate widget id")));
        let reg = json!({"widgets": [{"id": "a", "kind": "stat", "metric": "runs", "region": "nope"}]});
        let (e, _) = validate_dashboard(&reg, "overview", false);
        assert!(e.iter().any(|x| x["message"].as_str().unwrap().contains("unknown region")));
        let (e, _) = validate_dashboard(&json!({"widgets": [], "fixed_panels": []}), "overview", false);
        assert!(!e.is_empty());
        let (e, _) = validate_dashboard(&json!({"widgets": []}), "nope", false);
        assert!(!e.is_empty());
        let (e, s) = validate_dashboard(&json!({"widgets": []}), "cost", false);
        assert!(e.is_empty());
        assert_eq!(s["default_window"], "7d");
        // a panel of another page is refused
        let (e, _) = validate_dashboard(&json!({"widgets": [{"id": "p", "kind": "panel", "panel": "comp_idle"}]}), "overview", false);
        assert!(!e.is_empty());
    }

    #[test]
    fn schema_lists_metrics_panels_and_bounds() {
        let v: Value = serde_json::from_str(&schema_json()).unwrap();
        assert_eq!(v["metrics"].as_array().unwrap().len(), 32);
        assert!(v["panels"].as_array().unwrap().iter().any(|p| p["key"] == "pipeline_graph"));
        assert_eq!(v["bounds"]["columns"], 12);
        assert_eq!(v["pinned_windows"], json!(["month"]));
        // windows are {id, label} objects (the filter bar draws the label), ids in the order specs accept them
        let ids: Vec<&str> = v["windows"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap()).collect();
        assert_eq!(ids, WINDOWS.to_vec());
        assert!(v["windows"].as_array().unwrap().iter().all(|w| !w["label"].as_str().unwrap().is_empty()));
        // every panel key is unique
        let mut keys: Vec<&str> = PANELS.iter().map(|p| p.key).collect();
        keys.sort_unstable();
        let n = keys.len();
        keys.dedup();
        assert_eq!(keys.len(), n);
    }

    #[test]
    fn json_entry_points_report_bad_input_readably() {
        let r: Value = serde_json::from_str(&widget_validate_json("{not json", None)).unwrap();
        assert_eq!(r["ok"], false);
        assert!(r["errors"][0]["message"].as_str().unwrap().contains("not valid JSON"));
        let r: Value = serde_json::from_str(&widget_validate_json(r#"{"id":"a","kind":"stat","metric":"runs"}"#, Some("overview"))).unwrap();
        assert_eq!(r["ok"], true);
        assert_eq!(r["spec"]["metric"], "runs");
    }
}
