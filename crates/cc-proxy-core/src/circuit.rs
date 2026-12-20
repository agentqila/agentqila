//! Per-upstream circuit breaker (plan 2026-11-08 S7, owner decision D4 proposal: 5 consecutive failures, 30 s open).

/// What a caller may do now.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Admit {
    /// Send.
    Yes,
    /// Send as the one half-open probe.
    Probe,
    /// Refuse; retry after this many seconds.
    No(f64),
}

/// A breaker: closed (counting consecutive failures), open for `open_s` after `threshold` of them, then half-open
/// (one probe; its success closes, its failure re-opens for a full period; a probe that never reports is released
/// after one period). `threshold` 0 never opens. The caller passes the clock; nothing here reads one.
#[derive(Debug, Clone, PartialEq)]
pub struct Breaker {
    threshold: u32,
    open_s: f64,
    failures: u32,
    opened_at: Option<f64>,
    probe_at: Option<f64>,
    probe_gen: u64,
}

impl Breaker {
    /// A closed breaker.
    pub fn new(threshold: u32, open_s: f64) -> Breaker {
        Breaker { threshold, open_s: if open_s.is_finite() && open_s > 0.0 { open_s } else { 30.0 }, failures: 0,
                  opened_at: None, probe_at: None, probe_gen: 0 }
    }

    /// Whether a call may go now (the one probe when half-open), or the seconds until it may.
    pub fn admit(&mut self, now: f64) -> Admit {
        let Some(opened) = self.opened_at else { return Admit::Yes };
        if now < opened + self.open_s {
            return Admit::No(opened + self.open_s - now);
        }
        match self.probe_at {
            Some(p) if now < p + self.open_s => Admit::No(p + self.open_s - now),
            _ => {
                self.probe_at = Some(now);
                self.probe_gen = self.probe_gen.wrapping_add(1);
                Admit::Probe
            }
        }
    }

    /// An admitted call ended before reaching the upstream (refused locally, client gone, an exception before the
    /// connect): neither success nor failure. A half-open probe is handed back so the next caller may probe at once.
    /// `token` is [`Breaker::probe_token`] read right after the probe's admit: a stale token (an older probe that
    /// stalled past a period while a newer one was granted) changes nothing.
    pub fn release(&mut self, _now: f64, token: u64) {
        if self.probe_at.is_some() && token == self.probe_gen {
            self.probe_at = None;
        }
    }

    /// The generation of the latest probe granted (read right after an admit that returned [`Admit::Probe`]).
    pub fn probe_token(&self) -> u64 { self.probe_gen }

    /// A call succeeded: closed, count reset.
    pub fn success(&mut self, _now: f64) {
        self.failures = 0;
        self.opened_at = None;
        self.probe_at = None;
    }

    /// A call failed (connect, timeout, 5xx): counted; at the threshold, or a failed probe, open from `now`.
    pub fn failure(&mut self, now: f64) {
        if self.threshold == 0 {
            return;
        }
        if self.probe_at.is_some() {
            self.opened_at = Some(now);
            self.probe_at = None;
            return;
        }
        self.failures = self.failures.saturating_add(1);
        if self.failures >= self.threshold && self.opened_at.is_none() {
            self.opened_at = Some(now);
        }
    }

    /// `closed`, `open` or `half_open` at `now`.
    pub fn state(&self, now: f64) -> &'static str {
        match self.opened_at {
            None => "closed",
            Some(o) if now < o + self.open_s => "open",
            Some(_) => "half_open",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn opens_after_threshold_consecutive_failures_and_refuses_fast() {
        let mut b = Breaker::new(5, 30.0);
        for i in 0..4 {
            assert_eq!(b.admit(i as f64), Admit::Yes);
            b.failure(i as f64);
        }
        assert_eq!(b.state(4.0), "closed");
        b.failure(4.0);
        assert_eq!(b.state(4.0), "open");
        match b.admit(10.0) {
            Admit::No(r) => assert!((r - 24.0).abs() < 1e-9, "{r}"),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_success_resets_the_count() {
        let mut b = Breaker::new(3, 30.0);
        b.failure(0.0);
        b.failure(1.0);
        b.success(2.0);
        b.failure(3.0);
        b.failure(4.0);
        assert_eq!(b.state(4.0), "closed");
    }

    #[test]
    fn half_open_lets_exactly_one_probe_through() {
        let mut b = Breaker::new(1, 30.0);
        b.failure(0.0);
        assert_eq!(b.state(31.0), "half_open");
        assert_eq!(b.admit(31.0), Admit::Probe);
        assert!(matches!(b.admit(31.5), Admit::No(_)), "a second caller waits for the probe");
        b.success(32.0);
        assert_eq!(b.state(32.0), "closed");
        assert_eq!(b.admit(32.0), Admit::Yes);
    }

    #[test]
    fn a_failed_probe_reopens_for_a_full_period() {
        let mut b = Breaker::new(1, 30.0);
        b.failure(0.0);
        assert_eq!(b.admit(30.0), Admit::Probe);
        b.failure(31.0);
        assert_eq!(b.state(31.0), "open");
        match b.admit(40.0) {
            Admit::No(r) => assert!((r - 21.0).abs() < 1e-9, "{r}"),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_probe_that_never_reports_is_released_after_a_period() {
        let mut b = Breaker::new(1, 30.0);
        b.failure(0.0);
        assert_eq!(b.admit(30.0), Admit::Probe);
        assert!(matches!(b.admit(45.0), Admit::No(_)));
        assert_eq!(b.admit(61.0), Admit::Probe);
    }

    #[test]
    fn a_zero_threshold_never_opens() {
        let mut b = Breaker::new(0, 30.0);
        for i in 0..100 {
            b.failure(i as f64);
        }
        assert_eq!(b.admit(100.0), Admit::Yes);
    }

    #[test]
    fn a_released_probe_lets_the_next_caller_probe_at_once() {
        let mut b = Breaker::new(1, 30.0);
        b.failure(0.0);
        assert_eq!(b.admit(30.0), Admit::Probe);
        let t = b.probe_token();
        b.release(30.1, t); // the probe never reached the upstream (refused locally, client gone, exception)
        assert_eq!(b.state(30.1), "half_open");
        assert_eq!(b.admit(30.2), Admit::Probe);
    }

    #[test]
    fn release_of_a_closed_breaker_changes_nothing() {
        let mut b = Breaker::new(2, 30.0);
        b.failure(0.0);
        b.release(1.0, b.probe_token());
        b.failure(2.0);
        assert_eq!(b.state(2.0), "open"); // the earlier failure still counts
    }


    #[test]
    fn a_stale_probe_release_never_frees_a_newer_probe() {
        let mut b = Breaker::new(1, 30.0);
        b.failure(0.0);
        assert_eq!(b.admit(30.0), Admit::Probe);
        let old = b.probe_token();
        assert_eq!(b.admit(61.0), Admit::Probe); // the old probe stalled past a period: a new one is granted
        let new = b.probe_token();
        assert_ne!(old, new);
        b.release(62.0, old); // the stalled request finally ends early: its token is stale
        assert!(matches!(b.admit(62.5), Admit::No(_)), "the newer probe still holds the slot");
        b.release(63.0, new);
        assert_eq!(b.admit(63.5), Admit::Probe);
    }

}
