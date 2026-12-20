//! Workspace budgets (C3 R2 slice 4): the period, pricing a usage into the shared counter, the verdict (allow,
//! warn, block, unavailable), the warning-once rule, staleness, the fail mode, the forecast and the status pages show.
//!
//! Money is integer micro-dollars (`i64`). No I/O: hosts pass time in, flush [`BudgetBook::take_deltas`] to their
//! ledger and feed the period's summed totals back with [`BudgetBook::set_shared`]. Nothing here panics on any input.
use crate::cost::{Prices, UsageRow, BUNDLED_PRICES};
use crate::state::civil_from_days;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Mutex, MutexGuard};

/// Shared totals older than this many seconds (or never read) are stale.
pub const STALE_S: f64 = 5.0;
/// The largest limit a budget may have: $10,000,000.
pub const MAX_LIMIT_MICROS: i64 = 10_000_000 * 1_000_000;
/// The default warning threshold (% of the limit) of a budget entry that names none.
pub const DEFAULT_WARN_PCT: u8 = 80;
/// The forecast's floor on elapsed time, so the first minutes of a month do not show absurd run-rates.
pub const FORECAST_MIN_ELAPSED_S: f64 = 3_600.0;
/// Seconds after the epoch of 9999-12-31 23:59:59 UTC; times are clamped into [0, this].
const MAX_NOW_S: f64 = 253_402_300_799.0;
/// The longest workspace id a book accepts.
const MAX_WORKSPACE_LEN: usize = 128;

/// What reaching the limit does.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Enforce {
    /// Warn only (the default of a new budget).
    #[default]
    Warn,
    /// Refuse further counted requests for the rest of the period.
    Block,
}

/// What the check does when the shared counters cannot be read (`cost_rules_fail`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum FailMode {
    /// Forward and record `budget_unknown` (programme 16.2 default).
    #[default]
    Open,
    /// Answer 503 `budget_unavailable`.
    Closed,
}

/// One workspace's budget, validated.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct BudgetDef {
    /// Workspace id.
    pub workspace: String,
    /// Limit per period, micro-dollars (0 < limit ≤ [`MAX_LIMIT_MICROS`]).
    pub limit_micros: i64,
    /// Warning threshold, % of the limit (1..=100; 100 never warns before exhaustion).
    pub warn_pct: u8,
    /// What reaching the limit does.
    pub enforce: Enforce,
}

/// A budget entry as hosts send it (`limit_usd` is a decimal string such as `"500.00"`).
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DefIn {
    workspace: String,
    limit_usd: String,
    #[serde(default = "default_warn_pct")]
    warn_pct: i64,
    #[serde(default)]
    enforce: Enforce,
}

fn default_warn_pct() -> i64 {
    i64::from(DEFAULT_WARN_PCT)
}

impl DefIn {
    fn validate(self) -> Result<BudgetDef, String> {
        if self.workspace.is_empty() || self.workspace.len() > MAX_WORKSPACE_LEN {
            return Err("invalid workspace id".into());
        }
        let limit_micros = usd_to_micros(&self.limit_usd).map_err(|e| format!("limit_usd: {e}"))?;
        if !(1..=100).contains(&self.warn_pct) {
            return Err("warn_pct must be between 1 and 100".into());
        }
        Ok(BudgetDef { workspace: self.workspace, limit_micros, warn_pct: self.warn_pct as u8, enforce: self.enforce })
    }
}

/// The book's input: `{"version": n, "fail": "open" | "closed", "budgets": [{workspace, limit_usd, warn_pct, enforce}]}`.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BookIn {
    #[serde(default)]
    #[allow(dead_code)]
    version: Option<Value>,
    #[serde(default)]
    fail: FailMode,
    #[serde(default)]
    budgets: Vec<DefIn>,
    /// Department budgets (the department rung): a cap on the sum of its workspaces' spend for the period.
    #[serde(default)]
    department_budgets: Vec<DeptIn>,
}

/// A department budget as hosts send it: `{department, limit_usd, warn_pct, enforce, workspaces: [ids]}`.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DeptIn {
    department: String,
    limit_usd: String,
    #[serde(default = "default_warn_pct")]
    warn_pct: i64,
    #[serde(default)]
    enforce: Enforce,
    #[serde(default)]
    workspaces: Vec<String>,
}

/// One department's budget, validated (`def.workspace` holds the department id) and its member workspaces.
struct DeptDef {
    def: BudgetDef,
    members: Vec<String>,
}

/// The reason of a department-budget verdict (action `block` or `warn`).
pub const DEPT_REASON: &str = "department_budget_exceeded";

/// A budget period: the UTC calendar month.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Period {
    /// `YYYY-MM`.
    pub key: String,
    /// 00:00 UTC on the 1st, seconds since the epoch.
    pub start_s: f64,
    /// 00:00 UTC on the 1st of the next month.
    pub end_s: f64,
}

/// `now` made finite and clamped into years 1970-9999.
fn clamp_now(now: f64) -> f64 {
    if now.is_finite() {
        now.clamp(0.0, MAX_NOW_S)
    } else {
        0.0
    }
}

/// `now` as a time the book may act on: a finite number clamped into years 1970-9999, `None` for NaN or ±∞. There is
/// no period without a time: the book refuses to charge or stamp a read, and the check answers the fail mode (keeping
/// a known exhaustion), never a fresh 1970-01 where nothing is spent.
fn finite_now(now: f64) -> Option<f64> {
    now.is_finite().then(|| now.clamp(0.0, MAX_NOW_S))
}

/// The error of a call that needs a time and was given NaN or ±∞.
const INVALID_TIME: &str = "invalid time";

/// Days since 1970-01-01 of (year, month, day), proleptic Gregorian (inverse of [`civil_from_days`]).
fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let m = i64::from(m);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + i64::from(d) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// The UTC calendar month containing `now_s`. Non-finite or out-of-range times are clamped (never panics).
pub fn period_of(now_s: f64) -> Period {
    let now = clamp_now(now_s);
    let days = (now.floor() as i64).div_euclid(86_400);
    let (y, m, _) = civil_from_days(days);
    month(y, m)
}

fn month(y: i64, m: u32) -> Period {
    let start = days_from_civil(y, m, 1) * 86_400;
    let (ny, nm) = if m == 12 { (y + 1, 1) } else { (y, m + 1) };
    let end = days_from_civil(ny, nm, 1) * 86_400;
    Period { key: format!("{y:04}-{m:02}"), start_s: start as f64, end_s: end as f64 }
}

/// The period of a `YYYY-MM` key; the empty period (key `""`, times 0) for anything else.
fn period_of_key(key: &str) -> Period {
    let parsed = valid_period_key(key).then(|| (key[0..4].parse::<i64>().ok(), key[5..7].parse::<u32>().ok()));
    match parsed {
        Some((Some(y), Some(m))) => month(y, m),
        _ => Period { key: String::new(), start_s: 0.0, end_s: 0.0 },
    }
}

/// A decimal dollar amount as micro-dollars: `"500.00"` → `500_000_000`. Digits with at most 2 decimals, no sign,
/// 0 < amount ≤ $10,000,000. Errors are fixed strings (the input is never echoed).
pub fn usd_to_micros(s: &str) -> Result<i64, &'static str> {
    let t = s.trim();
    let (int, frac) = match t.split_once('.') {
        Some((i, f)) => (i, Some(f)),
        None => (t, None),
    };
    if int.is_empty() || !int.bytes().all(|b| b.is_ascii_digit()) {
        return Err("not a dollar amount");
    }
    if let Some(f) = frac {
        if f.is_empty() || !f.bytes().all(|b| b.is_ascii_digit()) {
            return Err("not a dollar amount");
        }
        if f.len() > 2 {
            return Err("at most 2 decimals");
        }
    }
    let int = int.trim_start_matches('0');
    if int.len() > 9 {
        return Err("out of range");
    }
    let mut micros: i64 = 0;
    for b in int.bytes() {
        micros = micros * 10 + i64::from(b - b'0');
    }
    micros *= 1_000_000;
    if let Some(f) = frac {
        let mut cents: i64 = 0;
        for b in f.bytes() {
            cents = cents * 10 + i64::from(b - b'0');
        }
        if f.len() == 1 {
            cents *= 10;
        }
        micros += cents * 10_000;
    }
    if micros <= 0 || micros > MAX_LIMIT_MICROS {
        return Err("out of range");
    }
    Ok(micros)
}

/// What the host does with a request.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Action {
    /// Forward.
    Allow,
    /// Forward unchanged; record a warning.
    Warn,
    /// Refuse: 400 `budget_exhausted`.
    Block,
    /// Refuse: 503 `budget_unavailable` (counters unknown, org fails closed).
    Unavailable,
}

/// The answer of [`BudgetBook::check`].
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Verdict {
    /// What to do.
    pub action: Action,
    /// `no_budget`, `within`, `budget_warning`, `budget_exceeded`, `budget_exhausted`, `budget_unknown` or
    /// `budget_unavailable`.
    pub reason: &'static str,
    /// Workspace id.
    pub workspace: String,
    /// Period key (`YYYY-MM`).
    pub period: String,
    /// The period's spend as this replica knows it, micro-dollars.
    pub spent_micros: i64,
    /// The limit (0 without a budget).
    pub limit_micros: i64,
    /// spent / limit, in % (0 without a budget).
    pub pct: f64,
    /// When the period ends (00:00 UTC on the 1st of the next month).
    pub resets_at_s: f64,
    /// Age of the shared totals in seconds; `None` when they were never read.
    pub stale_s: Option<f64>,
    /// True the first time this book returns this (workspace, period, reason) for a reason the host reports once.
    pub first: bool,
}

/// Reasons that are reported once per (workspace, period) per book.
const REPORTED_ONCE: [&str; 6] =
    ["budget_warning", "budget_exceeded", "budget_exhausted", "budget_unknown", "budget_unavailable", DEPT_REASON];

type Key = (String, String);

#[derive(Default, Clone, Copy)]
struct Delta {
    micros: i64,
    requests: i64,
}

impl Delta {
    fn add(&mut self, micros: i64, requests: i64) {
        self.micros = self.micros.saturating_add(micros);
        self.requests = self.requests.saturating_add(requests);
    }
}

struct Inner {
    defs: HashMap<String, BudgetDef>,
    /// Department budgets; a workspace is under every department that lists it.
    depts: Vec<DeptDef>,
    /// A budget set was loaded at least once. Before that the book does not know who has a budget (nor the org's
    /// mode), so the check answers the fail mode (`open` by default: allow / `budget_unknown`), never `no_budget`.
    loaded: bool,
    fail: FailMode,
    prices: Prices,
    /// The last read's totals, `(workspace, period)` → micros.
    shared: HashMap<Key, i64>,
    /// When the last read happened.
    shared_at: Option<f64>,
    /// Unflushed charges.
    local: BTreeMap<Key, Delta>,
    /// Charges taken for a flush whose read has not come back yet (counted, so a check between the flush and the
    /// read does not dip); cleared by `set_shared` (the read includes them) or `restore_deltas`.
    pending: HashMap<Key, i64>,
    /// Pending charges a `set_shared` read already absorbed since the last `take_deltas`: if that flush's
    /// transaction then fails and the host restores the same deltas, they are taken back out of the shared totals so
    /// the view never counts them twice (and the floor never locks a double count in).
    absorbed: HashMap<Key, i64>,
    /// The largest spend this book ever saw per (workspace, period): spend only grows within a period, so this is a
    /// lower bound that a stale or dipping view can never go under (known exhaustion is sticky).
    floor: HashMap<Key, i64>,
    /// Requests charged at the default price because the table has no price for the model.
    unpriced: HashMap<Key, i64>,
    /// `(workspace, period, reason)` already returned with `first = true`.
    reported: HashSet<(String, String, &'static str)>,
    /// The newest period seen, to prune per-period state when a month passes.
    last_period: String,
}

impl Inner {
    fn view(&self, ws: &str, period: &str) -> i64 {
        let k = (ws.to_string(), period.to_string());
        let shared = self.shared.get(&k).copied().unwrap_or(0);
        let pending = self.pending.get(&k).copied().unwrap_or(0);
        let local = self.local.get(&k).map_or(0, |d| d.micros);
        let now = shared.saturating_add(pending).saturating_add(local);
        now.max(self.floor.get(&k).copied().unwrap_or(0))
    }

    fn stale_age(&self, now: f64) -> Option<f64> {
        self.shared_at.map(|t| (now - t).max(0.0))
    }

    fn prune(&mut self, period: &str) {
        if self.last_period.as_str() >= period {
            return;
        }
        // keep the current and the previous period (string order is time order for `YYYY-MM`)
        let prev = previous_period_key(period);
        self.floor.retain(|(_, p), _| p.as_str() >= prev.as_str());
        self.unpriced.retain(|(_, p), _| p.as_str() >= prev.as_str());
        self.reported.retain(|(_, p, _)| p.as_str() >= prev.as_str());
        self.last_period = period.to_string();
    }

    /// The newest period this book knows anything of for `ws` (a spend floor, a shared total, a pending or an
    /// unflushed charge), else the newest period it has seen; the empty period when none.
    fn newest_period(&self, ws: &str) -> Period {
        let mine = self
            .floor
            .keys()
            .chain(self.shared.keys())
            .chain(self.pending.keys())
            .chain(self.local.keys())
            .filter(|(w, _)| w == ws)
            .map(|(_, p)| p.as_str())
            .max();
        period_of_key(mine.unwrap_or(self.last_period.as_str()))
    }

    /// Rules 1-7 of the check; `first` is false here (the caller decides). `now` is `None` for a time that is not a
    /// finite number: the counters cannot be read for an unknown period, so the answer is the fail mode over the
    /// newest period the book knows for the workspace (a known exhaustion there still blocks; `stale_s` is null).
    fn evaluate(&self, ws: &str, now: Option<f64>) -> Verdict {
        let p = match now {
            Some(t) => period_of(t),
            None => self.newest_period(ws),
        };
        let spent = if p.key.is_empty() { 0 } else { self.view(ws, &p.key) };
        let stale_s = now.and_then(|t| self.stale_age(t));
        if !self.loaded {
            let (action, reason) = fail_answer(self.fail);
            return verdict(action, reason, ws, &p, spent, 0, stale_s);
        }
        let stale = now.is_none() || stale_s.is_none_or(|age| age > STALE_S);
        let own = match self.defs.get(ws) {
            None => verdict(Action::Allow, "no_budget", ws, &p, spent, 0, stale_s),
            Some(def) => {
                let (action, reason) = decide(def, spent, stale, self.fail);
                verdict(action, reason, ws, &p, spent, def.limit_micros, stale_s)
            }
        };
        self.department_rung(own, ws, &p, stale, stale_s)
    }

    /// The department rung: the workspace's own verdict stands when it blocks or is unavailable; otherwise a
    /// department of the workspace whose spend (the sum of its workspaces') reached its limit refuses (enforce
    /// block: action `block`) or warns, with reason `department_budget_exceeded`. Counters too old to judge a
    /// warn-only department are not acted on, except that fail closed answers `budget_unavailable` for a workspace
    /// with no budget of its own (the same setting as workspace budgets). A blocking department wins.
    fn department_rung(&self, own: Verdict, ws: &str, p: &Period, stale: bool, stale_s: Option<f64>) -> Verdict {
        if matches!(own.action, Action::Block | Action::Unavailable) || p.key.is_empty() {
            return own;
        }
        let mut best: Option<Verdict> = None;
        let mut unavailable = false;
        for d in self.depts.iter().filter(|d| d.members.iter().any(|m| m == ws)) {
            let spent = self.department_spent(d, &p.key);
            if spent < d.def.limit_micros {
                continue;
            }
            if d.def.enforce == Enforce::Block {
                return verdict(Action::Block, DEPT_REASON, ws, p, spent, d.def.limit_micros, stale_s);
            }
            if stale {
                unavailable |= self.fail == FailMode::Closed;
                continue;
            }
            if best.as_ref().is_none_or(|b| spent > b.spent_micros) {
                best = Some(verdict(Action::Warn, DEPT_REASON, ws, p, spent, d.def.limit_micros, stale_s));
            }
        }
        if unavailable && own.reason == "no_budget" {
            return verdict(Action::Unavailable, "budget_unavailable", ws, p, own.spent_micros, 0, stale_s);
        }
        match best {
            Some(b) if matches!(own.reason, "no_budget" | "within" | "budget_warning") => b,
            _ => own,
        }
    }

    /// A department's spend for the period: the sum of its workspaces' views (each at least its floor).
    fn department_spent(&self, d: &DeptDef, period: &str) -> i64 {
        d.members.iter().fold(0_i64, |a, m| a.saturating_add(self.view(m, period)))
    }
}

/// Rule 4: what the check answers when the counters cannot be read.
fn fail_answer(fail: FailMode) -> (Action, &'static str) {
    match fail {
        FailMode::Open => (Action::Allow, "budget_unknown"),
        FailMode::Closed => (Action::Unavailable, "budget_unavailable"),
    }
}

/// The status' forecast: a blocked workspace cannot spend more this period, so its forecast is its spend; otherwise
/// the linear run-rate ([`forecast_of`]); `None` without a time.
fn forecast_for(v: &Verdict, now: Option<f64>) -> Option<i64> {
    if v.action == Action::Block {
        return Some(v.spent_micros.max(0));
    }
    now.and_then(|t| forecast_of(v.spent_micros, t).ok())
}

fn previous_period_key(key: &str) -> String {
    let y: i64 = key.get(0..4).and_then(|s| s.parse().ok()).unwrap_or(0);
    let m: i64 = key.get(5..7).and_then(|s| s.parse().ok()).unwrap_or(1);
    if m <= 1 {
        format!("{:04}-12", y - 1)
    } else {
        format!("{y:04}-{:02}", m - 1)
    }
}

/// Rules 3-7 for a workspace with a budget.
fn decide(def: &BudgetDef, spent: i64, stale: bool, fail: FailMode) -> (Action, &'static str) {
    let reached = spent >= def.limit_micros;
    if def.enforce == Enforce::Block && reached {
        return (Action::Block, "budget_exhausted");
    }
    if stale {
        return fail_answer(fail);
    }
    if reached {
        return (Action::Warn, "budget_exceeded");
    }
    // spent ≥ warn_pct % of limit, in integers: spent * 100 ≥ limit * warn_pct
    if def.warn_pct < 100 && i128::from(spent) * 100 >= i128::from(def.limit_micros) * i128::from(def.warn_pct) {
        return (Action::Warn, "budget_warning");
    }
    (Action::Allow, "within")
}

fn verdict(action: Action, reason: &'static str, ws: &str, p: &Period, spent: i64, limit: i64, stale_s: Option<f64>) -> Verdict {
    Verdict {
        action,
        reason,
        workspace: ws.to_string(),
        period: p.key.clone(),
        spent_micros: spent,
        limit_micros: limit,
        pct: if limit > 0 { spent as f64 * 100.0 / limit as f64 } else { 0.0 },
        resets_at_s: p.end_s,
        stale_s,
        first: false,
    }
}

/// Usage priced into micro-dollars (rounded, never negative, never overflowing).
fn to_micros(usd: f64) -> i64 {
    if !usd.is_finite() || usd <= 0.0 {
        return 0;
    }
    let m = (usd * 1e6).round();
    if m >= i64::MAX as f64 {
        i64::MAX
    } else {
        m as i64
    }
}

fn valid_period_key(p: &str) -> bool {
    let b = p.as_bytes();
    b.len() == 7 && b[4] == b'-' && b[..4].iter().chain(&b[5..]).all(u8::is_ascii_digit) && matches!(&p[5..], "01" | "02" | "03" | "04" | "05" | "06" | "07" | "08" | "09" | "10" | "11" | "12")
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DeltaIn {
    workspace: String,
    period: String,
    micros: i64,
    #[serde(default)]
    requests: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TotalIn {
    workspace: String,
    period: String,
    micros: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SharedIn {
    #[serde(default)]
    periods: Vec<String>,
    #[serde(default)]
    totals: Vec<TotalIn>,
}

/// One replica's budget state: budgets, fail mode, prices, the shared totals and their read time, the unflushed
/// deltas, the spend floors (sticky exhaustion) and what was already reported. `Send + Sync` behind one `Mutex`.
pub struct BudgetBook {
    inner: Mutex<Inner>,
}

impl Default for BudgetBook {
    fn default() -> Self {
        Self::new()
    }
}

impl BudgetBook {
    /// An empty book: never loaded (every check answers the default fail mode, allow / `budget_unknown`, until the
    /// first successful [`BudgetBook::load`]), the bundled price table, never synced.
    pub fn new() -> Self {
        BudgetBook {
            inner: Mutex::new(Inner {
                defs: HashMap::new(),
                depts: Vec::new(),
                loaded: false,
                fail: FailMode::Open,
                prices: Prices::from_json(BUNDLED_PRICES).unwrap_or_default(),
                shared: HashMap::new(),
                shared_at: None,
                local: BTreeMap::new(),
                pending: HashMap::new(),
                absorbed: HashMap::new(),
                floor: HashMap::new(),
                unpriced: HashMap::new(),
                reported: HashSet::new(),
                last_period: String::new(),
            }),
        }
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Replaces the budgets and the fail mode atomically; returns the number of budgets. An invalid document or
    /// entry (unknown field, limit ≤ 0 or above the maximum, `warn_pct` out of range, a duplicate workspace) rejects
    /// the whole load and the previous set stays. Errors are fixed strings (an entry index, a line and column; never
    /// the input).
    pub fn load(&self, json: &str) -> Result<usize, String> {
        // serde's own message can quote the input (an unknown field or variant); only its position is kept.
        let doc: BookIn = serde_json::from_str(json)
            .map_err(|e| format!("invalid budget set at line {} column {}", e.line(), e.column()))?;
        let mut defs = HashMap::with_capacity(doc.budgets.len());
        for (i, d) in doc.budgets.into_iter().enumerate() {
            let def = d.validate().map_err(|e| format!("budgets[{i}]: {e}"))?;
            if defs.contains_key(&def.workspace) {
                return Err(format!("budgets[{i}]: duplicate workspace"));
            }
            defs.insert(def.workspace.clone(), def);
        }
        let n = defs.len();
        let mut depts: Vec<DeptDef> = Vec::with_capacity(doc.department_budgets.len());
        for (i, d) in doc.department_budgets.into_iter().enumerate() {
            let id = d.department.clone();
            let def = DefIn { workspace: d.department, limit_usd: d.limit_usd, warn_pct: d.warn_pct, enforce: d.enforce }
                .validate()
                .map_err(|e| format!("department_budgets[{i}]: {e}"))?;
            if depts.iter().any(|x| x.def.workspace == id) {
                return Err(format!("department_budgets[{i}]: duplicate department"));
            }
            if d.workspaces.iter().any(|w| w.is_empty() || w.len() > MAX_WORKSPACE_LEN) {
                return Err(format!("department_budgets[{i}]: invalid workspace id"));
            }
            depts.push(DeptDef { def, members: d.workspaces });
        }
        let mut g = self.lock();
        g.defs = defs;
        g.depts = depts;
        g.loaded = true;
        g.fail = doc.fail;
        Ok(n)
    }

    /// Replaces the price table (`cost::Prices::from_json`; the dashboard's `spend.prices_json()`).
    pub fn set_prices(&self, json: &str) -> Result<(), String> {
        // Prices::from_json names the model it could not read; the book's errors are fixed strings.
        let p = Prices::from_json(json).map_err(|_| "invalid price table".to_string())?;
        self.lock().prices = p;
        Ok(())
    }

    /// Prices one reply's usage (Anthropic or OpenAI shape) for `model` and adds it to the unflushed delta of
    /// `(workspace, period_of(now))`; returns the micro-dollars charged. A model the table cannot price is charged at
    /// the table's default price and counted unpriced. A `now` that is not a finite number is an error (nothing is
    /// charged: there is no period to charge).
    pub fn charge(&self, workspace: &str, model: &str, usage_json: &str, now: f64) -> Result<i64, String> {
        self.charge_family(workspace, model, "", usage_json, now)
    }

    /// [`BudgetBook::charge`] for a usage object of a known family (RA32): `family` is `anthropic`, `openai_chat`,
    /// `openai_responses`, or empty to detect the shape (`cost::UsageRow::from_usage`). Another family is an error
    /// (nothing is charged).
    pub fn charge_family(&self, workspace: &str, model: &str, family: &str, usage_json: &str, now: f64) -> Result<i64, String> {
        if workspace.is_empty() || workspace.len() > MAX_WORKSPACE_LEN {
            return Err("invalid workspace id".into());
        }
        let family = if family.is_empty() {
            None
        } else {
            Some(cc_shape::Family::parse(family).ok_or_else(|| "invalid family".to_string())?)
        };
        let now = finite_now(now).ok_or(INVALID_TIME)?;
        let usage: Value = serde_json::from_str(usage_json).map_err(|_| "invalid usage JSON".to_string())?;
        if !usage.is_object() {
            return Err("usage must be an object".into());
        }
        let row = family.map_or_else(|| UsageRow::from_usage(&usage), |f| UsageRow::from_usage_family(f, &usage));
        let p = period_of(now);
        let mut g = self.lock();
        g.prune(&p.key);
        let micros = to_micros(g.prices.cost(model, &row));
        let unpriced = g.prices.lookup(model).is_none();
        let k = (workspace.to_string(), p.key);
        if unpriced {
            let n = g.unpriced.entry(k.clone()).or_insert(0);
            *n = n.saturating_add(1);
        }
        g.local.entry(k).or_default().add(micros, 1);
        Ok(micros)
    }

    /// Empties the unflushed deltas for a flush: `[{workspace, period, micros, requests}]`, sorted. They stay
    /// counted in checks until [`BudgetBook::set_shared`] (the read after the flush) or
    /// [`BudgetBook::restore_deltas`] (the flush failed).
    pub fn take_deltas(&self) -> String {
        let mut g = self.lock();
        let local = std::mem::take(&mut g.local);
        g.absorbed.clear();
        let mut out = Vec::with_capacity(local.len());
        for ((ws, period), d) in local {
            let e = g.pending.entry((ws.clone(), period.clone())).or_insert(0);
            *e = e.saturating_add(d.micros);
            out.push(json!({"workspace": ws, "period": period, "micros": d.micros, "requests": d.requests}));
        }
        Value::Array(out).to_string()
    }

    /// Puts deltas back after a failed flush (nothing is lost while the replica lives): adds them to the unflushed
    /// deltas and forgets what was pending. When a `set_shared` from the failed transaction already absorbed them,
    /// they are taken back out of the shared totals, so a commit failing after the read never double counts.
    pub fn restore_deltas(&self, json: &str) -> Result<(), String> {
        let rows: Vec<DeltaIn> = serde_json::from_str(json).map_err(|_| "invalid deltas".to_string())?;
        for r in &rows {
            if r.workspace.is_empty() || r.workspace.len() > MAX_WORKSPACE_LEN || !valid_period_key(&r.period) {
                return Err("invalid deltas".into());
            }
            if r.micros < 0 || r.requests < 0 {
                return Err("negative delta".into());
            }
        }
        let mut g = self.lock();
        g.pending.clear();
        for r in &rows {
            let k = (r.workspace.clone(), r.period.clone());
            let Some(a) = g.absorbed.get_mut(&k) else { continue };
            let back = r.micros.min(*a);
            *a -= back;
            if let Some(s) = g.shared.get_mut(&k) {
                *s = s.saturating_sub(back).max(0);
            }
        }
        for r in rows {
            g.local.entry((r.workspace, r.period)).or_default().add(r.micros, r.requests);
        }
        Ok(())
    }

    /// Replaces the shared totals with a read `{"periods": [...], "totals": [{workspace, period, micros}]}` (the
    /// read that follows the flush in the same transaction, so it includes the pending deltas) and stamps the read
    /// time. A (workspace, period) with no row reads as 0. A `now` that is not a finite number is an error (a read
    /// with no time cannot be judged fresh); the previous totals stay.
    pub fn set_shared(&self, json: &str, now: f64) -> Result<(), String> {
        let now = finite_now(now).ok_or(INVALID_TIME)?;
        let doc: SharedIn = serde_json::from_str(json).map_err(|_| "invalid shared totals".to_string())?;
        if doc.periods.iter().any(|p| !valid_period_key(p)) {
            return Err("invalid shared totals".into());
        }
        let mut shared: HashMap<Key, i64> = HashMap::with_capacity(doc.totals.len());
        for t in doc.totals {
            if t.workspace.is_empty() || t.workspace.len() > MAX_WORKSPACE_LEN || !valid_period_key(&t.period) || t.micros < 0 {
                return Err("invalid shared totals".into());
            }
            let e = shared.entry((t.workspace, t.period)).or_insert(0);
            *e = e.saturating_add(t.micros);
        }
        let mut g = self.lock();
        g.shared = shared;
        g.shared_at = Some(now);
        let pending = std::mem::take(&mut g.pending);
        for (k, m) in pending {
            let a = g.absorbed.entry(k).or_insert(0);
            *a = a.saturating_add(m);
        }
        Ok(())
    }

    /// The check (spec §5.2 rules 1-7); sets `first` the first time a reported reason is returned for the
    /// (workspace, period), and remembers the spend seen so known exhaustion stays sticky. Before the first load it
    /// answers the fail mode; for a `now` that is not a finite number, the fail mode over the newest period the book
    /// knows for the workspace (a known exhaustion keeps blocking), never an empty 1970-01.
    pub fn check(&self, workspace: &str, now: f64) -> Verdict {
        let now = finite_now(now);
        let mut g = self.lock();
        let mut v = g.evaluate(workspace, now);
        if now.is_some() {
            g.prune(&v.period);
        }
        let in_dept = g.depts.iter().any(|d| d.members.iter().any(|m| m == workspace));
        let budgeted = g.defs.contains_key(workspace) || in_dept;
        if budgeted && !v.period.is_empty() {
            // known spend never goes down: the workspace's own and its departments' (a department's exhaustion
            // stays sticky when a later read dips)
            let mut ids: Vec<String> = vec![workspace.to_string()];
            for d in g.depts.iter().filter(|d| d.members.iter().any(|m| m == workspace)) {
                ids.extend(d.members.iter().cloned());
            }
            for id in ids {
                let seen = g.view(&id, &v.period);
                let f = g.floor.entry((id, v.period.clone())).or_insert(0);
                *f = (*f).max(seen);
            }
        }
        if (budgeted || !g.loaded) && REPORTED_ONCE.contains(&v.reason) {
            v.first = g.reported.insert((workspace.to_string(), v.period.clone(), v.reason));
        }
        v
    }

    /// The verdict numbers for pages, plus `forecast_micros` (the spend when blocked, null without a finite time),
    /// `unpriced_requests`, `unflushed_micros`, `enforce` and `warn_pct` (null without a budget); no side effect
    /// (`first` is always false). Answers like [`BudgetBook::check`] before a load or without a finite time.
    pub fn status(&self, workspace: &str, now: f64) -> String {
        let now = finite_now(now);
        let g = self.lock();
        let v = g.evaluate(workspace, now);
        let k = (workspace.to_string(), v.period.clone());
        let unflushed = g
            .local
            .get(&k)
            .map_or(0, |d| d.micros)
            .saturating_add(g.pending.get(&k).copied().unwrap_or(0));
        let def = g.defs.get(workspace);
        let mut out = verdict_value(&v);
        out["forecast_micros"] = json!(forecast_for(&v, now));
        out["unpriced_requests"] = json!(g.unpriced.get(&k).copied().unwrap_or(0));
        out["unflushed_micros"] = json!(unflushed);
        out["enforce"] = json!(def.map(|d| d.enforce));
        out["warn_pct"] = json!(def.map(|d| d.warn_pct));
        out.to_string()
    }
}

fn verdict_value(v: &Verdict) -> Value {
    serde_json::to_value(v).unwrap_or(Value::Null)
}

/// A verdict as JSON text.
pub fn verdict_json(v: &Verdict) -> String {
    verdict_value(v).to_string()
}

/// Every verdict reason, the closed set [`verdict_from_json`] accepts.
const REASONS: [&str; 8] = [
    "no_budget",
    "within",
    "budget_warning",
    "budget_exceeded",
    "budget_exhausted",
    "budget_unknown",
    "budget_unavailable",
    DEPT_REASON,
];

/// Rebuilds a [`Verdict`] from [`verdict_json`] / [`BudgetBook::status`] output (extra status fields are ignored), so
/// bindings can call [`refusal_message`] with the JSON they handed out. `action` and `reason` must be from the closed
/// sets; numbers default to 0 when absent. Errors are fixed strings (the input is never echoed).
pub fn verdict_from_json(json: &str) -> Result<Verdict, String> {
    let bad = || "invalid verdict".to_string();
    let v: Value = serde_json::from_str(json).map_err(|_| bad())?;
    let o = v.as_object().ok_or_else(bad)?;
    let action = match o.get("action").and_then(Value::as_str) {
        Some("allow") => Action::Allow,
        Some("warn") => Action::Warn,
        Some("block") => Action::Block,
        Some("unavailable") => Action::Unavailable,
        _ => return Err(bad()),
    };
    let reason = o.get("reason").and_then(Value::as_str).and_then(|r| REASONS.iter().copied().find(|x| *x == r)).ok_or_else(bad)?;
    let text = |k: &str| -> Result<String, String> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(String::new()),
            Some(Value::String(s)) => Ok(s.chars().take(MAX_WORKSPACE_LEN).collect()),
            _ => Err(bad()),
        }
    };
    let int = |k: &str| -> Result<i64, String> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(0),
            Some(n) => n.as_i64().or_else(|| n.as_f64().filter(|f| f.is_finite()).map(|f| f.clamp(i64::MIN as f64, i64::MAX as f64) as i64)).ok_or_else(bad),
        }
    };
    let num = |k: &str| -> Result<Option<f64>, String> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(None),
            Some(n) => n.as_f64().filter(|f| f.is_finite()).map(Some).ok_or_else(bad),
        }
    };
    let period = text("period")?;
    if !period.is_empty() && !valid_period_key(&period) {
        return Err(bad());
    }
    Ok(Verdict {
        action,
        reason,
        workspace: text("workspace")?,
        period,
        spent_micros: int("spent_micros")?,
        limit_micros: int("limit_micros")?,
        pct: num("pct")?.unwrap_or(0.0),
        resets_at_s: num("resets_at_s")?.unwrap_or(0.0),
        stale_s: num("stale_s")?,
        first: o.get("first").and_then(Value::as_bool).unwrap_or(false),
    })
}

/// [`refusal_message`] for a verdict given as JSON (what the bindings' `budget_refusal_message` calls).
pub fn refusal_message_json(verdict_json: &str, workspace_name: &str) -> Result<String, String> {
    verdict_from_json(verdict_json).map(|v| refusal_message(&v, workspace_name))
}

/// Status for pages that have a total from the database but no book: `def_json` is one budget entry (as in
/// [`BudgetBook::load`]) or `null` for none. Same fields as [`BudgetBook::status`] (`unpriced_requests` and
/// `unflushed_micros` are 0); `stale` stands for "the total could not be read". A `now` that is not a finite number
/// counts as stale (the fail mode, or `budget_exhausted` when the total reaches a blocking limit) over the empty
/// period (`""`, times 0), with a null forecast.
pub fn status_of(def_json: &str, spent_micros: i64, now: f64, fail: FailMode, stale: bool) -> Result<String, String> {
    let now = finite_now(now);
    let raw: Value = serde_json::from_str(def_json).map_err(|_| "invalid budget".to_string())?;
    let spent = spent_micros.max(0);
    let p = now.map_or_else(|| period_of_key(""), period_of);
    let stale = stale || now.is_none();
    let (v, def) = if raw.is_null() {
        (verdict(Action::Allow, "no_budget", "", &p, spent, 0, None), None)
    } else {
        let d: DefIn = serde_json::from_value(raw).map_err(|_| "invalid budget".to_string())?;
        let def = d.validate()?;
        let (action, reason) = decide(&def, spent, stale, fail);
        let ws = def.workspace.clone();
        (verdict(action, reason, &ws, &p, spent, def.limit_micros, None), Some(def))
    };
    let mut out = verdict_value(&v);
    out["forecast_micros"] = json!(forecast_for(&v, now));
    out["unpriced_requests"] = json!(0);
    out["unflushed_micros"] = json!(0);
    out["enforce"] = json!(def.as_ref().map(|d| d.enforce));
    out["warn_pct"] = json!(def.as_ref().map(|d| d.warn_pct));
    Ok(out.to_string())
}

/// The linear run-rate to the end of `now`'s period: `spent × period_length / elapsed`, elapsed at least one hour.
/// An error for a `now` that is not a finite number. (A status' forecast is the spend when the workspace is blocked:
/// see [`BudgetBook::status`].)
pub fn forecast_of(spent_micros: i64, now: f64) -> Result<i64, String> {
    let now = finite_now(now).ok_or(INVALID_TIME)?;
    let p = period_of(now);
    let elapsed = (now - p.start_s).max(FORECAST_MIN_ELAPSED_S);
    let length = p.end_s - p.start_s;
    let f = spent_micros.max(0) as f64 * length / elapsed;
    Ok(if f >= i64::MAX as f64 { i64::MAX } else { (f.round() as i64).max(spent_micros.max(0)) })
}

/// `$50.03`: micro-dollars to dollars with 2 decimals (half up).
fn dollars(micros: i64) -> String {
    let cents = (i128::from(micros.max(0)) + 5_000) / 10_000;
    format!("${}.{:02}", cents / 100, cents % 100)
}

/// Invisible format characters (zero-width, bidi embeddings/overrides/isolates, BOM) that could disguise a name.
fn is_invisible(c: char) -> bool {
    matches!(c, '\u{00AD}' | '\u{061C}' | '\u{180E}' | '\u{200B}'..='\u{200F}' | '\u{202A}'..='\u{202E}' | '\u{2060}'..='\u{2069}' | '\u{FEFF}')
}

/// A host-held workspace name made safe to quote: control and invisible format characters, quotes and backslashes
/// dropped, at most 80 characters.
fn safe_name(name: &str) -> String {
    let s: String = name.chars().filter(|c| !c.is_control() && !is_invisible(*c) && *c != '"' && *c != '\\').take(80).collect();
    let s = s.trim().to_string();
    if s.is_empty() {
        "(unnamed)".into()
    } else {
        s
    }
}

/// `2026-11-01 00:00 UTC`.
fn utc_minute(t: f64) -> String {
    let secs = clamp_now(t).floor() as i64;
    let (y, m, d) = civil_from_days(secs.div_euclid(86_400));
    let rem = secs.rem_euclid(86_400);
    format!("{y:04}-{m:02}-{d:02} {:02}:{:02} UTC", rem / 3600, (rem % 3600) / 60)
}

/// The message a client (or a toast) sees for a verdict (spec §6.3 wording), built from ids and numbers only plus
/// the workspace name the host holds (sanitized); nothing from the request is echoed.
pub fn refusal_message(v: &Verdict, workspace_name: &str) -> String {
    let name = safe_name(workspace_name);
    let spent = dollars(v.spent_micros);
    let limit = dollars(v.limit_micros);
    let reset = utc_minute(v.resets_at_s);
    match v.reason {
        "budget_exhausted" => format!(
            "AgentQila: budget_exhausted — workspace \"{name}\" has spent {spent} of its {limit} budget for {}; \
             it resets {reset}. An org admin can raise it in Account › Cost.",
            v.period
        ),
        DEPT_REASON if v.action == Action::Block => format!(
            "AgentQila: department_budget_exceeded — the department budget that covers workspace \"{name}\" \
             is spent ({spent} of {limit} for {}); it resets {reset}. An org admin can raise it in Account › Cost.",
            v.period
        ),
        DEPT_REASON => format!(
            "AgentQila: department_budget_exceeded — the department budget that covers workspace \"{name}\" \
             has spent {spent} of its {limit} for {} ({:.0}%); this budget warns only. It resets {reset}.",
            v.period, v.pct
        ),
        "budget_unavailable" => format!(
            "AgentQila: budget_unavailable — the spend counters for workspace \"{name}\" cannot be read right \
             now and this organization fails closed; retry in a few seconds."
        ),
        "budget_unknown" => format!(
            "AgentQila: budget_unknown — the spend counters for workspace \"{name}\" cannot be read right now; \
             requests are forwarded and recorded."
        ),
        "budget_exceeded" => format!(
            "AgentQila: budget_exceeded — workspace \"{name}\" has spent {spent} of its {limit} budget for {} \
             ({:.0}%); this budget warns only. It resets {reset}.",
            v.period, v.pct
        ),
        "budget_warning" => format!(
            "AgentQila: budget_warning — workspace \"{name}\" has spent {spent} of its {limit} budget for {} \
             ({:.0}%). It resets {reset}.",
            v.period, v.pct
        ),
        "within" => format!(
            "AgentQila: workspace \"{name}\" has spent {spent} of its {limit} budget for {}.",
            v.period
        ),
        _ => format!("AgentQila: workspace \"{name}\" has no budget."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn days_from_civil_inverts_civil_from_days() {
        for z in [-800_000_i64, -1, 0, 1, 59, 10_957, 20_000, 2_932_896] {
            let (y, m, d) = civil_from_days(z);
            assert_eq!(days_from_civil(y, m, d), z);
        }
    }

    #[test]
    fn previous_period_wraps_the_year() {
        assert_eq!(previous_period_key("2027-01"), "2026-12");
        assert_eq!(previous_period_key("2026-10"), "2026-09");
    }

    #[test]
    fn dollars_round_half_up() {
        assert_eq!(dollars(50_030_000), "$50.03");
        assert_eq!(dollars(4_999), "$0.00");
        assert_eq!(dollars(5_000), "$0.01");
        assert_eq!(dollars(-5), "$0.00");
    }

    // --- the department rung ---

    const NOW: f64 = 1_791_779_400.0; // 2026-10-12 04:30 UTC

    fn dept_book(enforce: &str, fail: &str, ws_budgets: &str) -> BudgetBook {
        let b = BudgetBook::new();
        let doc = format!(
            r#"{{"fail": "{fail}", "budgets": [{ws_budgets}],
                "department_budgets": [{{"department": "dep_a", "limit_usd": "10.00", "warn_pct": 80,
                                         "enforce": "{enforce}", "workspaces": ["w1", "w2"]}}]}}"#
        );
        b.load(&doc).unwrap();
        b
    }

    fn shared(b: &BudgetBook, w1: i64, w2: i64) {
        let doc = format!(
            r#"{{"periods": ["2026-10"], "totals": [{{"workspace": "w1", "period": "2026-10", "micros": {w1}}},
                                                     {{"workspace": "w2", "period": "2026-10", "micros": {w2}}}]}}"#
        );
        b.set_shared(&doc, NOW).unwrap();
    }

    #[test]
    fn department_spend_is_the_sum_of_its_workspaces_and_blocks_at_the_limit() {
        let b = dept_book("block", "open", "");
        shared(&b, 4_000_000, 5_000_000);
        let v = b.check("w1", NOW);
        assert_eq!((v.action, v.reason), (Action::Allow, "no_budget"));
        shared(&b, 4_000_000, 6_000_000);
        for ws in ["w1", "w2"] {
            let v = b.check(ws, NOW);
            assert_eq!((v.action, v.reason), (Action::Block, DEPT_REASON));
            assert_eq!((v.spent_micros, v.limit_micros), (10_000_000, 10_000_000));
        }
        // a workspace outside the department is untouched
        let v = b.check("w3", NOW);
        assert_eq!((v.action, v.reason), (Action::Allow, "no_budget"));
        let msg = refusal_message(&b.check("w1", NOW), "Alpha");
        assert!(msg.contains("department_budget_exceeded") && msg.contains("Alpha"), "{msg}");
    }

    #[test]
    fn a_warn_department_warns_and_never_refuses() {
        let b = dept_book("warn", "open", "");
        shared(&b, 7_000_000, 5_000_000);
        let v = b.check("w2", NOW);
        assert_eq!((v.action, v.reason, v.first), (Action::Warn, DEPT_REASON, true));
        assert!(!b.check("w2", NOW).first, "reported once per period");
        assert!(refusal_message(&v, "B").contains("warns only"));
    }

    #[test]
    fn workspace_block_wins_and_a_department_block_wins_over_a_workspace_warning() {
        let own = r#"{"workspace": "w1", "limit_usd": "1.00", "enforce": "block"}"#;
        let b = dept_book("block", "open", own);
        shared(&b, 2_000_000, 0);
        assert_eq!(b.check("w1", NOW).reason, "budget_exhausted");
        let b = dept_book("block", "open", own);
        shared(&b, 500_000, 9_500_000);
        let v = b.check("w1", NOW);
        assert_eq!((v.action, v.reason), (Action::Block, DEPT_REASON));
        let warn_own = r#"{"workspace": "w1", "limit_usd": "100.00", "warn_pct": 5, "enforce": "warn"}"#;
        let b = dept_book("block", "open", warn_own);
        shared(&b, 500_000, 9_500_000);
        assert_eq!(b.check("w1", NOW).reason, DEPT_REASON);
    }

    #[test]
    fn stale_counters_follow_the_fail_mode_but_known_department_exhaustion_is_sticky() {
        let b = dept_book("block", "closed", "");
        assert_eq!(b.check("w1", NOW).reason, "no_budget");
        shared(&b, 10_000_000, 0);
        assert_eq!(b.check("w1", NOW).reason, DEPT_REASON);
        // the read goes stale: still blocked
        let v = b.check("w2", NOW + 10_000.0);
        assert_eq!((v.action, v.reason), (Action::Block, DEPT_REASON));
        // a warn department, stale counters, fail closed: unavailable for a workspace with no budget of its own
        let b = dept_book("warn", "closed", "");
        shared(&b, 10_000_000, 0);
        let v = b.check("w1", NOW + 10_000.0);
        assert_eq!((v.action, v.reason), (Action::Unavailable, "budget_unavailable"));
        let b = dept_book("warn", "open", "");
        shared(&b, 10_000_000, 0);
        assert_eq!(b.check("w1", NOW + 10_000.0).action, Action::Allow);
    }

    #[test]
    fn local_charges_count_toward_the_department_and_a_new_period_starts_at_zero() {
        let b = dept_book("block", "open", "");
        shared(&b, 0, 0);
        let usage = r#"{"input_tokens": 1000000, "output_tokens": 0}"#;
        b.charge("w2", "claude-opus-5-5", usage, NOW).unwrap();
        b.charge("w1", "claude-opus-5-5", usage, NOW).unwrap();
        assert!(b.check("w1", NOW).spent_micros > 0);
        let nov = 1_793_491_200.0 + 3_600.0;
        b.set_shared(r#"{"periods": ["2026-11"], "totals": []}"#, nov).unwrap();
        assert_eq!(b.check("w1", nov).reason, "no_budget");
    }

    #[test]
    fn invalid_department_budgets_are_refused_and_the_previous_set_stays() {
        let b = dept_book("block", "open", "");
        assert!(b.load(r#"{"department_budgets": [{"department": "d", "limit_usd": "0"}]}"#).is_err());
        assert!(b
            .load(r#"{"department_budgets": [{"department": "d", "limit_usd": "1"}, {"department": "d", "limit_usd": "2"}]}"#)
            .is_err());
        shared(&b, 10_000_000, 0);
        assert_eq!(b.check("w1", NOW).reason, DEPT_REASON);
        assert_eq!(verdict_from_json(&verdict_json(&b.check("w1", NOW))).unwrap().reason, DEPT_REASON);
    }
}
