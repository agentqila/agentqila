//! Workspace budgets (slice 4, spec §5): the B-fixtures (tests/budget/B*.json, also replayed by the Python and Node
//! bindings through tests/conformance/run.mjs and python/tests/test_budget_core.py), one test per rule, a property
//! test and a fuzz test.
//!
//! Fixture format: `{name, book, prices?, steps: [{call, args, expect?, expect_error?}]}`. `prices` is set, then
//! `book` loaded, before the steps. Calls and their args (JSON-valued args are passed to the binding as JSON text):
//! `load {book}` → count; `set_prices {prices}` → null; `charge {workspace, model, usage, now}` → micros;
//! `take_deltas {}` → list; `restore_deltas {deltas}` → null; `set_shared {shared, now}` → null;
//! `check {workspace, now}` → verdict; `status {workspace, now}` → status; `forecast_of {spent_micros, now}` → micros;
//! `period_of {now}` → period; `status_of {def, spent_micros, now, fail, stale}` → status.
//! `book: null` leaves the book never loaded. JSON has no NaN or infinity: a `now` given as the string `"NaN"`,
//! `"Infinity"` or `"-Infinity"` is passed to the binding as that number (a missing `now` is 0).
use cc_rules::budget::{self, Action, BudgetBook, FailMode, Verdict};
use serde_json::{json, Value};
use std::path::PathBuf;

const T: f64 = 1_791_779_400.0; // 2026-10-12 04:30 UTC
const OCT1: f64 = 1_790_812_800.0;
const NOV1: f64 = 1_793_491_200.0;
const JAN1: f64 = 1_798_761_600.0;

const PRICES: &str = r#"{"models": [["claude-opus-5-5", {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0}],
                                   ["gpt-4o", {"input": 2.5, "output": 10.0, "cached_input": 1.25}]],
                        "default": {"input": 3.0, "output": 15.0, "cached_input": 0.3}}"#;
const OPUS_4USD: &str = r#"{"input_tokens": 1000000, "output_tokens": 0}"#;

fn fixtures() -> Vec<(String, Value)> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("budget");
    let mut paths: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|p| {
            let name = p.file_name().unwrap().to_string_lossy().into_owned();
            (name, serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap())
        })
        .collect()
}

/// The matcher of tests/conformance.rs (every runner implements it identically).
fn check(want: &Value, got: &Value, path: &str, errs: &mut Vec<String>) {
    let mut fail = |why: String| errs.push(format!("{path}: {why}"));
    if let Some(o) = want.as_object() {
        if let Some(p) = o.get("$prefix") {
            let p = p.as_str().unwrap_or("");
            if !got.as_str().is_some_and(|g| g.starts_with(p)) {
                fail(format!("want a string starting with {p:?}, got {got}"));
            }
            return;
        }
        if let Some(n) = o.get("$gt").and_then(Value::as_f64) {
            if !got.as_f64().is_some_and(|g| g > n) {
                fail(format!("want > {n}, got {got}"));
            }
            return;
        }
        if let Some(n) = o.get("$gte").and_then(Value::as_f64) {
            if !got.as_f64().is_some_and(|g| g >= n) {
                fail(format!("want >= {n}, got {got}"));
            }
            return;
        }
        if let Some(m) = o.get("$contains") {
            let hit = got.as_array().is_some_and(|a| {
                a.iter().any(|g| {
                    let mut e = Vec::new();
                    check(m, g, path, &mut e);
                    e.is_empty()
                })
            });
            if !hit {
                fail(format!("no element matches {m}; got {got}"));
            }
            return;
        }
        if o.contains_key("$absent") {
            if !got.is_null() {
                fail(format!("want absent, got {got}"));
            }
            return;
        }
        let Some(g) = got.as_object() else {
            fail(format!("want an object, got {got}"));
            return;
        };
        for (k, w) in o {
            check(w, g.get(k).unwrap_or(&Value::Null), &format!("{path}.{k}"), errs);
        }
        return;
    }
    if let Some(a) = want.as_array() {
        match got.as_array() {
            Some(g) if g.len() == a.len() => {
                for (i, (w, x)) in a.iter().zip(g).enumerate() {
                    check(w, x, &format!("{path}[{i}]"), errs);
                }
            }
            _ => fail(format!("want {want}, got {got}")),
        }
        return;
    }
    if let (Some(w), Some(g)) = (want.as_f64(), got.as_f64()) {
        if (w - g).abs() > 1e-9 * w.abs().max(1.0) {
            fail(format!("want {w}, got {g}"));
        }
        return;
    }
    if want != got {
        fail(format!("want {want}, got {got}"));
    }
}

fn s<'a>(a: &'a Value, k: &str) -> &'a str {
    a.get(k).and_then(Value::as_str).unwrap_or("")
}

fn fail_mode(a: &Value) -> FailMode {
    if s(a, "fail") == "closed" {
        FailMode::Closed
    } else {
        FailMode::Open
    }
}

/// A step's `now`: a number, or one of the strings `"NaN"`, `"Infinity"`, `"-Infinity"` (JSON has no such numbers).
fn fixture_now(a: &Value) -> f64 {
    match a.get("now") {
        Some(Value::String(t)) => match t.as_str() {
            "NaN" => f64::NAN,
            "Infinity" => f64::INFINITY,
            "-Infinity" => f64::NEG_INFINITY,
            other => panic!("unknown now {other:?}"),
        },
        Some(v) => v.as_f64().unwrap_or(0.0),
        None => 0.0,
    }
}

fn run(file: &str, case: &Value) -> Vec<String> {
    let b = BudgetBook::new();
    if let Some(p) = case.get("prices") {
        b.set_prices(&p.to_string()).unwrap();
    }
    if let Some(book) = case.get("book").filter(|v| !v.is_null()) {
        b.load(&book.to_string()).unwrap();
    }
    let mut errs = Vec::new();
    for (i, step) in case["steps"].as_array().unwrap().iter().enumerate() {
        let call = step["call"].as_str().unwrap();
        let a = &step["args"];
        let now = fixture_now(a);
        let spent = a.get("spent_micros").and_then(Value::as_i64).unwrap_or(0);
        let got: Result<String, String> = match call {
            "load" => b.load(&a["book"].to_string()).map(|n| n.to_string()),
            "set_prices" => b.set_prices(&a["prices"].to_string()).map(|_| "null".into()),
            "charge" => b.charge(s(a, "workspace"), s(a, "model"), &a["usage"].to_string(), now).map(|n| n.to_string()),
            "take_deltas" => Ok(b.take_deltas()),
            "restore_deltas" => b.restore_deltas(&a["deltas"].to_string()).map(|_| "null".into()),
            "set_shared" => b.set_shared(&a["shared"].to_string(), now).map(|_| "null".into()),
            "check" => Ok(budget::verdict_json(&b.check(s(a, "workspace"), now))),
            "status" => Ok(b.status(s(a, "workspace"), now)),
            "forecast_of" => budget::forecast_of(spent, now).map(|n| n.to_string()),
            "period_of" => Ok(serde_json::to_string(&budget::period_of(now)).unwrap()),
            "status_of" => budget::status_of(
                &a["def"].to_string(),
                spent,
                now,
                fail_mode(a),
                a.get("stale").and_then(Value::as_bool).unwrap_or(false),
            ),
            other => panic!("{file}: unknown call {other}"),
        };
        let at = format!("{file} step {} ({call})", i + 1);
        match (got, step.get("expect_error").and_then(Value::as_bool).unwrap_or(false)) {
            (Ok(_), true) => errs.push(format!("{at}: expected an error")),
            (Err(_), true) => {}
            (Err(msg), false) => errs.push(format!("{at}: {msg}")),
            (Ok(text), false) => {
                if let Some(want) = step.get("expect") {
                    let v: Value = serde_json::from_str(&text).unwrap();
                    check(want, &v, &at, &mut errs);
                }
            }
        }
    }
    errs
}

#[test]
fn budget_fixtures_pass_on_the_rust_book() {
    let all = fixtures();
    assert!(all.len() >= 16, "budget fixtures missing: {}", all.len());
    for i in 1..=16 {
        let prefix = format!("B{i:02}-");
        assert!(all.iter().any(|(f, _)| f.starts_with(&prefix)), "no fixture {prefix}");
    }
    let errs: Vec<String> = all.iter().flat_map(|(f, c)| run(f, c)).collect();
    assert!(errs.is_empty(), "{}", errs.join("\n"));
}

// ---------------------------------------------------------------- helpers

fn book_json(limit: &str, enforce: &str, warn_pct: u32, fail: &str) -> String {
    json!({"version": 1, "fail": fail,
           "budgets": [{"workspace": "ws_s", "limit_usd": limit, "warn_pct": warn_pct, "enforce": enforce}]})
    .to_string()
}

fn book(limit: &str, enforce: &str, warn_pct: u32, fail: &str) -> BudgetBook {
    let b = BudgetBook::new();
    b.set_prices(PRICES).unwrap();
    assert_eq!(b.load(&book_json(limit, enforce, warn_pct, fail)).unwrap(), 1);
    b
}

fn shared(b: &BudgetBook, micros: i64, now: f64) {
    let p = budget::period_of(now).key;
    b.set_shared(&json!({"periods": [p], "totals": [{"workspace": "ws_s", "period": p, "micros": micros}]}).to_string(), now)
        .unwrap();
}

fn is(v: &Verdict, action: Action, reason: &str) -> bool {
    v.action == action && v.reason == reason
}

// ---------------------------------------------------------------- one test per rule

#[test]
fn no_budget_allows() {
    let b = book("10.00", "block", 80, "open");
    let v = b.check("ws_other", T);
    assert!(is(&v, Action::Allow, "no_budget"));
    assert!(!v.first);
    assert_eq!(v.limit_micros, 0);
}

#[test]
fn within_allows() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 2_000_000, T);
    let v = b.check("ws_s", T + 1.0);
    assert!(is(&v, Action::Allow, "within"));
    assert_eq!((v.spent_micros, v.limit_micros, v.resets_at_s), (2_000_000, 10_000_000, NOV1));
    assert!((v.pct - 20.0).abs() < 1e-9);
    assert_eq!(v.period, "2026-10");
}

#[test]
fn warning_at_warn_pct_is_first_once() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 8_000_000, T);
    let v1 = b.check("ws_s", T + 1.0);
    let v2 = b.check("ws_s", T + 2.0);
    assert!(is(&v1, Action::Warn, "budget_warning") && v1.first);
    assert!(is(&v2, Action::Warn, "budget_warning") && !v2.first);
    // status never consumes `first`
    let fresh = book("10.00", "block", 80, "open");
    shared(&fresh, 8_000_000, T);
    let st: Value = serde_json::from_str(&fresh.status("ws_s", T + 1.0)).unwrap();
    assert_eq!(st["first"], false);
    assert!(fresh.check("ws_s", T + 1.0).first);
}

#[test]
fn exceeded_under_warn_warns() {
    let b = book("10.00", "warn", 80, "open");
    shared(&b, 15_000_000, T);
    let v = b.check("ws_s", T + 1.0);
    assert!(is(&v, Action::Warn, "budget_exceeded") && v.first);
}

#[test]
fn exhausted_under_block_blocks() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 10_000_000, T);
    assert!(is(&b.check("ws_s", T + 1.0), Action::Block, "budget_exhausted"));
    shared(&b, 9_999_999, T + 2.0);
    // the 10,000,000 already seen is a floor: spend only grows in a period
    assert!(is(&b.check("ws_s", T + 2.0), Action::Block, "budget_exhausted"));
}

#[test]
fn local_delta_plus_shared_crosses() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 7_000_000, T);
    assert_eq!(b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T).unwrap(), 4_000_000);
    let v = b.check("ws_s", T + 1.0);
    assert!(is(&v, Action::Block, "budget_exhausted"));
    assert_eq!(v.spent_micros, 11_000_000);
    // taken for a flush: still counted until the read comes back
    let d: Value = serde_json::from_str(&b.take_deltas()).unwrap();
    assert_eq!(d[0]["micros"], 4_000_000);
    let fresh = book("10.00", "block", 80, "open");
    shared(&fresh, 7_000_000, T);
    fresh.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T).unwrap();
    fresh.take_deltas();
    assert_eq!(fresh.check("ws_s", T + 1.0).spent_micros, 11_000_000);
    shared(&fresh, 11_000_000, T + 1.0);
    assert_eq!(fresh.check("ws_s", T + 1.0).spent_micros, 11_000_000, "set_shared replaces pending, no double count");
}

#[test]
fn stale_fails_open_by_default() {
    let b = book("10.00", "block", 80, "open");
    let never = b.check("ws_s", T);
    assert!(is(&never, Action::Allow, "budget_unknown") && never.first && never.stale_s.is_none());
    shared(&b, 1_000_000, T);
    assert!(is(&b.check("ws_s", T + budget::STALE_S), Action::Allow, "within"));
    let v = b.check("ws_s", T + budget::STALE_S + 0.5);
    assert!(is(&v, Action::Allow, "budget_unknown") && !v.first);
    assert_eq!(v.stale_s, Some(5.5));
}

#[test]
fn stale_fails_closed_when_closed() {
    let b = book("10.00", "warn", 80, "closed");
    assert!(is(&b.check("ws_s", T), Action::Unavailable, "budget_unavailable"));
    shared(&b, 1_000_000, T);
    assert!(is(&b.check("ws_s", T + 1.0), Action::Allow, "within"));
    assert!(is(&b.check("ws_s", T + 10.0), Action::Unavailable, "budget_unavailable"));
}

#[test]
fn known_exhaustion_is_sticky_when_stale_both_modes() {
    for fail in ["open", "closed"] {
        let b = book("10.00", "block", 80, fail);
        shared(&b, 10_000_000, T);
        assert!(is(&b.check("ws_s", T + 1.0), Action::Block, "budget_exhausted"));
        // the counters break: an empty read, then nothing for a minute
        b.set_shared(r#"{"periods": [], "totals": []}"#, T + 2.0).unwrap();
        assert!(is(&b.check("ws_s", T + 3.0), Action::Block, "budget_exhausted"), "{fail}");
        assert!(is(&b.check("ws_s", T + 60.0), Action::Block, "budget_exhausted"), "{fail}");
        // an engine reload with the other mode does not unblock either
        let other = if fail == "open" { "closed" } else { "open" };
        b.load(&book_json("10.00", "block", 80, other)).unwrap();
        assert!(is(&b.check("ws_s", T + 61.0), Action::Block, "budget_exhausted"), "{fail}");
        // the next period is a fresh start
        let v = b.check("ws_s", NOV1 + 1.0);
        assert_ne!(v.reason, "budget_exhausted");
        assert_eq!(v.period, "2026-11");
    }
}

#[test]
fn new_period_starts_at_zero() {
    let b = book("5.00", "block", 80, "open");
    shared(&b, 5_000_000, JAN1 - 3.0);
    let dec = b.check("ws_s", JAN1 - 1.0);
    assert!(is(&dec, Action::Block, "budget_exhausted"));
    assert_eq!((dec.period.as_str(), dec.resets_at_s), ("2026-12", JAN1));
    let jan = b.check("ws_s", JAN1);
    assert!(is(&jan, Action::Allow, "within"));
    assert_eq!((jan.period.as_str(), jan.spent_micros), ("2027-01", 0));
    // 13 consecutive month starts, Dec → Jan included: each starts where the previous ended, at 00:00 UTC
    let mut p = budget::period_of(OCT1);
    for _ in 0..13 {
        let next = budget::period_of(p.end_s);
        assert_eq!(next.start_s, p.end_s);
        assert_eq!(budget::period_of(p.end_s - 1.0).key, p.key);
        assert_eq!(next.start_s as i64 % 86_400, 0);
        assert!(next.key > p.key);
        p = next;
    }
    assert_eq!(p.key, "2027-11");
    assert_eq!(budget::period_of(f64::NAN).key, "1970-01");
    assert_eq!(budget::period_of(1e300).key, "9999-12");
}

#[test]
fn openai_usage_is_priced() {
    let b = book("10.00", "block", 80, "open");
    let usage = r#"{"prompt_tokens": 1000000, "completion_tokens": 100000, "prompt_tokens_details": {"cached_tokens": 200000}}"#;
    // 800k × $2.5 + 200k × $1.25 + 100k × $10 per million
    assert_eq!(b.charge("ws_s", "gpt-4o", usage, T).unwrap(), 3_250_000);
}

#[test]
fn unknown_model_charged_at_default_and_counted() {
    let b = book("10.00", "block", 80, "open");
    let micros = b.charge("ws_s", "no-such-model", r#"{"input_tokens": 1000000, "output_tokens": 100000}"#, T).unwrap();
    assert_eq!(micros, 4_500_000);
    b.charge("ws_s", "", r#"{"input_tokens": 1000000}"#, T).unwrap();
    b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T).unwrap();
    let st: Value = serde_json::from_str(&b.status("ws_s", T)).unwrap();
    assert_eq!(st["unpriced_requests"], 2);
    assert_eq!(st["unflushed_micros"], 4_500_000 + 3_000_000 + 4_000_000);
}

#[test]
fn restore_after_failed_flush_loses_nothing() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 0, T);
    for _ in 0..3 {
        b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T).unwrap();
    }
    let taken = b.take_deltas();
    assert_eq!(b.take_deltas(), "[]");
    b.restore_deltas(&taken).unwrap();
    assert_eq!(b.check("ws_s", T + 1.0).spent_micros, 12_000_000);
    let again: Value = serde_json::from_str(&b.take_deltas()).unwrap();
    assert_eq!(again, json!([{"workspace": "ws_s", "period": "2026-10", "micros": 12_000_000, "requests": 3}]));
    assert!(b.restore_deltas(r#"[{"workspace": "ws_s", "period": "2026-13", "micros": 1}]"#).is_err());
    assert!(b.restore_deltas("{").is_err());
}

#[test]
fn invalid_load_keeps_previous() {
    let b = book("10.00", "block", 80, "open");
    for bad in [
        book_json("0", "block", 80, "open"),
        book_json("-1.00", "block", 80, "open"),
        book_json("10000000.01", "block", 80, "open"),
        book_json("1.234", "block", 80, "open"),
        book_json("10.00", "block", 0, "open"),
        book_json("10.00", "block", 101, "open"),
        book_json("10.00", "maybe", 80, "open"),
        book_json("10.00", "block", 80, "sometimes"),
        r#"{"budgets": [{"workspace": "ws_s", "limit_usd": "1.00", "colour": "red"}]}"#.to_string(),
        r#"{"budgets": [{"workspace": "", "limit_usd": "1.00"}]}"#.to_string(),
        r#"{"budgets": [{"workspace": "a", "limit_usd": "1.00"}, {"workspace": "a", "limit_usd": "2.00"}]}"#.to_string(),
        r#"{"budgets": [{"workspace": "a", "limit_usd": 1.0}]}"#.to_string(),
        "not json".to_string(),
    ] {
        assert!(b.load(&bad).is_err(), "{bad}");
    }
    shared(&b, 10_000_000, T);
    let v = b.check("ws_s", T);
    assert!(is(&v, Action::Block, "budget_exhausted"), "previous set (block at $10) still applies");
    // defaults of an entry: warn at 80%
    let d = BudgetBook::new();
    d.load(r#"{"budgets": [{"workspace": "ws_s", "limit_usd": "10"}]}"#).unwrap();
    shared(&d, 10_000_000, T);
    assert!(is(&d.check("ws_s", T), Action::Warn, "budget_exceeded"));
}

#[test]
fn forecast_is_linear_with_one_hour_floor() {
    let month = NOV1 - OCT1;
    assert_eq!(budget::forecast_of(1_000_000, OCT1 + 60.0), Ok((1_000_000.0 * month / 3600.0) as i64));
    assert_eq!(budget::forecast_of(3_100_000, OCT1 + 10.0 * 86_400.0), Ok(9_610_000));
    assert_eq!(budget::forecast_of(5_000_000, NOV1 - 1.0), Ok(5_000_002));
    assert_eq!(budget::forecast_of(-5, T), Ok(0));
    assert_eq!(budget::forecast_of(i64::MAX, OCT1), Ok(i64::MAX));
    for t in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        assert_eq!(budget::forecast_of(1, t), Err("invalid time".to_string()));
    }
}

#[test]
fn warn_pct_100_never_warns_before_exhaustion() {
    let b = book("10.00", "warn", 100, "open");
    for spent in [0, 5_000_000, 9_999_999] {
        shared(&b, spent, T);
        assert!(is(&b.check("ws_s", T), Action::Allow, "within"), "{spent}");
    }
    shared(&b, 10_000_000, T);
    assert!(is(&b.check("ws_s", T), Action::Warn, "budget_exceeded"));
}

#[test]
fn usd_to_micros_rejects_bad_input() {
    assert_eq!(budget::usd_to_micros("500.00"), Ok(500_000_000));
    assert_eq!(budget::usd_to_micros("500"), Ok(500_000_000));
    assert_eq!(budget::usd_to_micros(" 0.5 "), Ok(500_000));
    assert_eq!(budget::usd_to_micros("0.01"), Ok(10_000));
    assert_eq!(budget::usd_to_micros("10000000"), Ok(budget::MAX_LIMIT_MICROS));
    assert_eq!(budget::usd_to_micros("0010.10"), Ok(10_100_000));
    for bad in ["", " ", "0", "0.00", "-1", "+1", "1.", ".5", "1.234", "1e3", "1,000", "abc", "10000000.01", "99999999999999999999999", "１"] {
        assert!(budget::usd_to_micros(bad).is_err(), "{bad:?}");
    }
    // errors are fixed strings, never the input
    assert!(!budget::usd_to_micros("<script>").unwrap_err().contains("script"));
}

#[test]
fn refusal_message_has_no_input_echo() {
    let b = book("50.00", "block", 80, "open");
    shared(&b, 50_030_000, T);
    let v = b.check("ws_s", T);
    let msg = budget::refusal_message(&v, "Support");
    assert_eq!(
        msg,
        "AgentQila: budget_exhausted — workspace \"Support\" has spent $50.03 of its $50.00 budget for 2026-10; \
         it resets 2026-11-01 00:00 UTC. An org admin can raise it in Account › Cost."
    );
    // a hostile name loses its quotes and control characters and is capped
    let hostile = format!("Sup\"port\n\r\u{1b}[31m{}", "x".repeat(500));
    let m = budget::refusal_message(&v, &hostile);
    assert!(!m.contains('\n') && !m.contains('\u{1b}') && !m.contains("Sup\"port"));
    assert!(m.len() < 400);
    let closed = book("50.00", "block", 80, "closed");
    let u = closed.check("ws_s", T);
    assert!(budget::refusal_message(&u, "Support").starts_with("AgentQila: budget_unavailable"));
    assert!(budget::refusal_message(&b.check("nobody", T), "").contains("(unnamed)"));
}

#[test]
fn budget_errors_are_fixed_and_never_echo_input() {
    const SECRET: &str = "sk-ant-SECRET-c3r2";
    let b = BudgetBook::new();
    let bad_books = [
        format!(r#"{{"budgets": [{{"workspace": "a", "limit_usd": "1.00", "{SECRET}": 1}}]}}"#),
        format!(r#"{{"{SECRET}": 1}}"#),
        format!(r#"{{"fail": "{SECRET}"}}"#),
        format!(r#"{{"budgets": [{{"workspace": "a", "limit_usd": "1.00", "enforce": "{SECRET}"}}]}}"#),
        format!(r#"{{"budgets": [{{"workspace": "a", "limit_usd": "{SECRET}"}}]}}"#),
        format!(r#"{{"budgets": [{{"workspace": "{SECRET}{}", "limit_usd": "1.00"}}]}}"#, "x".repeat(200)),
        format!(r#"{{"budgets": [{{"workspace": "{SECRET}", "limit_usd": "1.00"}}, {{"workspace": "{SECRET}", "limit_usd": "1.00"}}]}}"#),
        format!(r#"{{"budgets": "{SECRET}"}}"#),
        format!("{SECRET} not json"),
    ];
    for bad in &bad_books {
        let e = b.load(bad).unwrap_err();
        assert!(!e.contains(SECRET) && !e.contains("sk-"), "load echoed input: {e}");
    }
    // a parse error keeps only its position
    let e = b.load(&bad_books[0]).unwrap_err();
    assert!(e.starts_with("invalid budget set at line 1 column "), "{e}");
    for bad in [format!(r#"{{"models": {{"{SECRET}": "free"}}}}"#), format!(r#"{{"models": [["{SECRET}", 1]]}}"#), SECRET.to_string()] {
        let e = b.set_prices(&bad).unwrap_err();
        assert_eq!(e, "invalid price table");
    }
    for bad in [format!(r#"{{"{SECRET}": 1}}"#), format!(r#"[{{"workspace": "a", "period": "{SECRET}", "micros": 1}}]"#)] {
        assert!(!b.restore_deltas(&bad).unwrap_err().contains(SECRET));
        assert!(!b.set_shared(&bad, T).unwrap_err().contains(SECRET));
    }
    for bad in [format!(r#"["{SECRET}"]"#), SECRET.to_string()] {
        assert!(!b.charge("a", "m", &bad, T).unwrap_err().contains(SECRET));
    }
    assert!(!b.charge(&format!("{SECRET}{}", "x".repeat(200)), "m", OPUS_4USD, T).unwrap_err().contains(SECRET));
    for bad in [format!(r#"{{"workspace": "a", "limit_usd": "1.00", "{SECRET}": 1}}"#), format!(r#"{{"workspace": "a", "limit_usd": "{SECRET}"}}"#)] {
        assert!(!budget::status_of(&bad, 0, T, FailMode::Open, false).unwrap_err().contains(SECRET));
    }
    assert!(!budget::verdict_from_json(&format!(r#"{{"action": "{SECRET}"}}"#)).unwrap_err().contains(SECRET));
}

// ---------------------------------------------------------------- property and fuzz

struct XorShift(u64);

impl XorShift {
    fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n.max(1)
    }
}

/// Under `block`, `check` never allows once the spend this replica knows (its own charges + every other replica's
/// spend as of its last read) reaches the limit, whatever the order of charges, flushes (failed or not), reads,
/// stale gaps and reloads.
#[test]
fn never_allows_at_or_past_limit_under_block() {
    let mut r = XorShift(0x9E37_79B9_7F4A_7C15);
    let mut blocked = 0;
    for round in 0..200 {
        let b = BudgetBook::new();
        b.set_prices(PRICES).unwrap();
        let mut limit_usd = 1 + r.below(20) as i64;
        let fail = if r.below(2) == 0 { "open" } else { "closed" };
        b.load(&book_json(&limit_usd.to_string(), "block", 80, fail)).unwrap();
        let mut now = OCT1 + r.below(30 * 86_400) as f64;
        // ledger per period: this replica's flushed micros, other replicas' micros
        let mut mine_flushed: std::collections::HashMap<String, i64> = Default::default();
        let mut mine_unflushed: std::collections::HashMap<String, i64> = Default::default();
        let mut others: std::collections::HashMap<String, i64> = Default::default();
        let mut others_seen: std::collections::HashMap<String, i64> = Default::default();
        let mut taken: Option<Value> = None;
        for step in 0..300 {
            let period = budget::period_of(now).key;
            match r.below(10) {
                0..=2 => {
                    let tokens = r.below(400_000);
                    let m = b.charge("ws_s", "claude-opus-5-5", &json!({"input_tokens": tokens}).to_string(), now).unwrap();
                    *mine_unflushed.entry(period.clone()).or_insert(0) += m;
                }
                3 => *others.entry(period.clone()).or_insert(0) += r.below(2_000_000) as i64,
                4 => {
                    // a flush starts: the deltas leave the book; checks may run before its read comes back
                    if taken.is_none() {
                        taken = Some(serde_json::from_str(&b.take_deltas()).unwrap());
                    }
                }
                5 => {
                    // the flush ends: it failed (restore), or it committed and the period totals were read
                    if let Some(t) = taken.take() {
                        if r.below(4) == 0 {
                            b.restore_deltas(&t.to_string()).unwrap();
                        } else {
                            for d in t.as_array().unwrap() {
                                let p = d["period"].as_str().unwrap().to_string();
                                let m = d["micros"].as_i64().unwrap();
                                *mine_flushed.entry(p.clone()).or_insert(0) += m;
                                *mine_unflushed.entry(p).or_insert(0) -= m;
                            }
                            let totals: Vec<Value> = mine_flushed
                                .keys()
                                .chain(others.keys())
                                .collect::<std::collections::BTreeSet<_>>()
                                .into_iter()
                                .map(|p| {
                                    let t = mine_flushed.get(p).copied().unwrap_or(0) + others.get(p).copied().unwrap_or(0);
                                    json!({"workspace": "ws_s", "period": p, "micros": t})
                                })
                                .collect();
                            others_seen = others.clone();
                            b.set_shared(&json!({"periods": [period], "totals": totals}).to_string(), now).unwrap();
                        }
                    }
                }
                6 => now += r.below(20) as f64, // a stale gap
                7 => {
                    limit_usd = 1 + r.below(20) as i64;
                    b.load(&book_json(&limit_usd.to_string(), "block", 80, fail)).unwrap();
                }
                8 if r.below(20) == 0 => now += 20.0 * 86_400.0, // maybe into the next month
                _ => now += r.below(2) as f64,
            }
            let period = budget::period_of(now).key;
            let known = mine_flushed.get(&period).copied().unwrap_or(0)
                + mine_unflushed.get(&period).copied().unwrap_or(0)
                + others_seen.get(&period).copied().unwrap_or(0);
            let v = b.check("ws_s", now);
            if known >= limit_usd * 1_000_000 {
                assert!(
                    v.action == Action::Block && v.reason == "budget_exhausted",
                    "round {round} step {step}: known {known} ≥ limit ${limit_usd} but {v:?}"
                );
                blocked += 1;
            }
        }
    }
    assert!(blocked > 1_000, "the property was exercised only {blocked} times");
}

fn random_text(r: &mut XorShift) -> String {
    const PIECES: [&str; 24] = [
        "{", "}", "[", "]", ",", ":", "\"workspace\"", "\"ws_s\"", "\"limit_usd\"", "\"1.00\"", "\"budgets\"", "\"fail\"",
        "\"open\"", "\"periods\"", "\"totals\"", "\"micros\"", "-1", "9223372036854775807", "1e400", "null", "true",
        "\"2026-10\"", "\"period\"", "\u{0}",
    ];
    let n = r.below(30);
    (0..n).map(|_| PIECES[r.below(PIECES.len() as u64) as usize]).collect()
}

fn mutate(r: &mut XorShift, base: &str) -> String {
    let mut bytes: Vec<u8> = base.as_bytes().to_vec();
    for _ in 0..1 + r.below(4) {
        if bytes.is_empty() {
            break;
        }
        let i = r.below(bytes.len() as u64) as usize;
        match r.below(3) {
            0 => bytes[i] = r.below(128) as u8,
            1 => {
                bytes.remove(i);
            }
            _ => bytes.insert(i, b"{}[]\",:0-9e"[r.below(11) as usize]),
        }
    }
    String::from_utf8_lossy(&bytes).into_owned()
}

#[test]
fn fuzz_10_000_inputs_never_panic() {
    let mut r = XorShift(0xDEAD_BEEF_CAFE_F00D);
    let b = BudgetBook::new();
    let seeds = [
        book_json("10.00", "block", 80, "open"),
        r#"{"periods": ["2026-10"], "totals": [{"workspace": "ws_s", "period": "2026-10", "micros": 5}]}"#.to_string(),
        r#"[{"workspace": "ws_s", "period": "2026-10", "micros": 5, "requests": 1}]"#.to_string(),
        r#"{"input_tokens": 9223372036854775807, "output_tokens": 1e300, "cache_creation": {"ephemeral_1h_input_tokens": -5}}"#.to_string(),
        r#"{"prompt_tokens": "12", "completion_tokens": [], "prompt_tokens_details": {"cached_tokens": 1e30}}"#.to_string(),
    ];
    let times = [T, f64::NAN, f64::INFINITY, -1e18, 1e300, 0.0, -0.0, JAN1];
    for i in 0..10_000 {
        let text = if r.below(2) == 0 {
            random_text(&mut r)
        } else {
            let seed = &seeds[r.below(seeds.len() as u64) as usize];
            mutate(&mut r, seed)
        };
        let now = times[r.below(times.len() as u64) as usize];
        let ws = if i % 7 == 0 { "" } else { "ws_s" };
        let _ = b.load(&text);
        let _ = b.charge(ws, "claude-opus-5-5", &text, now);
        let _ = b.set_shared(&text, now);
        let _ = b.restore_deltas(&text);
        let _ = budget::status_of(&text, i64::MIN, now, FailMode::Closed, i % 2 == 0);
        let v = b.check(ws, now);
        let _ = budget::refusal_message(&v, &text);
        let _ = b.status(ws, now);
        if i % 50 == 0 {
            let _ = b.take_deltas();
        }
    }
    // a huge priced usage saturates instead of overflowing
    let b = book("10.00", "block", 80, "open");
    let m = b.charge("ws_s", "claude-opus-5-5", r#"{"input_tokens": 9223372036854775807}"#, T).unwrap();
    assert!(m > 0);
    b.charge("ws_s", "claude-opus-5-5", r#"{"input_tokens": 9223372036854775807}"#, T).unwrap();
    shared(&b, i64::MAX, T);
    assert!(is(&b.check("ws_s", T), Action::Block, "budget_exhausted"));
}

// ---------------------------------------------------------------- review (T1): boundaries, races, helpers

#[test]
fn periods_roll_at_exactly_midnight_utc_including_leap_februaries() {
    for (start, end, key, days) in [
        (1_832_976_000.0, 1_835_481_600.0, "2028-02", 29.0), // leap year
        (4_105_123_200.0, 4_107_542_400.0, "2100-02", 28.0), // century, not leap
        (1_706_745_600.0, 1_709_251_200.0, "2024-02", 29.0),
    ] {
        let p = budget::period_of(start);
        assert_eq!((p.key.as_str(), p.start_s, p.end_s), (key, start, end));
        assert_eq!(end - start, days * 86_400.0);
        assert_eq!(budget::period_of(end - 0.001).key, key);
        assert_ne!(budget::period_of(end).key, key);
        assert_eq!(budget::period_of(end).start_s, end);
    }
    assert_eq!(budget::period_of(NOV1 - 1.0).key, "2026-10");
    assert_eq!(budget::period_of(NOV1).key, "2026-11");
    assert_eq!(budget::period_of(JAN1).key, "2027-01");
    assert_eq!(budget::period_of(f64::NAN).key, "1970-01");
    assert_eq!(budget::period_of(f64::INFINITY).key, "1970-01");
    assert_eq!(budget::period_of(1e300).key, "9999-12");
}

#[test]
fn sticky_floor_resets_at_a_new_period_and_follows_a_raised_limit() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 12_000_000, T);
    assert!(is(&b.check("ws_s", T), Action::Block, "budget_exhausted"));
    // a read that dips (or a stale gap) cannot unblock
    shared(&b, 0, T + 1.0);
    assert!(is(&b.check("ws_s", T + 1.0), Action::Block, "budget_exhausted"));
    // lowering then raising: raising above the known spend unblocks, the floor still counts the known spend
    b.load(&book_json("5.00", "block", 80, "open")).unwrap();
    assert!(is(&b.check("ws_s", T + 2.0), Action::Block, "budget_exhausted"));
    b.load(&book_json("100.00", "block", 80, "open")).unwrap();
    let v = b.check("ws_s", T + 2.0);
    assert!(is(&v, Action::Allow, "within") && v.spent_micros == 12_000_000, "{v:?}");
    b.load(&book_json("12.00", "block", 80, "open")).unwrap();
    assert!(is(&b.check("ws_s", T + 2.0), Action::Block, "budget_exhausted"));
    // the next period starts at 0, even with the old period still exhausted
    shared(&b, 0, NOV1);
    let n = b.check("ws_s", NOV1);
    assert!(is(&n, Action::Allow, "within") && n.spent_micros == 0 && n.period == "2026-11", "{n:?}");
}

#[test]
fn restore_after_a_read_in_the_failed_transaction_never_double_counts() {
    let b = book("100.00", "warn", 80, "open");
    shared(&b, 10_000_000, T);
    b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T).unwrap();
    let d = b.take_deltas();
    assert_eq!(b.check("ws_s", T).spent_micros, 14_000_000); // pending still counted
    // the read inside the transaction includes the flushed delta ...
    shared(&b, 14_000_000, T + 0.5);
    assert_eq!(b.check("ws_s", T + 0.5).spent_micros, 14_000_000);
    // ... then the commit fails and the host restores the same deltas: still 14, not 18
    b.restore_deltas(&d).unwrap();
    assert_eq!(b.check("ws_s", T + 0.6).spent_micros, 14_000_000);
    // the retried flush lands and the next read is exact; the floor never locked a double count in
    let d2: Value = serde_json::from_str(&b.take_deltas()).unwrap();
    assert_eq!(d2[0]["micros"], json!(4_000_000));
    shared(&b, 14_000_000, T + 1.5);
    assert_eq!(b.check("ws_s", T + 1.5).spent_micros, 14_000_000);
    // a restore before any read (flush failed early) adds back exactly once (the take forgot what the last
    // successful read absorbed, so nothing is subtracted from the shared total)
    b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, T + 2.0).unwrap();
    let d3 = b.take_deltas();
    b.restore_deltas(&d3).unwrap();
    assert_eq!(b.check("ws_s", T + 2.0).spent_micros, 18_000_000);
}

#[test]
fn verdict_from_json_round_trips_and_rejects_open_sets() {
    let b = book("50.00", "block", 80, "open");
    shared(&b, 50_030_000, T);
    let v = b.check("ws_s", T);
    let back = budget::verdict_from_json(&budget::verdict_json(&v)).unwrap();
    assert_eq!(back, v);
    assert_eq!(budget::refusal_message_json(&budget::verdict_json(&v), "Support").unwrap(), budget::refusal_message(&v, "Support"));
    // status output works too (extra fields ignored)
    let st = b.status("ws_s", T);
    assert!(budget::refusal_message_json(&st, "Support").unwrap().contains("budget_exhausted"));
    for bad in [
        "",
        "[]",
        r#"{"action": "allow"}"#,
        r#"{"action": "nope", "reason": "within"}"#,
        r#"{"action": "block", "reason": "<script>"}"#,
        r#"{"action": "block", "reason": "within", "period": "2026-13"}"#,
        r#"{"action": "block", "reason": "within", "spent_micros": "1"}"#,
    ] {
        let e = budget::verdict_from_json(bad).unwrap_err();
        assert_eq!(e, "invalid verdict");
    }
    let huge = budget::verdict_from_json(r#"{"action":"block","reason":"budget_exhausted","spent_micros":1e300,"limit_micros":-5}"#).unwrap();
    assert_eq!(huge.spent_micros, i64::MAX);
    let _ = budget::refusal_message(&huge, "x"); // never panics
}

#[test]
fn refusal_message_drops_invisible_and_bidi_characters() {
    let b = book("50.00", "block", 80, "open");
    shared(&b, 50_030_000, T);
    let v = b.check("ws_s", T);
    let m = budget::refusal_message(&v, "Sup\u{202E}troppuS\u{200B}\u{2066}\u{FEFF}");
    assert!(m.contains("\"SuptroppuS\""), "{m}");
}

// ---------------------------------------------------------------- final review: time, first load, blocked forecast

fn status(b: &BudgetBook, ws: &str, now: f64) -> Value {
    serde_json::from_str(&b.status(ws, now)).unwrap()
}

#[test]
fn a_time_that_is_not_finite_never_fails_open() {
    for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        // known exhaustion from the shared totals alone (no timed check before): still blocked, in its period
        let b = book("10.00", "block", 80, "open");
        shared(&b, 10_000_000, T);
        let v = b.check("ws_s", bad);
        assert!(is(&v, Action::Block, "budget_exhausted"), "{v:?}");
        assert_eq!((v.period.as_str(), v.spent_micros, v.resets_at_s, v.stale_s), ("2026-10", 10_000_000, NOV1, None));
        let st = status(&b, "ws_s", bad);
        assert_eq!((st["reason"].as_str(), st["forecast_micros"].as_i64()), (Some("budget_exhausted"), Some(10_000_000)));
        // charge and set_shared refuse it and change nothing
        assert_eq!(b.charge("ws_s", "claude-opus-5-5", OPUS_4USD, bad), Err("invalid time".into()));
        assert_eq!(b.take_deltas(), "[]");
        let read = json!({"periods": ["2026-10"], "totals": []}).to_string();
        assert_eq!(b.set_shared(&read, bad), Err("invalid time".into()));
        let after = b.check("ws_s", T + 1.0);
        assert!(is(&after, Action::Block, "budget_exhausted") && after.stale_s == Some(1.0), "{after:?}");
        // without a known exhaustion: the loaded fail mode (stale), never a fresh 1970-01 `within`
        let open = book("10.00", "block", 80, "open");
        shared(&open, 1_000_000, T);
        let v = open.check("ws_s", bad);
        assert!(is(&v, Action::Allow, "budget_unknown") && v.first, "{v:?}");
        assert_eq!((v.period.as_str(), v.spent_micros), ("2026-10", 1_000_000));
        assert!(!open.check("ws_s", bad).first);
        assert!(status(&open, "ws_s", bad)["forecast_micros"].is_null());
        let closed = book("10.00", "warn", 80, "closed");
        let v = closed.check("ws_s", bad);
        assert!(is(&v, Action::Unavailable, "budget_unavailable"), "{v:?}");
        assert_eq!((v.period.as_str(), v.resets_at_s), ("", 0.0)); // no period known, none made up
        // a workspace without a budget still has none
        assert!(is(&open.check("ws_other", bad), Action::Allow, "no_budget"));
        // the static status: stale, so the fail mode or a reached blocking limit
        let def = r#"{"workspace": "ws_s", "limit_usd": "10.00", "enforce": "block"}"#;
        let st: Value = serde_json::from_str(&budget::status_of(def, 20_000_000, bad, FailMode::Open, false).unwrap()).unwrap();
        assert_eq!((st["reason"].as_str(), st["forecast_micros"].as_i64()), (Some("budget_exhausted"), Some(20_000_000)));
        let st: Value = serde_json::from_str(&budget::status_of(def, 1, bad, FailMode::Closed, false).unwrap()).unwrap();
        assert_eq!((st["reason"].as_str(), st["period"].as_str()), (Some("budget_unavailable"), Some("")));
        assert!(st["forecast_micros"].is_null());
    }
}

#[test]
fn a_book_never_loaded_answers_the_default_fail_mode() {
    let b = BudgetBook::new();
    let v = b.check("ws_s", T);
    assert!(is(&v, Action::Allow, "budget_unknown") && v.first, "{v:?}");
    assert!(!b.check("ws_s", T).first);
    assert_eq!((v.period.as_str(), v.limit_micros), ("2026-10", 0));
    let st = status(&b, "ws_s", T);
    assert_eq!(st["reason"], "budget_unknown");
    assert!(st["enforce"].is_null());
    // a failed load is not a load
    assert!(b.load(r#"{"budgets": [{"workspace": "ws_s", "limit_usd": 5}]}"#).is_err());
    assert!(is(&b.check("ws_s", T), Action::Allow, "budget_unknown"));
    // the first load decides: an empty set means no budgets
    assert_eq!(b.load(r#"{"fail": "closed", "budgets": []}"#).unwrap(), 0);
    let v = b.check("ws_s", T);
    assert!(is(&v, Action::Allow, "no_budget") && !v.first, "{v:?}");
}

#[test]
fn a_blocked_workspace_forecasts_its_spend() {
    let b = book("10.00", "block", 80, "open");
    shared(&b, 3_100_000, OCT1 + 10.0 * 86_400.0);
    assert_eq!(status(&b, "ws_s", OCT1 + 10.0 * 86_400.0)["forecast_micros"], 9_610_000);
    shared(&b, 12_000_000, OCT1 + 10.0 * 86_400.0);
    let st = status(&b, "ws_s", OCT1 + 10.0 * 86_400.0);
    assert_eq!((st["action"].as_str(), st["forecast_micros"].as_i64()), (Some("block"), Some(12_000_000)));
    // exceeded under warn keeps growing: the run-rate
    let w = book("10.00", "warn", 80, "open");
    shared(&w, 12_000_000, OCT1 + 10.0 * 86_400.0);
    let st = status(&w, "ws_s", OCT1 + 10.0 * 86_400.0);
    assert_eq!((st["reason"].as_str(), st["forecast_micros"].as_i64()), (Some("budget_exceeded"), Some(37_200_000)));
    let def = r#"{"workspace": "ws_s", "limit_usd": "10.00", "enforce": "block"}"#;
    let st: Value =
        serde_json::from_str(&budget::status_of(def, 12_000_000, OCT1 + 10.0 * 86_400.0, FailMode::Open, false).unwrap()).unwrap();
    assert_eq!(st["forecast_micros"], 12_000_000);
}
