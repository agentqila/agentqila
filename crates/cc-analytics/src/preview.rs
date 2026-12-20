//! Preview before acting, phase 1 (wireframe `preview_wireframe`, decision record `2026-11-29-action-center`): what a fix would
//! have changed over a recorded window, before anyone applies it.
//!
//! One fix kind: [`FIX_STUB`], "replace tool results older than [`STUB_AFTER_REQUESTS`] requests with a short stub". It is
//! SIMULATED over data the proxy already records, never over captured text:
//!
//! * `cc_llm_usage`: the tokens and the input-side dollars of each request (uncached input, cache reads, cache writes).
//! * `cc_context_manifest`: per request, the tool-result units in body order with their estimated sent tokens, a keyed
//!   unit id (stable across the requests of one conversation, so a unit's age in requests is known) and the keyed refs the
//!   current turn points at (so "was a stubbed result asked for again" is measurable).
//!
//! What this cannot know, and says so: the model is not re-run, so quality is "Not measured"; the unit tokens are
//! estimates (`ceil(bytes / 4)`) of what the proxy forwarded; a unit's age is counted from the first request of the window
//! it appears in (older history is not read, so ages are never overstated).
//!
//! The saving is a RANGE. The high end prices the removed tokens at the request's blended input rate. The low end prices
//! them at the cache-read rate (old history is mostly read from cache) and gives up the whole saving of any request where a
//! result first crossed the age line (the changed prefix is re-written once, which costs about what it saves).
//!
//! Edge states (board 4): `not_enough_data` (fewer than [`MIN_REQUESTS`] recorded requests in scope), `low_confidence`
//! (more than [`LOW_CONFIDENCE_DISAGREE`] of the replayed requests disagree with what was billed: the range widens and Apply
//! stays off), `cannot_replay` (the data this needs was not recorded) and `blocked` (a rule set above the viewer forbids the
//! change: no simulation). Every state carries a one-line next step. Pilot / one-request replay (boards 3 and 5) are not built.
//!
//! Python gathers the rows and calls [`op`]; every threshold, formula and word is here.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

/// The one fix kind of phase 1.
pub const FIX_STUB: &str = "stub_old_tool_results";
/// Action-id prefixes the fix applies to: the advisor's "long session dominated by cache writes" finding (the existing cost
/// action about a big, re-billed old context).
pub const FIX_ACTION_PREFIXES: [&str; 1] = ["advisor:cache_write_heavy:"];
/// The window dropdown (days).
pub const WINDOWS: [i64; 2] = [7, 30];
/// A tool result this many requests old (or older) is stubbed.
pub const STUB_AFTER_REQUESTS: i64 = 50;
/// What a stub costs, in estimated tokens (a short sentence saying where the full text is kept).
pub const STUB_TOKENS: i64 = 30;
/// A result smaller than this is left alone (stubbing it saves nothing worth the change).
pub const MIN_UNIT_TOKENS: i64 = 64;
/// Fewer replayed requests than this and no number is shown.
pub const MIN_REQUESTS: usize = 200;
/// More than this share of replayed requests disagreeing with the billed tokens is `low_confidence`.
pub const LOW_CONFIDENCE_DISAGREE: f64 = 0.15;
/// Requests at which the volume part of the confidence is full.
pub const FULL_VOLUME_REQUESTS: f64 = 1000.0;
/// Confidence never exceeds this: the model was not re-run.
pub const CONFIDENCE_CAP: f64 = 0.9;
/// Most scope options and agents listed.
pub const MAX_LIST: usize = 20;
const MS_DAY: i64 = 86_400_000;

/// One tool-result unit of a request (the manifest's metadata, never text).
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Unit {
    /// Keyed unit id.
    pub unit_id: String,
    /// Coarse kind; only `tool` is simulated.
    pub kind: String,
    /// Keyed digest of the reference the turn can point at.
    pub ref_key: Option<String>,
    /// Estimated tokens forwarded.
    pub tokens_after: i64,
}

/// The recorded context manifest of one request.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Manifest {
    /// Fingerprints were keyed (unit ids are comparable across requests).
    pub keyed: bool,
    /// The row was cut short (units beyond the cap were not recorded).
    pub truncated: bool,
    /// Units not recorded.
    pub dropped: i64,
    /// The tool units, body order.
    pub units: Vec<Unit>,
    /// Keyed refs the current turn points at.
    pub referenced: Vec<String>,
}

/// One recorded request: the usage row and, when it was recorded, its manifest.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Req {
    /// The proxy's request id (empty when the caller did not read it); the example request names it.
    pub request_id: String,
    /// Conversation (requests of one conversation age each other's results).
    pub conversation_id: String,
    /// The agent the request belongs to.
    pub agent_id: String,
    /// Unix milliseconds.
    pub ts_ms: i64,
    /// Whether a usage row exists with token counts.
    pub has_usage: bool,
    /// Uncached input tokens.
    pub input_tokens: i64,
    /// Cache-read tokens.
    pub cache_read_tokens: i64,
    /// Cache-write tokens.
    pub cache_write_tokens: i64,
    /// Priced input side of the request (uncached + cache read + cache write), USD.
    pub input_usd: f64,
    /// Price of one cache-read token, USD (None: unknown).
    pub cache_read_usd_per_token: Option<f64>,
    /// The manifest, None when none was recorded.
    pub manifest: Option<Manifest>,
}

/// A rule set above the viewer that forbids the change.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Blocked {
    /// The rule's name.
    pub rule: String,
    /// The level that set it.
    pub level: String,
}

/// Input of [`simulate`].
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct PreviewIn {
    /// Fix kind; only [`FIX_STUB`].
    pub fix: String,
    /// Window in days (one of [`WINDOWS`]).
    pub window_days: i64,
    /// `workspace` or `agent:<id>`.
    pub scope: String,
    /// The requests of the window (all agents of the workspace; the scope is applied here).
    pub requests: Vec<Req>,
    /// A mandatory rule that forbids the change.
    pub blocked_by: Option<Blocked>,
    /// The caller cut the request list at its cap (the oldest were left out).
    pub rows_truncated: bool,
}

/// A saving per week, as a range.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Saves {
    /// Low end, USD per week.
    pub low_usd_week: f64,
    /// High end, USD per week.
    pub high_usd_week: f64,
    /// Midpoint, USD per week (the per-day bars and the per-agent split use it).
    pub mid_usd_week: f64,
    /// Tokens removed over the window.
    pub tokens_removed: i64,
}

/// One day, before and after.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Day {
    /// UTC day `YYYY-MM-DD`.
    pub day: String,
    /// Input-side dollars as it ran.
    pub before_usd: f64,
    /// With the change (midpoint).
    pub after_usd: f64,
    /// Replayed requests that day.
    pub requests: usize,
    /// Of them, changed.
    pub changed: usize,
}

/// One agent's share of the saving.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct AgentSaving {
    /// Agent id.
    pub agent: String,
    /// Midpoint, USD per week.
    pub usd_week: f64,
}

/// A scope the viewer may pick.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ScopeOption {
    /// `workspace` or `agent:<id>`.
    pub value: String,
    /// Words.
    pub label: String,
    /// Recorded requests of the window in it.
    pub requests: usize,
}

/// The re-read risk proxy.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Reread {
    /// Whether it could be measured from the recorded data.
    pub measured: bool,
    /// Share of stubbed results the current turn pointed at again, percent (None when not measured).
    pub pct: Option<f64>,
    /// Results old enough to be stubbed.
    pub stubbed_units: usize,
    /// Of them, pointed at again after the cut-off age.
    pub asked_again: usize,
    /// Words: the figure, or why it is not measured.
    pub note: String,
}

/// How sure, with the reason.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Confidence {
    /// 0..1.
    pub value: f64,
    /// `high|medium|low`.
    pub level: String,
    /// Plain words.
    pub reason: String,
}

/// May Apply be pressed after this preview.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ApplyGate {
    /// Whether Apply may be enabled.
    pub allowed: bool,
    /// Why not, one line (empty when allowed).
    pub reason: String,
}

/// Why requests could not be replayed.
#[derive(Debug, Clone, Default, Serialize, PartialEq)]
pub struct Gaps {
    /// No usage row with tokens.
    pub no_usage: usize,
    /// No context manifest recorded.
    pub no_manifest: usize,
    /// Manifest recorded without the install key (unit ids not comparable).
    pub unkeyed: usize,
    /// No conversation id (the age of a result is unknown).
    pub no_conversation: usize,
}

/// The preview.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Preview {
    /// `ok|not_enough_data|low_confidence|cannot_replay|blocked`.
    pub state: String,
    /// The fix kind.
    pub fix: String,
    /// "What if" title.
    pub title: String,
    /// Window in days.
    pub window_days: i64,
    /// Scope as asked.
    pub scope: String,
    /// The scopes to pick from.
    pub scope_options: Vec<ScopeOption>,
    /// Recorded requests in scope.
    pub requests_in_scope: usize,
    /// Requests that could be replayed.
    pub replayed: usize,
    /// Replayed requests the change would have altered.
    pub changed: usize,
    /// Saving range; None when no number is honest.
    pub saves: Option<Saves>,
    /// Per day before and after (empty with no number).
    pub per_day: Vec<Day>,
    /// Agents that gain most.
    pub where_it_matters: Vec<AgentSaving>,
    /// Re-read risk.
    pub reread: Reread,
    /// The quality line (not measured in phase 1) in words.
    pub quality: String,
    /// How sure; None with no number.
    pub confidence: Option<Confidence>,
    /// Share of replayed requests whose manifest disagreed with the billed tokens.
    pub disagree_pct: Option<f64>,
    /// Why requests could not be replayed.
    pub gaps: Gaps,
    /// Apply gate.
    pub apply: ApplyGate,
    /// One line: what to do next.
    pub next: String,
    /// How the numbers were got, in words.
    pub basis: Vec<String>,
}

/// Title of the fix, as the panel's "What if" line.
pub fn title() -> String {
    format!("What if: replace tool results older than {STUB_AFTER_REQUESTS} requests with a short stub")
}

/// The fix an action key offers, if any.
pub fn fix_for_action(action_key: &str) -> Option<&'static str> {
    FIX_ACTION_PREFIXES.iter().any(|p| action_key.starts_with(p)).then_some(FIX_STUB)
}

fn input_total(r: &Req) -> i64 {
    r.input_tokens.max(0) + r.cache_read_tokens.max(0) + r.cache_write_tokens.max(0)
}

fn round6(x: f64) -> f64 {
    (x * 1e6).round() / 1e6
}

fn day_of(ms: i64) -> String {
    // civil date from days since 1970-01-01 (Howard Hinnant's algorithm)
    let z = ms.div_euclid(MS_DAY) + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    format!("{:04}-{:02}-{:02}", if m <= 2 { y + 1 } else { y }, m, d)
}

fn empty(state: &str, i: &PreviewIn, options: Vec<ScopeOption>, counts: (usize, usize), gaps: Gaps, next: String, gate: &str) -> Preview {
    let (in_scope, replayed) = counts;
    Preview {
        state: state.into(),
        fix: FIX_STUB.into(),
        title: title(),
        window_days: i.window_days,
        scope: i.scope.clone(),
        scope_options: options,
        requests_in_scope: in_scope,
        replayed,
        changed: 0,
        saves: None,
        per_day: Vec::new(),
        where_it_matters: Vec::new(),
        reread: Reread { measured: false, pct: None, stubbed_units: 0, asked_again: 0, note: "Not measured".into() },
        quality: "Not measured: the model is not re-run in a preview".into(),
        confidence: None,
        disagree_pct: None,
        gaps,
        apply: ApplyGate { allowed: false, reason: gate.into() },
        next,
        basis: Vec::new(),
    }
}

/// Simulate the fix over the recorded requests. `Err` is a refusal code for bad input.
pub fn simulate(i: &PreviewIn) -> Result<Preview, &'static str> {
    if i.fix != FIX_STUB {
        return Err("unknown_fix");
    }
    if !WINDOWS.contains(&i.window_days) {
        return Err("bad_window");
    }
    // scope options from everything recorded in the window
    let mut by_agent: BTreeMap<&str, usize> = BTreeMap::new();
    for r in &i.requests {
        *by_agent.entry(r.agent_id.as_str()).or_default() += 1;
    }
    let mut agents: Vec<(&str, usize)> = by_agent.into_iter().filter(|(a, _)| !a.is_empty()).collect();
    agents.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(b.0)));
    let mut options = vec![ScopeOption { value: "workspace".into(), label: "This workspace".into(), requests: i.requests.len() }];
    options.extend(agents.iter().take(MAX_LIST).map(|(a, n)| ScopeOption { value: format!("agent:{a}"), label: format!("Agent {a}"), requests: *n }));
    let scope = if i.scope.is_empty() { "workspace" } else { i.scope.as_str() };
    let mut i = i.clone();
    i.scope = scope.to_string();
    if scope != "workspace" && !options.iter().any(|o| o.value == scope) {
        // a scope with no recorded requests in the window: honest empty answer, not an error
        options.push(ScopeOption { value: scope.to_string(), label: scope.to_string(), requests: 0 });
    }
    let mut reqs: Vec<&Req> = i
        .requests
        .iter()
        .filter(|r| scope == "workspace" || scope.strip_prefix("agent:").is_some_and(|a| a == r.agent_id))
        .collect();
    let in_scope = reqs.len();
    let mut gaps = Gaps::default();
    if let Some(b) = &i.blocked_by {
        let who = if b.level.is_empty() { "a level above you".to_string() } else { format!("the {} level", b.level) };
        let next = format!(
            "This fix would loosen \"{}\", set by {who}. There is no preview of an edit to it; ask its owner for an exception.",
            b.rule
        );
        return Ok(empty("blocked", &i, options, (in_scope, 0), gaps, next, "A mandatory rule blocks this fix"));
    }

    reqs.sort_by(|a, b| a.conversation_id.cmp(&b.conversation_id).then(a.ts_ms.cmp(&b.ts_ms)));
    for r in &reqs {
        if !r.has_usage || input_total(r) == 0 {
            gaps.no_usage += 1;
        } else if r.manifest.is_none() {
            gaps.no_manifest += 1;
        } else if r.conversation_id.is_empty() {
            gaps.no_conversation += 1;
        } else if !r.manifest.as_ref().is_some_and(|m| m.keyed) {
            gaps.unkeyed += 1;
        }
    }

    // age every tool unit by the request ordinal of its conversation, then price what the stub would remove
    struct Row {
        day: String,
        agent: String,
        removed: i64,
        hi: f64,
        lo: f64,
        usd: f64,
        disagree: bool,
    }
    let mut rows: Vec<Row> = Vec::new();
    let mut stubbed: HashMap<(String, String), Option<String>> = HashMap::new(); // (conversation, unit) -> ref_key
    let mut asked: HashSet<(String, String)> = HashSet::new();
    let mut any_referenced = false;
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
        let replayable = r.has_usage && input_total(r) > 0 && r.conversation_id.as_str() != "" && r.manifest.as_ref().is_some_and(|m| m.keyed);
        let m = match (&r.manifest, replayable) {
            (Some(m), true) => m,
            _ => {
                // an unreplayable request still ages the conversation: its units are only known when a manifest exists
                if let Some(m) = &r.manifest {
                    for u in m.units.iter().filter(|u| u.kind == "tool") {
                        first.entry(u.unit_id.as_str()).or_insert(k);
                    }
                }
                continue;
            }
        };
        let total = input_total(r);
        let mut removed = 0i64;
        let mut unit_sum = 0i64;
        let mut crossing = false;
        for u in m.units.iter().filter(|u| u.kind == "tool") {
            let at = *first.entry(u.unit_id.as_str()).or_insert(k);
            unit_sum += u.tokens_after.max(0);
            if k - at >= STUB_AFTER_REQUESTS && u.tokens_after >= MIN_UNIT_TOKENS {
                removed += u.tokens_after - STUB_TOKENS;
                let key = (r.conversation_id.clone(), u.unit_id.clone());
                if !stubbed.contains_key(&key) {
                    crossing = true;
                    stubbed.insert(key.clone(), u.ref_key.clone());
                }
                if let Some(rk) = &u.ref_key {
                    if m.referenced.iter().any(|x| x == rk) {
                        asked.insert(key);
                    }
                }
            }
        }
        any_referenced |= !m.referenced.is_empty();
        let disagree = m.truncated || m.dropped > 0 || unit_sum > total;
        let frac = (removed as f64 / total as f64).min(1.0);
        let hi = r.input_usd.max(0.0) * frac;
        let per_tok = match r.cache_read_usd_per_token {
            Some(p) if r.cache_read_tokens > 0 => p,
            _ => r.input_usd.max(0.0) / total as f64,
        };
        let lo = if crossing { 0.0 } else { (removed.min(total) as f64 * per_tok).min(hi) };
        rows.push(Row { day: day_of(r.ts_ms), agent: r.agent_id.clone(), removed, hi, lo, usd: r.input_usd.max(0.0), disagree });
    }
    let replayed = rows.len();
    let changed = rows.iter().filter(|r| r.removed > 0).count();

    let next_window = if i.window_days < 30 { " Try the 30-day window." } else { "" };
    if in_scope < MIN_REQUESTS {
        let next = format!("Only {in_scope} recorded requests in scope; a preview needs at least {MIN_REQUESTS}, so no number is shown.{next_window}");
        return Ok(empty("not_enough_data", &i, options, (in_scope, replayed), gaps, next, "Run a preview with enough data first"));
    }
    if replayed == 0 {
        let mut why = Vec::new();
        if gaps.no_manifest > 0 {
            why.push(format!("{} have no context manifest", gaps.no_manifest));
        }
        if gaps.unkeyed > 0 {
            why.push(format!("{} were recorded without the install key, so a result's age is unknown", gaps.unkeyed));
        }
        if gaps.no_conversation > 0 {
            why.push(format!("{} carry no conversation id", gaps.no_conversation));
        }
        if gaps.no_usage > 0 {
            why.push(format!("{} have no token counts", gaps.no_usage));
        }
        let next = format!("Cannot be previewed: the data this needs was not recorded ({}). Nothing is estimated in its place.", why.join("; "));
        return Ok(empty("cannot_replay", &i, options, (in_scope, 0), gaps, next, "No preview could be run on this data"));
    }
    if replayed < MIN_REQUESTS {
        let next = format!(
            "Only {replayed} of {in_scope} recorded requests could be replayed; a preview needs at least {MIN_REQUESTS}, so no number is shown.{next_window}"
        );
        return Ok(empty("not_enough_data", &i, options, (in_scope, replayed), gaps, next, "Run a preview with enough data first"));
    }

    let scale = 7.0 / i.window_days as f64;
    let hi_total: f64 = rows.iter().map(|r| r.hi).sum();
    let mut lo_total: f64 = rows.iter().map(|r| r.lo).sum();
    let disagree_rate = rows.iter().filter(|r| r.disagree).count() as f64 / replayed as f64;
    let low_conf = disagree_rate > LOW_CONFIDENCE_DISAGREE;
    if low_conf {
        lo_total = 0.0; // the range widens: the low end gives up the whole saving
    }
    let tokens_removed: i64 = rows.iter().map(|r| r.removed).sum();
    let mid_total = (lo_total + hi_total) / 2.0;
    let saves = Saves {
        low_usd_week: round6(lo_total * scale),
        high_usd_week: round6(hi_total * scale),
        mid_usd_week: round6(mid_total * scale),
        tokens_removed,
    };

    // per day (midpoint) and per agent
    let mut days: BTreeMap<String, (f64, f64, usize, usize)> = BTreeMap::new();
    let mut agent_mid: BTreeMap<String, f64> = BTreeMap::new();
    for r in &rows {
        let mid = if low_conf { r.hi / 2.0 } else { (r.lo + r.hi) / 2.0 };
        let d = days.entry(r.day.clone()).or_default();
        d.0 += r.usd;
        d.1 += r.usd - mid;
        d.2 += 1;
        d.3 += usize::from(r.removed > 0);
        *agent_mid.entry(r.agent.clone()).or_default() += mid;
    }
    let per_day = days
        .into_iter()
        .map(|(day, (b, a, n, c))| Day { day, before_usd: round6(b), after_usd: round6(a), requests: n, changed: c })
        .collect();
    let mut where_it_matters: Vec<AgentSaving> = agent_mid
        .into_iter()
        .filter(|(a, v)| !a.is_empty() && *v > 0.0)
        .map(|(agent, v)| AgentSaving { agent, usd_week: round6(v * scale) })
        .collect();
    where_it_matters.sort_by(|a, b| b.usd_week.partial_cmp(&a.usd_week).unwrap_or(std::cmp::Ordering::Equal).then(a.agent.cmp(&b.agent)));
    where_it_matters.truncate(3);

    // re-read risk proxy
    let stubbed_units = stubbed.len();
    let reread = if stubbed_units == 0 {
        Reread { measured: false, pct: None, stubbed_units, asked_again: 0, note: "Not measured: no result in this window was old enough to be stubbed".into() }
    } else if !any_referenced {
        Reread {
            measured: false,
            pct: None,
            stubbed_units,
            asked_again: 0,
            note: "Not measured: no request recorded what the turn pointed at, so \"never needed\" cannot be told from \"not recorded\"".into(),
        }
    } else {
        let a = asked.len();
        let pct = (a as f64 / stubbed_units as f64 * 1000.0).round() / 10.0;
        Reread {
            measured: true,
            pct: Some(pct),
            stubbed_units,
            asked_again: a,
            note: format!("{pct}% of the {stubbed_units} results old enough to stub were pointed at again by a later turn"),
        }
    };

    // confidence
    let vol = (replayed as f64 / FULL_VOLUME_REQUESTS).min(1.0);
    let consistency = 1.0 - (disagree_rate / LOW_CONFIDENCE_DISAGREE).min(1.0);
    let mut c = 0.35 + 0.35 * vol + 0.2 * consistency + if reread.measured { 0.1 } else { 0.0 };
    if i.rows_truncated {
        c -= 0.1;
    }
    if low_conf {
        c = c.min(0.4);
    }
    let value = (c.clamp(0.05, CONFIDENCE_CAP) * 100.0).round() / 100.0;
    let level = if value >= 0.7 { "high" } else if value >= 0.5 { "medium" } else { "low" };
    let mut parts = vec![format!(
        "{replayed} recorded requests used; token sizes are estimates of what was forwarded and the model was not re-run, so it might act differently with a shorter context"
    )];
    if disagree_pct_of(disagree_rate) > 0.0 {
        parts.push(format!("{}% of requests disagreed with the billed tokens", disagree_pct_of(disagree_rate)));
    }
    if !reread.measured {
        parts.push("re-read risk could not be measured".into());
    }
    if i.rows_truncated {
        parts.push("only the newest requests were read".into());
    }
    let confidence = Confidence { value, level: level.into(), reason: format!("{}.", parts.join("; ")) };

    let (state, apply, next) = if low_conf {
        (
            "low_confidence",
            ApplyGate { allowed: false, reason: "Low confidence: the recorded data disagrees with what was billed, so Apply stays off".into() },
            format!(
                "More than {}% of replayed requests disagreed with the billed tokens, so the range is widened to start at $0. Apply stays off until the recording is fixed or a pilot exists.",
                (LOW_CONFIDENCE_DISAGREE * 100.0) as i64
            ),
        )
    } else {
        ("ok", ApplyGate { allowed: true, reason: String::new() }, "Review the range and the how-sure line, then apply the fix or leave it.".to_string())
    };
    let basis = vec![
        format!("Replayed {replayed} of {in_scope} recorded requests of the last {} days.", i.window_days),
        "The model was not re-run: this is arithmetic over recorded request sizes, not a trial.".into(),
        format!("High end prices removed tokens at each request's blended input rate; low end at the cache-read rate, and gives up the saving of requests where a result first crossed {STUB_AFTER_REQUESTS} requests old."),
        "A result's age is counted from the first request of the window it appears in.".into(),
    ];
    Ok(Preview {
        state: state.into(),
        fix: FIX_STUB.into(),
        title: title(),
        window_days: i.window_days,
        scope: i.scope.clone(),
        scope_options: options,
        requests_in_scope: in_scope,
        replayed,
        changed,
        saves: Some(saves),
        per_day,
        where_it_matters,
        reread,
        quality: "Not measured: the model is not re-run in a preview".into(),
        confidence: Some(confidence),
        disagree_pct: Some(disagree_pct_of(disagree_rate)),
        gaps,
        apply,
        next,
        basis,
    })
}

fn disagree_pct_of(rate: f64) -> f64 {
    (rate * 1000.0).round() / 10.0
}

/// JSON entry: `{"op": "simulate", ...PreviewIn}` | `{"op": "fixes"}` | `{"op": "fix_for_action", "action_key"}`.
pub fn op(input: &str) -> String {
    let v: Value = match serde_json::from_str(input) {
        Ok(v) => v,
        Err(_) => return json!({"ok": false, "refusal": {"code": "bad_json"}}).to_string(),
    };
    let out = match v.get("op").and_then(|x| x.as_str()).unwrap_or("") {
        "simulate" => match serde_json::from_value::<PreviewIn>(v) {
            Ok(i) => match simulate(&i) {
                Ok(p) => json!({"ok": true, "result": p}),
                Err(code) => json!({"ok": false, "refusal": {"code": code}}),
            },
            Err(e) => json!({"ok": false, "refusal": {"code": "bad_input", "detail": e.to_string()}}),
        },
        "fixes" => json!({"ok": true, "fixes": [{"fix": FIX_STUB, "title": title(), "action_prefixes": FIX_ACTION_PREFIXES}],
                          "windows": WINDOWS, "min_requests": MIN_REQUESTS, "stub_after_requests": STUB_AFTER_REQUESTS}),
        "fix_for_action" => {
            let k = v.get("action_key").and_then(|x| x.as_str()).unwrap_or("");
            json!({"ok": true, "fix": fix_for_action(k)})
        }
        _ => json!({"ok": false, "refusal": {"code": "unknown_op"}}),
    };
    out.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    const T0: i64 = 1_764_374_400_000; // 2025-11-29T00:00:00Z

    fn unit(id: &str, tokens: i64, rk: Option<&str>) -> Unit {
        Unit { unit_id: id.into(), kind: "tool".into(), ref_key: rk.map(String::from), tokens_after: tokens }
    }

    /// `n` requests of one conversation, each billed 20k input ($0.06 input side, 10k of it cache read at $3e-7/token);
    /// a 10k-token tool result appears at request 0, a small one at every request.
    fn convo(conv: &str, agent: &str, n: usize, referenced: bool) -> Vec<Req> {
        (0..n)
            .map(|k| Req {
                request_id: format!("{conv}-{k}"),
                conversation_id: conv.into(),
                agent_id: agent.into(),
                ts_ms: T0 + (k as i64) * 60_000,
                has_usage: true,
                input_tokens: 2_000,
                cache_read_tokens: 17_000,
                cache_write_tokens: 1_000,
                input_usd: 0.06,
                cache_read_usd_per_token: Some(3e-7),
                manifest: Some(Manifest {
                    keyed: true,
                    truncated: false,
                    dropped: 0,
                    units: vec![unit("big", 10_000, Some("rk-big")), unit(&format!("small{k}"), 20, None)],
                    referenced: if referenced { vec!["rk-other".into()] } else { Vec::new() },
                }),
            })
            .collect()
    }

    fn input(reqs: Vec<Req>) -> PreviewIn {
        PreviewIn { fix: FIX_STUB.into(), window_days: 7, scope: "workspace".into(), requests: reqs, ..Default::default() }
    }

    #[test]
    fn ok_state_gives_a_range_per_day_bars_and_counts() {
        let p = simulate(&input(convo("c1", "payments", 300, true))).unwrap();
        assert_eq!("ok", p.state);
        assert_eq!(300, p.requests_in_scope);
        assert_eq!(300, p.replayed);
        // ages >= 50 from request 50 on: 250 requests changed
        assert_eq!(250, p.changed);
        let s = p.saves.unwrap();
        assert!(s.low_usd_week > 0.0 && s.low_usd_week <= s.mid_usd_week && s.mid_usd_week <= s.high_usd_week);
        assert_eq!(250 * (10_000 - STUB_TOKENS), s.tokens_removed);
        // high end: 9970/20000 of $0.06 per changed request, scaled 7/7
        let hi = 250.0 * 0.06 * 9_970.0 / 20_000.0;
        assert!((s.high_usd_week - hi).abs() < 1e-4, "{} vs {hi}", s.high_usd_week);
        // low end prices at the cache read rate and gives up the crossing request
        let lo = 249.0 * 9_970.0 * 3e-7;
        assert!((s.low_usd_week - lo).abs() < 1e-4, "{} vs {lo}", s.low_usd_week);
        assert_eq!(1, p.per_day.len());
        let d = &p.per_day[0];
        assert_eq!("2025-11-29", d.day);
        assert!(d.after_usd < d.before_usd);
        assert_eq!(300, d.requests);
        assert_eq!(250, d.changed);
        assert_eq!("payments", p.where_it_matters[0].agent);
        assert!(p.apply.allowed);
        assert!(p.confidence.unwrap().value <= CONFIDENCE_CAP);
        assert_eq!("Not measured: the model is not re-run in a preview", p.quality);
    }

    #[test]
    fn window_scales_to_a_week() {
        let a = simulate(&input(convo("c1", "a", 300, true))).unwrap().saves.unwrap();
        let mut i = input(convo("c1", "a", 300, true));
        i.window_days = 30;
        let b = simulate(&i).unwrap().saves.unwrap();
        assert!((b.high_usd_week - a.high_usd_week * 7.0 / 30.0).abs() < 1e-4);
    }

    #[test]
    fn scope_filters_by_agent_and_lists_options() {
        let mut reqs = convo("c1", "payments", 250, true);
        reqs.extend(convo("c2", "ledger", 220, true));
        let mut i = input(reqs);
        i.scope = "agent:ledger".into();
        let p = simulate(&i).unwrap();
        assert_eq!(220, p.requests_in_scope);
        let vals: Vec<&str> = p.scope_options.iter().map(|o| o.value.as_str()).collect();
        assert_eq!(vec!["workspace", "agent:payments", "agent:ledger"], vals);
        assert_eq!(470, p.scope_options[0].requests);
    }

    #[test]
    fn not_enough_data_below_200_requests_shows_no_number() {
        let p = simulate(&input(convo("c1", "a", 199, true))).unwrap();
        assert_eq!("not_enough_data", p.state);
        assert!(p.saves.is_none() && p.confidence.is_none() && p.per_day.is_empty());
        assert!(p.next.contains("30-day"));
        assert!(!p.apply.allowed);
        let mut i = input(convo("c1", "a", 10, true));
        i.window_days = 30;
        assert!(!simulate(&i).unwrap().next.contains("30-day"));
        assert_eq!("not_enough_data", simulate(&input(Vec::new())).unwrap().state);
    }

    #[test]
    fn few_replayable_of_many_recorded_is_not_enough_data() {
        let mut reqs = convo("c1", "a", 100, true);
        reqs.extend((0..150).map(|k| Req { conversation_id: "c2".into(), ts_ms: T0 + k, has_usage: true, input_tokens: 1000, input_usd: 0.01, ..Default::default() }));
        let p = simulate(&input(reqs)).unwrap();
        assert_eq!("not_enough_data", p.state);
        assert_eq!(100, p.replayed);
        assert_eq!(250, p.requests_in_scope);
        assert_eq!(150, p.gaps.no_manifest);
        assert!(p.next.contains("100 of 250"));
    }

    #[test]
    fn cannot_replay_when_the_data_was_not_recorded() {
        let reqs: Vec<Req> = (0..300)
            .map(|k| Req { conversation_id: "c".into(), ts_ms: T0 + k, has_usage: true, input_tokens: 5000, input_usd: 0.02, ..Default::default() })
            .collect();
        let p = simulate(&input(reqs)).unwrap();
        assert_eq!("cannot_replay", p.state);
        assert!(p.saves.is_none());
        assert_eq!(300, p.gaps.no_manifest);
        assert!(p.next.contains("not recorded") && p.next.contains("300 have no context manifest"));
        assert!(!p.apply.allowed);
    }

    #[test]
    fn unkeyed_and_conversationless_requests_are_named_not_guessed() {
        let mut a = convo("c1", "a", 150, true);
        a.iter_mut().for_each(|r| r.manifest.as_mut().unwrap().keyed = false);
        let mut b = convo("", "a", 150, true);
        b.iter_mut().for_each(|r| r.manifest.as_mut().unwrap().keyed = true);
        a.extend(b);
        let p = simulate(&input(a)).unwrap();
        assert_eq!("cannot_replay", p.state);
        assert_eq!(150, p.gaps.unkeyed);
        assert_eq!(150, p.gaps.no_conversation);
        let none: Vec<Req> = (0..250).map(|k| Req { conversation_id: "c".into(), ts_ms: k, ..Default::default() }).collect();
        assert_eq!(250, simulate(&input(none)).unwrap().gaps.no_usage);
    }

    #[test]
    fn low_confidence_when_manifest_disagrees_with_billed_tokens() {
        let mut reqs = convo("c1", "a", 300, true);
        // 20% of requests claim more tool tokens than the whole billed input
        for (k, r) in reqs.iter_mut().enumerate() {
            if k % 5 == 0 {
                r.manifest.as_mut().unwrap().units.push(unit("huge", 50_000, None));
            }
        }
        let p = simulate(&input(reqs)).unwrap();
        assert_eq!("low_confidence", p.state);
        let s = p.saves.unwrap();
        assert_eq!(0.0, s.low_usd_week); // the range widens to start at zero
        assert!(s.high_usd_week > 0.0);
        assert!(p.disagree_pct.unwrap() > 15.0);
        assert!(p.confidence.unwrap().value <= 0.4);
        assert!(!p.apply.allowed && p.apply.reason.contains("Low confidence"));
    }

    #[test]
    fn exactly_15_percent_disagreement_is_still_ok() {
        let mut reqs = convo("c1", "a", 200, true);
        for r in reqs.iter_mut().take(30) {
            r.manifest.as_mut().unwrap().truncated = true;
        }
        assert_eq!("ok", simulate(&input(reqs)).unwrap().state);
    }

    #[test]
    fn blocked_by_a_mandatory_rule_gives_no_simulation() {
        let mut i = input(convo("c1", "a", 300, true));
        i.blocked_by = Some(Blocked { rule: "Keep tool output".into(), level: "org".into() });
        let p = simulate(&i).unwrap();
        assert_eq!("blocked", p.state);
        assert!(p.saves.is_none() && p.per_day.is_empty());
        assert!(p.next.contains("Keep tool output") && p.next.contains("org level") && p.next.contains("exception"));
        assert!(!p.apply.allowed);
        assert_eq!(0, p.replayed);
    }

    #[test]
    fn reread_is_not_measured_when_nothing_was_recorded_as_referenced() {
        let p = simulate(&input(convo("c1", "a", 300, false))).unwrap();
        assert!(!p.reread.measured && p.reread.pct.is_none());
        assert!(p.reread.note.starts_with("Not measured"));
        assert!(p.confidence.unwrap().reason.contains("re-read risk could not be measured"));
    }

    #[test]
    fn reread_counts_stubbed_results_pointed_at_again() {
        let mut reqs = convo("c1", "a", 300, true);
        // the big result is pointed at again at request 120 (well past 50 requests old)
        reqs[120].manifest.as_mut().unwrap().referenced.push("rk-big".into());
        let p = simulate(&input(reqs)).unwrap();
        assert!(p.reread.measured);
        assert_eq!(1, p.reread.asked_again);
        assert_eq!(1, p.reread.stubbed_units);
        assert_eq!(Some(100.0), p.reread.pct);
        // a reference while the result was still young does not count
        let mut young = convo("c1", "a", 300, true);
        young[10].manifest.as_mut().unwrap().referenced.push("rk-big".into());
        assert_eq!(Some(0.0), simulate(&input(young)).unwrap().reread.pct);
    }

    #[test]
    fn small_results_and_young_conversations_change_nothing() {
        let mut reqs = convo("c1", "a", 300, true);
        for r in reqs.iter_mut() {
            r.manifest.as_mut().unwrap().units = vec![unit("tiny", 40, None)];
        }
        let p = simulate(&input(reqs)).unwrap();
        assert_eq!(0, p.changed);
        assert_eq!(0.0, p.saves.unwrap().high_usd_week);
        assert!(!p.reread.measured);
        // many short conversations: no result reaches 50 requests of age
        let mut many = Vec::new();
        for c in 0..10 {
            many.extend(convo(&format!("c{c}"), "a", 30, true));
        }
        assert_eq!(0, simulate(&input(many)).unwrap().changed);
    }

    #[test]
    fn refusals_for_bad_input() {
        let mut i = input(Vec::new());
        i.window_days = 14;
        assert_eq!(Err("bad_window"), simulate(&i).map(|_| ()));
        i.window_days = 7;
        i.fix = "x".into();
        assert_eq!(Err("unknown_fix"), simulate(&i).map(|_| ()));
    }

    #[test]
    fn fix_for_action_and_op_roundtrip() {
        assert_eq!(Some(FIX_STUB), fix_for_action("advisor:cache_write_heavy:session"));
        assert_eq!(None, fix_for_action("advisor:cache_loss:x"));
        let v: Value = serde_json::from_str(&op(r#"{"op":"fix_for_action","action_key":"advisor:cache_write_heavy:session"}"#)).unwrap();
        assert_eq!("stub_old_tool_results", v["fix"]);
        let v: Value = serde_json::from_str(&op("{")).unwrap();
        assert_eq!("bad_json", v["refusal"]["code"]);
        let v: Value = serde_json::from_str(&op(r#"{"op":"simulate","fix":"stub_old_tool_results","window_days":3}"#)).unwrap();
        assert_eq!("bad_window", v["refusal"]["code"]);
        let v: Value = serde_json::from_str(&op(r#"{"op":"fixes"}"#)).unwrap();
        assert_eq!(json!([7, 30]), v["windows"]);
    }

    #[test]
    fn day_of_is_utc_calendar() {
        assert_eq!("2025-11-29", day_of(T0));
        assert_eq!("1970-01-01", day_of(0));
        assert_eq!("2024-02-29", day_of(1_709_164_800_000));
    }
}
