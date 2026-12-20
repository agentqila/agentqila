//! `retry_plan`: exponential backoff with a bounded jitter, a maximum number of attempts, and a dead letter once the
//! budget is spent. The retryable classes match the alert webhook sender today (5xx, 429, a network failure or a timeout
//! retry; any other 4xx and a refused target do not). Time and jitter are injected: no clock, no RNG here.
use serde_json::{json, Value};

/// What one delivery attempt came to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    /// Delivered (2xx).
    Ok,
    /// An HTTP status.
    Http(u16),
    /// The attempt timed out.
    Timeout,
    /// A network failure (connect, DNS, TLS).
    Network,
    /// The egress check refused the target.
    Refused,
}

impl Outcome {
    /// Parse the host's outcome words: `ok`, `http:<status>`, `timeout`, `network`, `refused`.
    pub fn parse(s: &str) -> Outcome {
        match s {
            "ok" => Outcome::Ok,
            "timeout" => Outcome::Timeout,
            "refused" => Outcome::Refused,
            other => match other.strip_prefix("http:").and_then(|n| n.parse::<u16>().ok()) {
                Some(n) if (200..300).contains(&n) => Outcome::Ok,
                Some(n) => Outcome::Http(n),
                None => Outcome::Network,
            },
        }
    }

    /// The error class kept in health and dead letters (never a message).
    pub fn error_class(self) -> &'static str {
        match self {
            Outcome::Ok => "",
            Outcome::Http(401) | Outcome::Http(403) => "auth",
            Outcome::Http(429) => "rate_limited",
            Outcome::Http(n) if n >= 500 => "server_error",
            Outcome::Http(_) => "rejected",
            Outcome::Timeout => "timeout",
            Outcome::Network => "network",
            Outcome::Refused => "refused",
        }
    }

    fn retryable(self) -> bool {
        match self {
            Outcome::Ok | Outcome::Refused => false,
            Outcome::Http(n) => n >= 500 || n == 429,
            Outcome::Timeout | Outcome::Network => true,
        }
    }
}

/// The backoff budget.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Policy {
    /// Attempts allowed in total (the first included).
    pub max_attempts: u32,
    /// Delay before the second attempt.
    pub base_ms: u64,
    /// No delay is longer than this.
    pub cap_ms: u64,
    /// Jitter is at most this percent of the delay.
    pub jitter_pct: u64,
    /// An event older than this is dead-lettered instead of retried.
    pub max_age_ms: u64,
}

impl Default for Policy {
    fn default() -> Policy {
        Policy { max_attempts: 4, base_ms: 500, cap_ms: 30_000, jitter_pct: 20, max_age_ms: 600_000 }
    }
}

/// The next step.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Next {
    /// Delivered: nothing more.
    Done,
    /// Try again at this time.
    Retry {
        /// Epoch milliseconds.
        at_ms: u64,
        /// The delay used.
        delay_ms: u64,
    },
    /// Give up; record a metadata-only dead letter with this reason.
    DeadLetter(&'static str),
}

/// The delay before attempt `attempt + 1`: `base * 2^(attempt-1)` capped, plus a jitter in `[0, delay * jitter_pct / 100]`
/// chosen by `jitter_seed` (the sum never exceeds the cap).
pub fn delay_ms(p: &Policy, attempt: u32, jitter_seed: u64) -> u64 {
    let exp = attempt.saturating_sub(1).min(20);
    let d = p.base_ms.saturating_mul(1u64 << exp).min(p.cap_ms);
    let span = d * p.jitter_pct.min(100) / 100;
    let j = if span == 0 { 0 } else { jitter_seed % (span + 1) };
    (d + j).min(p.cap_ms)
}

/// Decide after `attempt` attempts (1 for the first) ended in `outcome`. `first_at_ms`: when the event was first tried.
pub fn retry_plan(p: &Policy, attempt: u32, outcome: Outcome, first_at_ms: u64, now_ms: u64, jitter_seed: u64) -> Next {
    if outcome == Outcome::Ok {
        return Next::Done;
    }
    if !outcome.retryable() {
        return Next::DeadLetter(if outcome == Outcome::Refused { "refused" } else { "not_retryable" });
    }
    if attempt >= p.max_attempts {
        return Next::DeadLetter("attempts_exhausted");
    }
    let d = delay_ms(p, attempt, jitter_seed);
    if now_ms.saturating_sub(first_at_ms).saturating_add(d) > p.max_age_ms {
        return Next::DeadLetter("expired");
    }
    Next::Retry { at_ms: now_ms.saturating_add(d), delay_ms: d }
}

/// JSON entry: `{attempt, outcome, first_at_ms, now_ms, jitter_seed, policy?}`.
pub fn plan_value(v: &Value) -> Value {
    let mut p = Policy::default();
    if let Some(o) = v.get("policy").and_then(Value::as_object) {
        let g = |k: &str, d: u64| o.get(k).and_then(Value::as_u64).unwrap_or(d);
        p = Policy { max_attempts: g("max_attempts", 4).clamp(1, 20) as u32, base_ms: g("base_ms", 500).min(60_000), cap_ms: g("cap_ms", 30_000).min(3_600_000),
                     jitter_pct: g("jitter_pct", 20).min(100), max_age_ms: g("max_age_ms", 600_000) };
    }
    let attempt = v.get("attempt").and_then(Value::as_u64).unwrap_or(1).min(1000) as u32;
    let outcome = Outcome::parse(v.get("outcome").and_then(Value::as_str).unwrap_or("network"));
    let n = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let next = retry_plan(&p, attempt, outcome, n("first_at_ms"), n("now_ms"), n("jitter_seed"));
    let error_class = outcome.error_class();
    match next {
        Next::Done => json!({"next": "done", "error_class": error_class}),
        Next::Retry { at_ms, delay_ms } => json!({"next": "retry", "at_ms": at_ms, "delay_ms": delay_ms, "error_class": error_class}),
        Next::DeadLetter(r) => json!({"next": "dead_letter", "reason": r, "error_class": error_class}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_plan_table() {
        let p = Policy { max_attempts: 3, base_ms: 1000, cap_ms: 5000, jitter_pct: 0, max_age_ms: 60_000 };
        let t = |attempt, o, first, now| retry_plan(&p, attempt, o, first, now, 0);
        assert_eq!(t(1, Outcome::Ok, 0, 0), Next::Done);
        assert_eq!(t(1, Outcome::Http(503), 0, 10), Next::Retry { at_ms: 1010, delay_ms: 1000 });
        assert_eq!(t(2, Outcome::Http(429), 0, 2000), Next::Retry { at_ms: 4000, delay_ms: 2000 });
        assert_eq!(t(1, Outcome::Timeout, 0, 0), Next::Retry { at_ms: 1000, delay_ms: 1000 });
        assert_eq!(t(1, Outcome::Network, 0, 0), Next::Retry { at_ms: 1000, delay_ms: 1000 });
        assert_eq!(t(3, Outcome::Http(500), 0, 9000), Next::DeadLetter("attempts_exhausted"));
        assert_eq!(t(1, Outcome::Http(400), 0, 0), Next::DeadLetter("not_retryable"));
        assert_eq!(t(1, Outcome::Http(404), 0, 0), Next::DeadLetter("not_retryable"));
        assert_eq!(t(1, Outcome::Refused, 0, 0), Next::DeadLetter("refused"));
        assert_eq!(t(2, Outcome::Http(502), 0, 59_500), Next::DeadLetter("expired"));
    }

    #[test]
    fn backoff_doubles_is_capped_and_jitter_is_bounded() {
        let p = Policy { max_attempts: 30, base_ms: 500, cap_ms: 30_000, jitter_pct: 20, max_age_ms: u64::MAX };
        let mut last = 0;
        for a in 1..=10 {
            let lo = delay_ms(&p, a, 0);
            let hi = delay_ms(&p, a, u64::MAX);
            assert!(lo >= last && hi >= lo && hi <= 30_000, "attempt {a}: {lo} {hi}");
            assert!(hi - lo <= lo / 5 + 1);
            last = lo;
        }
        assert_eq!(delay_ms(&p, 1, 0), 500);
        assert_eq!(delay_ms(&p, 2, 0), 1000);
        assert_eq!(delay_ms(&p, 30, u64::MAX), 30_000);
    }

    #[test]
    fn outcome_words_and_classes() {
        assert_eq!(Outcome::parse("http:204"), Outcome::Ok);
        assert_eq!(Outcome::parse("http:503"), Outcome::Http(503));
        assert_eq!(Outcome::parse("garbage"), Outcome::Network);
        assert_eq!(Outcome::Http(401).error_class(), "auth");
        assert_eq!(Outcome::Http(500).error_class(), "server_error");
    }
}
