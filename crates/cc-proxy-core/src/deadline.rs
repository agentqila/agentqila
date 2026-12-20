//! Deadline arithmetic (D3/D4): the seconds the next blocking call may wait.
//!
//! Inputs are monotonic-clock milliseconds supplied by the caller; this crate never reads a clock.
//! Semantics of a timeout value (seconds, f64):
//! - NaN, negative or `0`: invalid, the D4 default for that phase is used. A bare 0 never disables anything.
//! - `+inf`: explicitly disabled, no limit for that phase. The overall deadline still applies unless it is also
//!   `+inf`. A caller that passes `+inf` for the overall deadline must surface a warning in /__cc_status (Task 12).
//! - Finite values above [`MAX_WAIT_S`] are clamped to it.
//!
//! A wait is never longer than [`MAX_WAIT_S`]; when everything is `+inf` the cap is the answer (never infinity).
//! Non-finite `start_ms` or `now_ms` (NaN, inf) fail CLOSED: `next_timeout` returns `None` (deadline treated as
//! passed) and the caller logs `internal_error`. `now < start` counts as zero elapsed (a monotonic clock cannot go
//! backwards). A returned wait can be below 1 ms; it is returned as-is and callers (Task 5) treat < 1 ms as expired.

/// D4 defaults, seconds.
pub const DEFAULT_CONNECT_S: f64 = 10.0;
pub const DEFAULT_HEADER_S: f64 = 600.0; // Task 5 review: non-streamed extended-thinking calls send headers late
pub const DEFAULT_IDLE_S: f64 = 300.0;
pub const DEFAULT_OVERALL_S: f64 = 3600.0;
/// Upper bound on any returned wait (one year): keeps results finite and valid for `socket.settimeout`.
pub const MAX_WAIT_S: f64 = 31_536_000.0;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Phase {
    Connect,
    Header,
    Idle,
}

impl Phase {
    /// `connect`, `header`, `idle`; any other name is `None` (the binding raises `ValueError`).
    pub fn parse(s: &str) -> Option<Phase> {
        match s {
            "connect" => Some(Phase::Connect),
            "header" => Some(Phase::Header),
            "idle" => Some(Phase::Idle),
            _ => None,
        }
    }
}

/// Raw timeouts in seconds as supplied by configuration (see module docs for NaN/0/inf).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Timeouts {
    pub connect: f64,
    pub header: f64,
    pub idle: f64,
    pub overall: f64,
}

impl Default for Timeouts {
    fn default() -> Self {
        Timeouts { connect: DEFAULT_CONNECT_S, header: DEFAULT_HEADER_S, idle: DEFAULT_IDLE_S, overall: DEFAULT_OVERALL_S }
    }
}

/// Seconds to a sanitised limit: `None` = no limit.
fn limit(v: f64, default: f64) -> Option<f64> {
    let v = if v.is_nan() || v <= 0.0 { default } else { v };
    if v.is_infinite() {
        None
    } else {
        Some(v.min(MAX_WAIT_S))
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Budget {
    start_ms: f64,
    connect: Option<f64>,
    header: Option<f64>,
    idle: Option<f64>,
    overall: Option<f64>,
}

impl Budget {
    pub fn new(start_ms: f64, t: Timeouts) -> Budget {
        Budget {
            start_ms,
            connect: limit(t.connect, DEFAULT_CONNECT_S),
            header: limit(t.header, DEFAULT_HEADER_S),
            idle: limit(t.idle, DEFAULT_IDLE_S),
            overall: limit(t.overall, DEFAULT_OVERALL_S),
        }
    }

    /// Seconds left before the overall deadline (`None` when the overall limit is disabled).
    fn remaining_s(&self, now_ms: f64) -> Option<f64> {
        let overall = self.overall?;
        Some(overall - (now_ms - self.start_ms).max(0.0) / 1000.0)
    }

    /// The seconds the next blocking call of `phase` may wait: min(phase timeout, remaining overall).
    /// `None` when the overall deadline has passed (remaining <= 0, including exactly at the deadline).
    pub fn next_timeout(&self, phase: Phase, now_ms: f64) -> Option<f64> {
        let phase_s = match phase {
            Phase::Connect => self.connect,
            Phase::Header => self.header,
            Phase::Idle => self.idle,
        };
        if !now_ms.is_finite() || !self.start_ms.is_finite() {
            return None; // fail closed: a bad clock reading ends the request
        }
        let rem = self.remaining_s(now_ms);
        if let Some(r) = rem {
            if r.is_nan() || r <= 0.0 {
                return None;
            }
        }
        let w = match (phase_s, rem) {
            (Some(p), Some(r)) => p.min(r),
            (Some(p), None) => p,
            (None, Some(r)) => r,
            (None, None) => MAX_WAIT_S,
        };
        Some(w.min(MAX_WAIT_S))
    }
}

/// An unknown phase name was given.
#[derive(Debug, PartialEq, Eq)]
pub struct UnknownPhase;

/// One-shot form for the Python binding: primitives in, seconds out; `Err` for an unknown phase name.
pub fn deadline_next(start_ms: f64, connect: f64, header: f64, idle: f64, overall: f64, phase: &str, now_ms: f64) -> Result<Option<f64>, UnknownPhase> {
    let p = Phase::parse(phase).ok_or(UnknownPhase)?;
    Ok(Budget::new(start_ms, Timeouts { connect, header, idle, overall }).next_timeout(p, now_ms))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn b() -> Budget {
        Budget::new(1000.0, Timeouts::default())
    }

    #[test]
    fn defaults_at_start() {
        assert_eq!(b().next_timeout(Phase::Connect, 1000.0), Some(10.0));
        assert_eq!(b().next_timeout(Phase::Header, 1000.0), Some(600.0));
        assert_eq!(b().next_timeout(Phase::Idle, 1000.0), Some(300.0));
    }

    #[test]
    fn idle_never_exceeds_remaining_overall() {
        // 3590 s elapsed: 10 s remain, idle (300) is capped to 10.
        assert_eq!(b().next_timeout(Phase::Idle, 1000.0 + 3_590_000.0), Some(10.0));
        assert_eq!(b().next_timeout(Phase::Header, 1000.0 + 3_590_000.0), Some(10.0));
    }

    #[test]
    fn header_after_deadline_is_none() {
        assert_eq!(b().next_timeout(Phase::Header, 1000.0 + 3_600_001.0), None);
        assert_eq!(b().next_timeout(Phase::Header, 1000.0 + 9e12), None);
    }

    #[test]
    fn exactly_at_deadline_is_none_and_just_before_is_some() {
        assert_eq!(b().next_timeout(Phase::Idle, 1000.0 + 3_600_000.0), None);
        let w = b().next_timeout(Phase::Idle, 1000.0 + 3_599_999.0).unwrap();
        assert!((w - 0.001).abs() < 1e-9);
    }

    #[test]
    fn nan_negative_and_zero_timeouts_use_default() {
        let t = Timeouts { connect: f64::NAN, header: -5.0, idle: 0.0, overall: f64::NAN };
        let b = Budget::new(0.0, t);
        assert_eq!(b.next_timeout(Phase::Connect, 0.0), Some(10.0));
        assert_eq!(b.next_timeout(Phase::Header, 0.0), Some(600.0));
        assert_eq!(b.next_timeout(Phase::Idle, 3_599_000.0), Some(1.0));
    }

    #[test]
    fn zero_connect_header_idle_fall_back_to_defaults() {
        let b = Budget::new(0.0, Timeouts { connect: 0.0, header: 0.0, idle: 0.0, overall: DEFAULT_OVERALL_S });
        assert_eq!(b.next_timeout(Phase::Idle, 0.0), Some(300.0));
        assert_eq!(b.next_timeout(Phase::Connect, 0.0), Some(10.0));
        assert_eq!(b.next_timeout(Phase::Header, 0.0), Some(600.0));
    }

    #[test]
    fn zero_overall_is_default_not_disabled() {
        let b = Budget::new(0.0, Timeouts { connect: 10.0, header: 120.0, idle: 300.0, overall: 0.0 });
        assert_eq!(b.next_timeout(Phase::Idle, 3_600_000.0), None);
        assert_eq!(b.next_timeout(Phase::Idle, 3_590_000.0), Some(10.0));
    }

    #[test]
    fn inf_disables_a_phase_but_overall_still_applies() {
        let i = f64::INFINITY;
        let b = Budget::new(0.0, Timeouts { connect: i, header: i, idle: i, overall: 50.0 });
        assert_eq!(b.next_timeout(Phase::Idle, 0.0), Some(50.0));
        assert_eq!(b.next_timeout(Phase::Idle, 20_000.0), Some(30.0));
        assert_eq!(b.next_timeout(Phase::Idle, 50_000.0), None);
    }

    #[test]
    fn inf_overall_disables_deadline_and_all_inf_is_capped() {
        let i = f64::INFINITY;
        let b = Budget::new(0.0, Timeouts { connect: 10.0, header: 120.0, idle: 300.0, overall: i });
        assert_eq!(b.next_timeout(Phase::Idle, 9e15), Some(300.0));
        let all = Budget::new(0.0, Timeouts { connect: i, header: i, idle: i, overall: i });
        assert_eq!(all.next_timeout(Phase::Idle, 1.0), Some(MAX_WAIT_S));
    }

    #[test]
    fn huge_timeouts_are_clamped() {
        let t = Timeouts { connect: 1e300, header: f64::MAX, idle: 1e12, overall: 1e300 };
        let b = Budget::new(0.0, t);
        for p in [Phase::Connect, Phase::Header, Phase::Idle] {
            let w = b.next_timeout(p, 5.0).unwrap();
            assert!(w <= MAX_WAIT_S && w > MAX_WAIT_S - 1.0);
        }
    }

    #[test]
    fn non_finite_clock_inputs_fail_closed() {
        for now in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert_eq!(b().next_timeout(Phase::Connect, now), None);
        }
        let nb = Budget::new(f64::NAN, Timeouts::default());
        assert_eq!(nb.next_timeout(Phase::Connect, 0.0), None);
        let ib = Budget::new(f64::INFINITY, Timeouts::default());
        assert_eq!(ib.next_timeout(Phase::Connect, 0.0), None);
        // finite extremes do not panic
        for now in [-1e18, 1e300] {
            let _ = b().next_timeout(Phase::Idle, now);
        }
    }

    #[test]
    fn now_before_start_is_zero_elapsed() {
        assert_eq!(b().next_timeout(Phase::Connect, 0.0), Some(10.0));
    }

    #[test]
    fn unknown_phase_is_an_error() {
        assert_eq!(Phase::parse("bogus"), None);
        assert_eq!(Phase::parse(""), None);
        assert_eq!(Phase::parse("idle"), Some(Phase::Idle));
        assert!(deadline_next(0.0, 10.0, 120.0, 300.0, 3600.0, "bogus", 0.0).is_err());
        assert_eq!(deadline_next(0.0, 10.0, 120.0, 300.0, 3600.0, "idle", 0.0), Ok(Some(300.0)));
    }

    #[test]
    fn property_bounded_and_monotone() {
        let mut s: u64 = 0x9E3779B97F4A7C15;
        let mut rnd = move || {
            s ^= s << 13;
            s ^= s >> 7;
            s ^= s << 17;
            (s >> 11) as f64 / (1u64 << 53) as f64
        };
        for _ in 0..500 {
            let t = Timeouts { connect: 1.0 + rnd() * 30.0, header: 1.0 + rnd() * 200.0, idle: 1.0 + rnd() * 500.0, overall: 1.0 + rnd() * 4000.0 };
            let start = rnd() * 1e6;
            let b = Budget::new(start, t);
            for (ph, pt) in [(Phase::Connect, t.connect), (Phase::Header, t.header), (Phase::Idle, t.idle)] {
                let mut prev = f64::INFINITY;
                let mut now = start;
                for _ in 0..40 {
                    now += rnd() * 300_000.0;
                    let rem = t.overall - (now - start) / 1000.0;
                    match b.next_timeout(ph, now) {
                        Some(w) => {
                            assert!(rem > 0.0);
                            assert!((w - pt.min(rem)).abs() < 1e-9, "w={w} pt={pt} rem={rem}");
                            assert!(w <= prev + 1e-9);
                            prev = w;
                        }
                        None => {
                            assert!(rem <= 1e-9);
                            prev = 0.0;
                        }
                    }
                }
            }
        }
    }
}
