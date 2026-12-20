//! Sampling of structured data over its budget (C3 R3, Task 13): tables and JSON record arrays.
//!
//! A table keeps its header and its column statistics whatever the budget, then the rows that match the task, then
//! the first and last rows, as many as fit; a JSON array of objects keeps the records the same way. Each result
//! carries one `[cc: ...]` note with the counts. Ties go by original row order (no hashing), so the output is
//! deterministic. Under budget the functions return `None` and the caller keeps the bytes.

use crate::select::query_terms;
use cc_frontend::csv_extract::{match_score, pick_rows, CsvExtractConfig, ParsedCsv};
use cc_hir::estimate_tokens;
use serde_json::Value;

/// A sampled table.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TableSample {
    /// The table summary: header, kept rows, one note, column statistics.
    pub text: String,
    /// Rows in the table (duplicates included).
    pub total_rows: usize,
    /// Rows shown.
    pub kept_rows: usize,
    /// Shown rows that matched the task.
    pub matched_rows: usize,
}

/// A sampled record array.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordSample {
    /// The encoded sample followed by one note line.
    pub text: String,
    /// Records in the array.
    pub total: usize,
    /// Records kept.
    pub kept: usize,
    /// Kept records that matched the task.
    pub matched: usize,
}

/// A Markdown pipe table as plain delimited text (rule line dropped, outer pipes trimmed); `None` for other text.
fn unpipe(text: &str) -> Option<String> {
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    let first = lines.first()?.trim();
    if !(first.starts_with('|') && first.ends_with('|') && lines.len() > 1) {
        return None;
    }
    let is_rule = |l: &str| {
        let t = l.trim().trim_matches('|');
        !t.is_empty() && t.chars().all(|c| matches!(c, '-' | ':' | '|' | ' ')) && t.contains('-')
    };
    let rows: Vec<String> = lines
        .iter()
        .enumerate()
        .filter(|(i, l)| !(*i == 1 && is_rule(l)))
        .map(|(_, l)| l.trim().trim_start_matches('|').trim_end_matches('|').to_string())
        .collect();
    Some(rows.join("\n"))
}

/// Sample a table (CSV, TSV, pipe-separated or Markdown) down to `budget_tokens`. The header and the column
/// statistics are always kept; rows matching `task` come first, then the first and last rows. `None` when the text
/// is within budget, is not a parseable table, or sampling would not make it smaller.
pub fn sample_table(text: &str, task: Option<&str>, budget_tokens: u32) -> Option<TableSample> {
    let input_tokens = estimate_tokens(text);
    if input_tokens <= budget_tokens {
        return None;
    }
    let piped = unpipe(text);
    let (source, delimiter) = match &piped {
        Some(p) => (p.as_str(), Some('|')),
        None => (text, None),
    };
    let task_terms = task.map(query_terms).unwrap_or_default();
    // Parsed once: the search below renders the same table for about log2(rows) row limits.
    let config = CsvExtractConfig { max_rows: usize::MAX, sample: true, task_terms, delimiter, ..Default::default() };
    let parsed = ParsedCsv::parse(source, &config)?;
    let run = |max_rows: usize| parsed.render(max_rows);
    let all = run(usize::MAX);
    if all.candidate_rows < 3 {
        return None;
    }
    let best = if estimate_tokens(&all.text) <= budget_tokens {
        all
    } else {
        // The largest row count that fits (token counts grow with the rows), at least two rows.
        let size = |r: &cc_frontend::csv_extract::CsvReport| u64::from(estimate_tokens(&r.text));
        let n = all.candidate_rows;
        let hint = (n as u64 * u64::from(budget_tokens) / u64::from(input_tokens.max(1))) as usize;
        largest_fitting(n, hint.max(3), run, size, u64::from(budget_tokens))
    };
    if estimate_tokens(&best.text) >= input_tokens || best.text.trim().is_empty() {
        return None;
    }
    Some(TableSample { text: best.text, total_rows: best.total_rows, kept_rows: best.shown_rows, matched_rows: best.matched_rows })
}

/// The result of `build(k)` for the largest `k` in `2..n` whose `size` is within `limit` (`build(2)` when even that is
/// not). Sizes never shrink as `k` grows, so the answer is where the fitting probes meet the first one that does not;
/// each probe writes `k` rows, so the probes are few and mostly small: the first is `hint` (the rows a proportional
/// share of the budget would hold), then the point where the line through the last fitting and the last failing
/// probe crosses `limit`, with a bisection every third probe to bound the worst case. `n` is at least 3.
fn largest_fitting<T>(n: usize, hint: usize, build: impl Fn(usize) -> T, size: impl Fn(&T) -> u64, limit: u64) -> T {
    let mut best = build(2);
    let mut lo = 2usize;
    let mut lo_size = size(&best);
    if lo_size > limit {
        return best;
    }
    let cap = n - 1;
    let mut fail: Option<(usize, u64)> = None;
    let mut inc = (hint / 8).max(1);
    let mut probes = 0u32;
    loop {
        let upper = fail.map_or(cap, |(k, _)| k - 1);
        if lo >= upper {
            return best;
        }
        probes += 1;
        let raw = if probes.is_multiple_of(3) {
            (lo + upper).div_ceil(2)
        } else {
            match fail {
                Some((fk, fs)) => {
                    let span = (limit - lo_size) as f64 * (fk - lo) as f64 / (fs - lo_size) as f64;
                    lo + span as usize
                }
                None if probes == 1 => hint,
                None => {
                    let k = lo + inc;
                    inc = inc.saturating_mul(2);
                    k
                }
            }
        };
        let k = raw.clamp(lo + 1, upper);
        let r = build(k);
        let s = size(&r);
        if s <= limit {
            best = r;
            lo = k;
            lo_size = s;
        } else {
            fail = Some((k, s));
        }
    }
}

/// Where the records are: the root array, or the object field holding the largest array of objects.
fn record_path(root: &Value) -> Option<Option<&str>> {
    let objects = |a: &Vec<Value>| a.len() >= 3 && a.iter().all(Value::is_object);
    match root {
        Value::Array(a) if objects(a) => Some(None),
        Value::Object(m) => m
            .iter()
            .filter_map(|(k, v)| match v {
                Value::Array(a) if objects(a) => Some((k.as_str(), estimate_tokens(&v.to_string()))),
                _ => None,
            })
            .max_by(|a, b| a.1.cmp(&b.1).then(b.0.cmp(a.0)))
            .map(|(k, _)| Some(k)),
        _ => None,
    }
}

fn records<'a>(root: &'a Value, path: Option<&str>) -> &'a Vec<Value> {
    let v = match path {
        None => root,
        Some(k) => &root[k],
    };
    v.as_array().expect("record_path found an array")
}

fn with_records(root: &Value, path: Option<&str>, subset: Vec<Value>) -> Value {
    match path {
        None => Value::Array(subset),
        Some(k) => {
            let mut v = root.clone();
            v[k] = Value::Array(subset);
            v
        }
    }
}

/// Sample a JSON array of objects (the root array, or the largest such array field of a root object) down to
/// `budget_tokens`, measured on `encode` (the caller's TOON encoder). Records matching `task` come first, then the
/// first and last records; kept records stay in order; one `[cc: ...]` line follows the encoded sample. `None`
/// when the encoded value is within budget or the value has no record array of 3 or more objects.
pub fn sample_records(value: &Value, task: Option<&str>, budget_tokens: u32, encode: &dyn Fn(&Value) -> String) -> Option<RecordSample> {
    let path = record_path(value)?;
    let all = records(value, path);
    let full = encode(value);
    let full_tokens = estimate_tokens(&full);
    if full_tokens <= budget_tokens {
        return None;
    }
    let terms = task.map(query_terms).unwrap_or_default();
    let scores: Vec<usize> = all.iter().map(|r| match_score(&r.to_string(), &terms)).collect();
    let n = all.len();
    let build = |keep: usize| {
        let picked = pick_rows(&scores, keep);
        let matched = picked.iter().filter(|&&i| scores[i] > 0).count();
        let subset: Vec<Value> = picked.iter().map(|&i| all[i].clone()).collect();
        let how = if terms.is_empty() {
            "first and last records".to_string()
        } else {
            format!("{matched} matched the task, then first and last records")
        };
        let note = format!("[cc: {} of {} records kept ({how}); {} dropped]", picked.len(), n, n - picked.len());
        let text = format!("{}\n{}", encode(&with_records(value, path, subset)), note);
        RecordSample { text, total: n, kept: picked.len(), matched }
    };
    let size = |s: &RecordSample| u64::from(estimate_tokens(&s.text));
    let hint = (n as u64 * u64::from(budget_tokens) / u64::from(full_tokens.max(1))) as usize;
    let best = largest_fitting(n, hint.max(3), build, size, u64::from(budget_tokens));
    (estimate_tokens(&best.text) < full_tokens).then_some(best)
}

#[cfg(test)]
mod search_tests {
    use super::largest_fitting;

    /// A deterministic pseudo-random generator (no dependency).
    fn next(state: &mut u64) -> u64 {
        *state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        *state >> 33
    }

    #[test]
    fn it_finds_the_largest_fitting_count_of_any_non_decreasing_size() {
        let mut st = 7u64;
        for _ in 0..400 {
            let n = 3 + (next(&mut st) % 300) as usize;
            // sizes[k] never shrink as k grows; steps of 0 (ties) up to 40
            let mut sizes = vec![0u64; n];
            for k in 1..n {
                sizes[k] = sizes[k - 1] + next(&mut st) % 41;
            }
            let limit = next(&mut st) % (sizes[n - 1] + 20);
            let hint = 3 + (next(&mut st) % n as u64) as usize;
            let want = (2..n).rev().find(|&k| sizes[k] <= limit).unwrap_or(2);
            let got = largest_fitting(n, hint, |k| k, |k| sizes[*k], limit);
            assert_eq!(got, want, "n={n} limit={limit} hint={hint}");
        }
    }
}
