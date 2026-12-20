//! The snapshot freshness gate (SO13): may a cached snapshot answer now, or must the host check its version,
//! rebuild it, or deny?
//!
//! A cached snapshot answers when no invalidation arrived since it was built or last confirmed and either the listener
//! is healthy (a change would have been pushed) or its last confirmation — the build or a version check that matched —
//! is at most [`CHECK_S`] old (SO13's two paths; an invalidation always sends the host to check). Otherwise the host checks
//! the version (one primary-key query) and asks again with the result: a match answers (and the host stamps a new
//! confirmation), a moved version rebuilds, a failed check or rebuild denies — except that a snapshot confirmed at most
//! [`GRACE_S`] ago, with no invalidation pending, still answers while the listener is healthy (the listener itself
//! turns unhealthy at most 5 s after the database goes away). So **no access decision uses a snapshot unconfirmed for
//! more than 5 s**. The guard variant (`fail_open`) answers [`Action::Use`] marked `stale` where the access gate
//! denies (guard is fail-open by design).
use serde::{Deserialize, Serialize};

/// A version check younger than this many seconds confirms the snapshot without a new check.
pub const CHECK_S: f64 = 1.0;
/// After a failed check, a snapshot confirmed at most this many seconds ago may still answer (listener healthy).
pub const GRACE_S: f64 = 5.0;

/// The result of the version check the host ran for this decision.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Check {
    /// No check ran yet for this decision.
    None,
    /// The stored version equals the snapshot's.
    Match,
    /// The stored version moved: the snapshot is out of date.
    Moved,
    /// The check (or the rebuild that followed it) failed: the database did not answer.
    Failed,
}

/// The gate's inputs.
#[derive(Debug, Clone, Copy, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Inputs {
    /// A snapshot is cached (built at least once).
    pub built: bool,
    /// The push listener is connected and healthy.
    pub listener_healthy: bool,
    /// An invalidation for this snapshot's kind arrived since it was built or last confirmed.
    pub invalidated: bool,
    /// Seconds since the last successful confirmation (build or matching check); `None` (null): never. A value that
    /// is negative or not finite counts as never confirmed.
    pub confirm_age_s: Option<f64>,
    /// The result of the version check run for this decision.
    pub check: Check,
    /// The guard variant: answer [`Action::Use`] (stale) where the access gate denies.
    #[serde(default)]
    pub fail_open: bool,
}

/// What the host must do.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Action {
    /// Answer from the cached snapshot.
    Use,
    /// Check the stored version (one query) and ask again with the result.
    Check,
    /// Rebuild the snapshot (then ask again: a failed rebuild is [`Check::Failed`]).
    Rebuild,
    /// Refuse: `policy_unavailable` (503).
    Deny,
}

/// The gate's answer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct Verdict {
    /// What to do.
    pub action: Action,
    /// The answer uses a snapshot that is not confirmed fresh (the grace after a failed check, or the guard's fail
    /// open); the host reports it.
    pub stale: bool,
}

const fn verdict(action: Action, stale: bool) -> Verdict {
    Verdict { action, stale }
}

/// The confirmation age, or `None` when never confirmed or not a usable number.
fn age(i: &Inputs) -> Option<f64> {
    i.confirm_age_s.filter(|a| a.is_finite() && *a >= 0.0)
}

/// The decision (see the module docs). Pure and total.
pub fn decide(i: &Inputs) -> Verdict {
    let fail = || if i.fail_open { verdict(Action::Use, true) } else { verdict(Action::Deny, false) };
    match i.check {
        Check::Match | Check::Moved | Check::None if !i.built => verdict(Action::Rebuild, false),
        Check::Match => verdict(Action::Use, false),
        Check::Moved => verdict(Action::Rebuild, false),
        Check::Failed => {
            let grace = i.built
                && i.listener_healthy
                && !i.invalidated
                && age(i).is_some_and(|a| a <= GRACE_S);
            if grace {
                verdict(Action::Use, true)
            } else {
                fail()
            }
        }
        Check::None => {
            // pushed: the listener would have said so; pulled: a check under 1 s old matched. Either way, an
            // invalidation that arrived since sends the host to check.
            let pushed = i.listener_healthy;
            let pulled = age(i).is_some_and(|a| a <= CHECK_S);
            if !i.invalidated && (pushed || pulled) {
                verdict(Action::Use, false)
            } else {
                verdict(Action::Check, false)
            }
        }
    }
}
