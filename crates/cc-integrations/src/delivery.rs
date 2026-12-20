//! The delivery loop contract (track E5). The host worker owns threads, sockets and rows; every decision is made here:
//! what to pull next (`plan_pull`), what one attempt's outcome means (`settle`: retry, dead letter, hold, the counters
//! to bump and whether the cursor may advance), and whether the audited action may proceed (`gate`).
//!
//! Semantics. A cursor-fed sink (audit, guard decisions) reads rows after its cursor in id order, ships a batch and
//! advances the cursor ONLY past a batch that was delivered or dead-lettered: at-least-once, and the stable event ids
//! (see `siem`) let a receiver de-duplicate. The durable rows are the queue, so nothing is lost by a restart. Fail-open
//! sheds the oldest backlog beyond the capacity and counts it (`dropped`); fail-closed (audit sinks only) never sheds:
//! it holds the cursor, retries at the slowest pace, and the gate refuses new audited actions while the backlog is at
//! capacity, so evidence is never silently lost.
use crate::kind::FailureMode;
use crate::retry::{retry_plan, Next, Outcome, Policy};
use serde_json::{json, Map, Value};

/// Rows per batch.
pub const BATCH_MAX: u64 = 100;
/// Backlog beyond which fail-open sheds and fail-closed gates.
pub const CAPACITY: u64 = 10_000;

/// The cursor: the last id delivered per source. Stored as JSON text in `cc_integration_state.cursor`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Cursor {
    /// Last audit row id.
    pub audit: i64,
    /// Last guard event id.
    pub guard: i64,
}

impl Cursor {
    /// Parse the stored text (`""` or bad text is the start).
    pub fn parse(t: &str) -> Cursor {
        let v: Value = serde_json::from_str(t).unwrap_or(Value::Null);
        let n = |k: &str| v.get(k).and_then(Value::as_i64).unwrap_or(0).max(0);
        Cursor { audit: n("audit"), guard: n("guard") }
    }

    /// The stored text.
    pub fn text(&self) -> String {
        json!({"audit": self.audit, "guard": self.guard}).to_string()
    }
}

/// Which sources a connector reads: `both`, `audit` or `guard`.
pub fn sources(setting: &str) -> Vec<&'static str> {
    match setting {
        "audit" => vec!["audit"],
        "guard" => vec!["guard"],
        _ => vec!["audit", "guard"],
    }
}

/// The first cursor of a connector that has none: `now` starts after the newest row (no flood of history), `beginning`
/// replays everything. `max` is the newest id per source.
pub fn initial_cursor(start_from: &str, max_audit: i64, max_guard: i64) -> Cursor {
    if start_from == "beginning" { Cursor::default() } else { Cursor { audit: max_audit.max(0), guard: max_guard.max(0) } }
}

/// What the worker does next for a cursor-fed connector. Input: `{backlog, failure_mode, capacity?, batch?}` where
/// `backlog` is the count of rows after the cursor across the connector's sources.
pub fn plan_pull(backlog: u64, mode: FailureMode, capacity: u64, batch: u64) -> Value {
    let batch = batch.clamp(1, BATCH_MAX);
    if backlog == 0 {
        return json!({"action": "idle", "limit": 0, "shed": 0, "gate": "open"});
    }
    let over = backlog > capacity;
    let shed = if over && mode == FailureMode::FailOpen { backlog - capacity } else { 0 };
    let gate = if mode == FailureMode::FailClosed && backlog >= capacity { "refuse" } else { "open" };
    json!({"action": if shed > 0 { "shed_then_pull" } else { "pull" }, "limit": batch, "shed": shed, "gate": gate})
}

/// Whether an audited action must be refused now: only for an enabled fail-closed connector whose backlog is at capacity.
pub fn gate(enabled: bool, mode: FailureMode, queued: u64, capacity: u64) -> bool {
    enabled && mode == FailureMode::FailClosed && queued >= capacity
}

/// The verdict on one attempt: input `{failure_mode, attempt, outcome, first_at_ms, now_ms, jitter_seed, events, policy?}`.
/// Output `{next: done|retry|dead_letter|hold, at_ms, delay_ms, error_class, reason, advance, delta{delivered,dead_lettered},
/// dead_letter_rows}`.
pub fn settle(v: &Value) -> Value {
    let u = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let mode = v.get("failure_mode").and_then(Value::as_str).and_then(FailureMode::parse).unwrap_or(FailureMode::FailOpen);
    let mut p = Policy::default();
    if let Some(o) = v.get("policy").and_then(Value::as_object) {
        let g = |k: &str, d: u64| o.get(k).and_then(Value::as_u64).unwrap_or(d);
        p = Policy { max_attempts: g("max_attempts", 4).clamp(1, 20) as u32, base_ms: g("base_ms", 500).min(60_000), cap_ms: g("cap_ms", 30_000).min(3_600_000),
                     jitter_pct: g("jitter_pct", 20).min(100), max_age_ms: g("max_age_ms", 600_000) };
    }
    let attempt = u("attempt").clamp(1, 1000) as u32;
    let outcome = Outcome::parse(v.get("outcome").and_then(Value::as_str).unwrap_or("network"));
    let events = u("events");
    let class = outcome.error_class();
    let now = u("now_ms");
    let mut o = Map::new();
    o.insert("error_class".into(), json!(class));
    let plan = retry_plan(&p, attempt, outcome, u("first_at_ms"), now, u("jitter_seed"));
    let mut delta = json!({"delivered": 0, "dead_lettered": 0});
    match plan {
        Next::Done => {
            delta["delivered"] = json!(events);
            o.extend([("next".into(), json!("done")), ("advance".into(), json!(true))]);
        }
        Next::Retry { at_ms, delay_ms } => {
            o.extend([("next".into(), json!("retry")), ("at_ms".into(), json!(at_ms)), ("delay_ms".into(), json!(delay_ms)), ("advance".into(), json!(false))]);
        }
        Next::DeadLetter(reason) if mode == FailureMode::FailClosed => {
            // evidence is never dropped: hold the cursor and try again at the slowest pace
            o.extend([("next".into(), json!("hold")), ("reason".into(), json!(reason)), ("at_ms".into(), json!(now + p.cap_ms)), ("delay_ms".into(), json!(p.cap_ms)),
                      ("advance".into(), json!(false))]);
        }
        Next::DeadLetter(reason) => {
            delta["dead_lettered"] = json!(events);
            o.extend([("next".into(), json!("dead_letter")), ("reason".into(), json!(reason)), ("advance".into(), json!(true))]);
        }
    }
    o.insert("dead_letter_rows".into(), json!(if o["next"] == "dead_letter" { events.min(10) } else { 0 }));
    o.insert("delta".into(), delta);
    Value::Object(o)
}

/// Fold a request-path event into a bounded in-memory queue (alerts): `{len, capacity, failure_mode}` -> the decision plus
/// the counter to bump (`dropped` when it was dropped).
pub fn admit(len: u64, capacity: u64, mode: FailureMode) -> Value {
    let d = crate::buffer::accept(crate::buffer::BufferState { len: len as usize, capacity: capacity as usize }, mode);
    json!({"decision": d.id(), "dropped": if d == crate::buffer::Admission::Drop { 1 } else { 0 }})
}

/// JSON entries. `plan_pull`: `{backlog, failure_mode, capacity?, batch?}`; `cursor_next`: `{cursor, advance: {audit?, guard?}}`;
/// `initial_cursor`: `{start_from, max_audit, max_guard}`; `gate`: `{enabled, failure_mode, queued, capacity?}`.
pub fn plan_pull_value(v: &Value) -> Value {
    let u = |k: &str, d: u64| v.get(k).and_then(Value::as_u64).unwrap_or(d);
    let mode = v.get("failure_mode").and_then(Value::as_str).and_then(FailureMode::parse).unwrap_or(FailureMode::FailOpen);
    plan_pull(u("backlog", 0), mode, u("capacity", CAPACITY), u("batch", BATCH_MAX))
}

/// The cursor after a delivered batch: each source moves to the batch's newest id, never backwards.
pub fn cursor_next_value(v: &Value) -> Value {
    let cur = Cursor::parse(v.get("cursor").and_then(Value::as_str).unwrap_or(""));
    let adv = v.get("advance");
    let g = |k: &str, c: i64| adv.and_then(|a| a.get(k)).and_then(Value::as_i64).map_or(c, |n| n.max(c));
    let next = Cursor { audit: g("audit", cur.audit), guard: g("guard", cur.guard) };
    json!({"cursor": next.text(), "audit": next.audit, "guard": next.guard})
}

/// `initial_cursor` as JSON.
pub fn initial_cursor_value(v: &Value) -> Value {
    let n = |k: &str| v.get(k).and_then(Value::as_i64).unwrap_or(0);
    let c = initial_cursor(v.get("start_from").and_then(Value::as_str).unwrap_or("now"), n("max_audit"), n("max_guard"));
    json!({"cursor": c.text(), "audit": c.audit, "guard": c.guard})
}

/// `gate` as JSON.
pub fn gate_value(v: &Value) -> Value {
    let mode = v.get("failure_mode").and_then(Value::as_str).and_then(FailureMode::parse).unwrap_or(FailureMode::FailOpen);
    json!({"refuse": gate(v.get("enabled").and_then(Value::as_bool).unwrap_or(false), mode, v.get("queued").and_then(Value::as_u64).unwrap_or(0),
                          v.get("capacity").and_then(Value::as_u64).unwrap_or(CAPACITY))})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn settle_with(mode: &str, attempt: u64, outcome: &str, now: u64) -> Value {
        settle(&json!({"failure_mode": mode, "attempt": attempt, "outcome": outcome, "first_at_ms": 0, "now_ms": now, "jitter_seed": 0, "events": 3,
                       "policy": {"max_attempts": 3, "base_ms": 1000, "cap_ms": 5000, "jitter_pct": 0, "max_age_ms": 60000}}))
    }

    #[test]
    fn cursor_roundtrip_and_never_goes_back() {
        assert_eq!(Cursor::parse(""), Cursor::default());
        assert_eq!(Cursor::parse("garbage"), Cursor::default());
        let c = Cursor { audit: 5, guard: 9 };
        assert_eq!(Cursor::parse(&c.text()), c);
        let n = cursor_next_value(&json!({"cursor": c.text(), "advance": {"audit": 12, "guard": 3}}));
        assert_eq!((n["audit"].as_i64(), n["guard"].as_i64()), (Some(12), Some(9)));
        assert_eq!(initial_cursor("now", 40, 7), Cursor { audit: 40, guard: 7 });
        assert_eq!(initial_cursor("beginning", 40, 7), Cursor::default());
        assert_eq!(sources("audit"), ["audit"]);
        assert_eq!(sources("both"), ["audit", "guard"]);
    }

    #[test]
    fn plan_pull_admission_table() {
        let p = |b, m| plan_pull(b, m, 100, 50);
        assert_eq!(p(0, FailureMode::FailOpen)["action"], "idle");
        assert_eq!((p(10, FailureMode::FailOpen)["action"].as_str(), p(10, FailureMode::FailOpen)["limit"].as_u64()), (Some("pull"), Some(50)));
        let shed = p(130, FailureMode::FailOpen);
        assert_eq!((shed["action"].as_str(), shed["shed"].as_u64(), shed["gate"].as_str()), (Some("shed_then_pull"), Some(30), Some("open")));
        let closed = p(130, FailureMode::FailClosed);
        assert_eq!((closed["action"].as_str(), closed["shed"].as_u64(), closed["gate"].as_str()), (Some("pull"), Some(0), Some("refuse")));
        assert_eq!(p(99, FailureMode::FailClosed)["gate"], "open");
        assert_eq!(p(100, FailureMode::FailClosed)["gate"], "refuse");
        assert!(gate(true, FailureMode::FailClosed, 100, 100));
        assert!(!gate(false, FailureMode::FailClosed, 100, 100));
        assert!(!gate(true, FailureMode::FailOpen, 1_000_000, 100));
    }

    #[test]
    fn settle_success_counts_and_advances() {
        let s = settle_with("fail_open", 1, "http:200", 10);
        assert_eq!((s["next"].as_str(), s["advance"].as_bool(), s["delta"]["delivered"].as_u64()), (Some("done"), Some(true), Some(3)));
    }

    #[test]
    fn settle_retry_then_dead_letter_when_fail_open() {
        let r = settle_with("fail_open", 1, "http:503", 10);
        assert_eq!((r["next"].as_str(), r["at_ms"].as_u64(), r["advance"].as_bool(), r["error_class"].as_str()), (Some("retry"), Some(1010), Some(false), Some("server_error")));
        let d = settle_with("fail_open", 3, "http:503", 9000);
        assert_eq!((d["next"].as_str(), d["reason"].as_str(), d["advance"].as_bool(), d["delta"]["dead_lettered"].as_u64(), d["dead_letter_rows"].as_u64()),
                   (Some("dead_letter"), Some("attempts_exhausted"), Some(true), Some(3), Some(3)));
        let nr = settle_with("fail_open", 1, "http:400", 10);
        assert_eq!((nr["next"].as_str(), nr["reason"].as_str()), (Some("dead_letter"), Some("not_retryable")));
        let rf = settle_with("fail_open", 1, "refused", 10);
        assert_eq!((rf["next"].as_str(), rf["reason"].as_str()), (Some("dead_letter"), Some("refused")));
    }

    #[test]
    fn settle_fail_closed_holds_and_never_dead_letters() {
        for (attempt, outcome) in [(3, "http:503"), (1, "http:400"), (1, "refused")] {
            let h = settle_with("fail_closed", attempt, outcome, 100);
            assert_eq!((h["next"].as_str(), h["advance"].as_bool(), h["delta"]["dead_lettered"].as_u64(), h["dead_letter_rows"].as_u64(), h["at_ms"].as_u64()),
                       (Some("hold"), Some(false), Some(0), Some(0), Some(5100)), "{outcome}");
        }
        // a transient failure still retries on the normal schedule
        assert_eq!(settle_with("fail_closed", 1, "timeout", 10)["next"], "retry");
    }

    #[test]
    fn admit_counts_drops() {
        assert_eq!(admit(3, 4, FailureMode::FailOpen), json!({"decision": "admit", "dropped": 0}));
        assert_eq!(admit(4, 4, FailureMode::FailOpen), json!({"decision": "drop", "dropped": 1}));
        assert_eq!(admit(4, 4, FailureMode::FailClosed), json!({"decision": "refuse", "dropped": 0}));
    }
}
