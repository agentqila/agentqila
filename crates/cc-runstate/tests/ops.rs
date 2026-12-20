//! Operations queue (slice O3).

use cc_runstate::ops::*;
use cc_runstate::proxy_facts::{assess_rows, HoldRow, RateLimitRow, RunRows, SpanRow, UsageRow};
use cc_runstate::rules_stuck::Settings;
use cc_runstate::state::StateName;

const MIN: i64 = 60_000;
const T0: i64 = 1_000_000 * MIN;

fn span(id: &str, kind: &str, name: &str, start: i64) -> SpanRow {
    SpanRow { span_id: id.into(), kind: kind.into(), name: name.into(), started_ms: start, ended_ms: None }
}
fn world() -> Vec<RunRows> {
    let run = |id: &str| RunRows { run_id: id.into(), spans: vec![span("t", "turn", "", T0)], ..Default::default() };
    let mut held_old = run("held-old");
    held_old.holds = vec![HoldRow { held_id: "h1".into(), held_ms: T0 + MIN, released_ms: None }];
    let mut held_new = run("held-new");
    held_new.holds = vec![HoldRow { held_id: "h2".into(), held_ms: T0 + 5 * MIN, released_ms: None }];
    let mut capped = run("capped");
    capped.rate_limits = vec![RateLimitRow { ts_ms: T0 + 2 * MIN, retry_after_s: None }];
    let mut tool = run("tool");
    tool.usage = vec![UsageRow { ts_ms: T0 + MIN }];
    tool.spans.push(span("s", "tool", "cargo", T0 + 2 * MIN));
    let gen = run("gen"); // model request since T0, no reply: no_model_reply at 10 min
    let mut fresh = run("fresh");
    fresh.spans = vec![span("t", "turn", "", T0 + 19 * MIN)];
    vec![fresh, held_new, tool, capped, gen, held_old]
}
fn assessed() -> Vec<cc_runstate::proxy_facts::RunAssessment> {
    let exp = Settings { agent_min: 10, tool_min: 5, model_min: 10, ..Settings::default() };
    assess_rows(&world(), T0 + 20 * MIN, &exp)
}
fn ids(q: &Queue) -> Vec<&str> {
    q.rows.iter().map(|r| r.run.run_id.as_str()).collect()
}

#[test]
fn states_map_to_views() {
    assert_eq!(view_of(StateName::WaitingApproval), Some("needs-me"));
    assert_eq!(view_of(StateName::WaitingUser), Some("needs-me"));
    assert_eq!(view_of(StateName::WaitingChild), Some("waiting"));
    assert_eq!(view_of(StateName::WaitingCapacity), Some("waiting"));
    assert_eq!(view_of(StateName::PossiblyStalled), Some("stalled"));
    assert_eq!(view_of(StateName::Generating), None);
}

#[test]
fn needs_me_is_oldest_first_with_counts_of_every_view() {
    let q = queue(assessed(), "needs-me", T0 + 20 * MIN);
    assert_eq!(ids(&q), ["held-old", "held-new"]);
    assert_eq!(q.counts, Counts { needs_me: 2, waiting: 1, stalled: 2, all: 6 });
    assert_eq!(q.rows[0].age_s, Some(19 * 60));
    assert_eq!(q.view, "needs-me");
}

#[test]
fn stalled_and_waiting_and_all() {
    let q = queue(assessed(), "stalled", T0 + 20 * MIN);
    assert_eq!(ids(&q), ["gen", "tool"]); // same confidence: oldest first (gen since T0, tool since T0+2)
    assert!(q.rows.iter().all(|r| r.run.assessment.state == StateName::PossiblyStalled));
    assert_eq!(ids(&queue(assessed(), "waiting", T0 + 20 * MIN)), ["capped"]);
    let all = queue(assessed(), "all", T0 + 20 * MIN);
    assert_eq!(all.rows.len(), 6);
    assert_eq!(ids(&all)[0], "gen", "all is oldest state first too");
    assert_eq!(queue(assessed(), "nonsense", T0 + 20 * MIN).view, "all");
}
