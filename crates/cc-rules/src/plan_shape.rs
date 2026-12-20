//! Plan shape: structure-only snapshots of an agent's plan, re-plan counting and plan-versus-actual findings.
//!
//! Recognised plan tools ([`PLAN_TOOLS`]): Claude Code `TodoWrite` (`todos[].status`), Claude Code
//! `ExitPlanMode` (a proposed plan; items = markdown list items / numbered lines of `plan`) and Codex
//! `update_plan` (`plan[].status`).
//!
//! Privacy: this module is **structure-only**. Tool inputs are read only to count items by normalised
//! status (`pending | in_progress | completed | other`). No item text, title, description or plan text is
//! ever returned, stored or logged; the output types carry numbers and fixed vocabulary only.
//! Items are matched by position (titles are not kept), so a reordered plan of equal size reads as an update.
//!
//! Status codes in [`PlanSnapshot::statuses`]: 0 pending, 1 in_progress, 2 completed, 3 other.

use serde::Serialize;
use serde_json::Value;

/// Tool names whose calls carry a plan. A tool name is protocol vocabulary, not a client name.
pub const PLAN_TOOLS: &[&str] = &["TodoWrite", "ExitPlanMode", "update_plan"];

/// Upper bound on items read from one plan; anything beyond is ignored.
pub const MAX_ITEMS: usize = 1000;

/// Status code: pending.
pub const PENDING: u8 = 0;
/// Status code: in progress.
pub const IN_PROGRESS: u8 = 1;
/// Status code: completed.
pub const COMPLETED: u8 = 2;
/// Status code: any other (unknown, missing or wrongly typed) status.
pub const OTHER: u8 = 3;

/// What kind of plan a snapshot came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum PlanKind {
    /// A todo list with per-item statuses (`TodoWrite`).
    Todo,
    /// A proposed plan without statuses (`ExitPlanMode`); its items count as `other`.
    Proposed,
    /// A step list with per-step statuses (Codex `update_plan`).
    Steps,
}

impl PlanKind {
    /// `"todo" | "proposed" | "steps"`.
    pub fn as_str(&self) -> &'static str {
        match self {
            PlanKind::Todo => "todo",
            PlanKind::Proposed => "proposed",
            PlanKind::Steps => "steps",
        }
    }
}

/// Counts of one plan at one moment. No input text is kept.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PlanSnapshot {
    /// The plan tool (one of [`PLAN_TOOLS`]).
    pub tool: &'static str,
    /// The plan kind.
    pub kind: PlanKind,
    /// Number of items (capped at [`MAX_ITEMS`]).
    pub items: u32,
    /// Items pending.
    pub pending: u32,
    /// Items in progress.
    pub in_progress: u32,
    /// Items completed.
    pub completed: u32,
    /// Items with any other status.
    pub other: u32,
    /// Status code per position (0..=3).
    pub statuses: Vec<u8>,
    /// The input held more than [`MAX_ITEMS`] items (or plan lines); the rest were ignored.
    pub truncated: bool,
}

/// Plan metrics of one run.
///
/// Progress metrics (`first_items`, `max_items`, `last_completion`, `replans`, `items_added`) use only
/// progress snapshots (`Todo`, `Steps`). Proposed plans (`ExitPlanMode`) have no statuses; they are counted
/// in `proposed_plans` and otherwise ignored.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PlanMetrics {
    /// At least one snapshot (of any kind) was recorded.
    pub planned: bool,
    /// Number of snapshots (of any kind).
    pub snapshots: u32,
    /// Items of the first progress snapshot.
    pub first_items: u32,
    /// Largest item count of a progress snapshot.
    pub max_items: u32,
    /// completed / items of the last NON-EMPTY progress snapshot (a final clearing call with 0 items does
    /// not mask the list before it). None without such a snapshot.
    pub last_completion: Option<f64>,
    /// Snapshots whose size changed or that reset a completed item (matched by position).
    pub replans: u32,
    /// Items added after the first snapshot (sum of size increases).
    pub items_added: u32,
    /// Proposed plans (`ExitPlanMode`) seen.
    pub proposed_plans: u32,
}

/// A plan-versus-actual finding. `detail` holds numbers and fixed words only.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Divergence {
    /// `no_plan | abandoned | stuck | ran_past_plan | replan_churn`.
    pub code: &'static str,
    /// Numbers and fixed words only; never input text.
    pub detail: String,
}

/// `no_plan`: minimum model calls in a run without any snapshot.
pub const NO_PLAN_MIN_CALLS: u64 = 10;
/// `stuck`: minimum consecutive snapshots with the same item in progress.
pub const STUCK_MIN_SNAPSHOTS: usize = 3;
/// `stuck`: minimum share of the run's calls the item stayed in progress, in whole percent.
pub const STUCK_MIN_PCT: u64 = 30;
/// `ran_past_plan`: minimum share of run cost after the all-completed snapshot, in whole percent.
pub const RAN_PAST_MIN_PCT: u64 = 30;
/// `replan_churn`: minimum re-plans.
pub const REPLAN_CHURN_MIN: u32 = 3;

/// Normalise a status: trim, lowercase, `-`/space to `_`, then exactly `pending | in_progress | completed`.
/// Anything else (including synonyms such as `done` or `todo`, non-strings and missing) is `other`.
fn normalise_status(v: Option<&Value>) -> u8 {
    let Some(s) = v.and_then(Value::as_str) else { return OTHER };
    let s = s.trim().to_ascii_lowercase().replace(['-', ' '], "_");
    match s.as_str() {
        "pending" => PENDING,
        "in_progress" => IN_PROGRESS,
        "completed" => COMPLETED,
        _ => OTHER,
    }
}

fn status_items(arr: &[Value]) -> (Vec<u8>, bool) {
    (arr.iter().take(MAX_ITEMS).map(|it| normalise_status(it.get("status"))).collect(), arr.len() > MAX_ITEMS)
}

/// The item array of a Codex `update_plan` call.
///
/// The real argument shape is NOT confirmed: it is assumed from the Codex CLI (`{"plan": [{"step", "status"}],
/// "explanation"?}`). A todos-style `{"todos": [{"content", "status"}]}` and a bare array are accepted too.
/// This must be confirmed on live traffic (plan Task 17 step 6); keep all `update_plan` shape knowledge here.
fn update_plan_items(input: &Value) -> Option<&Vec<Value>> {
    input
        .get("plan")
        .and_then(Value::as_array)
        .or_else(|| input.get("todos").and_then(Value::as_array))
        .or_else(|| input.as_array())
}

/// Number of markdown list items / numbered lines in a proposed plan (capped at [`MAX_ITEMS`]) and whether
/// the cap was hit. The text is not kept. Approximate: a line starting `- `, `* `, `+ ` or digits followed by
/// `.`/`)` counts, so prose like "1.5 million" or a `* * *` rule is a false positive, and items written as
/// plain paragraphs are missed.
fn count_plan_lines(plan: &str) -> (usize, bool) {
    let n = plan
        .lines()
        .filter(|l| {
            let t = l.trim_start();
            if t.starts_with("- ") || t.starts_with("* ") || t.starts_with("+ ") {
                return true;
            }
            let digits = t.bytes().take_while(u8::is_ascii_digit).count();
            digits > 0 && matches!(t.as_bytes().get(digits), Some(b'.') | Some(b')'))
        })
        .take(MAX_ITEMS + 1)
        .count();
    (n.min(MAX_ITEMS), n > MAX_ITEMS)
}

fn from_statuses(tool: &'static str, kind: PlanKind, (statuses, truncated): (Vec<u8>, bool)) -> PlanSnapshot {
    let n = |c: u8| statuses.iter().filter(|&&s| s == c).count() as u32;
    PlanSnapshot {
        tool,
        kind,
        items: statuses.len() as u32,
        pending: n(PENDING),
        in_progress: n(IN_PROGRESS),
        completed: n(COMPLETED),
        other: n(OTHER),
        statuses,
        truncated,
    }
}

/// Snapshot of one plan-tool call, or None for an unknown tool or malformed input (never an error).
/// `input` may be an object or a JSON string (Responses API arguments).
pub fn snapshot_of(tool_name: &str, input: &Value) -> Option<PlanSnapshot> {
    let tool = *PLAN_TOOLS.iter().find(|t| **t == tool_name)?;
    let parsed;
    let input = match input {
        Value::String(s) => {
            parsed = serde_json::from_str::<Value>(s).ok()?;
            &parsed
        }
        v => v,
    };
    match tool {
        "TodoWrite" => {
            let arr = input.get("todos")?.as_array()?;
            Some(from_statuses(tool, PlanKind::Todo, status_items(arr)))
        }
        "update_plan" => {
            let arr = update_plan_items(input)?;
            Some(from_statuses(tool, PlanKind::Steps, status_items(arr)))
        }
        "ExitPlanMode" => {
            let plan = input.get("plan")?.as_str()?;
            let (n, truncated) = count_plan_lines(plan);
            Some(from_statuses(tool, PlanKind::Proposed, (vec![OTHER; n], truncated)))
        }
        _ => None,
    }
}

/// Longest item title kept, in characters.
pub const MAX_TITLE_CHARS: usize = 200;

fn clip_title(s: &str, scrub: &dyn Fn(&str) -> String) -> Option<String> {
    // Scrub the WHOLE title first, then clip: a credential that straddles the cut is replaced before it can be
    // half-kept, and a long credential collapsing to its placeholder frees room for the text after it.
    let t = scrub(s.trim());
    let t = t.trim();
    if t.is_empty() {
        return None;
    }
    Some(t.chars().take(MAX_TITLE_CHARS).collect())
}

/// [`item_titles_with`] without a scrubber (the titles as sent).
pub fn item_titles(tool_name: &str, input: &Value) -> Option<Vec<String>> {
    item_titles_with(tool_name, input, &|s| s.to_string())
}

/// The item titles of one plan-tool call, for the opt-in text capture only (default off; nothing here is stored
/// unless the capture setting is on and the secret guard has cleared the text). Each raw title goes through `scrub`
/// BEFORE it is cut at [`MAX_TITLE_CHARS`]. `TodoWrite`: each todo's `content`; `update_plan`: each step's `step` (or
/// `content`); `ExitPlanMode`: the list lines of the proposed plan without their markers. At most [`MAX_ITEMS`]
/// titles. `None` for an unknown tool or malformed input.
pub fn item_titles_with(tool_name: &str, input: &Value, scrub: &dyn Fn(&str) -> String) -> Option<Vec<String>> {
    let tool = *PLAN_TOOLS.iter().find(|t| **t == tool_name)?;
    let parsed;
    let input = match input {
        Value::String(s) => {
            parsed = serde_json::from_str::<Value>(s).ok()?;
            &parsed
        }
        v => v,
    };
    let from_items = |arr: &Vec<Value>| -> Vec<String> {
        arr.iter()
            .take(MAX_ITEMS)
            .filter_map(|it| {
                ["content", "step", "title"]
                    .iter()
                    .find_map(|k| it.get(*k).and_then(Value::as_str))
                    .and_then(|t| clip_title(t, scrub))
            })
            .collect()
    };
    match tool {
        "TodoWrite" => Some(from_items(input.get("todos")?.as_array()?)),
        "update_plan" => Some(from_items(update_plan_items(input)?)),
        "ExitPlanMode" => {
            let plan = input.get("plan")?.as_str()?;
            Some(
                plan.lines()
                    .filter_map(|l| {
                        let t = l.trim_start();
                        let body = if let Some(r) = t.strip_prefix("- ").or_else(|| t.strip_prefix("* ")).or_else(|| t.strip_prefix("+ ")) {
                            r
                        } else {
                            let d = t.bytes().take_while(u8::is_ascii_digit).count();
                            if d > 0 && matches!(t.as_bytes().get(d), Some(b'.') | Some(b')')) { &t[d + 1..] } else { return None }
                        };
                        clip_title(body, scrub)
                    })
                    .take(MAX_ITEMS)
                    .collect(),
            )
        }
        _ => None,
    }
}

fn is_replan(prev: &PlanSnapshot, cur: &PlanSnapshot) -> bool {
    prev.items != cur.items
        || prev.statuses.iter().zip(&cur.statuses).any(|(a, b)| *a == COMPLETED && *b != COMPLETED)
}

fn is_progress(s: &PlanSnapshot) -> bool {
    s.kind != PlanKind::Proposed
}

/// The last non-empty progress snapshot (the one completion and `abandoned` are judged on).
fn last_progress<T>(items: &[T], snap: impl Fn(&T) -> &PlanSnapshot) -> Option<&T> {
    items.iter().rev().find(|x| is_progress(snap(x)) && snap(x).items > 0)
}

/// Metrics over a run's snapshots in order. See [`PlanMetrics`] for which snapshots each field uses.
pub fn plan_metrics(snaps: &[PlanSnapshot]) -> PlanMetrics {
    let progress: Vec<&PlanSnapshot> = snaps.iter().filter(|s| is_progress(s)).collect();
    let mut replans = 0;
    let mut items_added = 0;
    for w in progress.windows(2) {
        if is_replan(w[0], w[1]) {
            replans += 1;
        }
        items_added += w[1].items.saturating_sub(w[0].items);
    }
    PlanMetrics {
        planned: !snaps.is_empty(),
        snapshots: snaps.len() as u32,
        first_items: progress.first().map_or(0, |s| s.items),
        max_items: progress.iter().map(|s| s.items).max().unwrap_or(0),
        last_completion: last_progress(snaps, |s| s).map(|s| s.completed as f64 / s.items as f64),
        replans,
        items_added,
        proposed_plans: (snaps.len() - progress.len()) as u32,
    }
}

fn pct(x: f64) -> u64 {
    (x * 100.0).round() as u64
}

/// Plan-versus-actual findings (plan Decision 5). Each entry pairs a snapshot with the run's model calls
/// and cost so far when it was taken. The caller only asks for `no_plan` on root runs whose client's
/// recorder is live (a missing snapshot otherwise means "not recorded", not "did not plan").
///
/// Contract: `m` is `plan_metrics` of exactly the snapshots in `snaps_with_calls`, in the same order
/// (`no_plan` and `replan_churn` read `m`; the rest read `snaps_with_calls`). Proposed snapshots are ignored
/// here; `abandoned` uses the last non-empty progress snapshot. Thresholds are compared in a
/// rounding-safe form: shares are compared as `part * 100 >= pct * whole` (integer for calls; for cost with a
/// relative epsilon of 1e-9 so decimal-dollar values like 0.3 of 1.0 are not lost to binary rounding).
pub fn divergence(
    m: &PlanMetrics,
    snaps_with_calls: &[(PlanSnapshot, u64, f64)],
    run_calls: u64,
    run_cost: f64,
    ended: bool,
) -> Vec<Divergence> {
    let mut out = Vec::new();
    if !m.planned && run_calls >= NO_PLAN_MIN_CALLS {
        out.push(Divergence { code: "no_plan", detail: format!("{run_calls} model calls and no plan") });
    }
    let snaps_with_calls: Vec<&(PlanSnapshot, u64, f64)> = snaps_with_calls.iter().filter(|x| is_progress(&x.0)).collect();
    if ended {
        if let Some((last, _, _)) = last_progress(&snaps_with_calls, |x| &x.0).copied() {
            if last.pending > 0 {
                out.push(Divergence {
                    code: "abandoned",
                    detail: format!("run ended with {} of {} items pending", last.pending, last.items),
                });
            }
        }
    }
    // stuck: the same position in progress across consecutive snapshots.
    if run_calls > 0 {
        let max_len = snaps_with_calls.iter().map(|s| s.0.statuses.len()).max().unwrap_or(0);
        'pos: for i in 0..max_len {
            let mut j = 0;
            while j < snaps_with_calls.len() {
                if snaps_with_calls[j].0.statuses.get(i) != Some(&IN_PROGRESS) {
                    j += 1;
                    continue;
                }
                let start = j;
                while j < snaps_with_calls.len() && snaps_with_calls[j].0.statuses.get(i) == Some(&IN_PROGRESS) {
                    j += 1;
                }
                let count = j - start;
                let from = snaps_with_calls[start].1;
                let to = snaps_with_calls.get(j).map_or(run_calls, |s| s.1);
                let span = to.saturating_sub(from);
                let share = span as f64 / run_calls as f64;
                if count >= STUCK_MIN_SNAPSHOTS && span * 100 >= STUCK_MIN_PCT * run_calls {
                    out.push(Divergence {
                        code: "stuck",
                        detail: format!("item {} in progress across {} snapshots and {}% of calls", i + 1, count, pct(share)),
                    });
                    break 'pos;
                }
            }
        }
    }
    if run_cost > 0.0 {
        if let Some((_, _, cost_at)) =
            snaps_with_calls.iter().find(|(s, _, _)| s.items > 0 && s.completed == s.items)
        {
            let after = (run_cost - cost_at).max(0.0);
            let share = after / run_cost;
            if after * 100.0 >= RAN_PAST_MIN_PCT as f64 * run_cost * (1.0 - 1e-9) {
                out.push(Divergence {
                    code: "ran_past_plan",
                    detail: format!("{}% of run cost after all items completed", pct(share)),
                });
            }
        }
    }
    if m.replans >= REPLAN_CHURN_MIN {
        out.push(Divergence { code: "replan_churn", detail: format!("{} re-plans", m.replans) });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const CANARY: &str = "secret-xyz";

    fn todo(statuses: &[&str]) -> Value {
        let todos: Vec<Value> = statuses
            .iter()
            .enumerate()
            .map(|(i, s)| json!({"content": format!("{CANARY} task {i}"), "activeForm": format!("{CANARY} doing {i}"), "status": s}))
            .collect();
        json!({ "todos": todos })
    }

    fn snap(statuses: &[&str]) -> PlanSnapshot {
        snapshot_of("TodoWrite", &todo(statuses)).unwrap()
    }

    #[test]
    fn plan_shape_m2_counts_and_no_text() {
        let s = snap(&["completed", "completed", "in_progress", "pending", "pending"]);
        assert_eq!((s.items, s.completed, s.in_progress, s.pending, s.other), (5, 2, 1, 2, 0));
        assert_eq!(s.kind, PlanKind::Todo);
        let out = serde_json::to_string(&s).unwrap();
        assert!(!out.contains(CANARY) && !out.contains("task") && !out.contains("doing"), "{out}");
    }

    #[test]
    fn plan_shape_m3_update_plan_string_and_object_match_todo() {
        let args = json!({"explanation": CANARY, "plan": [
            {"step": format!("{CANARY} a"), "status": "completed"},
            {"step": format!("{CANARY} b"), "status": "in_progress"},
            {"step": format!("{CANARY} c"), "status": "pending"}]});
        let from_str = snapshot_of("update_plan", &Value::String(args.to_string())).unwrap();
        let from_obj = snapshot_of("update_plan", &args).unwrap();
        assert_eq!(from_str, from_obj);
        assert_eq!(from_str.kind, PlanKind::Steps);
        assert_eq!(from_str.kind.as_str(), "steps");
        let t = snap(&["completed", "in_progress", "pending"]);
        assert_eq!(from_str.statuses, t.statuses);
        assert_eq!((from_str.items, from_str.completed, from_str.in_progress, from_str.pending), (3, 1, 1, 1));
        assert!(!serde_json::to_string(&from_str).unwrap().contains(CANARY));
        // todos-style shape accepted too
        let alt = snapshot_of("update_plan", &todo(&["completed", "in_progress", "pending"])).unwrap();
        assert_eq!(alt.statuses, t.statuses);
    }

    #[test]
    fn plan_shape_m3_exit_plan_mode_counts_lines() {
        let plan = format!("# {CANARY} plan\n\nIntro {CANARY}\n1. {CANARY} one\n2) two\n- three\n  * four\nnot an item 3\n");
        let s = snapshot_of("ExitPlanMode", &json!({ "plan": plan })).unwrap();
        assert_eq!(s.items, 4);
        assert_eq!(s.kind, PlanKind::Proposed);
        assert_eq!(s.kind.as_str(), "proposed");
        assert!(!serde_json::to_string(&s).unwrap().contains(CANARY));
    }

    #[test]
    fn plan_shape_malformed_and_unknown_are_none() {
        assert!(snapshot_of("Bash", &todo(&["pending"])).is_none());
        assert!(snapshot_of("TodoWrite", &json!({})).is_none());
        assert!(snapshot_of("TodoWrite", &json!({"todos": "x"})).is_none());
        assert!(snapshot_of("TodoWrite", &Value::String("{not json".into())).is_none());
        assert!(snapshot_of("TodoWrite", &json!(null)).is_none());
        assert!(snapshot_of("ExitPlanMode", &json!({"plan": 5})).is_none());
        assert!(snapshot_of("update_plan", &json!({"plan": {"a": 1}})).is_none());
        // wrong item types and unknown statuses count as other, never dropped
        let s = snapshot_of("TodoWrite", &json!({"todos": [1, {"status": 7}, {"status": "Blocked"}, {"status": "In-Progress"}]})).unwrap();
        assert_eq!((s.items, s.other, s.in_progress), (4, 3, 1));
    }

    #[test]
    fn plan_shape_huge_array_is_capped() {
        let todos: Vec<Value> = (0..MAX_ITEMS + 50).map(|_| json!({"status": "pending"})).collect();
        let s = snapshot_of("TodoWrite", &json!({ "todos": todos })).unwrap();
        assert_eq!(s.items as usize, MAX_ITEMS);
        assert_eq!(s.statuses.len(), MAX_ITEMS);
    }

    #[test]
    fn plan_shape_m4_replans() {
        let a = snap(&["pending", "pending", "pending"]);
        let b = snap(&["completed", "in_progress", "pending"]);
        let c = snap(&["completed", "completed", "in_progress"]);
        assert_eq!(plan_metrics(&[a.clone(), b.clone(), c.clone()]).replans, 0);
        let d = snap(&["completed", "completed", "in_progress", "pending"]);
        let m = plan_metrics(&[a.clone(), b.clone(), d]);
        assert_eq!((m.replans, m.items_added, m.first_items, m.max_items), (1, 1, 3, 4));
        let e = snap(&["pending", "in_progress", "pending"]);
        assert_eq!(plan_metrics(&[b, e]).replans, 1);
        let m = plan_metrics(&[a, c]);
        assert!(m.planned);
        assert_eq!(m.snapshots, 2);
        assert!((m.last_completion.unwrap() - 2.0 / 3.0).abs() < 1e-9);
        let empty = plan_metrics(&[]);
        assert!(!empty.planned && empty.last_completion.is_none());
    }

    fn codes(d: &[Divergence]) -> Vec<&'static str> {
        d.iter().map(|x| x.code).collect()
    }

    fn assert_detail_clean(d: &[Divergence]) {
        for x in d {
            assert!(x.detail.chars().any(|c| c.is_ascii_digit()), "{}", x.detail);
            assert!(!x.detail.contains(CANARY));
            assert!(x.detail.chars().all(|c| c.is_ascii_alphanumeric() || " %-".contains(c)), "{}", x.detail);
        }
    }

    #[test]
    fn plan_shape_no_plan_threshold() {
        let m = plan_metrics(&[]);
        let d = divergence(&m, &[], 10, 1.0, true);
        assert_eq!(codes(&d), vec!["no_plan"]);
        assert_detail_clean(&d);
        assert!(divergence(&m, &[], 9, 1.0, true).is_empty());
    }

    #[test]
    fn plan_shape_abandoned() {
        let s = snap(&["completed", "pending"]);
        let m = plan_metrics(std::slice::from_ref(&s));
        let d = divergence(&m, &[(s.clone(), 1, 0.0)], 5, 0.0, true);
        assert_eq!(codes(&d), vec!["abandoned"]);
        assert_detail_clean(&d);
        assert!(divergence(&m, &[(s, 1, 0.0)], 5, 0.0, false).is_empty());
        let done = snap(&["completed", "completed"]);
        assert!(divergence(&plan_metrics(std::slice::from_ref(&done)), &[(done, 1, 0.0)], 5, 0.0, true).is_empty());
    }

    #[test]
    fn plan_shape_stuck_threshold() {
        let ip = snap(&["in_progress", "pending"]);
        let fin = snap(&["completed", "in_progress"]);
        // 3 snapshots, item 1 in progress from call 10 to call 40 of 100 = 30%
        let seq = vec![(ip.clone(), 10, 0.0), (ip.clone(), 20, 0.0), (ip.clone(), 30, 0.0), (fin.clone(), 40, 0.0)];
        let m = plan_metrics(&seq.iter().map(|s| s.0.clone()).collect::<Vec<_>>());
        let d = divergence(&m, &seq, 100, 0.0, false);
        assert_eq!(codes(&d), vec!["stuck"]);
        assert_detail_clean(&d);
        // 29% of calls
        let seq2 = vec![(ip.clone(), 10, 0.0), (ip.clone(), 20, 0.0), (ip.clone(), 30, 0.0), (fin.clone(), 39, 0.0)];
        assert!(divergence(&m, &seq2, 100, 0.0, false).is_empty());
        // only 2 snapshots, large share
        let seq3 = vec![(ip.clone(), 0, 0.0), (ip, 10, 0.0), (fin, 90, 0.0)];
        assert!(divergence(&m, &seq3, 100, 0.0, false).is_empty());
    }

    #[test]
    fn plan_shape_ran_past_plan_threshold() {
        let a = snap(&["in_progress"]);
        let done = snap(&["completed"]);
        let m = plan_metrics(&[a.clone(), done.clone()]);
        // binary-exact costs (quarters and eighths)
        let d = divergence(&m, &[(a.clone(), 1, 0.25), (done.clone(), 5, 2.75)], 10, 4.0, true);
        // (4.0 - 2.75) / 4.0 = 0.3125 >= 30%
        assert_eq!(codes(&d), vec!["ran_past_plan"]);
        assert_detail_clean(&d);
        // (4.0 - 2.875) / 4.0 = 0.28125 < 30%
        assert!(divergence(&m, &[(a, 1, 0.25), (done, 5, 2.875)], 10, 4.0, true).is_empty());
    }

    fn proposed(n: usize) -> PlanSnapshot {
        let plan: String = (0..n).map(|i| format!("{}. {CANARY}\n", i + 1)).collect();
        snapshot_of("ExitPlanMode", &json!({ "plan": plan })).unwrap()
    }

    #[test]
    fn plan_shape_canary_in_status_absent_from_serde_and_debug() {
        let s = snap(&[CANARY, "pending", "completed"]);
        assert_eq!(s.other, 1);
        assert!(!serde_json::to_string(&s).unwrap().contains(CANARY));
        assert!(!format!("{s:?}").contains(CANARY));
        let p = proposed(2);
        assert!(!format!("{p:?}").contains(CANARY));
        let snaps = vec![s.clone(), snap(&[CANARY, CANARY]), snap(&[CANARY]), snap(&["pending"; 4])];
        let m = plan_metrics(&snaps);
        assert!(!format!("{m:?}").contains(CANARY));
        let seq: Vec<_> = snaps.iter().map(|x| (x.clone(), 1, 0.0)).collect();
        let d = divergence(&m, &seq, 100, 1.0, true);
        assert!(!d.is_empty());
        assert!(!format!("{d:?}").contains(CANARY));
    }

    #[test]
    fn plan_shape_status_trim_and_case() {
        let s = snap(&[" completed ", "COMPLETED", "In Progress", "done", "todo"]);
        assert_eq!((s.completed, s.in_progress, s.other), (2, 1, 2));
    }

    #[test]
    fn plan_shape_truncated_flag() {
        let todos: Vec<Value> = (0..MAX_ITEMS + 1).map(|_| json!({"status": "pending"})).collect();
        assert!(snapshot_of("TodoWrite", &json!({ "todos": todos })).unwrap().truncated);
        assert!(!snap(&["pending"]).truncated);
        let p = proposed(MAX_ITEMS + 1);
        assert!(p.truncated);
        assert_eq!(p.items as usize, MAX_ITEMS);
        assert!(!proposed(MAX_ITEMS).truncated);
    }

    #[test]
    fn plan_shape_proposed_ignored_for_progress() {
        let t = snap(&["pending", "pending"]);
        let m = plan_metrics(&[proposed(5), t.clone()]);
        assert_eq!((m.replans, m.first_items, m.max_items, m.proposed_plans, m.snapshots), (0, 2, 2, 1, 2));
        let done = snap(&["completed", "pending"]);
        let snaps = [t.clone(), done.clone(), proposed(7)];
        let m = plan_metrics(&snaps);
        assert_eq!(m.last_completion, Some(0.5));
        assert_eq!(m.replans, 0);
        let seq: Vec<_> = snaps.iter().map(|x| (x.clone(), 1, 0.0)).collect();
        assert_eq!(codes(&divergence(&m, &seq, 5, 0.0, true)), vec!["abandoned"]);
        let only = plan_metrics(&[proposed(3)]);
        assert!(only.planned && only.last_completion.is_none());
        assert_eq!((only.proposed_plans, only.first_items), (1, 0));
    }

    #[test]
    fn plan_shape_final_empty_snapshot_does_not_mask() {
        let all = snap(&["completed", "completed"]);
        let empty = snapshot_of("TodoWrite", &json!({"todos": []})).unwrap();
        let m = plan_metrics(&[all.clone(), empty.clone()]);
        assert_eq!(m.last_completion, Some(1.0));
        let seq = vec![(all, 1, 0.0), (empty.clone(), 2, 0.0)];
        assert!(divergence(&m, &seq, 5, 0.0, true).is_empty());
        let pend = snap(&["pending"]);
        let m = plan_metrics(&[pend.clone(), empty.clone()]);
        let seq = vec![(pend, 1, 0.0), (empty, 2, 0.0)];
        assert_eq!(codes(&divergence(&m, &seq, 5, 0.0, true)), vec!["abandoned"]);
    }

    #[test]
    fn plan_shape_stuck_until_run_end() {
        let ip = snap(&["pending", "in_progress"]);
        let seq = vec![(ip.clone(), 70, 0.0), (ip.clone(), 80, 0.0), (ip.clone(), 90, 0.0)];
        let m = plan_metrics(&seq.iter().map(|s| s.0.clone()).collect::<Vec<_>>());
        // from call 70 to run end 100 = 30 of 100 calls = 30%
        let d = divergence(&m, &seq, 100, 0.0, false);
        assert_eq!(codes(&d), vec!["stuck"]);
        assert_eq!(d[0].detail, "item 2 in progress across 3 snapshots and 30% of calls");
        // 71 -> 100 = 29%
        let seq2 = vec![(ip.clone(), 71, 0.0), (ip.clone(), 80, 0.0), (ip, 90, 0.0)];
        assert!(divergence(&m, &seq2, 100, 0.0, false).is_empty());
    }

    #[test]
    fn plan_shape_ran_past_plan_exact_boundary() {
        let a = snap(&["in_progress"]);
        let done = snap(&["completed"]);
        let m = plan_metrics(&[a.clone(), done.clone()]);
        // integer costs: 30 of 100 after completion = exactly 30%
        let d = divergence(&m, &[(a.clone(), 1, 10.0), (done.clone(), 5, 70.0)], 10, 100.0, true);
        assert_eq!(codes(&d), vec!["ran_past_plan"]);
        assert!(divergence(&m, &[(a.clone(), 1, 10.0), (done.clone(), 5, 71.0)], 10, 100.0, true).is_empty());
        // decimal dollars not exact in binary: 0.3 of 1.0 after completion still counts as 30%
        let d = divergence(&m, &[(a.clone(), 1, 0.1), (done.clone(), 5, 0.7)], 10, 1.0, true);
        assert_eq!(codes(&d), vec!["ran_past_plan"]);
        // run cost 0.3, 0.21 spent when the plan finished: 0.09 is exactly 30% of 0.3 in decimal, not in binary
        let d = divergence(&m, &[(a, 1, 0.1), (done, 5, 0.21)], 10, 0.3, true);
        assert_eq!(codes(&d), vec!["ran_past_plan"]);
    }

    #[test]
    fn plan_shape_replan_churn_threshold() {
        let sizes = [1usize, 2, 3, 4, 5];
        let snaps: Vec<PlanSnapshot> = sizes.iter().map(|n| snap(&vec!["pending"; *n])).collect();
        let m3 = plan_metrics(&snaps[..4]);
        assert_eq!(m3.replans, 3);
        let d = divergence(&m3, &[], 0, 0.0, false);
        assert_eq!(codes(&d), vec!["replan_churn"]);
        assert_detail_clean(&d);
        let m2 = plan_metrics(&snaps[..3]);
        assert!(divergence(&m2, &[], 0, 0.0, false).is_empty());
    }

    #[test]
    fn plan_shape_item_titles_per_tool() {
        let todo = serde_json::json!({"todos": [{"content": "rotate token", "status": "pending"}, {"content": "  ", "status": "pending"}]});
        assert_eq!(item_titles("TodoWrite", &todo), Some(vec!["rotate token".to_string()]));
        let steps = serde_json::json!({"plan": [{"step": "a", "status": "completed"}, {"step": "b", "status": "pending"}]});
        assert_eq!(item_titles("update_plan", &steps), Some(vec!["a".into(), "b".into()]));
        let proposed = serde_json::json!({"plan": "intro\n- first\n2) second\nprose"});
        assert_eq!(item_titles("ExitPlanMode", &proposed), Some(vec!["first".into(), "second".into()]));
        assert_eq!(item_titles("Bash", &todo), None);
        assert_eq!(item_titles("TodoWrite", &serde_json::json!({"nope": 1})), None);
        let long = serde_json::json!({"todos": [{"content": "x".repeat(500)}]});
        assert_eq!(item_titles("TodoWrite", &long).unwrap()[0].chars().count(), MAX_TITLE_CHARS);
        // the count of titles never exceeds the snapshot's item cap
        let many: Vec<Value> = (0..MAX_ITEMS + 5).map(|i| serde_json::json!({"content": format!("t{i}")})).collect();
        assert_eq!(item_titles("TodoWrite", &serde_json::json!({"todos": many})).unwrap().len(), MAX_ITEMS);
    }

    #[test]
    fn plan_shape_titles_are_scrubbed_before_they_are_clipped() {
        let scrub = |s: &str| s.replace("SECRETSECRETSECRETSECRET", "[R]");
        // the secret straddles char 200: clip-first would keep half of it; scrub-first keeps none and keeps the tail
        let title = format!("{}SECRETSECRETSECRETSECRET tail", "a".repeat(150));
        let v = serde_json::json!({"todos": [{"content": title}]});
        let out = item_titles_with("TodoWrite", &v, &scrub).unwrap();
        assert_eq!(out[0], format!("{}[R] tail", "a".repeat(150)));
        assert!(!out[0].contains("SECRET"));
        // without a scrubber the cut would have kept part of it
        assert!(item_titles("TodoWrite", &v).unwrap()[0].contains("SECRET"));
    }
}
