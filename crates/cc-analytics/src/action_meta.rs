//! What the Action cards and the Preview panel show beyond the ranking (`docs/handoff/actions-backend-api/decisions.md`):
//!
//! * the **verify target** of an action ("from 57% to under 5%"), worked out when the action is first seen and kept (the
//!   "from" is the figure at creation, so later refreshes do not move the goal post);
//! * the **range verdict**: the measured effect against the preview's low/high range, "within range" (promote?) or "outside";
//! * the **pilot** state machine: `none -> piloting -> (pilot_complete) -> promoted -> applied`, with the day count and what
//!   each step still allows;
//! * `detected_assets`: the real asset names an action was detected in, cleaned;
//! * the **example request**: one recorded request as it was sent and as it would be sent with the fix, metadata only unless
//!   content capture is on.
//!
//! Python reads and stores the rows; every decision, threshold and word is here. [`crate::actions::rank`] calls the
//! enrichment, [`crate::actions::op`] exposes `pilot` and `example_request`.

use crate::actions::{level_rank, Action, Refusal};
use crate::preview::{Req, MIN_UNIT_TOKENS, STUB_AFTER_REQUESTS, STUB_TOKENS};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeSet, HashMap};

/// Tunables in one place.
pub mod weights {
    /// Pilot length when the caller gives none.
    pub const PILOT_DEFAULT_DAYS: i64 = 7;
    /// Longest pilot.
    pub const PILOT_MAX_DAYS: i64 = 30;
    /// Goal of a percent metric that should go down, by action kind (default last).
    pub const PERCENT_DOWN_GOAL: [(&str, f64); 3] = [("tool_failure", 5.0), ("cache_miss", 10.0), ("quality", 10.0)];
    /// Goal of a percent metric that should go down, any other kind.
    pub const PERCENT_DOWN_DEFAULT: f64 = 5.0;
    /// Goal of a percent metric that should go up.
    pub const PERCENT_UP_GOAL: f64 = 90.0;
    /// A dollar target is the figure at creation minus the least move the 7-day check accepts.
    pub const USD_TARGET_FRACTION: f64 = 1.0 - crate::actions::weights::VERIFY_MIN_CHANGE;
    /// Most asset names listed on an action.
    pub const MAX_ASSETS: usize = 8;
    /// Longest asset name kept.
    pub const ASSET_MAX_CHARS: usize = 120;
    /// Most units listed on each side of an example request.
    pub const EXAMPLE_MAX_UNITS: usize = 20;
}

const MS_DAY: i64 = 86_400_000;
/// The stub text a replaced tool result becomes (shown only when content capture is on; the real stub is this sentence).
pub const STUB_TEXT: &str = "[An earlier tool result was removed to save tokens. The full text is kept and can be restored.]";

fn round2(x: f64) -> f64 {
    (x * 100.0).round() / 100.0
}

fn num(v: f64) -> String {
    if (v - v.round()).abs() < 1e-9 {
        format!("{:.0}", v)
    } else {
        format!("{:.1}", v)
    }
}

fn usd(v: f64) -> String {
    format!("${:.2}", v)
}

// ---- verify target ----------------------------------------------------------------------------------------------------

/// The goal of an action's verify metric.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct VerifyTarget {
    /// The words ("from 57% to under 5%").
    pub text: String,
    /// The figure at creation (None when the producer gave none).
    pub from: Option<f64>,
    /// The goal figure (None for a plain direction).
    pub to: Option<f64>,
    /// `under|at_most|over|direction`.
    pub cmp: String,
    /// `percent|count|usd_week|direction`.
    pub unit: String,
}

fn percent_goal(kind: &str) -> f64 {
    weights::PERCENT_DOWN_GOAL.iter().find(|(k, _)| *k == kind).map(|(_, v)| *v).unwrap_or(weights::PERCENT_DOWN_DEFAULT)
}

/// The verify target of an action. `stored_from` is the figure kept when the action was first seen; None on the first sight
/// (the caller then stores `from` of the result).
pub fn verify_target(a: &Action, stored_from: Option<f64>) -> VerifyTarget {
    let down = a.verify.expected != "up";
    let first = a.why.first().and_then(|f| f.value).filter(|v| v.is_finite());
    let t = |text: String, from: Option<f64>, to: Option<f64>, cmp: &str, unit: &str| VerifyTarget {
        text,
        from,
        to,
        cmp: cmp.into(),
        unit: unit.into(),
    };
    if a.verify.unit == "percent" {
        let from = stored_from.or(first);
        if down {
            let goal = percent_goal(&a.kind);
            return match from {
                Some(f) if f > goal => t(format!("from {}% to under {}%", num(f), num(goal)), Some(f), Some(goal), "under", "percent"),
                Some(f) => t(format!("stay under {}%", num(goal)), Some(f), Some(goal), "under", "percent"),
                None => t(format!("under {}%", num(goal)), None, Some(goal), "under", "percent"),
            };
        }
        let goal = weights::PERCENT_UP_GOAL;
        return match from {
            Some(f) if f < goal => t(format!("from {}% to over {}%", num(f), num(goal)), Some(f), Some(goal), "over", "percent"),
            Some(f) => t(format!("stay over {}%", num(goal)), Some(f), Some(goal), "over", "percent"),
            None => t(format!("over {}%", num(goal)), None, Some(goal), "over", "percent"),
        };
    }
    if a.verify.measure == "evidence_count" && down {
        let from = stored_from.or(first);
        return match from {
            Some(n) if n > 0.0 => t(format!("from {} to 0", num(n)), Some(n), Some(0.0), "at_most", "count"),
            _ => t("stay at 0".into(), from, Some(0.0), "at_most", "count"),
        };
    }
    if down && a.impact.usd_per_week > 0.0 {
        let from = stored_from.or(Some(a.impact.usd_per_week));
        if let Some(f) = from.filter(|f| *f > 0.0) {
            let to = round2(f * weights::USD_TARGET_FRACTION);
            return t(format!("from {} a week to {} or less", usd(f), usd(to)), Some(f), Some(to), "at_most", "usd_week");
        }
    }
    let text = if down { "lower than before the fix" } else { "higher than before the fix" };
    t(text.into(), stored_from.or(first), None, "direction", "direction")
}

// ---- preview range and its verdict -----------------------------------------------------------------------------------

/// The last saved preview of an action (what the store holds).
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct PreviewFig {
    /// Low end of the expected saving, USD per week.
    pub low_usd_week: Option<f64>,
    /// High end.
    pub high_usd_week: Option<f64>,
    /// Window the preview looked at.
    pub window_days: i64,
    /// Scope it simulated.
    pub scope: String,
    /// When it was saved, Unix ms.
    pub at_ms: Option<i64>,
    /// The effect measured afterwards, USD per week (None until something measured it).
    pub measured_usd_week: Option<f64>,
}

/// The expected effect, as the card shows it.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct PreviewRange {
    /// Low end, USD per week.
    pub low_usd_week: f64,
    /// High end, USD per week.
    pub high_usd_week: f64,
    /// Window of the preview.
    pub window_days: i64,
    /// Scope of the preview.
    pub scope: String,
    /// When it was saved, Unix ms.
    pub at_ms: Option<i64>,
}

/// Measured against the range.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct RangeVerdict {
    /// `within_range|outside_range|not_measured`.
    pub verdict: String,
    /// For `outside_range`: `below` (less than expected) or `above` (more than expected); else empty.
    pub side: String,
    /// The measured figure.
    pub measured_usd_week: Option<f64>,
    /// One line.
    pub text: String,
    /// Offer "promote": the measure sits inside the range.
    pub promote: bool,
}

/// Compare a measured weekly effect with the expected range (ends in either order).
pub fn range_verdict(low: f64, high: f64, measured: Option<f64>) -> RangeVerdict {
    let (lo, hi) = if low <= high { (low, high) } else { (high, low) };
    let span = format!("{} to {} a week", usd(lo), usd(hi));
    let Some(m) = measured.filter(|m| m.is_finite()) else {
        return RangeVerdict { verdict: "not_measured".into(), side: String::new(), measured_usd_week: None,
                              text: format!("Not measured yet. Expected {span}."), promote: false };
    };
    let eps = 1e-9;
    let (verdict, side, text, promote) = if m + eps < lo {
        ("outside_range", "below", format!("Measured {} a week, below the expected {span}.", usd(m)), false)
    } else if m - eps > hi {
        ("outside_range", "above", format!("Measured {} a week, above the expected {span}.", usd(m)), false)
    } else {
        ("within_range", "", format!("Measured {} a week, within the expected {span}.", usd(m)), true)
    };
    RangeVerdict { verdict: verdict.into(), side: side.into(), measured_usd_week: Some(m), text, promote }
}

/// The range and the verdict for an action's saved preview (None when the preview gave no honest number).
pub fn range_of(p: &PreviewFig, realised_usd: Option<f64>) -> Option<(PreviewRange, RangeVerdict)> {
    let (lo, hi) = (p.low_usd_week.filter(|v| v.is_finite())?, p.high_usd_week.filter(|v| v.is_finite())?);
    let (lo, hi) = if lo <= hi { (lo, hi) } else { (hi, lo) };
    let range = PreviewRange { low_usd_week: lo, high_usd_week: hi, window_days: p.window_days, scope: p.scope.clone(), at_ms: p.at_ms };
    let v = range_verdict(lo, hi, p.measured_usd_week.or(realised_usd));
    Some((range, v))
}

// ---- detected assets -------------------------------------------------------------------------------------------------

/// A name that is a stand-in, not an asset: a sealed/redacted stub (`[SEALED chars=42 h=..]`, `[REDACTED]`) or a null-like
/// placeholder. These are never shown as an asset name.
fn is_placeholder_name(n: &str) -> bool {
    let u = n.to_ascii_uppercase();
    u.starts_with("[SEALED") || u.starts_with("[REDACTED") || matches!(u.as_str(), "NULL" | "NONE" | "UNKNOWN" | "N/A" | "-" | "[]" | "{}")
}

/// The asset names an action was detected in: trimmed, no empties, no sealed/redacted stubs or placeholders, no repeats
/// (first sight order), capped.
pub fn detected_assets(raw: &[String]) -> Vec<String> {
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for r in raw {
        let n: String = r.trim().chars().take(weights::ASSET_MAX_CHARS).collect();
        if !n.is_empty() && !is_placeholder_name(&n) && seen.insert(n.clone()) {
            out.push(n);
            if out.len() == weights::MAX_ASSETS {
                break;
            }
        }
    }
    out
}

// ---- pilot -----------------------------------------------------------------------------------------------------------

/// Stored pilot row of an action (`cc_action_meta`); times are Unix milliseconds.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct PilotRow {
    /// `none|piloting|promoted|applied`.
    pub status: String,
    /// `workspace` or `agent:<id>`.
    pub scope: String,
    /// Pilot length in days.
    pub days: i64,
    /// When the pilot started.
    pub started_ms: Option<i64>,
    /// When it ends.
    pub ends_ms: Option<i64>,
    /// When it was promoted.
    pub promoted_ms: Option<i64>,
    /// When it was applied.
    pub applied_ms: Option<i64>,
    /// What it was applied to (`parent:<level>`).
    pub applied_scope: String,
    /// Row version (0: no row yet).
    pub version: i64,
}

impl Default for PilotRow {
    fn default() -> Self {
        PilotRow {
            status: "none".into(),
            scope: String::new(),
            days: 0,
            started_ms: None,
            ends_ms: None,
            promoted_ms: None,
            applied_ms: None,
            applied_scope: String::new(),
            version: 0,
        }
    }
}

/// Display phase of a pilot at `now_ms`: `none|piloting|pilot_complete|promoted|applied`.
pub fn pilot_phase(p: &PilotRow, now_ms: i64) -> &'static str {
    match p.status.as_str() {
        "piloting" => {
            if p.ends_ms.map(|e| now_ms >= e).unwrap_or(false) {
                "pilot_complete"
            } else {
                "piloting"
            }
        }
        "promoted" => "promoted",
        "applied" => "applied",
        _ => "none",
    }
}

/// What the pilot looks like to a client.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct PilotView {
    /// `none|piloting|pilot_complete|promoted|applied`.
    pub status: String,
    /// Pilot scope ("" none).
    pub scope: String,
    /// Pilot length in days (0 none).
    pub days: i64,
    /// Start, Unix ms.
    pub started_at_ms: Option<i64>,
    /// End, Unix ms.
    pub ends_at_ms: Option<i64>,
    /// Whole days left (rounded up) while piloting.
    pub days_left: Option<i64>,
    /// Promotion time.
    pub promoted_at_ms: Option<i64>,
    /// Apply time.
    pub applied_at_ms: Option<i64>,
    /// What it was applied to.
    pub applied_scope: String,
    /// Row version, for `expected_version`.
    pub version: i64,
    /// The steps still open: `pilot|promote|apply`.
    pub allowed: Vec<String>,
}

/// The view of a pilot row.
pub fn pilot_view(p: &PilotRow, now_ms: i64) -> PilotView {
    let phase = pilot_phase(p, now_ms);
    let allowed: &[&str] = match phase {
        "none" => &["pilot", "apply"],
        "piloting" => &["promote", "apply"],
        "pilot_complete" => &["pilot", "promote", "apply"],
        "promoted" => &["apply"],
        _ => &[],
    };
    let days_left = (phase == "piloting").then(|| p.ends_ms.map(|e| ((e - now_ms) + MS_DAY - 1) / MS_DAY).unwrap_or(0).max(0));
    PilotView {
        status: phase.into(),
        scope: p.scope.clone(),
        days: p.days,
        started_at_ms: p.started_ms,
        ends_at_ms: p.ends_ms,
        days_left,
        promoted_at_ms: p.promoted_ms,
        applied_at_ms: p.applied_ms,
        applied_scope: p.applied_scope.clone(),
        version: p.version,
        allowed: allowed.iter().map(|s| s.to_string()).collect(),
    }
}

/// A pilot step asked for.
#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum PilotStep {
    /// Try the fix on a scope for some days.
    #[serde(rename = "pilot")]
    Start {
        /// `workspace` (default) or `agent:<id>`.
        #[serde(default)]
        scope: String,
        /// 1..=30, default 7.
        #[serde(default)]
        days: Option<i64>,
    },
    /// Keep what the pilot did.
    Promote,
    /// Apply to the whole parent level.
    Apply {
        /// Only `parent`.
        #[serde(default)]
        scope: String,
        /// The action's parent level (its `escalates_to`), read by the caller from the action.
        #[serde(default)]
        parent_level: String,
    },
}

fn refuse(code: &'static str) -> Result<PilotRow, Refusal> {
    Err(Refusal { code })
}

/// Whether a pilot scope is one a preview can be run on.
pub fn valid_pilot_scope(s: &str) -> bool {
    s == "workspace"
        || s.strip_prefix("agent:").is_some_and(|id| {
            let n = id.chars().count();
            (1..=200).contains(&n) && id.chars().all(|c| c.is_ascii_alphanumeric() || "._:@ -".contains(c))
        })
}

/// Decide one pilot step. The returned row has the next version.
pub fn pilot_step(cur: &PilotRow, step: &PilotStep, now_ms: i64) -> Result<PilotRow, Refusal> {
    let phase = pilot_phase(cur, now_ms);
    let mut n = cur.clone();
    n.version = cur.version + 1;
    match step {
        PilotStep::Start { scope, days } => {
            if phase != "none" && phase != "pilot_complete" {
                return refuse("invalid_transition");
            }
            let scope = if scope.trim().is_empty() { "workspace" } else { scope.trim() };
            if !valid_pilot_scope(scope) {
                return refuse("bad_scope");
            }
            let d = days.unwrap_or(weights::PILOT_DEFAULT_DAYS);
            if !(1..=weights::PILOT_MAX_DAYS).contains(&d) {
                return refuse("bad_days");
            }
            n.status = "piloting".into();
            n.scope = scope.to_string();
            n.days = d;
            n.started_ms = Some(now_ms);
            n.ends_ms = Some(now_ms + d * MS_DAY);
            n.promoted_ms = None;
        }
        PilotStep::Promote => {
            if phase != "piloting" && phase != "pilot_complete" {
                return refuse("invalid_transition");
            }
            n.status = "promoted".into();
            n.promoted_ms = Some(now_ms);
        }
        PilotStep::Apply { scope, parent_level } => {
            if scope != "parent" {
                return refuse("bad_scope");
            }
            if phase == "applied" {
                return refuse("invalid_transition");
            }
            if parent_level.is_empty() || level_rank(parent_level).is_none() {
                return refuse("no_parent_level");
            }
            n.status = "applied".into();
            n.applied_ms = Some(now_ms);
            n.applied_scope = format!("parent:{parent_level}");
        }
    }
    Ok(n)
}

// ---- example request -------------------------------------------------------------------------------------------------

/// One tool-result unit on one side of the pair.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ExampleUnit {
    /// Keyed unit id (a digest, never text).
    pub unit_id: String,
    /// Estimated tokens forwarded.
    pub tokens: i64,
    /// Replaced by a stub on the after side.
    pub stubbed: bool,
}

/// A request as sent, or as it would be sent with the fix.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ExampleSide {
    /// `before|after`.
    pub label: String,
    /// Input tokens of the whole request.
    pub input_tokens: i64,
    /// Tool-result tokens in it.
    pub tool_tokens: i64,
    /// Tool-result units (largest first, capped).
    pub units: Vec<ExampleUnit>,
}

/// What of the content this answer carries.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ExampleContent {
    /// `metadata_only` (content capture off or unknown) or `stub_text` (capture on: the stub sentence is added).
    pub mode: String,
    /// The stub text, only in mode `stub_text`.
    pub stub_text: Option<String>,
    /// One line on what is and is not here.
    pub note: String,
}

/// One before/after pair.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Example {
    /// The request's id.
    pub request_id: String,
    /// When it was sent, Unix ms.
    pub ts_ms: i64,
    /// Its agent.
    pub agent_id: String,
    /// As it was sent.
    pub before: ExampleSide,
    /// With the fix.
    pub after: ExampleSide,
    /// Tokens the fix removes from this request.
    pub tokens_removed: i64,
    /// Content handling.
    pub content: ExampleContent,
}

/// Input of [`example_request`].
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct ExampleIn {
    /// The recorded requests of the window.
    pub requests: Vec<Req>,
    /// `workspace` or `agent:<id>`.
    pub scope: String,
    /// Content capture is on (an unknown state is passed as off).
    pub content_on: bool,
}

/// The recorded request the fix changes most, as a before/after pair. None when no request in scope would change.
pub fn example_request(i: &ExampleIn) -> Option<Example> {
    let scope = if i.scope.is_empty() { "workspace" } else { i.scope.as_str() };
    let mut reqs: Vec<&Req> = i
        .requests
        .iter()
        .filter(|r| scope == "workspace" || scope.strip_prefix("agent:").is_some_and(|a| a == r.agent_id))
        .collect();
    reqs.sort_by(|a, b| a.conversation_id.cmp(&b.conversation_id).then(a.ts_ms.cmp(&b.ts_ms)));
    let mut best: Option<(i64, &Req, Vec<(String, i64, bool)>)> = None;
    let mut cur = "";
    let mut ordinal = 0i64;
    let mut first: HashMap<&str, i64> = HashMap::new();
    for r in &reqs {
        if r.conversation_id != cur {
            cur = r.conversation_id.as_str();
            ordinal = 0;
            first.clear();
        }
        let k = ordinal;
        ordinal += 1;
        let Some(m) = &r.manifest else { continue };
        let total = r.input_tokens.max(0) + r.cache_read_tokens.max(0) + r.cache_write_tokens.max(0);
        let replayable = r.has_usage && total > 0 && !r.conversation_id.is_empty() && m.keyed;
        let mut units = Vec::new();
        let mut removed = 0i64;
        for u in m.units.iter().filter(|u| u.kind == "tool") {
            let at = *first.entry(u.unit_id.as_str()).or_insert(k);
            let stub = k - at >= STUB_AFTER_REQUESTS && u.tokens_after >= MIN_UNIT_TOKENS;
            if stub {
                removed += u.tokens_after - STUB_TOKENS;
            }
            units.push((u.unit_id.clone(), u.tokens_after.max(0), stub));
        }
        if !replayable || removed <= 0 {
            continue;
        }
        let better = match &best {
            None => true,
            Some((b, br, _)) => removed > *b || (removed == *b && (r.ts_ms, &r.request_id) < (br.ts_ms, &br.request_id)),
        };
        if better {
            best = Some((removed, r, units));
        }
    }
    let (removed, r, mut units) = best?;
    let total = r.input_tokens.max(0) + r.cache_read_tokens.max(0) + r.cache_write_tokens.max(0);
    units.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
    let tool_before: i64 = units.iter().map(|u| u.1).sum();
    let side = |label: &str, after: bool| {
        let list: Vec<ExampleUnit> = units
            .iter()
            .take(weights::EXAMPLE_MAX_UNITS)
            .map(|(id, t, stub)| ExampleUnit { unit_id: id.clone(), tokens: if after && *stub { STUB_TOKENS } else { *t }, stubbed: after && *stub })
            .collect();
        ExampleSide {
            label: label.into(),
            input_tokens: if after { total - removed } else { total },
            tool_tokens: if after { tool_before - removed } else { tool_before },
            units: list,
        }
    };
    let content = if i.content_on {
        ExampleContent {
            mode: "stub_text".into(),
            stub_text: Some(STUB_TEXT.into()),
            note: "The stub sentence that replaces an old tool result. The original text of a result is not returned here; it stays behind the audited restore.".into(),
        }
    } else {
        ExampleContent {
            mode: "metadata_only".into(),
            stub_text: None,
            note: "Content capture is off, so only sizes and ids are shown. Turn capture on to see the stub sentence.".into(),
        }
    };
    Some(Example {
        request_id: r.request_id.clone(),
        ts_ms: r.ts_ms,
        agent_id: r.agent_id.clone(),
        before: side("before", false),
        after: side("after", true),
        tokens_removed: removed,
        content,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::actions::{Fact, Impact, Verify};
    use crate::preview::{Manifest, Unit};

    fn act(kind: &str, verify: Verify, why: Option<f64>, usd: f64) -> Action {
        Action {
            id: "a".into(),
            kind: kind.into(),
            why: vec![Fact { label: "l".into(), link: "/x".into(), value: why }],
            impact: Impact { usd_per_week: usd, ..Default::default() },
            verify,
            ..Default::default()
        }
    }

    #[test]
    fn percent_targets_read_from_x_to_under_goal() {
        let v = Verify { unit: "percent".into(), expected: "down".into(), ..Default::default() };
        assert_eq!(verify_target(&act("tool_failure", v.clone(), Some(57.0), 0.0), None).text, "from 57% to under 5%");
        assert_eq!(verify_target(&act("cache_miss", v.clone(), Some(33.5), 0.0), None).text, "from 33.5% to under 10%");
        // the stored "from" wins over today's figure
        let t = verify_target(&act("tool_failure", v.clone(), Some(20.0), 0.0), Some(57.0));
        assert_eq!((t.text.as_str(), t.from, t.to), ("from 57% to under 5%", Some(57.0), Some(5.0)));
        assert_eq!(verify_target(&act("tool_failure", v.clone(), Some(3.0), 0.0), None).text, "stay under 5%");
        assert_eq!(verify_target(&act("tool_failure", v, None, 0.0), None).text, "under 5%");
        let up = Verify { unit: "percent".into(), expected: "up".into(), ..Default::default() };
        assert_eq!(verify_target(&act("quality", up, Some(60.0), 0.0), None).text, "from 60% to over 90%");
    }

    #[test]
    fn count_dollar_and_direction_targets() {
        let c = Verify { measure: "evidence_count".into(), expected: "down".into(), ..Default::default() };
        assert_eq!(verify_target(&act("shadow_tool", c.clone(), Some(12.0), 0.0), None).text, "from 12 to 0");
        assert_eq!(verify_target(&act("shadow_tool", c, Some(0.0), 0.0), None).text, "stay at 0");
        let d = Verify { expected: "down".into(), ..Default::default() };
        let t = verify_target(&act("cost", d.clone(), None, 10.0), None);
        assert_eq!((t.text.as_str(), t.to, t.unit.as_str()), ("from $10.00 a week to $9.00 or less", Some(9.0), "usd_week"));
        let t = verify_target(&act("cost", d, None, 0.0), None);
        assert_eq!((t.text.as_str(), t.cmp.as_str(), t.to), ("lower than before the fix", "direction", None));
        assert_eq!(verify_target(&act("cost", Verify { expected: "up".into(), ..Default::default() }, None, 0.0), None).text, "higher than before the fix");
    }

    #[test]
    fn the_verdict_compares_measured_with_the_range() {
        let v = range_verdict(3.0, 6.0, Some(4.2));
        assert_eq!((v.verdict.as_str(), v.promote), ("within_range", true));
        assert_eq!(v.text, "Measured $4.20 a week, within the expected $3.00 to $6.00 a week.");
        assert_eq!(range_verdict(3.0, 6.0, Some(3.0)).verdict, "within_range"); // the ends are inside
        assert_eq!(range_verdict(3.0, 6.0, Some(6.0)).verdict, "within_range");
        let lo = range_verdict(3.0, 6.0, Some(1.0));
        assert_eq!((lo.verdict.as_str(), lo.side.as_str(), lo.promote), ("outside_range", "below", false));
        assert_eq!(range_verdict(3.0, 6.0, Some(9.0)).side, "above");
        assert_eq!(range_verdict(6.0, 3.0, Some(4.0)).verdict, "within_range"); // ends in either order
        let n = range_verdict(3.0, 6.0, None);
        assert_eq!((n.verdict.as_str(), n.promote), ("not_measured", false));
        assert_eq!(range_verdict(3.0, 6.0, Some(f64::NAN)).verdict, "not_measured");
    }

    #[test]
    fn a_range_needs_both_ends_and_falls_back_to_the_verified_saving() {
        assert!(range_of(&PreviewFig::default(), Some(1.0)).is_none());
        let p = PreviewFig { low_usd_week: Some(2.0), high_usd_week: Some(4.0), window_days: 7, scope: "workspace".into(), ..Default::default() };
        let (r, v) = range_of(&p, Some(3.0)).unwrap();
        assert_eq!((r.low_usd_week, r.high_usd_week, v.verdict.as_str()), (2.0, 4.0, "within_range"));
        let p2 = PreviewFig { measured_usd_week: Some(9.0), ..p };
        assert_eq!(range_of(&p2, Some(3.0)).unwrap().1.side, "above"); // a measured figure beats realised_usd
    }

    #[test]
    fn assets_are_trimmed_unique_and_capped() {
        let raw: Vec<String> = [" Bash ", "", "Bash", "web_search"].iter().map(|s| s.to_string()).collect();
        assert_eq!(detected_assets(&raw), ["Bash", "web_search"]);
        let many: Vec<String> = (0..20).map(|i| format!("a{i}")).collect();
        assert_eq!(detected_assets(&many).len(), weights::MAX_ASSETS);
    }

    #[test]
    fn sealed_stubs_and_placeholders_are_not_asset_names() {
        let raw: Vec<String> = ["[SEALED chars=42 h=1d2efb3789ec]", " [sealed chars=3] ", "[REDACTED]", "null", "-", "Bash"].iter().map(|s| s.to_string()).collect();
        assert_eq!(detected_assets(&raw), ["Bash"]);
        let only: Vec<String> = vec!["[SEALED chars=42 h=1d2efb3789ec]".into(), "  ".into()];
        assert!(detected_assets(&only).is_empty());
    }

    const NOW: i64 = 1_000_000_000_000;
    fn go(cur: &PilotRow, s: PilotStep, now: i64) -> Result<PilotRow, &'static str> {
        pilot_step(cur, &s, now).map_err(|r| r.code)
    }
    fn start(scope: &str, days: Option<i64>) -> PilotStep {
        PilotStep::Start { scope: scope.into(), days }
    }
    fn apply(scope: &str, lvl: &str) -> PilotStep {
        PilotStep::Apply { scope: scope.into(), parent_level: lvl.into() }
    }

    #[test]
    fn the_pilot_flows_start_promote_apply() {
        let s0 = PilotRow::default();
        let s1 = go(&s0, start("", None), NOW).unwrap();
        assert_eq!((s1.status.as_str(), s1.scope.as_str(), s1.days, s1.version), ("piloting", "workspace", 7, 1));
        assert_eq!(s1.ends_ms, Some(NOW + 7 * MS_DAY));
        let v = pilot_view(&s1, NOW + 2 * MS_DAY + 1);
        assert_eq!((v.status.as_str(), v.days_left), ("piloting", Some(5)));
        assert_eq!(v.allowed, ["promote", "apply"]);
        let s2 = go(&s1, PilotStep::Promote, NOW + MS_DAY).unwrap();
        assert_eq!((s2.status.as_str(), s2.version), ("promoted", 2));
        assert_eq!(go(&s2, start("workspace", None), NOW + MS_DAY), Err("invalid_transition"));
        let s3 = go(&s2, apply("parent", "department"), NOW + 2 * MS_DAY).unwrap();
        assert_eq!((s3.status.as_str(), s3.applied_scope.as_str()), ("applied", "parent:department"));
        assert!(pilot_view(&s3, NOW).allowed.is_empty());
        assert_eq!(go(&s3, apply("parent", "department"), NOW), Err("invalid_transition"));
        assert_eq!(go(&s3, PilotStep::Promote, NOW), Err("invalid_transition"));
    }

    #[test]
    fn a_finished_pilot_can_be_restarted_and_a_running_one_cannot() {
        let s1 = go(&PilotRow::default(), start("agent:payments", Some(3)), NOW).unwrap();
        assert_eq!(go(&s1, start("workspace", None), NOW + MS_DAY), Err("invalid_transition"));
        assert_eq!(pilot_phase(&s1, NOW + 3 * MS_DAY), "pilot_complete");
        assert_eq!(pilot_view(&s1, NOW + 3 * MS_DAY).allowed, ["pilot", "promote", "apply"]);
        let s2 = go(&s1, start("workspace", Some(14)), NOW + 4 * MS_DAY).unwrap();
        assert_eq!((s2.days, s2.version), (14, 2));
    }

    #[test]
    fn pilot_input_is_refused_not_guessed() {
        let s0 = PilotRow::default();
        assert_eq!(go(&s0, start("everything", None), NOW), Err("bad_scope"));
        assert_eq!(go(&s0, start("agent:", None), NOW), Err("bad_scope"));
        assert_eq!(go(&s0, start("agent:a/b", None), NOW), Err("bad_scope"));
        assert_eq!(go(&s0, start("workspace", Some(0)), NOW), Err("bad_days"));
        assert_eq!(go(&s0, start("workspace", Some(31)), NOW), Err("bad_days"));
        assert_eq!(go(&s0, PilotStep::Promote, NOW), Err("invalid_transition"));
        assert_eq!(go(&s0, apply("workspace", "org"), NOW), Err("bad_scope"));
        assert_eq!(go(&s0, apply("parent", ""), NOW), Err("no_parent_level"));
        assert_eq!(go(&s0, apply("parent", "galaxy"), NOW), Err("no_parent_level"));
        assert!(go(&s0, apply("parent", "org"), NOW).is_ok()); // a pilot is advised, not required
    }

    fn req(id: &str, k: i64, big: i64, agent: &str) -> Req {
        Req {
            request_id: id.into(),
            conversation_id: "c".into(),
            agent_id: agent.into(),
            ts_ms: k,
            has_usage: true,
            input_tokens: 20_000,
            input_usd: 0.05,
            manifest: Some(Manifest {
                keyed: true,
                units: vec![
                    Unit { unit_id: "big".into(), kind: "tool".into(), ref_key: None, tokens_after: big },
                    Unit { unit_id: format!("s{k}"), kind: "tool".into(), ref_key: None, tokens_after: 10 },
                ],
                ..Default::default()
            }),
            ..Default::default()
        }
    }

    #[test]
    fn the_example_is_the_request_the_fix_changes_most() {
        let reqs: Vec<Req> = (0..60).map(|k| req(&format!("r{k}"), k, 10_000, "pay")).collect();
        let e = example_request(&ExampleIn { requests: reqs.clone(), scope: "workspace".into(), content_on: false }).unwrap();
        assert_eq!(e.request_id, "r50"); // first request where the big result is 50 requests old
        assert_eq!(e.tokens_removed, 10_000 - STUB_TOKENS);
        assert_eq!(e.before.input_tokens, 20_000);
        assert_eq!(e.after.input_tokens, 20_000 - e.tokens_removed);
        assert_eq!((e.before.units[0].tokens, e.after.units[0].tokens, e.after.units[0].stubbed), (10_000, STUB_TOKENS, true));
        assert!(!e.before.units[0].stubbed);
        assert_eq!(e.content.mode, "metadata_only");
        assert!(e.content.stub_text.is_none());
        let on = example_request(&ExampleIn { requests: reqs.clone(), scope: "workspace".into(), content_on: true }).unwrap();
        assert_eq!((on.content.mode.as_str(), on.content.stub_text.as_deref()), ("stub_text", Some(STUB_TEXT)));
        // nothing changes: no example; another agent: no example
        assert!(example_request(&ExampleIn { requests: reqs[..40].to_vec(), ..Default::default() }).is_none());
        assert!(example_request(&ExampleIn { requests: reqs, scope: "agent:other".into(), content_on: false }).is_none());
    }
}
