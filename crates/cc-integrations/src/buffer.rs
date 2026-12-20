//! `accept`: the bounded queue decision. Fail-open drops and counts when the buffer is full, so a slow or dead destination
//! never blocks the request path. Fail-closed (audit sinks only) refuses the audited action when the event cannot be
//! queued, so evidence is never silently lost. A connector that is not enabled admits nothing and costs nothing.
use crate::kind::FailureMode;
use serde_json::{json, Value};

/// The buffer as the host sees it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BufferState {
    /// Events queued now.
    pub len: usize,
    /// The most that may be queued.
    pub capacity: usize,
}

/// The decision for one event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Admission {
    /// Queue it.
    Admit,
    /// Drop it and count it (fail-open).
    Drop,
    /// Refuse the audited action (fail-closed).
    Refuse,
}

impl Admission {
    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            Admission::Admit => "admit",
            Admission::Drop => "drop",
            Admission::Refuse => "refuse",
        }
    }
}

/// Decide for one event.
pub fn accept(state: BufferState, mode: FailureMode) -> Admission {
    if state.len < state.capacity {
        return Admission::Admit;
    }
    match mode {
        FailureMode::FailOpen => Admission::Drop,
        FailureMode::FailClosed => Admission::Refuse,
    }
}

/// JSON entry: `{len, capacity, failure_mode}`.
pub fn accept_value(v: &Value) -> Value {
    let n = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0) as usize;
    let mode = v.get("failure_mode").and_then(Value::as_str).and_then(FailureMode::parse).unwrap_or(FailureMode::FailOpen);
    json!({"decision": accept(BufferState { len: n("len"), capacity: n("capacity") }, mode).id()})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accept_failopen_vs_failclosed() {
        let room = BufferState { len: 3, capacity: 4 };
        let full = BufferState { len: 4, capacity: 4 };
        let over = BufferState { len: 9, capacity: 4 };
        for mode in [FailureMode::FailOpen, FailureMode::FailClosed] {
            assert_eq!(accept(room, mode), Admission::Admit);
        }
        assert_eq!(accept(full, FailureMode::FailOpen), Admission::Drop);
        assert_eq!(accept(over, FailureMode::FailOpen), Admission::Drop);
        assert_eq!(accept(full, FailureMode::FailClosed), Admission::Refuse);
        assert_eq!(accept(BufferState { len: 0, capacity: 0 }, FailureMode::FailOpen), Admission::Drop);
    }

    #[test]
    fn unknown_mode_is_fail_open() {
        assert_eq!(accept_value(&json!({"len": 5, "capacity": 5, "failure_mode": "weird"}))["decision"], "drop");
    }
}
