//! Node.js binding of the workspace budget book (`cc_rules::budget`, slice 4 spec §5.6): glue only. JSON text crosses
//! the boundary and every decision is made in Rust; `sdk/nodejs/rules.js` (`BudgetBook`) turns the text into objects
//! and never throws.
//!
//! The same surface as the Python binding (`crates/cc-python/src/rules.rs`, `PyBudgetBook`): a panic answers
//! `engine_error` and poisons the book, so every later call answers `engine_error` too (text methods return
//! `{"ok": false, "error": "engine_error"}`, the others throw `Error("engine_error")`) and the host falls to its fail
//! mode instead of trusting state a panic may have left half-updated. An invalid input throws the book's fixed message
//! (never `engine_error`).
use napi::{Error, Result, Status};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};

/// What every budget call answers on a panic, and every later call on a poisoned book.
const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;
/// Token for `BudgetBook.armTestPanic` (tests only; the same token as the Python binding's).
const TEST_PANIC_TOKEN: &str = "cc-rules: panic on the next budget book call (tests only)";

/// Runs `f` with panics caught: `None` on a panic.
fn caught<T>(f: impl FnOnce() -> T) -> Option<T> {
    catch_unwind(AssertUnwindSafe(f)).ok()
}

fn engine_error() -> Error {
    Error::new(Status::GenericFailure, "engine_error".to_string())
}

fn invalid(msg: impl Into<String>) -> Error {
    Error::new(Status::InvalidArg, msg.into())
}

/// One replica's budget book (`cc_rules::BudgetBook`), exported as `BudgetBook`.
#[napi(js_name = "BudgetBook")]
pub struct NodeBudgetBook {
    inner: cc_rules::BudgetBook,
    poisoned: AtomicBool,
    test_panic: AtomicBool,
}

impl NodeBudgetBook {
    /// One book call: `None` when the book is poisoned or `f` panics (which poisons it).
    fn call<T>(&self, f: impl FnOnce(&cc_rules::BudgetBook) -> T) -> Option<T> {
        if self.poisoned.load(Ordering::SeqCst) {
            return None;
        }
        let out = caught(|| {
            if self.test_panic.swap(false, Ordering::SeqCst) {
                panic!("cc-rules: test panic inside the budget book");
            }
            f(&self.inner)
        });
        if out.is_none() {
            self.poisoned.store(true, Ordering::SeqCst);
        }
        out
    }

    /// A text call: `engine_error` JSON on a panic or a poisoned book.
    fn text(&self, f: impl FnOnce(&cc_rules::BudgetBook) -> String) -> String {
        self.call(f).unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// A fallible call: throws the book's message on an error, `engine_error` on a panic or a poisoned book.
    fn fallible<T>(&self, f: impl FnOnce(&cc_rules::BudgetBook) -> std::result::Result<T, String>) -> Result<T> {
        match self.call(f) {
            None => Err(engine_error()),
            Some(r) => r.map_err(invalid),
        }
    }
}

#[napi]
impl NodeBudgetBook {
    /// An empty book: no budgets (every check allows), fail open, the bundled price table, never synced.
    #[napi(constructor)]
    #[allow(clippy::new_without_default)]
    pub fn new() -> Self {
        NodeBudgetBook { inner: cc_rules::BudgetBook::new(), poisoned: AtomicBool::new(false), test_panic: AtomicBool::new(false) }
    }

    /// Tests only: the next book call panics (and poisons the book). Needs the exact token.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(invalid("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// Replaces the budgets and fail mode (`{"version"?, "fail", "budgets": [...]}`); the number of budgets. Throws
    /// and changes nothing on any invalid entry.
    #[napi]
    pub fn load(&self, book_json: String) -> Result<u32> {
        self.fallible(|b| b.load(&book_json)).map(|n| u32::try_from(n).unwrap_or(u32::MAX))
    }

    /// Replaces the price table (`spend.prices_json()`). Throws on an invalid table.
    #[napi]
    pub fn set_prices(&self, prices_json: String) -> Result<()> {
        self.fallible(|b| b.set_prices(&prices_json))
    }

    /// Prices one reply's usage and adds it to `(workspace, period_of(now))`'s unflushed delta; the micro-dollars.
    #[napi]
    /// `family` (RA32): `anthropic`, `openai_chat`, `openai_responses`, or absent / empty to detect the usage shape.
    pub fn charge(&self, workspace: String, model: String, usage_json: String, now: f64, family: Option<String>) -> Result<i64> {
        self.fallible(|b| b.charge_family(&workspace, &model, family.as_deref().unwrap_or(""), &usage_json, now))
    }

    /// The unflushed deltas for a flush, JSON `[{workspace, period, micros, requests}]`.
    #[napi]
    pub fn take_deltas(&self) -> String {
        self.text(|b| b.take_deltas())
    }

    /// Puts deltas back after a failed flush. Throws on invalid deltas.
    #[napi]
    pub fn restore_deltas(&self, deltas_json: String) -> Result<()> {
        self.fallible(|b| b.restore_deltas(&deltas_json))
    }

    /// Replaces the shared totals with the read that follows a successful flush. Throws on an invalid read.
    #[napi]
    pub fn set_shared(&self, shared_json: String, now: f64) -> Result<()> {
        self.fallible(|b| b.set_shared(&shared_json, now))
    }

    /// The verdict for one request of `workspace`, JSON.
    #[napi]
    pub fn check(&self, workspace: String, now: f64) -> String {
        self.text(|b| cc_rules::budget::verdict_json(&b.check(&workspace, now)))
    }

    /// The status for pages (no side effect), JSON.
    #[napi]
    pub fn status(&self, workspace: String, now: f64) -> String {
        self.text(|b| b.status(&workspace, now))
    }
}

/// The budget period (UTC calendar month) containing `now`: JSON `{key, start_s, end_s}`; `engine_error` JSON on a
/// panic.
#[napi]
pub fn budget_period_of(now: f64) -> String {
    caught(|| serde_json::to_string(&cc_rules::budget::period_of(now)).unwrap_or_else(|_| ENGINE_ERROR.to_string()))
        .unwrap_or_else(|| ENGINE_ERROR.to_string())
}

/// Status for pages from a database total: `defJson` is one budget entry or `"null"`, `fail` is `"open"` or
/// `"closed"`. Throws on an invalid entry or fail mode; `engine_error` JSON on a panic.
#[napi]
pub fn budget_status_of(def_json: String, spent_micros: i64, now: f64, fail: String, stale: bool) -> Result<String> {
    let fail = match fail.as_str() {
        "open" => cc_rules::budget::FailMode::Open,
        "closed" => cc_rules::budget::FailMode::Closed,
        _ => return Err(invalid("invalid fail mode")),
    };
    match caught(|| cc_rules::budget::status_of(&def_json, spent_micros, now, fail, stale)) {
        None => Ok(ENGINE_ERROR.to_string()),
        Some(r) => r.map_err(invalid),
    }
}

/// The linear run-rate forecast to the end of `now`'s period, micro-dollars. Throws `invalid time` for a `now` that
/// is not a finite number, `engine_error` on a panic.
#[napi]
pub fn budget_forecast_of(spent_micros: i64, now: f64) -> Result<i64> {
    match caught(|| cc_rules::budget::forecast_of(spent_micros, now)) {
        None => Err(engine_error()),
        Some(r) => r.map_err(invalid),
    }
}

/// The client-facing message for a verdict (JSON from `check` or `status`) and the workspace's display name. Throws
/// `invalid verdict` on a verdict that does not parse, `engine_error` on a panic.
#[napi]
pub fn budget_refusal_message(verdict_json: String, workspace_name: String) -> Result<String> {
    match caught(|| cc_rules::budget::refusal_message_json(&verdict_json, &workspace_name)) {
        None => Err(engine_error()),
        Some(r) => r.map_err(invalid),
    }
}

/// A decimal dollar amount (`"500.00"`, at most 2 decimals, 0 < amount ≤ $10,000,000) as micro-dollars. Throws a
/// fixed message (the input is never echoed); `engine_error` on a panic.
#[napi]
pub fn budget_usd_to_micros(usd: String) -> Result<i64> {
    match caught(|| cc_rules::budget::usd_to_micros(&usd)) {
        None => Err(engine_error()),
        Some(r) => r.map_err(invalid),
    }
}
