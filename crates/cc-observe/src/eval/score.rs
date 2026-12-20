//! Eval scoring (plan 2026-11-07, Task 2): rubric-reply parsing, reference checks and
//! bootstrap aggregates.
//!
//! Scale (Decision 1): a rubric score 1..5 is normalised to 0..1 (`(s-1)/4`). A reply that does
//! not carry a valid whole-number score 1..5 is *unscored* (Decision 2): never clamped, never 0.
//! Aggregates exclude unscored rows from mean/CI/pass_rate and count them in `unscored`;
//! with no scored rows the mean is `None` ("not measurable", Decision 12), never 0.
//! Aggregate output is content-free: no reply text, only numbers and metric names.

use std::collections::BTreeMap;

use serde_json::Value;

/// Maximum length (in characters) of a judge's `reason` kept from a parsed reply.
pub const REASON_MAX_CHARS: usize = 200;
/// Only the LAST this-many bytes of a reply are searched (judges put the verdict last).
pub const SCAN_MAX_BYTES: usize = 256 * 1024;
/// Hard cap on JSON parse attempts per reply, anchored at the END: only the last this-many
/// candidate starts (a `{` followed, after whitespace, by `"` or `}`) are tried, scanning forward
/// from the earliest of them; a parsed object is skipped whole (its inner braces cost nothing).
/// The verdict nearest the end is always reached; earlier junk cannot use up the budget.
pub const SCAN_MAX_STARTS: usize = 256;
/// Bootstrap resamples and confidence level.
pub const BOOTSTRAP_RESAMPLES: usize = 1000;
/// Two-sided confidence level of the bootstrap interval.
pub const CI_LEVEL: f64 = 0.95;

/// Content-free reason codes for an unscored reply.
/// No JSON object with a `score` key was found.
pub const UNSCORED_NO_JSON: &str = "no_json_score";
/// The verdict object had `score` but it was not a finite whole number 1..5 (4 and 4.0 score;
/// 3.5, "4", null, 0 and 6 do not).
pub const UNSCORED_BAD_SCORE: &str = "score_out_of_range";

/// More score-bearing candidates than the parse budget and none found within it.
pub const UNSCORED_PARSE_BUDGET: &str = "parse_budget";

/// Result of parsing a rubric judge's reply.
#[derive(Debug, Clone, PartialEq)]
pub enum RubricParse {
    /// Valid integer score 1..5 with the (truncated) reason.
    Scored {
        /// Raw rubric score 1..5.
        score: u8,
        /// Judge reason, truncated to [`REASON_MAX_CHARS`].
        reason: String,
    },
    /// Not scorable. `code` is content-free; `raw` is the raw reply, kept only here for the
    /// caller to hold under its own content policy (Review Focus 3). It never enters aggregates.
    Unscored {
        /// Content-free reason code.
        code: &'static str,
        /// Raw reply text, for the caller only.
        raw: String,
    },
}

fn truncate_chars(s: &str, max: usize) -> String {
    s.chars().take(max).collect()
}

/// Largest suffix of `s` no longer than `max` bytes that starts on a char boundary.
fn suffix_bytes(s: &str, max: usize) -> &str {
    if s.len() <= max {
        return s;
    }
    let mut start = s.len() - max;
    while !s.is_char_boundary(start) {
        start += 1;
    }
    &s[start..]
}

/// Could a JSON object start here? (`{` then optional whitespace then `"` or `}`.)
fn may_start_object(rest: &str) -> bool {
    matches!(rest[1..].trim_start().as_bytes().first(), Some(b'"' | b'}'))
}

/// Whole number 1..5 from a JSON number (4 and 4.0 both give 4).
fn whole_score(v: &Value) -> Option<u8> {
    let f = v.as_f64().filter(|f| f.is_finite() && f.fract() == 0.0)?;
    (1.0..=5.0).contains(&f).then_some(f as u8)
}

/// Parse a judge reply. The verdict is the LAST valid JSON object (fenced or prose-wrapped)
/// with a top-level `score` key in the last [`SCAN_MAX_BYTES`] of the reply, so a format
/// example quoted earlier loses. A finite whole number 1..5 scores (4.0 counts as 4); 0, 6,
/// 3.5, strings, null and anything else are unscored. Fail-safe: if the LAST score-bearing
/// object has an invalid score, the reply is unscored (`score_out_of_range`) even when an
/// earlier object had a valid one. If there are more than [`SCAN_MAX_STARTS`] candidates and
/// none of the last ones carries a score, the reply is unscored (`parse_budget`): an earlier
/// verdict outside the budget is never returned. Never panics.
pub fn parse_rubric_reply(raw: &str) -> RubricParse {
    let hay = suffix_bytes(raw, SCAN_MAX_BYTES);
    let starts: Vec<usize> = hay.match_indices('{').map(|(i, _)| i).filter(|&i| may_start_object(&hay[i..])).collect();
    let truncated = starts.len() > SCAN_MAX_STARTS;
    let mut verdict: Option<Value> = None;
    let mut pos = 0usize;
    for &i in &starts[starts.len().saturating_sub(SCAN_MAX_STARTS)..] {
        if i < pos {
            continue; // inside an object already parsed whole
        }
        pos = i + 1;
        let mut it = serde_json::Deserializer::from_str(&hay[i..]).into_iter::<Value>();
        if let Some(Ok(Value::Object(obj))) = it.next() {
            pos = i + it.byte_offset().max(1);
            if let Some(score) = obj.get("score") {
                let reason = obj.get("reason").and_then(Value::as_str).unwrap_or("").to_string();
                verdict = Some(serde_json::json!([score, reason]));
            }
        }
    }
    let Some(v) = verdict else {
        let code = if truncated { UNSCORED_PARSE_BUDGET } else { UNSCORED_NO_JSON };
        return RubricParse::Unscored { code, raw: raw.to_string() };
    };
    match whole_score(&v[0]) {
        Some(score) => RubricParse::Scored { score, reason: truncate_chars(v[1].as_str().unwrap_or(""), REASON_MAX_CHARS) },
        None => RubricParse::Unscored { code: UNSCORED_BAD_SCORE, raw: raw.to_string() },
    }
}

/// 1 -> 0.0, 2 -> 0.25, 3 -> 0.5, 4 -> 0.75, 5 -> 1.0. Out-of-range input is a caller bug
/// (debug-asserted); in release it is clamped to 1..5.
pub fn normalise(score_1_5: u8) -> f64 {
    debug_assert!((1..=5).contains(&score_1_5), "rubric score out of range: {score_1_5}");
    (score_1_5.clamp(1, 5) - 1) as f64 / 4.0
}

/// Outcome of a mechanical reference check.
#[derive(Debug, Clone, PartialEq)]
pub enum RefCheck {
    /// The check ran: score 0..1 (a real failure is a real 0.0) and a short reason.
    Scored(f64, String),
    /// The check spec is unknown or malformed: unscored, with a content-free reason code.
    Unmeasurable(&'static str),
}

/// Content-free codes for an unmeasurable reference check.
pub const CHECK_UNKNOWN_TYPE: &str = "check_unknown_type";
/// The check type is known but its spec is malformed (missing/empty fields, bad regex).
pub const CHECK_MALFORMED: &str = "check_malformed";

/// Validate a check spec against the fields `quality_ab::run_check` reads. `run_check` turns a
/// bad spec into 0.0, which here must be unscored instead; validating first keeps
/// `quality_ab` unchanged for its other callers.
fn check_spec_error(check: &Value) -> Option<&'static str> {
    let s = |k: &str| check.get(k).and_then(Value::as_str);
    let nonempty_arr = |k: &str| check.get(k).and_then(Value::as_array).is_some_and(|a| a.iter().any(Value::is_string));
    let t = s("type").unwrap_or("");
    if !crate::quality_ab::KNOWN_CHECK_TYPES.contains(&t) {
        return Some(CHECK_UNKNOWN_TYPE);
    }
    let ok = match t {
        "exact" => s("expected").is_some(),
        "contains" => s("expected").is_some() || nonempty_arr("all"),
        "regex" => s("pattern").is_some_and(|p| regex::Regex::new(p).is_ok()),
        "json_fields" => check.get("expected").and_then(Value::as_object).is_some_and(|o| !o.is_empty()),
        "json_keys" => nonempty_arr("required"),
        // A type in KNOWN_CHECK_TYPES without a spec rule here: delegate (run_check decides).
        _ => true,
    };
    (!ok).then_some(CHECK_MALFORMED)
}

/// Mechanical reference check, delegating to [`crate::quality_ab::run_check`]. An unknown or
/// malformed check is [`RefCheck::Unmeasurable`]; a real failed check is `Scored(0.0, ..)`.
pub fn reference_check(check: &Value, answer: &str) -> RefCheck {
    if let Some(code) = check_spec_error(check) {
        return RefCheck::Unmeasurable(code);
    }
    let (v, why) = crate::quality_ab::run_check(check, answer);
    RefCheck::Scored(v, why)
}

/// One score for one item and metric. `value: None` means unscored, with a content-free code.
#[derive(Debug, Clone, PartialEq)]
pub struct ScoreRow {
    /// Dataset item id.
    pub item_id: String,
    /// Metric name.
    pub metric: String,
    /// Normalised 0..1 score; `None` = unscored.
    pub value: Option<f64>,
    /// Content-free unscored reason code.
    pub unscored_code: Option<String>,
}

/// Per-metric aggregate. `n` counts SCORED rows only; `unscored` counts the rest, so the
/// total rows for the metric = `n + unscored`. Counters saturate at `u32::MAX`.
#[derive(Debug, Clone, PartialEq)]
pub struct MetricAgg {
    /// Metric name.
    pub metric: String,
    /// Scored rows.
    pub n: u32,
    /// Unscored rows (excluded from the statistics).
    pub unscored: u32,
    /// Mean of scored rows; `None` when there are none.
    pub mean: Option<f64>,
    /// Bootstrap CI lower bound; `None` when `n < 2`.
    pub ci_low: Option<f64>,
    /// Bootstrap CI upper bound; `None` when `n < 2`.
    pub ci_high: Option<f64>,
    /// Share of scored rows at or above the threshold; `None` without one.
    pub pass_rate: Option<f64>,
}

/// splitmix64: small deterministic PRNG, local so the crate needs no `rand` dependency.
struct SplitMix64(u64);
impl SplitMix64 {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

/// Percentile bootstrap CI of the mean. `None` when n < 2 (one point says nothing about
/// spread); all-equal data with n >= 2 gives (v, v).
pub(crate) fn bootstrap_ci(vals: &[f64], seed: u64) -> Option<(f64, f64)> {
    if vals.len() < 2 {
        return None;
    }
    let mut rng = SplitMix64(seed);
    let n = vals.len();
    let mut means: Vec<f64> = (0..BOOTSTRAP_RESAMPLES)
        .map(|_| (0..n).map(|_| vals[rng.below(n)]).sum::<f64>() / n as f64)
        .collect();
    means.sort_by(f64::total_cmp);
    let (lo, hi) = percentile_pick(means.len());
    Some((means[lo], means[hi]))
}

/// Indices of the CI bounds in a sorted slice of `len` (>= 1) bootstrap means:
/// lo = floor(tail * (len-1)), hi = ceil((1-tail) * (len-1)), tail = (1 - CI_LEVEL) / 2.
fn percentile_pick(len: usize) -> (usize, usize) {
    let tail = (1.0 - CI_LEVEL) / 2.0;
    let last = len.saturating_sub(1) as f64;
    ((tail * last).floor() as usize, ((1.0 - tail) * last).ceil() as usize)
}

/// Aggregate per metric, sorted by metric name. Non-finite values are treated as unscored.
/// `pass_rate` = share of scored rows with value >= the metric's threshold (None without one);
/// thresholds for metrics with no rows are ignored.
pub fn aggregate(scores: &[ScoreRow], thresholds: &BTreeMap<String, f64>, seed: u64) -> Vec<MetricAgg> {
    let mut by: BTreeMap<&str, (Vec<f64>, u32)> = BTreeMap::new();
    for r in scores {
        let e = by.entry(r.metric.as_str()).or_default();
        match r.value {
            Some(v) if v.is_finite() => e.0.push(v),
            _ => e.1 = e.1.saturating_add(1),
        }
    }
    by.into_iter()
        .map(|(metric, (vals, unscored))| {
            let n = vals.len();
            let mean = (n > 0).then(|| vals.iter().sum::<f64>() / n as f64);
            let ci = bootstrap_ci(&vals, seed);
            let pass_rate = thresholds.get(metric).filter(|_| n > 0)
                .map(|t| vals.iter().filter(|v| **v >= *t).count() as f64 / n as f64);
            MetricAgg {
                metric: metric.to_string(),
                n: u32::try_from(n).unwrap_or(u32::MAX),
                unscored,
                mean,
                ci_low: ci.map(|c| c.0),
                ci_high: ci.map(|c| c.1),
                pass_rate,
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn row(metric: &str, v: Option<f64>) -> ScoreRow {
        ScoreRow { item_id: "i".into(), metric: metric.into(), value: v, unscored_code: v.is_none().then(|| "x".into()) }
    }
    fn unscored_code(p: &RubricParse) -> Option<&'static str> {
        match p { RubricParse::Unscored { code, .. } => Some(code), _ => None }
    }

    #[test]
    fn integral_float_scores_but_fraction_does_not() {
        assert_eq!(parse_rubric_reply("{\"score\":4.0}"), RubricParse::Scored { score: 4, reason: String::new() });
        assert_eq!(unscored_code(&parse_rubric_reply("{\"score\":3.5}")), Some(UNSCORED_BAD_SCORE));
    }

    fn score_of(p: &RubricParse) -> Option<u8> {
        match p { RubricParse::Scored { score, .. } => Some(*score), _ => None }
    }

    #[test]
    fn last_verdict_wins() {
        assert_eq!(score_of(&parse_rubric_reply("{\"score\":2} then {\"score\":5}")), Some(5));
        let r = "Format example: {\"score\": 1, \"reason\": \"example\"}\nMy verdict:\n```json\n{\"score\": 4, \"reason\": \"ok\"}\n```";
        assert_eq!(parse_rubric_reply(r), RubricParse::Scored { score: 4, reason: "ok".into() });
    }

    #[test]
    fn many_braces_before_verdict() {
        let code = "fn f() { if x { y(); } }\n".repeat(300); // 600 code braces
        // 300 braces in score-less objects: each is skipped whole, so it costs one attempt
        // (100 attempts), not three. 900 `{` precede the verdict in total.
        let objs = "{\"a\":{\"b\":{\"c\":1}}} ".repeat(100);
        let r = format!("{code}{objs}{{\"score\":3}}");
        assert_eq!(score_of(&parse_rubric_reply(&r)), Some(3));
    }

    #[test]
    fn long_preamble_then_verdict_and_garbage() {
        let r = format!("{}{{\"score\":5}}", "x".repeat(100 * 1024));
        assert_eq!(score_of(&parse_rubric_reply(&r)), Some(5));
        assert_eq!(unscored_code(&parse_rubric_reply("{{{ }}} {{")), Some(UNSCORED_NO_JSON));
    }

    #[test]
    fn budget_anchors_at_the_end() {
        let junk = "{\"a\":1} ".repeat(400); // 400 score-less objects, more than SCAN_MAX_STARTS
        let r = format!("example {{\"score\":1}} {junk} verdict {{\"score\":4}}");
        assert_eq!(score_of(&parse_rubric_reply(&r)), Some(4));
        // No later verdict: the early score is beyond the budget -> unscored, never stale.
        let r = format!("example {{\"score\":1}} {junk}");
        assert_eq!(unscored_code(&parse_rubric_reply(&r)), Some(UNSCORED_PARSE_BUDGET));
    }

    #[test]
    fn window_larger_than_scan_bytes_verdict_last() {
        let r = format!("{{\"score\":2}} {} {{\"score\":5}}", "y".repeat(SCAN_MAX_BYTES + 1000));
        assert_eq!(score_of(&parse_rubric_reply(&r)), Some(5));
    }

    #[test]
    fn trailing_invalid_score_object_is_unscored_fail_safe() {
        // The last score-bearing object is the verdict even if invalid; an earlier valid one
        // does not rescue it (fail-safe: unscored, not a guess).
        let r = "{\"score\":4} ... template: {\"score\":\"1-5\"}";
        assert_eq!(unscored_code(&parse_rubric_reply(r)), Some(UNSCORED_BAD_SCORE));
    }

    #[test]
    fn known_check_types_drift_guard() {
        for t in crate::quality_ab::KNOWN_CHECK_TYPES {
            let c = json!({"type": t});
            assert!(!crate::quality_ab::run_check(&c, "x").1.starts_with("unknown check type"), "{t}");
            assert_ne!(check_spec_error(&c), Some(CHECK_UNKNOWN_TYPE), "{t}");
        }
    }

    #[test]
    fn quality_ab_check_cases_match_through_reference_check() {
        // Mirrors quality_ab's own run_check test cases (quality_ab.rs tests).
        let fj = json!({"type": "json_fields", "expected": {"name": "x", "n": 2}});
        let cases = [
            (json!({"type": "exact", "expected": "42"}), " 42\n"),
            (json!({"type": "contains", "all": ["a", "b"]}), "a only"),
            (json!({"type": "regex", "pattern": r"^\d+$"}), "abc"),
            (fj.clone(), "Here: ```json\n{\"name\":\"x\",\"n\":2}\n```"),
            (fj.clone(), "{\"name\":\"x\",\"n\":3}"),
            (fj, "no json"),
            (json!({"type": "json_keys", "required": ["a"]}), "{\"a\":1}"),
        ];
        for (c, a) in cases {
            let (v, why) = crate::quality_ab::run_check(&c, a);
            assert_eq!(reference_check(&c, a), RefCheck::Scored(v, why), "{c}");
        }
        assert_eq!(reference_check(&json!({"type": "nope"}), "x"), RefCheck::Unmeasurable(CHECK_UNKNOWN_TYPE));
    }

    #[test]
    fn percentile_picks_on_1000() {
        // lo = floor(0.025 * 999) = floor(24.975) = 24; hi = ceil(0.975 * 999) = ceil(974.025) = 975
        assert_eq!(percentile_pick(1000), (24, 975));
    }

    #[test]
    fn non_finite_values_count_as_unscored() {
        let rows = [row("m", Some(f64::NAN)), row("m", Some(f64::INFINITY)), row("m", Some(0.5))];
        let a = &aggregate(&rows, &BTreeMap::new(), 1)[0];
        assert_eq!((a.n, a.unscored, a.mean), (1, 2, Some(0.5)));
    }

    #[test]
    fn unknown_or_malformed_check_is_unmeasurable() {
        for c in [json!({"type":"nope"}), json!({}), json!({"type":"regex","pattern":"("}), json!({"type":"contains"}),
                  json!({"type":"json_keys"}), json!({"type":"json_fields","expected":{}}), json!({"type":"exact"})] {
            assert!(matches!(reference_check(&c, "x"), RefCheck::Unmeasurable(_)), "{c}");
        }
        assert_eq!(reference_check(&json!({"type":"exact","expected":"a"}), "b"), RefCheck::Scored(0.0, "exact match".into()));
    }

    #[test]
    fn fenced_block_parses() {
        let p = parse_rubric_reply("```json\n{\"score\": 4, \"reason\": \"good\"}\n```");
        assert_eq!(p, RubricParse::Scored { score: 4, reason: "good".into() });
    }

    #[test]
    fn prose_wrapped_json_takes_last_object_with_score() {
        let p = parse_rubric_reply("Sure! {\"score\": 5} was a guess. Final: {\"score\": 2, \"reason\": \"meh\"} {\"note\": 1} done.");
        assert_eq!(p, RubricParse::Scored { score: 2, reason: "meh".into() });
    }

    #[test]
    fn score_zero_and_six_are_unscored() {
        assert_eq!(unscored_code(&parse_rubric_reply("{\"score\":0}")), Some(UNSCORED_BAD_SCORE));
        assert_eq!(unscored_code(&parse_rubric_reply("{\"score\":6}")), Some(UNSCORED_BAD_SCORE));
    }

    #[test]
    fn non_integer_nan_and_string_are_unscored() {
        for r in ["{\"score\":3.5}", "{\"score\":NaN}", "{\"score\":\"NaN\"}", "{\"score\":\"4\"}", "{\"score\":null}", "{\"score\":-1}"] {
            assert!(unscored_code(&parse_rubric_reply(r)).is_some(), "{r}");
        }
    }

    #[test]
    fn prose_without_json_is_unscored_with_raw_kept() {
        let raw = "I think it is fine, maybe four.";
        assert_eq!(parse_rubric_reply(raw), RubricParse::Unscored { code: UNSCORED_NO_JSON, raw: raw.into() });
    }

    #[test]
    fn reason_truncated_and_adversarial_input_does_not_panic() {
        let long = "é".repeat(1000);
        match parse_rubric_reply(&format!("{{\"score\":3,\"reason\":\"{long}\"}}")) {
            RubricParse::Scored { reason, .. } => assert_eq!(reason.chars().count(), REASON_MAX_CHARS),
            other => panic!("{other:?}"),
        }
        let _ = parse_rubric_reply(&"{".repeat(200_000));
        let _ = parse_rubric_reply(&format!("{}{}", "[{".repeat(5000), "}]".repeat(5000)));
        let _ = parse_rubric_reply("{\"score\": 3, 漢字 \u{0}");
        let _ = parse_rubric_reply("");
    }

    #[test]
    fn normalise_maps_1_to_5_onto_0_to_1() {
        assert_eq!([1, 2, 3, 4, 5].map(normalise), [0.0, 0.25, 0.5, 0.75, 1.0]);
    }

    #[test]
    fn reference_check_delegates() {
        let v = |c: Value, a: &str| match reference_check(&c, a) { RefCheck::Scored(v, _) => v, other => panic!("{other:?}") };
        assert_eq!(v(json!({"type":"exact","expected":"42"}), " 42 "), 1.0);
        assert_eq!(v(json!({"type":"contains","all":["a","b"]}), "a only"), 0.5);
        assert_eq!(v(json!({"type":"regex","pattern":"^\\d+$"}), "123"), 1.0);
        assert_eq!(v(json!({"type":"json_fields","expected":{"k":1}}), "{\"k\":1}"), 1.0);
        let c = json!({"type":"json_keys","required":["a"]});
        let (rv, why) = crate::quality_ab::run_check(&c, "{\"a\":0}");
        assert_eq!(reference_check(&c, "{\"a\":0}"), RefCheck::Scored(rv, why));
        assert_eq!(v(c, "not json"), 0.0); // a real failed check is a real 0.0
    }

    fn data() -> Vec<ScoreRow> {
        [0.0, 0.25, 0.5, 0.75, 1.0, 0.5, 0.25, 1.0, 0.75, 0.0].iter().map(|v| row("m", Some(*v))).collect()
    }

    #[test]
    fn ci_deterministic_for_seed_and_differs_across_seeds() {
        // Fine-grained values so different resample sequences land on different percentiles
        // (coarse quarter-step data can give equal CI bounds under two seeds by chance).
        let rows: Vec<ScoreRow> = (0..40u32).map(|i| row("m", Some(((i * 37) % 101) as f64 / 100.0))).collect();
        let t = BTreeMap::new();
        let a = aggregate(&rows, &t, 7);
        assert_eq!(a, aggregate(&rows, &t, 7));
        let b = aggregate(&rows, &t, 8);
        assert!(a[0].ci_low != b[0].ci_low || a[0].ci_high != b[0].ci_high);
    }

    #[test]
    fn ci_contains_mean() {
        let a = &aggregate(&data(), &BTreeMap::new(), 1)[0];
        let m = a.mean.unwrap();
        assert!(a.ci_low.unwrap() <= m && m <= a.ci_high.unwrap());
        assert!(a.ci_low.unwrap() < a.ci_high.unwrap());
    }

    #[test]
    fn all_unscored_gives_mean_none() {
        let t = BTreeMap::from([("m".to_string(), 0.5)]);
        let a = &aggregate(&[row("m", None), row("m", None)], &t, 1)[0];
        assert_eq!((a.n, a.unscored, a.mean, a.ci_low, a.ci_high, a.pass_rate), (0, 2, None, None, None, None));
    }

    #[test]
    fn single_value_and_all_equal_ci_is_the_value() {
        let a = &aggregate(&[row("m", Some(0.75))], &BTreeMap::new(), 1)[0];
        assert_eq!((a.n, a.mean, a.ci_low, a.ci_high), (1, Some(0.75), None, None)); // CI needs n >= 2
        let e = &aggregate(&[row("m", Some(0.5)), row("m", Some(0.5)), row("m", Some(0.5))], &BTreeMap::new(), 1)[0];
        assert_eq!((e.ci_low, e.ci_high), (Some(0.5), Some(0.5)));
    }

    #[test]
    fn hand_derived_example_with_and_without_threshold() {
        // scores [0.0, 0.5, 1.0] plus one unscored row:
        // mean = (0.0 + 0.5 + 1.0) / 3 = 1.5 / 3 = 0.5 (unscored excluded, n = 3, unscored = 1)
        // pass_rate at threshold 0.5: values >= 0.5 are {0.5, 1.0} -> 2 of 3 = 2/3
        let rows = vec![row("acc", Some(0.0)), row("acc", Some(0.5)), row("acc", Some(1.0)), row("acc", None), row("b", Some(1.0))];
        let t = BTreeMap::from([("acc".to_string(), 0.5), ("unknown".to_string(), 0.1)]);
        let out = aggregate(&rows, &t, 3);
        assert_eq!(out.iter().map(|a| a.metric.as_str()).collect::<Vec<_>>(), ["acc", "b"]);
        assert_eq!((out[0].n, out[0].unscored, out[0].mean), (3, 1, Some(0.5)));
        assert!((out[0].pass_rate.unwrap() - 2.0 / 3.0).abs() < 1e-12);
        assert_eq!(out[1].pass_rate, None); // no threshold for "b"
    }
}
