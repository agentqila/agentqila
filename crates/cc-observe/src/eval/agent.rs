//! Agent metrics (plan 2026-11-07, Task 11): tool-call correctness, trajectory match, step efficiency.
//!
//! Calls are compared by tool name and arguments. An expected argument object matches when every expected key is
//! present in the actual call with an equal value (extra actual arguments are allowed); an expected call with no
//! `args` accepts any arguments. `None` always means "not measurable", never 0. Results name tools and argument keys
//! only: never argument values.

use serde_json::Value;

pub use super::dataset::ExpectedTool;

/// A tool call the agent made.
#[derive(Debug, Clone, PartialEq)]
pub struct ToolCall {
    /// Tool name.
    pub name: String,
    /// Arguments as the agent passed them.
    pub args: Option<Value>,
}

/// How strictly expected and actual calls are compared.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// The same calls, no extra calls (order ignored).
    Exact,
    /// Every expected call was made; extra calls are fine (order ignored).
    Subset,
    /// Every expected call was made in the expected order; extra calls are fine.
    Ordered,
}

/// One expected call whose tool was called with a wrong or missing argument.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArgMismatch {
    /// Tool name.
    pub tool: String,
    /// The argument key that was wrong or absent.
    pub arg: String,
}

/// Tool-call correctness for one item.
#[derive(Debug, Clone, PartialEq)]
pub struct ToolCallScore {
    /// Share of calls that were right (see [`tool_call_correctness`]); `None` when nothing was expected.
    pub score: Option<f64>,
    /// True when nothing is missing, no argument is wrong, the order holds (Ordered) and no call is extra (Exact).
    pub ok: bool,
    /// Expected tools never called.
    pub missing: Vec<String>,
    /// Tools called but not expected.
    pub unexpected: Vec<String>,
    /// Expected calls whose tool was called with a wrong argument.
    pub arg_mismatches: Vec<ArgMismatch>,
}

/// Compare expected with actual calls. Score: Subset and Ordered = right calls / expected; Exact = right calls /
/// max(expected, actual). Ordered counts only the longest in-order run of right calls.
pub fn tool_call_correctness(expected: &[ExpectedTool], actual: &[ToolCall], mode: Mode) -> ToolCallScore {
    if expected.is_empty() {
        return ToolCallScore {
            score: None,
            ok: actual.is_empty() || mode != Mode::Exact,
            missing: vec![],
            unexpected: actual.iter().map(|c| c.name.clone()).collect(),
            arg_mismatches: vec![],
        };
    }
    let mut used = vec![false; actual.len()];
    let (mut missing, mut mismatches) = (Vec::new(), Vec::new());
    let mut matched_at: Vec<Option<usize>> = Vec::with_capacity(expected.len());
    // Exact matches first, across all expected calls, so a later exact match is not stolen by an earlier near miss.
    for e in expected {
        let exact = (0..actual.len()).find(|&i| !used[i] && actual[i].name == e.name && arg_mismatch(e, &actual[i]).is_none());
        if let Some(i) = exact {
            used[i] = true;
        }
        matched_at.push(exact);
    }
    // Then the leftovers: pair an unmatched expected call with an unused call of the same tool (a wrong argument).
    for (e, m) in expected.iter().zip(&matched_at) {
        if m.is_some() {
            continue;
        }
        match (0..actual.len()).find(|&i| !used[i] && actual[i].name == e.name) {
            Some(i) => {
                used[i] = true;
                let arg = arg_mismatch(e, &actual[i]).unwrap_or_default();
                mismatches.push(ArgMismatch { tool: e.name.clone(), arg });
            }
            None => missing.push(e.name.clone()),
        }
    }
    let unexpected: Vec<String> = actual.iter().zip(&used).filter(|(_, u)| !**u).map(|(c, _)| c.name.clone()).collect();
    let right = matched_at.iter().flatten().count();
    let in_order = longest_increasing(&matched_at.iter().flatten().copied().collect::<Vec<_>>());
    let credited = if mode == Mode::Ordered { in_order } else { right };
    let denom = if mode == Mode::Exact { expected.len().max(actual.len()) } else { expected.len() };
    let order_ok = mode != Mode::Ordered || in_order == right;
    let ok = missing.is_empty() && mismatches.is_empty() && order_ok && (mode != Mode::Exact || unexpected.is_empty());
    ToolCallScore { score: Some(credited as f64 / denom as f64), ok, missing, unexpected, arg_mismatches: mismatches }
}

/// The first expected argument key the actual call gets wrong or lacks; `None` when the arguments match.
fn arg_mismatch(e: &ExpectedTool, a: &ToolCall) -> Option<String> {
    let want = e.args.as_ref()?;
    match (want, a.args.as_ref()) {
        (Value::Object(w), Some(Value::Object(got))) => w.iter().find(|(k, v)| got.get(*k) != Some(*v)).map(|(k, _)| k.clone()),
        (Value::Object(w), _) => w.keys().next().cloned().or(Some(String::new())),
        (w, Some(g)) if w == g => None,
        _ => Some(String::new()),
    }
}

/// Length of the longest strictly increasing subsequence.
fn longest_increasing(v: &[usize]) -> usize {
    let mut best = vec![1usize; v.len()];
    for i in 0..v.len() {
        for j in 0..i {
            if v[j] < v[i] {
                best[i] = best[i].max(best[j] + 1);
            }
        }
    }
    best.into_iter().max().unwrap_or(0)
}

/// Order-aware similarity of two tool-name sequences: longest common subsequence / the longer length.
pub fn trajectory_match(expected: &[String], actual: &[String]) -> Option<f64> {
    if expected.is_empty() {
        return None;
    }
    let (n, m) = (expected.len(), actual.len());
    let mut dp = vec![vec![0usize; m + 1]; n + 1];
    for i in 1..=n {
        for j in 1..=m {
            dp[i][j] = if expected[i - 1] == actual[j - 1] { dp[i - 1][j - 1] + 1 } else { dp[i - 1][j].max(dp[i][j - 1]) };
        }
    }
    Some(dp[n][m] as f64 / n.max(m) as f64)
}

/// `min(1, expected / actual)`. `None` when either is zero (not recorded or not set).
pub fn step_efficiency(expected_steps: u32, actual_steps: u32) -> Option<f64> {
    if expected_steps == 0 || actual_steps == 0 {
        return None;
    }
    Some((expected_steps as f64 / actual_steps as f64).min(1.0))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn exp(name: &str, args: Option<Value>) -> ExpectedTool {
        ExpectedTool { name: name.into(), args }
    }
    fn act(name: &str, args: Option<Value>) -> ToolCall {
        ToolCall { name: name.into(), args }
    }

    #[test]
    fn a_wrong_argument_is_a_failure_naming_the_argument() {
        let s = tool_call_correctness(
            &[exp("get_weather", Some(json!({"city": "Oslo", "unit": "c"})))],
            &[act("get_weather", Some(json!({"city": "Bergen", "unit": "c"})))],
            Mode::Subset,
        );
        assert!(!s.ok);
        assert_eq!(s.arg_mismatches, vec![ArgMismatch { tool: "get_weather".into(), arg: "city".into() }]);
        assert_eq!(s.score, Some(0.0));
        assert!(s.missing.is_empty(), "the tool was called; its argument was wrong");
        let dbg = format!("{s:?}");
        assert!(!dbg.contains("Bergen") && !dbg.contains("Oslo"), "argument values never appear in the result");
    }

    #[test]
    fn a_missing_argument_is_named_and_extra_actual_arguments_are_fine() {
        let s = tool_call_correctness(&[exp("t", Some(json!({"a": 1})))], &[act("t", Some(json!({"b": 2})))], Mode::Subset);
        assert_eq!(s.arg_mismatches[0].arg, "a");
        let s = tool_call_correctness(&[exp("t", Some(json!({"a": 1})))], &[act("t", Some(json!({"a": 1, "z": 9})))], Mode::Subset);
        assert!(s.ok && s.score == Some(1.0));
        let s = tool_call_correctness(&[exp("t", None)], &[act("t", Some(json!({"anything": true})))], Mode::Exact);
        assert!(s.ok, "no expected args accepts any arguments");
    }

    #[test]
    fn an_extra_harmless_tool_passes_subset_but_not_exact() {
        let e = [exp("search", None)];
        let a = [act("search", None), act("log", None)];
        let sub = tool_call_correctness(&e, &a, Mode::Subset);
        assert!(sub.ok && sub.score == Some(1.0) && sub.unexpected == vec!["log"]);
        let ex = tool_call_correctness(&e, &a, Mode::Exact);
        assert!(!ex.ok && ex.score == Some(0.5), "1 right of max(1, 2)");
    }

    #[test]
    fn a_missing_tool_is_reported() {
        let s = tool_call_correctness(&[exp("a", None), exp("b", None)], &[act("a", None)], Mode::Subset);
        assert_eq!((s.missing.clone(), s.score, s.ok), (vec!["b".to_string()], Some(0.5), false));
    }

    #[test]
    fn an_order_swap_fails_ordered_but_not_subset() {
        let e = [exp("a", None), exp("b", None)];
        let a = [act("b", None), act("a", None)];
        let o = tool_call_correctness(&e, &a, Mode::Ordered);
        assert!(!o.ok && o.score == Some(0.5), "{o:?}");
        assert!(tool_call_correctness(&e, &a, Mode::Subset).ok);
        assert!(tool_call_correctness(&e, &[act("a", None), act("x", None), act("b", None)], Mode::Ordered).ok);
    }

    #[test]
    fn repeated_expected_calls_need_repeated_actual_calls() {
        let e = [exp("a", None), exp("a", None)];
        assert!(!tool_call_correctness(&e, &[act("a", None)], Mode::Subset).ok);
        assert!(tool_call_correctness(&e, &[act("a", None), act("a", None)], Mode::Exact).ok);
    }

    #[test]
    fn nothing_expected_is_not_measurable() {
        let s = tool_call_correctness(&[], &[act("a", None)], Mode::Subset);
        assert_eq!(s.score, None);
        assert_eq!(s.unexpected, vec!["a"]);
    }

    #[test]
    fn exact_matches_are_taken_first_then_the_mismatches_are_paired() {
        // expected t{a:1}, t{a:2}; actual t{a:2}, t{a:3}: the second expected call matches exactly, the first pairs with
        // the leftover (a wrong argument), so one of two is right.
        let s = tool_call_correctness(
            &[exp("t", Some(json!({"a": 1}))), exp("t", Some(json!({"a": 2})))],
            &[act("t", Some(json!({"a": 2}))), act("t", Some(json!({"a": 3})))],
            Mode::Subset,
        );
        assert_eq!(s.score, Some(0.5));
        assert_eq!(s.arg_mismatches, vec![ArgMismatch { tool: "t".into(), arg: "a".into() }]);
        assert!(s.missing.is_empty() && s.unexpected.is_empty() && !s.ok);
    }

    #[test]
    fn empty_expected_and_actual_are_explicit_cases() {
        for mode in [Mode::Exact, Mode::Subset, Mode::Ordered] {
            let both = tool_call_correctness(&[], &[], mode);
            assert_eq!((both.score, both.ok, both.missing.len(), both.unexpected.len()), (None, true, 0, 0), "{mode:?}");
            let none_made = tool_call_correctness(&[exp("a", None), exp("b", None)], &[], mode);
            assert_eq!((none_made.score, none_made.ok), (Some(0.0), false), "{mode:?}");
            assert_eq!(none_made.missing, vec!["a", "b"]);
        }
        let extra = tool_call_correctness(&[], &[act("x", None)], Mode::Exact);
        assert_eq!((extra.score, extra.ok), (None, false), "nothing expected but a call made is not ok in Exact mode");
    }

    #[test]
    fn trajectory_is_lcs_over_the_longer_length() {
        let v = |x: &[&str]| x.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(trajectory_match(&v(&["a", "b", "c"]), &v(&["a", "b", "c"])), Some(1.0));
        assert_eq!(trajectory_match(&v(&["a", "b", "c"]), &v(&["a", "c"])), Some(2.0 / 3.0));
        assert_eq!(trajectory_match(&v(&["a", "b"]), &v(&["b", "a"])), Some(0.5));
        assert_eq!(trajectory_match(&v(&["a"]), &v(&["x", "y", "a", "z"])), Some(0.25));
        assert_eq!(trajectory_match(&v(&["a"]), &[]), Some(0.0));
        assert_eq!(trajectory_match(&[], &v(&["a"])), None);
    }

    #[test]
    fn ten_steps_for_an_expected_five_is_half() {
        assert_eq!(step_efficiency(5, 10), Some(0.5));
        assert_eq!(step_efficiency(5, 5), Some(1.0));
        assert_eq!(step_efficiency(5, 3), Some(1.0), "fewer steps is not penalised");
        assert_eq!(step_efficiency(0, 3), None);
        assert_eq!(step_efficiency(5, 0), None);
    }
}
