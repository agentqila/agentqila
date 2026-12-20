//! Workspace quotas (SO9): the facts the `workspace_quota` built-in rule reads, and its limits check.
//!
//! The host builds the facts from the shared counters' views (the `ws_rpm` window and the `ws_streams` gauge, each the
//! count **before** this request) and checks them against the workspace's quotas. Over the requests-per-minute quota
//! the request is refused until the window's end; over the streams quota for 1 s. A quota that is not set (null)
//! never refuses; a quota of 0 refuses every request.
use crate::finite_now;
use crate::window::WINDOW_S;
use serde::{Deserialize, Serialize};

/// The facts the `workspace_quota` rule reads (their names are the rule's fact names).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Facts {
    /// Requests of the workspace in the current minute, before this one (all replicas).
    pub workspace_requests_per_min: u64,
    /// Streaming requests of the workspace open now, before this one (all live replicas).
    pub workspace_active_streams: u64,
}

/// The facts from the window and gauge totals.
pub fn facts(window_total: u64, gauge_total: u64) -> Facts {
    Facts { workspace_requests_per_min: window_total, workspace_active_streams: gauge_total }
}

/// A workspace's quotas (`cc_workspace_quotas`; null: none).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    /// Requests per minute.
    #[serde(default)]
    pub rpm: Option<u64>,
    /// Concurrent streaming requests.
    #[serde(default)]
    pub streams: Option<u64>,
}

/// Which quota refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Quota {
    /// Requests per minute.
    Rpm,
    /// Concurrent streams.
    Streams,
}

/// The check's answer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(tag = "decision", rename_all = "lowercase")]
pub enum Verdict {
    /// Within every quota.
    Allow,
    /// Over a quota: HTTP 429 `workspace_quota` with `Retry-After`.
    Over {
        /// The quota that refused (rpm is checked first).
        quota: Quota,
        /// Seconds until the window's end for rpm (≥ 1; 60 when `now` is not a finite number), 1 for streams.
        retry_after: u32,
    },
}

/// The limits check: over a quota when one more request would exceed it (`fact + 1 > quota`); requests per minute
/// first, then streams. With `streaming` false the streams quota is not checked (only streamed replies hold a slot).
pub fn check(f: &Facts, l: &Limits, streaming: bool, now: f64) -> Verdict {
    if let Some(rpm) = l.rpm {
        if f.workspace_requests_per_min.saturating_add(1) > rpm {
            let retry_after = finite_now(now).map_or(WINDOW_S as u32, |now| {
                let end = ((now / WINDOW_S as f64).floor() + 1.0) * WINDOW_S as f64;
                ((end - now).floor() as i64).clamp(1, WINDOW_S) as u32
            });
            return Verdict::Over { quota: Quota::Rpm, retry_after };
        }
    }
    if let (true, Some(streams)) = (streaming, l.streams) {
        if f.workspace_active_streams.saturating_add(1) > streams {
            return Verdict::Over { quota: Quota::Streams, retry_after: 1 };
        }
    }
    Verdict::Allow
}
