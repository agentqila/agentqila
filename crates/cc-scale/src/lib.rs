//! Scale-out decisions for the data plane (C3 R3 scale-out, plan
//! `docs/superpowers/plans/2026-10-23-c3-r3-scale-out.md`, SO6–SO9, SO13, SO15).
//!
//! k proxy replicas share counters and single-use values through Postgres; this crate makes every decision over
//! what the host read, and does no I/O itself:
//! - [`window`]: shared fixed 60 s windowed counters (rates) — `admit = shared + pending + unflushed + 1 ≤ limit`,
//!   the flush deltas, and the store-down local share (SO6, SO8);
//! - [`gauge`]: shared gauges (concurrency) summed over live replicas, with the same local share (SO7, SO8);
//! - [`freshness`]: may a cached snapshot answer now, or must it be checked, rebuilt or denied (SO13);
//! - [`single_use`]: the single-use admission outcome and the keyed value digest (SO15);
//! - [`quota`]: the workspace quota facts and the limits check behind the `workspace_quota` rule (SO9);
//! - [`doctor`]: the `cc doctor` verdicts over facts the host gathered (OC2);
//! - [`schema`]: the schema version decision at start-up (start, baseline, migrate or refuse);
//! - [`json`]: the same operations as JSON text, for the Python and Node bindings.
//!
//! Every decision is deterministic in its inputs (time is passed in), nothing panics on any input, and invalid
//! input refuses: a counter refuses the request, the gate denies, the single-use rule answers `unavailable`.
#![deny(missing_docs)]
#![forbid(unsafe_code)]

pub mod doctor;
pub mod freshness;
pub mod gauge;
pub mod json;
pub mod quota;
pub mod schema;
pub mod single_use;
pub mod sources;
pub mod window;

use std::fmt;

/// Every refusal in this crate, as a stable code (see [`Error::code`]). Messages never echo input.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Error {
    /// A time that is not a finite number.
    BadTime,
    /// A counter scope that is empty, longer than [`MAX_SCOPE_LEN`] bytes or has a control character.
    BadScope,
    /// A counter key longer than [`MAX_KEY_LEN`] bytes or with a control character.
    BadKey,
    /// A replica id that is empty, longer than [`MAX_REPLICA_LEN`] bytes or has a control character.
    BadReplica,
    /// A window start that is negative or not a multiple of the window length.
    BadWindow,
    /// A single-use key that is not exactly 64 hex characters.
    BadSecret,
    /// A single-use kind other than `nonce` or `hop`.
    BadKind,
    /// A document that does not parse into the expected shape (unknown fields refused).
    BadInput,
}

impl Error {
    /// The stable code.
    pub fn code(&self) -> &'static str {
        match self {
            Error::BadTime => "bad_time",
            Error::BadScope => "bad_scope",
            Error::BadKey => "bad_key",
            Error::BadReplica => "bad_replica",
            Error::BadWindow => "bad_window",
            Error::BadSecret => "bad_secret",
            Error::BadKind => "bad_kind",
            Error::BadInput => "bad_input",
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for Error {}

/// Shared totals older than this many seconds are stale: the counters fall to the local share (SO8).
pub const STALE_S: f64 = 5.0;
/// The most keys one counter book holds (as `runtime_api.RateLimiter.MAX_KEYS`).
pub const MAX_KEYS: usize = 100_000;
/// The longest counter scope, in bytes (`ws_rpm`, `rt_route`, `guard_rpm`, `ws_streams`, `guard_subagents`).
pub const MAX_SCOPE_LEN: usize = 32;
/// The longest counter key, in bytes (a workspace id or a route / caller digest).
pub const MAX_KEY_LEN: usize = 256;
/// The longest replica id, in bytes (`CC_REPLICA_ID` is at most 48; `px_<16 hex>` is 19).
pub const MAX_REPLICA_LEN: usize = 64;
/// Seconds after the epoch of 9999-12-31 23:59:59 UTC; times are clamped into [0, this].
const MAX_NOW_S: f64 = 253_402_300_799.0;

/// A finite time clamped into [0, 9999-12-31], else `None`.
pub(crate) fn finite_now(now: f64) -> Option<f64> {
    now.is_finite().then(|| now.clamp(0.0, MAX_NOW_S))
}

fn has_control(s: &str) -> bool {
    s.chars().any(char::is_control)
}

/// Checks a counter `(scope, key)`.
pub(crate) fn check_name(scope: &str, key: &str) -> Result<(), Error> {
    if scope.is_empty() || scope.len() > MAX_SCOPE_LEN || has_control(scope) {
        return Err(Error::BadScope);
    }
    if key.len() > MAX_KEY_LEN || has_control(key) {
        return Err(Error::BadKey);
    }
    Ok(())
}

/// Checks a replica id.
pub(crate) fn check_replica(id: &str) -> Result<(), Error> {
    if id.is_empty() || id.len() > MAX_REPLICA_LEN || has_control(id) {
        return Err(Error::BadReplica);
    }
    Ok(())
}

/// The counters' mode at a time: how the last shared read is used.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// Never read: no shared store (local mode, tests) or before the first tick; counts locally against the full
    /// limit, exactly as a single process did before.
    Local,
    /// The last read is at most [`STALE_S`] old: shared totals plus this replica's unflushed counts.
    Shared,
    /// The last read is older than [`STALE_S`]: local counts against `limit ÷ max(1, live replicas at that read)`
    /// (SO8, status `counters: degraded`).
    Degraded,
}

/// The mode for a read at `read_at` (`None`: never read) seen at `now`. A read "from the future" (the clock went
/// back) counts as fresh; exactly [`STALE_S`] old is still fresh.
pub(crate) fn mode_at(read_at: Option<f64>, now: f64) -> Mode {
    match read_at {
        None => Mode::Local,
        Some(t) if now - t > STALE_S => Mode::Degraded,
        Some(_) => Mode::Shared,
    }
}

/// What one counter decision used: the count it compared, the limit it compared against (the local share when
/// degraded) and the mode. The quota facts (Task 4) are built from it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct View {
    /// The count before this request (shared + unflushed, or local only when not shared).
    pub count: u64,
    /// The limit the count is compared against: the given limit, or its local share when degraded.
    pub limit: u64,
    /// How the shared read was used.
    pub mode: Mode,
}

impl View {
    /// One more request fits: `count + 1 ≤ limit`.
    pub fn admits(&self) -> bool {
        self.count.saturating_add(1) <= self.limit
    }
}

/// The local share of `limit` among `live` replicas: `max(1, limit ÷ max(1, live))`, rounded down so that k replicas
/// each at their share never exceed the limit together — except that a limit below the live count still leaves each
/// replica 1 (a small quota keeps admitting during an outage; over-admission ≤ live − 1). A limit of 0 stays 0.
pub fn local_share(limit: u64, live: u32) -> u64 {
    if limit == 0 {
        return 0;
    }
    (limit / u64::from(live.max(1))).max(1)
}

/// The decision of a counter call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Hit {
    /// Counted.
    Admit,
    /// Not counted; retry after this many seconds (≥ 1).
    Refuse {
        /// Seconds until the request could fit (the window's end for rates, 1 for gauges).
        retry_after: u32,
    },
}

impl Hit {
    /// `None` when admitted, else the seconds to wait (the shape of `runtime_api.RateLimiter.hit`).
    pub fn retry_after(&self) -> Option<u32> {
        match self {
            Hit::Admit => None,
            Hit::Refuse { retry_after } => Some(*retry_after),
        }
    }
}
