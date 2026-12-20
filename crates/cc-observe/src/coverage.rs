//! Enforcement coverage (governance plan G-D): what share of recorded model calls went through governance.
//!
//! One place defines the figure. Every recorded call node falls into exactly one bucket
//! (`governed`, `bypass`, `degraded`, `unsigned`, `unknown`); `coverage_pct = governed / total`, where the total is the
//! sum of all five. A group with no calls is `no_traffic`, never 100 %. A bypass count is only a figure where the
//! tripwire is known to be watching: otherwise it is `None` ("not measured"), never zero. Classification is a
//! versioned table of marker rows ([`MARKERS`]); adding a marker is one row.
//!
//! Nothing here reads a clock or a database: callers pass aggregated counts and `now_ms`. JSON in, JSON out through
//! [`call_json`] (ops `schema`, `classify`, `compute`, `alert`). Content-free: node types, marker prefixes, bounded
//! labels and counts only.
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// Version of the classification rules; stored per rolled-up row so a change of rules is visible.
pub const CLASSIFIER_VERSION: u32 = 1;
/// Longest label kept in a breakdown (node names only, bounded).
pub const LABEL_MAX: usize = 128;
/// Most distinct labels kept per bucket per day (the rest are folded into `other`).
pub const LABELS_PER_BUCKET: usize = 20;

/// Where a counted call lands.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Bucket {
    /// Went through the proxy or a governed client.
    Governed,
    /// A model-provider call that did not go through a governed client (egress tripwire).
    Bypass,
    /// Governance was unavailable and the call ran fail-open.
    Degraded,
    /// Not attributable to a verified identity (shadow or unattested record).
    Unsigned,
    /// Recorded as a call but not classifiable; counted against coverage and shown apart.
    Unknown,
}

/// What a matched marker row does.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Effect {
    /// The node is one call in this bucket.
    Count(Bucket),
    /// The node is not a call; it proves the egress tripwire is watching (bypass is then measured).
    TripwireArmed,
}

/// One classification row: a node type, a label prefix (`""` = any), a basis (`None` = any; `Some("")` = no basis).
#[derive(Debug, Clone, Copy)]
pub struct Marker {
    /// Stable name of the rule (shown in breakdowns).
    pub kind: &'static str,
    /// Execution node type (`model_call`, `custom`).
    pub node_type: &'static str,
    /// Label prefix before the first `:` (`""` matches any label).
    pub prefix: &'static str,
    /// Required basis: `None` any, `Some("")` absent, else exact.
    pub basis: Option<&'static str>,
    /// What it does.
    pub effect: Effect,
}

/// The rules, first match wins. Versioned by [`CLASSIFIER_VERSION`]; every row has a test.
pub const MARKERS: &[Marker] = &[
    Marker { kind: "governed_explicit", node_type: "model_call", prefix: "", basis: Some("explicit"), effect: Effect::Count(Bucket::Governed) },
    Marker { kind: "governed_recorded", node_type: "model_call", prefix: "", basis: Some(""), effect: Effect::Count(Bucket::Governed) },
    Marker { kind: "observed_unattested", node_type: "model_call", prefix: "", basis: Some("observed"), effect: Effect::Count(Bucket::Unsigned) },
    Marker { kind: "unclassified_call", node_type: "model_call", prefix: "", basis: None, effect: Effect::Count(Bucket::Unknown) },
    Marker { kind: "bypass", node_type: "custom", prefix: "bypass", basis: None, effect: Effect::Count(Bucket::Bypass) },
    Marker { kind: "degraded", node_type: "custom", prefix: "degraded", basis: None, effect: Effect::Count(Bucket::Degraded) },
    Marker { kind: "unsigned", node_type: "custom", prefix: "unsigned", basis: None, effect: Effect::Count(Bucket::Unsigned) },
    Marker { kind: "shadow", node_type: "custom", prefix: "shadow", basis: None, effect: Effect::Count(Bucket::Unsigned) },
    Marker { kind: "tripwire_armed", node_type: "custom", prefix: "egress", basis: None, effect: Effect::TripwireArmed },
];

/// The label prefixes the classifier recognises on `custom` nodes (a SQL prefilter, so the table stays here).
pub fn marker_prefixes() -> Vec<&'static str> {
    let mut v: Vec<&'static str> = MARKERS.iter().filter(|m| m.node_type == "custom").map(|m| m.prefix).collect();
    v.sort_unstable();
    v.dedup();
    v
}

fn prefix_of(label: &str) -> &str {
    label.split(':').next().unwrap_or("")
}

/// The first marker row a node matches; `None` for a node that is not a call and not a marker.
pub fn classify(node_type: &str, label: &str, basis: &str) -> Option<&'static Marker> {
    MARKERS.iter().find(|m| {
        m.node_type == node_type
            && (m.prefix.is_empty() || (label.contains(':') && prefix_of(label) == m.prefix))
            && match m.basis {
                None => true,
                Some(b) => b == basis,
            }
    })
}

// ------------------------------------------------------------------------------------------------ dates

/// Days since 1970-01-01 of a `YYYY-MM-DD` string.
pub fn day_index(s: &str) -> Option<i64> {
    let b = s.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let y: i64 = s[0..4].parse().ok()?;
    let m: i64 = s[5..7].parse().ok()?;
    let d: i64 = s[8..10].parse().ok()?;
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    let y2 = if m <= 2 { y - 1 } else { y };
    let era = if y2 >= 0 { y2 } else { y2 - 399 } / 400;
    let yoe = y2 - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146097 + doe - 719468)
}

/// The `YYYY-MM-DD` of a day index.
pub fn day_string(z: i64) -> String {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}")
}

/// The UTC day of a unix-millisecond instant.
pub fn day_of_ms(ms: i64) -> String {
    day_string(ms.div_euclid(86_400_000))
}

fn pct(num: u64, den: u64) -> Option<f64> {
    if den == 0 {
        None
    } else {
        Some(((num as f64 / den as f64) * 10000.0).round() / 100.0)
    }
}

// ------------------------------------------------------------------------------------------------ classify

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct NodeRow {
    #[serde(default)]
    workspace_id: String,
    #[serde(default)]
    application_id: String,
    day: String,
    node_type: String,
    #[serde(default)]
    label: String,
    #[serde(default)]
    basis: String,
    #[serde(default)]
    verified: bool,
    n: u64,
}

#[derive(Debug, Default, Clone)]
struct Daily {
    counts: [u64; 5],
    attested: u64,
    armed: bool,
    detail: BTreeMap<&'static str, BTreeMap<String, u64>>,
}

fn bucket_ix(b: Bucket) -> usize {
    match b {
        Bucket::Governed => 0,
        Bucket::Bypass => 1,
        Bucket::Degraded => 2,
        Bucket::Unsigned => 3,
        Bucket::Unknown => 4,
    }
}

fn bucket_name(i: usize) -> &'static str {
    ["governed", "bypass", "degraded", "unsigned", "unknown"][i]
}

/// Fold aggregated node counts into daily bucket rows (one per workspace, application and day).
pub fn classify_rows(rows: &[Value]) -> Result<Value, String> {
    let mut acc: BTreeMap<(String, String, String), Daily> = BTreeMap::new();
    for r in rows {
        let n: NodeRow = serde_json::from_value(r.clone()).map_err(|e| format!("bad node row: {e}"))?;
        if day_index(&n.day).is_none() {
            return Err(format!("bad day {:?}", n.day));
        }
        let Some(m) = classify(&n.node_type, &n.label, &n.basis) else { continue };
        let d = acc.entry((n.workspace_id.clone(), n.application_id.clone(), n.day.clone())).or_default();
        match m.effect {
            Effect::TripwireArmed => d.armed = true,
            Effect::Count(b) => {
                d.counts[bucket_ix(b)] += n.n;
                if b == Bucket::Governed && n.verified {
                    d.attested += n.n;
                }
                if !matches!(b, Bucket::Governed) {
                    let label: String = if n.label.is_empty() { m.kind.to_string() } else { n.label.chars().take(LABEL_MAX).collect() };
                    *d.detail.entry(bucket_name(bucket_ix(b))).or_default().entry(label).or_insert(0) += n.n;
                }
            }
        }
    }
    let mut out = Vec::new();
    for ((ws, app, day), mut d) in acc {
        let mut detail = Map::new();
        for (bucket, labels) in d.detail.iter_mut() {
            let mut v: Vec<(String, u64)> = labels.iter().map(|(k, v)| (k.clone(), *v)).collect();
            v.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
            let mut m = Map::new();
            let mut other = 0u64;
            for (i, (k, c)) in v.into_iter().enumerate() {
                if i < LABELS_PER_BUCKET {
                    m.insert(k, json!(c));
                } else {
                    other += c;
                }
            }
            if other > 0 {
                m.insert("other".into(), json!(other));
            }
            detail.insert((*bucket).to_string(), Value::Object(m));
        }
        out.push(json!({"workspace_id": ws, "application_id": app, "day": day, "governed": d.counts[0], "bypass": d.counts[1],
            "degraded": d.counts[2], "unsigned": d.counts[3], "unknown": d.counts[4], "attested": d.attested,
            "tripwire_armed": d.armed, "detail": Value::Object(detail), "classifier_version": CLASSIFIER_VERSION}));
    }
    Ok(json!({"rows": out, "classifier_version": CLASSIFIER_VERSION}))
}

// ------------------------------------------------------------------------------------------------ compute

#[derive(Debug, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
struct DailyIn {
    #[serde(default)]
    workspace_id: String,
    #[serde(default)]
    application_id: String,
    day: String,
    #[serde(default)]
    governed: u64,
    #[serde(default)]
    bypass: u64,
    #[serde(default)]
    degraded: u64,
    #[serde(default)]
    unsigned: u64,
    #[serde(default)]
    unknown: u64,
    #[serde(default)]
    attested: u64,
    #[serde(default)]
    tripwire_armed: bool,
    #[serde(default)]
    detail: Value,
    #[serde(default)]
    classifier_version: Option<u32>,
}

impl DailyIn {
    fn total(&self) -> u64 {
        self.governed + self.bypass + self.degraded + self.unsigned + self.unknown
    }
}

/// A coverage target as the store keeps it.
#[derive(Debug, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Target {
    /// Percentage governed the scope should reach.
    pub target_pct: f64,
    /// Days with fewer calls than this are not evaluated.
    #[serde(default = "default_min_calls")]
    pub min_calls: u64,
    /// Consecutive qualifying days below target before an alert fires.
    #[serde(default = "default_window")]
    pub window_days: u32,
    /// How far above target the clear side must climb.
    #[serde(default)]
    pub margin_pct: f64,
    /// Whether alerts are on for this target.
    #[serde(default)]
    pub alerts_on: bool,
}

fn default_min_calls() -> u64 {
    10
}
fn default_window() -> u32 {
    3
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ComputeIn {
    rows: Vec<DailyIn>,
    #[serde(default = "group_app")]
    group_by: String,
    /// Groups that exist but may have no rows (an application with no calls is `no_traffic`).
    #[serde(default)]
    known: Vec<String>,
    /// Groups whose bypass is known to be watched, in addition to what the rows prove.
    #[serde(default)]
    measured: Vec<String>,
    #[serde(default)]
    targets: BTreeMap<String, Target>,
    /// Inclusive last day of the window (default: the latest day with a row).
    #[serde(default)]
    to_day: Option<String>,
}

fn group_app() -> String {
    "application".into()
}

fn sum_window(rows: &[&DailyIn], from: i64, to: i64) -> [u64; 7] {
    let mut s = [0u64; 7];
    for r in rows {
        let Some(i) = day_index(&r.day) else { continue };
        if i >= from && i <= to {
            s[0] += r.governed;
            s[1] += r.bypass;
            s[2] += r.degraded;
            s[3] += r.unsigned;
            s[4] += r.unknown;
            s[5] += r.attested;
            s[6] += r.total();
        }
    }
    s
}

fn target_status(coverage: Option<f64>, t: Option<&Target>) -> &'static str {
    match (coverage, t) {
        (None, _) => "no_traffic",
        (Some(_), None) => "no_target",
        (Some(c), Some(t)) => {
            if c >= t.target_pct {
                "meets"
            } else {
                "below"
            }
        }
    }
}

/// The coverage report of a window of daily rows.
pub fn compute(v: &Value) -> Result<Value, String> {
    let inp: ComputeIn = serde_json::from_value(v.clone()).map_err(|e| format!("bad coverage input: {e}"))?;
    if inp.group_by != "application" && inp.group_by != "workspace" {
        return Err("group_by must be application or workspace".into());
    }
    let mut groups: BTreeMap<String, Vec<&DailyIn>> = BTreeMap::new();
    for k in &inp.known {
        groups.entry(k.clone()).or_default();
    }
    let mut latest = i64::MIN;
    for r in &inp.rows {
        let i = day_index(&r.day).ok_or_else(|| format!("bad day {:?}", r.day))?;
        latest = latest.max(i);
        let key = if inp.group_by == "workspace" { r.workspace_id.clone() } else { r.application_id.clone() };
        groups.entry(key).or_default().push(r);
    }
    let to = match &inp.to_day {
        Some(d) => day_index(d).ok_or("bad to_day")?,
        None if latest > i64::MIN => latest,
        None => 0,
    };
    let mut out = Vec::new();
    for (key, rows) in &groups {
        let measured = inp.measured.contains(key)
            || rows.iter().any(|r| r.bypass > 0 || r.tripwire_armed);
        let all = sum_window(rows, i64::MIN, i64::MAX);
        let coverage = pct(all[0], all[6]);
        let attested = pct(all[5], all[6]);
        // daily series with a trailing 7-day figure
        let mut by_day: BTreeMap<i64, Vec<&DailyIn>> = BTreeMap::new();
        for r in rows {
            by_day.entry(day_index(&r.day).unwrap_or(0)).or_default().push(r);
        }
        let mut series = Vec::new();
        for (d, rs) in &by_day {
            let day = sum_window(rs, *d, *d);
            let w = sum_window(rows, d - 6, *d);
            series.push(json!({"day": day_string(*d), "governed": day[0], "bypass": if measured { json!(day[1]) } else { Value::Null },
                "degraded": day[2], "unsigned": day[3], "unknown": day[4], "attested": day[5], "total": day[6],
                "coverage_pct": pct(day[0], day[6]), "avg7_pct": pct(w[0], w[6])}));
        }
        let this_week = sum_window(rows, to - 6, to);
        let prev_week = sum_window(rows, to - 13, to - 7);
        let wow = match (pct(this_week[0], this_week[6]), pct(prev_week[0], prev_week[6])) {
            (Some(a), Some(b)) => Some(((a - b) * 100.0).round() / 100.0),
            _ => None,
        };
        // breakdown by marker kind (bucket) and by label
        let mut by_kind = Map::new();
        for (name, n) in [("bypass", all[1]), ("degraded", all[2]), ("unsigned", all[3]), ("unknown", all[4])] {
            if name == "bypass" && !measured {
                by_kind.insert(name.into(), Value::Null);
            } else {
                by_kind.insert(name.into(), json!(n));
            }
        }
        let mut by_label: BTreeMap<String, BTreeMap<String, u64>> = BTreeMap::new();
        for r in rows {
            if let Some(o) = r.detail.as_object() {
                for (bucket, labels) in o {
                    if let Some(l) = labels.as_object() {
                        for (name, c) in l {
                            *by_label.entry(bucket.clone()).or_default().entry(name.clone()).or_insert(0) += c.as_u64().unwrap_or(0);
                        }
                    }
                }
            }
        }
        let tgt = inp.targets.get(key);
        let status = target_status(coverage, tgt);
        let versions: Vec<u32> = {
            let mut v: Vec<u32> = rows.iter().filter_map(|r| r.classifier_version).collect();
            v.sort_unstable();
            v.dedup();
            v
        };
        out.push(json!({
            "key": key, "status": status, "calls": all[6], "governed": all[0],
            "coverage_pct": coverage, "attested_pct": attested, "week_over_week": wow,
            "bypass": {"measured": measured, "count": if measured { json!(all[1]) } else { Value::Null },
                       "note": if measured { Value::Null } else { json!("not measured: no egress tripwire report for this application") }},
            "degraded": all[2], "unsigned": all[3], "unknown": all[4],
            "breakdown": {"by_kind": Value::Object(by_kind), "by_label": by_label},
            "series": series,
            "target": tgt.map(|t| json!({"target_pct": t.target_pct, "min_calls": t.min_calls, "window_days": t.window_days,
                                         "margin_pct": t.margin_pct, "alerts_on": t.alerts_on})),
            "caveat": if coverage.is_some() && !measured { json!("bypass_not_measured") } else { Value::Null },
            "classifier_versions": versions,
        }));
    }
    Ok(json!({"group_by": inp.group_by, "classifier_version": CLASSIFIER_VERSION,
              "limits": LIMITS, "groups": out}))
}

/// What the figure can and cannot see, stated with every report.
pub const LIMITS: &str = "Coverage measures what governance can see: a bypass is counted only where the egress tripwire or an \
unattested record reports it. Calls that bypass everything leave no trace.";

// ------------------------------------------------------------------------------------------------ alert

#[derive(Debug, Deserialize, Serialize, Default, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
struct AlertState {
    #[serde(default)]
    firing: bool,
    #[serde(default)]
    episode: u64,
    #[serde(default)]
    fired_at_ms: Option<i64>,
    #[serde(default)]
    cleared_at_ms: Option<i64>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct AlertIn {
    /// Daily `(day, governed, total)` rows, any order.
    series: Vec<DaySeries>,
    target: Target,
    #[serde(default)]
    state: AlertState,
    now_ms: i64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct DaySeries {
    day: String,
    governed: u64,
    total: u64,
}

/// The alert decision: `fire` once when the last `window_days` qualifying days are all below target, `clear` when the
/// last `window_days` qualifying days are all at or above target + margin, otherwise `none`. A day under `min_calls`
/// is ignored (neither breach nor recovery). With alerts off nothing fires or clears and the state is returned as is.
pub fn alert(v: &Value) -> Result<Value, String> {
    let a: AlertIn = serde_json::from_value(v.clone()).map_err(|e| format!("bad alert input: {e}"))?;
    let mut days: Vec<(i64, f64)> = Vec::new();
    for s in &a.series {
        let i = day_index(&s.day).ok_or_else(|| format!("bad day {:?}", s.day))?;
        if s.total >= a.target.min_calls.max(1) {
            days.push((i, s.governed as f64 * 100.0 / s.total as f64));
        }
    }
    days.sort_by_key(|d| d.0);
    let k = a.target.window_days.max(1) as usize;
    let mut st = a.state.clone();
    let mut action = "none";
    let mut reason = "";
    if !a.target.alerts_on {
        reason = "alerts_off";
    } else if days.len() < k {
        reason = "not_enough_days";
    } else {
        let last = &days[days.len() - k..];
        if !st.firing && last.iter().all(|(_, p)| *p < a.target.target_pct) {
            st.firing = true;
            st.episode += 1;
            st.fired_at_ms = Some(a.now_ms);
            action = "fire";
        } else if st.firing && last.iter().all(|(_, p)| *p >= a.target.target_pct + a.target.margin_pct) {
            st.firing = false;
            st.cleared_at_ms = Some(a.now_ms);
            action = "clear";
        }
    }
    Ok(json!({"action": action, "reason": reason, "state": st, "episode": st.episode,
              "latest_pct": days.last().map(|d| (d.1 * 100.0).round() / 100.0)}))
}

// ------------------------------------------------------------------------------------------------ target validation

/// Validate and normalise a target a caller wants to store. `target_pct: null` means "remove the target". Returns
/// `{ok, clear, errors: [{field, code}], target}`; the host stores `target` untouched and never re-derives a limit.
pub fn validate_target(v: &Value) -> Value {
    let mut errors: Vec<Value> = Vec::new();
    let mut err = |field: &str, code: &str| errors.push(json!({"field": field, "code": code}));
    let kind = v.get("scope_kind").and_then(|x| x.as_str()).unwrap_or("");
    if !["org", "workspace", "application"].contains(&kind) {
        err("scope_kind", "invalid");
    }
    let sid = v.get("scope_id").and_then(|x| x.as_str()).unwrap_or("");
    if sid.is_empty() || sid.len() > 64 || !sid.chars().all(|c| c.is_ascii_alphanumeric() || "-_.:".contains(c)) {
        err("scope_id", "invalid");
    }
    let num = |k: &str| v.get(k).filter(|x| !x.is_null());
    let clear = v.get("target_pct").map(|x| x.is_null()).unwrap_or(false);
    let mut target = Value::Null;
    if !clear {
        let tp = num("target_pct").and_then(|x| x.as_f64());
        match tp {
            Some(t) if t > 0.0 && t <= 100.0 => {}
            _ => err("target_pct", "out_of_range"),
        }
        let min_calls = match num("min_calls") { None => Some(default_min_calls() as i64), Some(x) => x.as_i64() };
        if !matches!(min_calls, Some(n) if (1..=1_000_000).contains(&n)) {
            err("min_calls", "out_of_range");
        }
        let window = match num("window_days") { None => Some(default_window() as i64), Some(x) => x.as_i64() };
        if !matches!(window, Some(n) if (1..=30).contains(&n)) {
            err("window_days", "out_of_range");
        }
        let margin = match num("margin_pct") { None => Some(2.0), Some(x) => x.as_f64() };
        if !matches!(margin, Some(m) if (0.0..=50.0).contains(&m)) {
            err("margin_pct", "out_of_range");
        }
        let alerts = match num("alerts_on") { None => Some(false), Some(x) => x.as_bool() };
        if alerts.is_none() {
            err("alerts_on", "invalid");
        }
        if errors.is_empty() {
            target = json!({"scope_kind": kind, "scope_id": sid, "target_pct": tp, "min_calls": min_calls,
                            "window_days": window, "margin_pct": margin, "alerts_on": alerts});
        }
    }
    json!({"ok": errors.is_empty(), "clear": clear && errors.is_empty(), "errors": errors, "target": target})
}

// ------------------------------------------------------------------------------------------------ schema + entry

/// The classifier table, bucket and status vocabulary (the dashboard shows chips from this; nothing is hard-coded there).
pub fn schema() -> Value {
    json!({
        "classifier_version": CLASSIFIER_VERSION,
        "buckets": ["governed", "bypass", "degraded", "unsigned", "unknown"],
        "statuses": ["meets", "below", "no_target", "no_traffic"],
        "marker_prefixes": marker_prefixes(),
        "markers": MARKERS.iter().map(|m| json!({"kind": m.kind, "node_type": m.node_type, "prefix": m.prefix,
            "basis": m.basis, "effect": match m.effect { Effect::Count(b) => json!(b), Effect::TripwireArmed => json!("tripwire_armed") }})).collect::<Vec<_>>(),
        "limits": LIMITS,
        "max_days": 90,
        "defaults": {"target_pct": null, "alerts_on": false, "min_calls": default_min_calls(), "window_days": default_window(), "margin_pct": 2.0},
    })
}

/// JSON in, JSON out. `schema`, `classify` (`{rows}`), `compute`, `alert`.
pub fn call_json(op: &str, payload: &str) -> Result<String, String> {
    let v: Value = if payload.trim().is_empty() { json!({}) } else { serde_json::from_str(payload).map_err(|e| format!("bad json: {e}"))? };
    let out = match op {
        "schema" => schema(),
        "classify" => {
            let rows = v.get("rows").and_then(|r| r.as_array()).ok_or("classify needs rows")?;
            classify_rows(rows)?
        }
        "compute" => compute(&v)?,
        "alert" => alert(&v)?,
        "validate_target" => validate_target(&v),
        "capability_matrix" => crate::capability_coverage::matrix(&v)?,
        other => return Err(format!("unknown coverage op {other:?}")),
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node(ws: &str, app: &str, day: &str, ty: &str, label: &str, basis: &str, verified: bool, n: u64) -> Value {
        json!({"workspace_id": ws, "application_id": app, "day": day, "node_type": ty, "label": label, "basis": basis, "verified": verified, "n": n})
    }

    fn rows_of(nodes: Vec<Value>) -> Vec<Value> {
        classify_rows(&nodes).unwrap()["rows"].as_array().unwrap().clone()
    }

    fn report(rows: Vec<Value>, extra: Value) -> Value {
        let mut v = json!({"rows": rows});
        for (k, x) in extra.as_object().unwrap() {
            v[k] = x.clone();
        }
        compute(&v).unwrap()
    }

    #[test]
    fn coverage_counts_match_hand_count() {
        // app a, day 1: 6 governed (2 verified), 1 bypass, 1 degraded, 1 unsigned, 1 unknown = 10 calls -> 60 %
        let nodes = vec![
            node("w", "a", "2026-11-01", "model_call", "", "explicit", true, 2),
            node("w", "a", "2026-11-01", "model_call", "", "explicit", false, 3),
            node("w", "a", "2026-11-01", "model_call", "", "", false, 1),
            node("w", "a", "2026-11-01", "custom", "bypass:api.openai.com/v1/chat:crewai", "", false, 1),
            node("w", "a", "2026-11-01", "custom", "degraded:control_plane_outage", "", false, 1),
            node("w", "a", "2026-11-01", "custom", "unsigned:batch", "", false, 1),
            node("w", "a", "2026-11-01", "model_call", "", "mystery", false, 1),
            // app b, day 1: 4 governed of 4
            node("w", "b", "2026-11-01", "model_call", "", "explicit", true, 4),
        ];
        let rep = report(rows_of(nodes), json!({}));
        let g = rep["groups"].as_array().unwrap();
        let a = g.iter().find(|x| x["key"] == "a").unwrap();
        assert_eq!(a["calls"], 10);
        assert_eq!(a["coverage_pct"], 60.0);
        assert_eq!(a["attested_pct"], 20.0);
        assert_eq!(a["bypass"]["count"], 1);
        assert_eq!(a["degraded"], 1);
        assert_eq!(a["unsigned"], 1);
        assert_eq!(a["unknown"], 1);
        let b = g.iter().find(|x| x["key"] == "b").unwrap();
        assert_eq!(b["coverage_pct"], 100.0);
        assert_eq!(b["attested_pct"], 100.0);
    }

    #[test]
    fn coverage_zero_calls_is_no_traffic() {
        let rep = report(vec![], json!({"known": ["idle"]}));
        let g = &rep["groups"][0];
        assert_eq!(g["status"], "no_traffic");
        assert!(g["coverage_pct"].is_null(), "no traffic is never 100 %: {g}");
        assert!(g["attested_pct"].is_null());
        assert_eq!(g["calls"], 0);
    }

    #[test]
    fn coverage_degraded_node_counts_against() {
        let rows = rows_of(vec![
            node("w", "a", "2026-11-01", "model_call", "", "explicit", false, 9),
            node("w", "a", "2026-11-01", "custom", "degraded:control_plane_outage", "", false, 1),
        ]);
        let rep = report(rows, json!({}));
        assert_eq!(rep["groups"][0]["coverage_pct"], 90.0);
        assert_eq!(rep["groups"][0]["degraded"], 1);
    }

    #[test]
    fn coverage_unsigned_batch_counts_against() {
        let rows = rows_of(vec![
            node("w", "a", "2026-11-01", "model_call", "", "explicit", true, 7),
            node("w", "a", "2026-11-01", "model_call", "", "observed", false, 3),
        ]);
        let rep = report(rows, json!({}));
        let a = &rep["groups"][0];
        assert_eq!(a["coverage_pct"], 70.0);
        assert_eq!(a["unsigned"], 3);
    }

    #[test]
    fn coverage_tripwire_absent_not_measured() {
        let rows = rows_of(vec![node("w", "a", "2026-11-01", "model_call", "", "explicit", true, 5)]);
        let rep = report(rows.clone(), json!({}));
        let a = &rep["groups"][0];
        assert_eq!(a["bypass"]["measured"], false);
        assert!(a["bypass"]["count"].is_null(), "not measured is never zero: {a}");
        assert_eq!(a["caveat"], "bypass_not_measured");
        assert!(a["series"][0]["bypass"].is_null());
        // the caller can say the tripwire is watching: then zero is a real zero
        let rep = report(rows, json!({"measured": ["a"]}));
        assert_eq!(rep["groups"][0]["bypass"]["count"], 0);
        // an armed marker proves it too and is not itself a call
        let rows = rows_of(vec![
            node("w", "a", "2026-11-01", "model_call", "", "explicit", true, 5),
            node("w", "a", "2026-11-01", "custom", "egress:armed", "", false, 1),
        ]);
        let rep = report(rows, json!({}));
        assert_eq!(rep["groups"][0]["calls"], 5);
        assert_eq!(rep["groups"][0]["bypass"]["count"], 0);
    }

    #[test]
    fn coverage_each_marker_row() {
        let cases: &[(&str, &str, &str, Option<Bucket>, &str)] = &[
            ("model_call", "", "explicit", Some(Bucket::Governed), "governed_explicit"),
            ("model_call", "", "", Some(Bucket::Governed), "governed_recorded"),
            ("model_call", "", "observed", Some(Bucket::Unsigned), "observed_unattested"),
            ("model_call", "", "other", Some(Bucket::Unknown), "unclassified_call"),
            ("custom", "bypass:h.com/p:fw", "", Some(Bucket::Bypass), "bypass"),
            ("custom", "degraded:control_plane_outage", "", Some(Bucket::Degraded), "degraded"),
            ("custom", "unsigned:x", "", Some(Bucket::Unsigned), "unsigned"),
            ("custom", "shadow:x", "", Some(Bucket::Unsigned), "shadow"),
            ("custom", "egress:armed", "", None, "tripwire_armed"),
        ];
        for (ty, label, basis, bucket, kind) in cases {
            let m = classify(ty, label, basis).unwrap_or_else(|| panic!("no marker for {ty} {label}"));
            assert_eq!(m.kind, *kind, "{ty} {label} {basis}");
            match (m.effect, bucket) {
                (Effect::Count(b), Some(want)) => assert_eq!(b, *want, "{kind}"),
                (Effect::TripwireArmed, None) => {}
                _ => panic!("{kind}"),
            }
        }
        // every table row is exercised above
        let covered: Vec<&str> = cases.iter().map(|c| c.4).collect();
        for m in MARKERS {
            assert!(covered.contains(&m.kind), "marker {} has no test", m.kind);
        }
        // a plain custom node, a tool, an agent are not calls
        assert!(classify("custom", "deferred_call", "").is_none());
        assert!(classify("custom", "bypassed", "").is_none(), "a prefix needs its colon");
        assert!(classify("tool", "bypass:x", "").is_none());
        assert!(classify("agent", "", "explicit").is_none());
    }

    #[test]
    fn coverage_unrecognised_model_call_basis_is_unknown_and_visible() {
        let rows = rows_of(vec![node("w", "a", "2026-11-01", "model_call", "", "future_basis", false, 2)]);
        assert_eq!(rows[0]["unknown"], 2);
        let rep = report(rows, json!({}));
        assert_eq!(rep["groups"][0]["unknown"], 2);
        assert_eq!(rep["groups"][0]["coverage_pct"], 0.0);
    }

    #[test]
    fn coverage_trend_and_week_over_week() {
        let mut nodes = vec![];
        for d in 1..=14 {
            let day = format!("2026-11-{d:02}");
            let (gov, byp) = if d <= 7 { (5, 5) } else { (8, 2) };
            nodes.push(node("w", "a", &day, "model_call", "", "explicit", false, gov));
            nodes.push(node("w", "a", &day, "custom", "bypass:h.com/p:fw", "", false, byp));
        }
        let rep = report(rows_of(nodes), json!({}));
        let a = &rep["groups"][0];
        assert_eq!(a["week_over_week"], 30.0);
        let s = a["series"].as_array().unwrap();
        assert_eq!(s.len(), 14);
        assert_eq!(s[13]["avg7_pct"], 80.0);
        assert_eq!(s[0]["avg7_pct"], 50.0);
        assert_eq!(a["breakdown"]["by_label"]["bypass"]["bypass:h.com/p:fw"], 49);
    }

    #[test]
    fn coverage_target_status_chips() {
        let rows = rows_of(vec![node("w", "a", "2026-11-01", "model_call", "", "explicit", true, 9),
                                node("w", "a", "2026-11-01", "custom", "bypass:h:fw", "", false, 1)]);
        let t = |p: f64| json!({"a": {"target_pct": p}});
        assert_eq!(report(rows.clone(), json!({"targets": t(90.0)}))["groups"][0]["status"], "meets");
        assert_eq!(report(rows.clone(), json!({"targets": t(95.0)}))["groups"][0]["status"], "below");
        assert_eq!(report(rows, json!({}))["groups"][0]["status"], "no_target");
    }

    #[test]
    fn coverage_workspace_grouping_and_dates() {
        let rows = rows_of(vec![node("w1", "a", "2026-11-01", "model_call", "", "explicit", false, 1),
                                node("w2", "a", "2026-11-01", "model_call", "", "explicit", false, 3)]);
        let rep = report(rows, json!({"group_by": "workspace"}));
        assert_eq!(rep["groups"].as_array().unwrap().len(), 2);
        assert_eq!(day_index("1970-01-02"), Some(1));
        assert_eq!(day_string(day_index("2026-02-28").unwrap() + 1), "2026-03-01");
        assert_eq!(day_of_ms(86_400_000 * 20_000), day_string(20_000));
        assert!(day_index("2026-13-01").is_none());
    }

    fn series(vals: &[(u32, u64, u64)]) -> Value {
        Value::Array(vals.iter().map(|(d, g, t)| json!({"day": format!("2026-11-{d:02}"), "governed": g, "total": t})).collect())
    }

    fn run_alert(series: Value, state: Value, now: i64, extra: Value) -> Value {
        let mut target = json!({"target_pct": 90.0, "min_calls": 10, "window_days": 3, "margin_pct": 2.0, "alerts_on": true});
        for (k, v) in extra.as_object().unwrap() {
            target[k] = v.clone();
        }
        alert(&json!({"series": series, "target": target, "state": state, "now_ms": now})).unwrap()
    }

    #[test]
    fn alert_fires_once_per_episode() {
        let s = series(&[(1, 95, 100), (2, 80, 100), (3, 80, 100), (4, 80, 100)]);
        let r = run_alert(s.clone(), json!({}), 1000, json!({}));
        assert_eq!(r["action"], "fire");
        assert_eq!(r["state"]["episode"], 1);
        // the same breach again: no second fire
        let again = run_alert(series(&[(1, 95, 100), (2, 80, 100), (3, 80, 100), (4, 80, 100), (5, 70, 100)]), r["state"].clone(), 2000, json!({}));
        assert_eq!(again["action"], "none");
        assert_eq!(again["state"]["episode"], 1);
        // below target for only two days: no fire
        let two = run_alert(series(&[(1, 95, 100), (2, 95, 100), (3, 80, 100), (4, 80, 100)]), json!({}), 1, json!({}));
        assert_eq!(two["action"], "none");
    }

    #[test]
    fn alert_clears_with_margin() {
        let firing = json!({"firing": true, "episode": 1, "fired_at_ms": 5});
        // at exactly the target the episode stays open (needs target + margin = 92)
        let r = run_alert(series(&[(1, 90, 100), (2, 90, 100), (3, 91, 100)]), firing.clone(), 9, json!({}));
        assert_eq!(r["action"], "none");
        assert_eq!(r["state"]["firing"], true);
        let r = run_alert(series(&[(1, 92, 100), (2, 93, 100), (3, 95, 100)]), firing, 9, json!({}));
        assert_eq!(r["action"], "clear");
        assert_eq!(r["state"]["firing"], false);
        assert_eq!(r["state"]["cleared_at_ms"], 9);
        // a new breach after the clear is a new episode
        let again = run_alert(series(&[(4, 10, 100), (5, 10, 100), (6, 10, 100)]), r["state"].clone(), 10, json!({}));
        assert_eq!(again["action"], "fire");
        assert_eq!(again["state"]["episode"], 2);
    }

    #[test]
    fn alert_ignores_days_under_min_calls() {
        // the 3 qualifying days are 100, 100, 100: the low-volume bad days in between do not count
        let s = series(&[(1, 100, 100), (2, 0, 3), (3, 100, 100), (4, 0, 2), (5, 100, 100)]);
        assert_eq!(run_alert(s, json!({}), 1, json!({}))["action"], "none");
        // only low-volume days: nothing to evaluate
        let s = series(&[(1, 0, 3), (2, 0, 3), (3, 0, 3)]);
        let r = run_alert(s, json!({}), 1, json!({}));
        assert_eq!(r["action"], "none");
        assert_eq!(r["reason"], "not_enough_days");
        // alerts off: never fires even when far below target
        let s = series(&[(1, 0, 100), (2, 0, 100), (3, 0, 100)]);
        let r = run_alert(s, json!({}), 1, json!({"alerts_on": false}));
        assert_eq!(r["action"], "none");
        assert_eq!(r["reason"], "alerts_off");
    }

    #[test]
    fn target_validation_rejects_bad_values_and_normalises() {
        let ok = validate_target(&json!({"scope_kind": "application", "scope_id": "app_1", "target_pct": 95, "alerts_on": true}));
        assert_eq!(ok["ok"], true);
        assert_eq!(ok["target"]["min_calls"], 10);
        assert_eq!(ok["target"]["window_days"], 3);
        assert_eq!(ok["target"]["margin_pct"], 2.0);
        for bad in [json!({"scope_kind": "x", "scope_id": "a", "target_pct": 90}),
                    json!({"scope_kind": "workspace", "scope_id": "", "target_pct": 90}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 0}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 101}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 90, "window_days": 0}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 90, "min_calls": 0}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 90, "margin_pct": 60}),
                    json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": 90, "alerts_on": "yes"}),
                    json!({"scope_kind": "workspace", "scope_id": "a b", "target_pct": 90}),
                    json!({"scope_kind": "workspace", "scope_id": "a"})] {
            assert_eq!(validate_target(&bad)["ok"], false, "{bad}");
        }
        let clear = validate_target(&json!({"scope_kind": "workspace", "scope_id": "a", "target_pct": null}));
        assert_eq!((clear["ok"].clone(), clear["clear"].clone()), (json!(true), json!(true)));
    }

    #[test]
    fn call_json_ops_and_errors() {
        assert!(call_json("schema", "").unwrap().contains("classifier_version"));
        assert!(call_json("nope", "{}").is_err());
        assert!(call_json("compute", r#"{"rows":[{"day":"bad"}]}"#).is_err());
        assert!(call_json("compute", r#"{"rows":[],"group_by":"x"}"#).is_err());
        assert!(call_json("classify", r#"{"rows":[{"day":"2026-11-01","node_type":"model_call","n":1,"content":"secret"}]}"#).is_err(),
                "an unknown field is refused, so content can never ride in");
    }
}
