//! Throttle state: per-scope rate windows and in-flight subagent request slots per root run.
//!
//! The engine computes every wait under its lock (see `RuleEngine::before_request`); hosts sleep outside any lock,
//! poll [`crate::RuleEngine::slot_wait`] while a subagent slot is queued, and call
//! [`crate::RuleEngine::request_done`] when a request ends (every path). Slots also expire after [`SLOT_TTL_S`] (a
//! host that crashed or never reports). Waits never exceed [`MAX_WAIT_MS`].
//!
//! Across replicas (C3 R3 SO7, SO14) the host passes, per root, the subagent requests other live replicas have in
//! flight (the `guard_subagents` gauge) with [`Throttle::set_remote`]; they count against `n` like local ones. While
//! the shared counters are degraded the host passes no remote count but the live replica count at the last read,
//! and `n` becomes this replica's local share `max(1, n ÷ live)`.
use crate::rule::Over;
use crate::state::Lru;
use serde::Serialize;
use std::collections::VecDeque;

/// The longest wait (milliseconds) the engine ever asks for.
pub const MAX_WAIT_MS: u64 = 60_000;
/// An in-flight slot not released within this many seconds is dropped.
pub const SLOT_TTL_S: f64 = 600.0;
/// How long a host sleeps between slot polls (milliseconds, at most).
pub const POLL_MS: u64 = 100;
/// A queued waiter whose host stopped polling is dropped this long after its deadline (seconds).
const WAITER_GRACE_S: f64 = 60.0;

/// The waits of one request (part of the `before_request` outcome).
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct ThrottleView {
    /// Fixed wait before forwarding (delays and rate limits), at most [`MAX_WAIT_MS`].
    pub wait_ms: u64,
    /// After the fixed wait, poll `slot_wait` until it no longer says `wait` (a subagent slot is queued).
    pub slot_wait: bool,
    /// One note per throttle action that acted.
    pub notes: Vec<ThrottleNote>,
}

/// What one throttle action did.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ThrottleNote {
    /// Rule id.
    pub rule_id: String,
    /// `delay`, `rate_limit` or `max_concurrent_subagents`.
    pub action: String,
    /// This action's wait (milliseconds).
    pub wait_ms: u64,
    /// The action's outcome (as on the firing).
    pub outcome: String,
}

/// The answer to a slot poll.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SlotPoll {
    /// `go` (forward now), `wait` (sleep `wait_ms`, then poll again) or `over` (the wait budget is spent).
    pub state: String,
    /// For `wait`: how long to sleep before the next poll.
    pub wait_ms: u64,
    /// For `over`: `warn` (forward with a warning) or `block`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub over: Option<String>,
    /// For `over`: the rule.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rule_id: Option<String>,
    /// For `over`: the guard message.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

impl SlotPoll {
    fn go() -> SlotPoll {
        SlotPoll { state: "go".into(), wait_ms: 0, over: None, rule_id: None, message: None }
    }
}

/// A request queued for a subagent slot.
#[derive(Debug, Clone)]
pub struct Waiter {
    /// The request.
    pub request_id: String,
    /// Slots allowed by the rule.
    pub n: u32,
    /// When the wait budget is spent (epoch seconds).
    pub deadline: f64,
    /// What happens then.
    pub over: Over,
    /// The rule.
    pub rule_id: String,
    /// The guard message used when the budget is spent.
    pub message: String,
    /// Firing-log entries the request wrote, with their previous values (undone when it is blocked here).
    pub undo: Vec<((String, String, bool), Option<f64>)>,
    /// The turn whose sticky edits this request (a turn start) set (dropped when it is blocked here).
    pub sticky: Option<(String, i64)>,
}

#[derive(Debug, Clone, Default)]
struct Slots {
    /// (request id, taken at)
    inflight: Vec<(String, f64)>,
    queue: VecDeque<Waiter>,
}

impl Slots {
    fn expire(&mut self, now: f64) {
        self.inflight.retain(|(_, at)| now - at < SLOT_TTL_S);
        self.queue.retain(|w| now - w.deadline < WAITER_GRACE_S);
    }
}

/// Rate windows and subagent slots (bounded tables).
#[derive(Debug, Clone)]
pub struct Throttle {
    windows: Lru<(String, String), VecDeque<f64>>,
    roots: Lru<String, Slots>,
    /// Per root: (subagent requests other live replicas have in flight, live replicas for the local share).
    remote: Lru<String, (usize, u32)>,
}

/// The slots `n` allows here given the live replica count of a degraded read (`live` ≤ 1: all of them).
fn share(n: u32, live: u32) -> usize {
    if live > 1 {
        cc_scale::local_share(u64::from(n), live) as usize
    } else {
        n as usize
    }
}

impl Throttle {
    /// Empty state; each table holds at most `max` entries.
    pub fn new(max: usize) -> Throttle {
        Throttle { windows: Lru::new(max), roots: Lru::new(max), remote: Lru::new(max) }
    }

    /// (rate windows, roots with slots) held.
    pub fn sizes(&self) -> (usize, usize) {
        (self.windows.len(), self.roots.len())
    }

    /// Seconds until a request may be sent under `per_min` for this rule and scope instance (0: now).
    pub fn rate_wait_s(&self, rule_id: &str, scope_key: &str, per_min: u32, now: f64) -> f64 {
        if per_min == 0 {
            return f64::INFINITY;
        }
        let Some(times) = self.windows.get(&(rule_id.to_string(), scope_key.to_string())) else { return 0.0 };
        let recent: Vec<f64> = times.iter().copied().filter(|t| *t > now - 60.0).collect();
        let per = per_min as usize;
        if recent.len() < per {
            return 0.0;
        }
        (recent[recent.len() - per] + 60.0 - now).max(0.0)
    }

    /// Records a request admitted by a rate window, sent at `at` (now plus its wait).
    pub fn rate_commit(&mut self, rule_id: &str, scope_key: &str, at: f64, now: f64) {
        let key = (rule_id.to_string(), scope_key.to_string());
        let mut times = self.windows.remove(&key).unwrap_or_default();
        while times.front().is_some_and(|t| *t <= now - 60.0) {
            times.pop_front();
        }
        let pos = times.iter().position(|t| *t > at).unwrap_or(times.len());
        times.insert(pos, at);
        while times.len() > 10_000 {
            times.pop_front();
        }
        self.windows.put(key, times);
    }

    /// (in flight, queued) for a root, expired entries dropped.
    pub fn slot_counts(&mut self, root: &str, now: f64) -> (usize, usize) {
        match self.roots.get_mut(root) {
            Some(s) => {
                s.expire(now);
                (s.inflight.len(), s.queue.len())
            }
            None => (0, 0),
        }
    }

    fn slots(&mut self, root: &str) -> Option<&mut Slots> {
        if !self.roots.contains_key(root) {
            self.roots.put(root.to_string(), Slots::default());
        }
        self.roots.touch(root);
        self.roots.get_mut(root)
    }

    /// Sets what other replicas hold for a root: `others` subagent requests in flight there (shared counters), or,
    /// while the counters are degraded, `others` 0 and `live` the replica count for the local share. `(0, ≤ 1)`
    /// forgets the root (a single replica: today's behaviour).
    pub fn set_remote(&mut self, root: &str, others: usize, live: u32) {
        if others == 0 && live <= 1 {
            self.remote.remove(root);
        } else {
            self.remote.put(root.to_string(), (others, live));
        }
    }

    /// (others in flight, live for the share) of a root.
    pub fn remote_of(&self, root: &str) -> (usize, u32) {
        self.remote.get(root).copied().unwrap_or((0, 1))
    }

    /// Whether `used` slots (local in flight, queued ahead, other replicas') leave room under `n` for a root.
    pub fn fits(&self, root: &str, used: usize, n: u32) -> bool {
        let (others, live) = self.remote_of(root);
        used + others < share(n, live)
    }

    /// Takes an in-flight slot for a request.
    pub fn take(&mut self, root: &str, request_id: &str, now: f64) {
        if let Some(s) = self.slots(root) {
            if !s.inflight.iter().any(|(r, _)| r == request_id) {
                s.inflight.push((request_id.to_string(), now));
            }
        }
    }

    /// Queues a request for a slot.
    pub fn enqueue(&mut self, root: &str, w: Waiter) {
        if let Some(s) = self.slots(root) {
            s.queue.retain(|x| x.request_id != w.request_id);
            s.queue.push_back(w);
        }
    }

    /// A queued request asks whether it may go: it takes a slot once the requests in flight plus those queued
    /// ahead of it leave room under its rule's `n`; past its deadline its rule's `over` applies (`warn`: it goes,
    /// holding a slot; `block`: it is dropped and returned, so the engine can undo what the request recorded). A
    /// request that is not queued goes.
    pub fn poll(&mut self, root: &str, request_id: &str, now: f64) -> (SlotPoll, Option<Waiter>) {
        let (others, live) = self.remote_of(root);
        let Some(s) = self.roots.get_mut(root) else { return (SlotPoll::go(), None) };
        s.expire(now);
        let Some(pos) = s.queue.iter().position(|w| w.request_id == request_id) else { return (SlotPoll::go(), None) };
        let (n, deadline) = (s.queue[pos].n, s.queue[pos].deadline);
        if s.inflight.len() + pos + others < share(n, live) {
            if let Some(w) = s.queue.remove(pos) {
                s.inflight.push((w.request_id, now));
            }
            return (SlotPoll::go(), None);
        }
        if now >= deadline {
            let Some(w) = s.queue.remove(pos) else { return (SlotPoll::go(), None) };
            let poll = |over: &str, w: &Waiter| SlotPoll {
                state: "over".into(),
                wait_ms: 0,
                over: Some(over.into()),
                rule_id: Some(w.rule_id.clone()),
                message: Some(w.message.clone()),
            };
            return match w.over {
                Over::Warn => {
                    s.inflight.push((w.request_id.clone(), now));
                    (poll("warn", &w), None)
                }
                Over::Block => (poll("block", &w), Some(w)),
            };
        }
        let left_ms = ((deadline - now) * 1000.0).ceil().max(1.0) as u64;
        (SlotPoll { state: "wait".into(), wait_ms: left_ms.min(POLL_MS), over: None, rule_id: None, message: None }, None)
    }

    /// A request ended: its slot (or its place in the queue) is released.
    pub fn done(&mut self, root: &str, request_id: &str) {
        if let Some(s) = self.roots.get_mut(root) {
            s.inflight.retain(|(r, _)| r != request_id);
            s.queue.retain(|w| w.request_id != request_id);
            if s.inflight.is_empty() && s.queue.is_empty() {
                self.roots.remove(root);
            }
        }
    }
}

/// A wait in seconds as capped milliseconds.
pub fn wait_ms(seconds: f64) -> u64 {
    if !seconds.is_finite() {
        return MAX_WAIT_MS;
    }
    ((seconds.max(0.0) * 1000.0).ceil() as u64).min(MAX_WAIT_MS)
}
