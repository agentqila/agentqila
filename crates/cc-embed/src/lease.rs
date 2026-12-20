//! Budget leases (plan EM13–EM15): how much of a workspace's remaining budget the control plane grants one embedded
//! host ([`size`]), and the host's verdict while it spends a lease ([`LeaseBook`]).
//!
//! **Size.** The control plane reads the period's ledger (`spent_micros`, priced on the server) and the unspent part
//! of every other active lease (`reserved_micros`; they count as spent for every proxy replica and every grant), so
//! the host's view is `seen = spent + reserved`. With `remaining = max(0, limit - seen)`:
//!
//! ```text
//! enforce block, known exhausted (sticky) or spent >= limit -> 0 micros, reason budget_exhausted (exhausted: true)
//! enforce block, seen >= limit only through reservations    -> 0 micros, reason budget_unavailable (exhausted: false,
//!                                                              snapshot = spent): transient, other leases may still
//!                                                              settle below their size
//! enforce block                                             -> min(ceil(remaining / 10), max_lease, remaining)
//! enforce warn                                              -> min(ceil(base / 10), max_lease), base = remaining,
//!                                                              or the limit once nothing remains (a warn budget never
//!                                                              stops calls; the lease still bounds unrecorded spend)
//! ```
//!
//! `max_lease_micros` defaults to [`DEFAULT_MAX_LEASE_MICROS`] ($2). The grant carries the snapshot the host's
//! verdict starts from (`spent_snapshot_micros = seen`; for the transient 0 lease the ledger's `spent`, so the host
//! answers `budget_unavailable`, never a sticky `budget_exhausted` the ledger does not show).
//!
//! **Admit.** A [`LeaseBook`] is a `cc_rules` [`BudgetBook`] (the proxy's) loaded with the lease's budget and fail
//! mode `closed` (EM14), whose shared total is the lease's snapshot plus the host's own debits, read fresh at every
//! check: for the same spend it answers the proxy's verdict, byte for byte. Two embedded-only answers come first or
//! last: a check in a later period than the lease's is `budget_unavailable` (the lease no longer describes the
//! period), and a lease whose micros are used up is `budget_unavailable` (the host needs a new lease) unless the
//! budget already blocks. Known exhaustion stays sticky: within a book (its spend floor), and across leases through
//! the lease's `exhausted` flag, which [`size`] sets with every `budget_exhausted` grant.
//!
//! No I/O, no clock of its own; never panics on any input.
use cc_rules::budget::{period_of, verdict_json, Action, BudgetBook, Enforce, Verdict, MAX_LIMIT_MICROS};
use serde::{Deserialize, Serialize};
use serde_json::json;

/// The default largest lease: $2 in micro-dollars.
pub const DEFAULT_MAX_LEASE_MICROS: i64 = 2_000_000;
/// The share of the remaining budget one lease may take, in percent.
pub const LEASE_SHARE_PCT: i64 = 10;
/// A lease's lifetime in seconds (EM13).
pub const LEASE_TTL_S: u64 = 60;
/// The longest workspace id a lease names.
const MAX_WORKSPACE_LEN: usize = 128;

/// The facts the control plane sizes a grant from.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SizeInput {
    /// The workspace id.
    pub workspace: String,
    /// The period (`YYYY-MM`) the ledger figures are for.
    pub period: String,
    /// The budget's limit, micro-dollars (whole cents, 0 < limit <= $10,000,000).
    pub limit_micros: i64,
    /// The warning threshold, % of the limit (1..=100).
    pub warn_pct: u8,
    /// What reaching the limit does.
    pub enforce: Enforce,
    /// The period's priced spend in the ledger (>= 0).
    pub spent_micros: i64,
    /// The unspent part of every other active lease (>= 0).
    pub reserved_micros: i64,
    /// The workspace's largest lease (absent: [`DEFAULT_MAX_LEASE_MICROS`]).
    #[serde(default)]
    pub max_lease_micros: Option<i64>,
    /// The period is known exhausted (a block was already answered in it): stays exhausted.
    #[serde(default)]
    pub exhausted: bool,
}

/// What a lease is: the grant's answer, and the signed lease's body (the control plane adds `lease_id`, `iss`,
/// `aud`, `iat` and `ttl_s`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Lease {
    /// The workspace id.
    pub workspace: String,
    /// The period (`YYYY-MM`) the lease is for.
    pub period: String,
    /// Micro-dollars the host may spend on it (0: none, the budget is exhausted).
    pub micros: i64,
    /// The spend the host's verdict starts from: ledger plus other leases.
    pub spent_snapshot_micros: i64,
    /// The budget's limit.
    pub limit_micros: i64,
    /// The warning threshold, % of the limit.
    pub warn_pct: u8,
    /// What reaching the limit does.
    pub enforce: Enforce,
    /// The period is known exhausted (a blocking budget answered `budget_exhausted`): the host blocks as the proxy
    /// does (its spend floor), whatever the snapshot reads, and does not ask for a new lease on every check. Only
    /// with `enforce: block` and `micros: 0`.
    pub exhausted: bool,
}

/// The answer of [`size`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Grant {
    /// `granted`, `budget_exhausted` (micros 0: the host refuses like the proxy), or `budget_unavailable` (micros 0, not
    /// exhausted: other leases hold what remains; the host refuses `budget_unavailable` and asks again).
    pub reason: &'static str,
    /// The lease to sign.
    pub lease: Lease,
}

/// Why a size or a lease was refused (a fixed code; the input is never echoed).
pub const INVALID_LEASE: &str = "invalid_lease";

fn valid_period(p: &str) -> bool {
    let b = p.as_bytes();
    b.len() == 7
        && b[4] == b'-'
        && b[..4].iter().chain(&b[5..]).all(u8::is_ascii_digit)
        && matches!(&p[5..], "01" | "02" | "03" | "04" | "05" | "06" | "07" | "08" | "09" | "10" | "11" | "12")
}

fn valid_workspace(ws: &str) -> bool {
    (1..=MAX_WORKSPACE_LEN).contains(&ws.len())
        && ws.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b':'))
}

/// A budget limit as the book takes it: whole cents, in range.
fn valid_limit(limit: i64) -> bool {
    limit > 0 && limit <= MAX_LIMIT_MICROS && limit % 10_000 == 0
}

fn ceil_share(base: i64) -> i64 {
    // base >= 0; ceil(base * 10 / 100) without overflow
    let q = base / 100 * LEASE_SHARE_PCT;
    let r = base % 100 * LEASE_SHARE_PCT;
    q + (r + 99) / 100
}

/// Size one grant (see the module docs). Errors: [`INVALID_LEASE`] for an input out of range.
pub fn size(input: &SizeInput) -> Result<Grant, &'static str> {
    let max = input.max_lease_micros.unwrap_or(DEFAULT_MAX_LEASE_MICROS);
    if !valid_workspace(&input.workspace)
        || !valid_period(&input.period)
        || !valid_limit(input.limit_micros)
        || !(1..=100).contains(&input.warn_pct)
        || input.spent_micros < 0
        || input.reserved_micros < 0
        || !(1..=MAX_LIMIT_MICROS).contains(&max)
    {
        return Err(INVALID_LEASE);
    }
    let seen = input.spent_micros.saturating_add(input.reserved_micros);
    let remaining = input.limit_micros.saturating_sub(seen).max(0);
    let (reason, micros) = match input.enforce {
        Enforce::Block if input.exhausted || input.spent_micros >= input.limit_micros => ("budget_exhausted", 0),
        // only other hosts' leases hold what remains: transient, never sticky
        Enforce::Block if remaining == 0 => ("budget_unavailable", 0),
        Enforce::Block => ("granted", ceil_share(remaining).min(max).min(remaining)),
        Enforce::Warn => {
            let base = if remaining > 0 { remaining } else { input.limit_micros };
            ("granted", ceil_share(base).min(max))
        }
    };
    Ok(Grant {
        reason,
        lease: Lease {
            workspace: input.workspace.clone(),
            period: input.period.clone(),
            micros,
            spent_snapshot_micros: if reason == "budget_unavailable" { input.spent_micros } else { seen },
            limit_micros: input.limit_micros,
            warn_pct: input.warn_pct,
            enforce: input.enforce,
            exhausted: reason == "budget_exhausted",
        },
    })
}

/// The answer of [`LeaseBook::check`].
#[derive(Debug, Clone, PartialEq)]
pub struct LeaseVerdict {
    /// The proxy's verdict for the same spend, or `budget_unavailable` (lease used up, or for another period).
    pub verdict: Verdict,
    /// Micro-dollars debited against the lease so far.
    pub debited_micros: i64,
    /// Micro-dollars of the lease not yet debited (never negative).
    pub remaining_micros: i64,
    /// The host should fetch a new lease now (half of it is used).
    pub refresh: bool,
}

impl LeaseVerdict {
    /// As JSON: `{"verdict": <cc_rules verdict JSON>, "debited_micros", "remaining_micros", "refresh"}`.
    pub fn to_json(&self) -> serde_json::Value {
        let verdict: serde_json::Value =
            serde_json::from_str(&verdict_json(&self.verdict)).unwrap_or(serde_json::Value::Null);
        json!({
            "verdict": verdict,
            "debited_micros": self.debited_micros,
            "remaining_micros": self.remaining_micros,
            "refresh": self.refresh,
        })
    }
}

/// One host's view of one lease (see the module docs). Not shared between processes (EM30).
pub struct LeaseBook {
    lease: Lease,
    book: BudgetBook,
    debited: i64,
}

impl LeaseBook {
    /// A book for a verified lease. Errors: [`INVALID_LEASE`] for a lease out of range (the host then has no lease and
    /// refuses budgeted calls `budget_unavailable`).
    pub fn new(lease: Lease) -> Result<LeaseBook, &'static str> {
        if !valid_workspace(&lease.workspace)
            || !valid_period(&lease.period)
            || !valid_limit(lease.limit_micros)
            || !(1..=100).contains(&lease.warn_pct)
            || lease.micros < 0
            || lease.spent_snapshot_micros < 0
            || (lease.exhausted && (lease.enforce != Enforce::Block || lease.micros != 0))
        {
            return Err(INVALID_LEASE);
        }
        let book = BudgetBook::new();
        let def = json!({
            "fail": "closed",
            "budgets": [{
                "workspace": lease.workspace,
                "limit_usd": format!("{}.{:02}", lease.limit_micros / 1_000_000, lease.limit_micros % 1_000_000 / 10_000),
                "warn_pct": lease.warn_pct,
                "enforce": lease.enforce,
            }],
        });
        book.load(&def.to_string()).map_err(|_| INVALID_LEASE)?;
        Ok(LeaseBook { lease, book, debited: 0 })
    }

    /// The lease.
    pub fn lease(&self) -> &Lease {
        &self.lease
    }

    /// Debit an amount already priced (micro-dollars, negative counts as 0).
    pub fn debit_micros(&mut self, micros: i64) {
        self.debited = self.debited.saturating_add(micros.max(0));
    }

    /// Price one reply's usage (Anthropic or OpenAI shape) for `model` with the proxy's price table and debit it;
    /// returns the micro-dollars debited. The figure is for the verdict only: the server prices the uploaded usage
    /// itself (EM15). Errors are fixed strings (`invalid usage JSON`, a time that is not finite, ...).
    pub fn debit_usage(&mut self, model: &str, usage_json: &str, now: f64) -> Result<i64, String> {
        self.debit_usage_family(model, "", usage_json, now)
    }

    /// [`LeaseBook::debit_usage`] for a usage object of a known family (`cc_rules::budget::BudgetBook::charge_family`,
    /// RA32; "" detects the shape).
    pub fn debit_usage_family(&mut self, model: &str, family: &str, usage_json: &str, now: f64) -> Result<i64, String> {
        let micros = self.book.charge_family(&self.lease.workspace, model, family, usage_json, now)?;
        // the charge sits in the book's unflushed deltas; the lease keeps its own sum (the shared total below)
        let _ = self.book.take_deltas();
        self.debit_micros(micros);
        Ok(micros)
    }

    /// The verdict at `now` (unix s; the server-synchronised wall clock the host keeps for periods).
    pub fn check(&mut self, now: f64) -> LeaseVerdict {
        let remaining = self.lease.micros.saturating_sub(self.debited).max(0);
        // an exhausted lease has nothing to refresh: the host fetches the next one when it expires (EM13)
        let refresh = !self.lease.exhausted && self.debited.saturating_mul(2) >= self.lease.micros;
        let ws = self.lease.workspace.clone();
        let p = period_of(now);
        let mut total = self.lease.spent_snapshot_micros.saturating_add(self.debited);
        if self.lease.exhausted {
            // the proxy's spend floor: known exhaustion is never undone by a lower read
            total = total.max(self.lease.limit_micros);
        }
        let shared = json!({"periods": [self.lease.period], "totals": [{"workspace": ws, "period": self.lease.period, "micros": total}]});
        let fresh = now.is_finite() && p.key == self.lease.period && self.book.set_shared(&shared.to_string(), now).is_ok();
        let verdict = if fresh {
            let v = self.book.check(&ws, now);
            if v.action != Action::Block && self.debited >= self.lease.micros {
                unavailable(v)
            } else {
                v
            }
        } else {
            // another period (or no finite time): the lease says nothing about it
            let (period, spent, resets_at_s) = if now.is_finite() {
                (p.key, 0, p.end_s)
            } else {
                (self.lease.period.clone(), total, 0.0)
            };
            let limit = self.lease.limit_micros;
            Verdict {
                action: Action::Unavailable,
                reason: "budget_unavailable",
                workspace: ws,
                period,
                spent_micros: spent,
                limit_micros: limit,
                pct: spent as f64 * 100.0 / limit as f64,
                resets_at_s,
                stale_s: None,
                first: false,
            }
        };
        LeaseVerdict { verdict, debited_micros: self.debited, remaining_micros: remaining, refresh: refresh || !fresh }
    }
}

fn unavailable(mut v: Verdict) -> Verdict {
    v.action = Action::Unavailable;
    v.reason = "budget_unavailable";
    v.first = false;
    v
}

#[cfg(test)]
mod tests {
    use super::*;

    fn input(enforce: Enforce, spent: i64, reserved: i64) -> SizeInput {
        SizeInput {
            workspace: "ws_a".into(),
            period: "2026-10".into(),
            limit_micros: 1_000_000,
            warn_pct: 80,
            enforce,
            spent_micros: spent,
            reserved_micros: reserved,
            max_lease_micros: None,
            exhausted: false,
        }
    }

    #[test]
    fn share_is_ceiled_and_never_overflows() {
        assert_eq!(ceil_share(0), 0);
        assert_eq!(ceil_share(1), 1);
        assert_eq!(ceil_share(10), 1);
        assert_eq!(ceil_share(11), 2);
        assert_eq!(ceil_share(1_000_000), 100_000);
        assert!(ceil_share(i64::MAX) > 0);
    }

    #[test]
    fn a_small_remainder_is_granted_whole() {
        let g = size(&input(Enforce::Block, 999_995, 0)).unwrap();
        assert_eq!((g.reason, g.lease.micros), ("granted", 1));
        let g = size(&input(Enforce::Block, 999_999, 0)).unwrap();
        assert_eq!(g.lease.micros, 1);
    }

    #[test]
    fn out_of_range_inputs_are_refused() {
        for bad in [
            SizeInput { limit_micros: 0, ..input(Enforce::Block, 0, 0) },
            SizeInput { limit_micros: 1_000_001, ..input(Enforce::Block, 0, 0) },
            SizeInput { warn_pct: 0, ..input(Enforce::Block, 0, 0) },
            SizeInput { period: "2026-13".into(), ..input(Enforce::Block, 0, 0) },
            SizeInput { workspace: "".into(), ..input(Enforce::Block, 0, 0) },
            SizeInput { max_lease_micros: Some(0), ..input(Enforce::Block, 0, 0) },
            input(Enforce::Block, -1, 0),
            input(Enforce::Block, 0, -1),
        ] {
            assert_eq!(size(&bad), Err(INVALID_LEASE));
        }
        let ok = size(&input(Enforce::Block, i64::MAX, i64::MAX)).unwrap();
        assert_eq!(ok.lease.micros, 0);
    }

    #[test]
    fn nan_and_other_periods_are_unavailable() {
        let g = size(&input(Enforce::Block, 0, 0)).unwrap();
        let mut b = LeaseBook::new(g.lease).unwrap();
        // 2026-11-01
        assert_eq!(b.check(1_793_491_200.0).verdict.reason, "budget_unavailable");
        assert_eq!(b.check(f64::NAN).verdict.reason, "budget_unavailable");
        assert_eq!(b.check(f64::INFINITY).verdict.reason, "budget_unavailable");
    }
}
