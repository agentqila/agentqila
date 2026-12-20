//! The content-free page-view counter (page-consolidation plan, section 9).
//!
//! What is counted: how many times a dashboard page was opened per day. The only inputs are a route pattern
//! (`/runs/:runId`, never a real id, query or hash) and a day; the only output is a count. No user, session, address,
//! run id, content, timing or referrer ever reaches this module, so none can be stored. The counter is OFF by default
//! (an organization setting); [`record_decision`] is where "off writes nothing" is decided.
//!
//! The database side (a `cc_page_views(page_id, day, count)` upsert, the retention delete) is Python's; the decisions
//! (is this a page id, may it be counted, which day is the retention cutoff, how a window sums up) are here so every
//! front end answers the same way.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Rows older than this many days are deleted.
pub const RETENTION_DAYS: u32 = 90;
/// A page id is at most this long (route patterns are short).
pub const MAX_PAGE_ID_LEN: usize = 64;
/// A page id has at most this many segments.
pub const MAX_SEGMENTS: usize = 5;

/// A lowercase word with single hyphens (`tool-decisions`), or a route parameter (`:runId`). Digits are refused in a
/// word on purpose: a real id (a run id, a span id) has them, a route pattern does not.
fn segment_ok(s: &str) -> bool {
    if let Some(p) = s.strip_prefix(':') {
        return !p.is_empty() && p.len() <= 24 && p.chars().all(|c| c.is_ascii_alphabetic());
    }
    !s.is_empty()
        && s.len() <= 24
        && !s.starts_with('-')
        && !s.ends_with('-')
        && !s.contains("--")
        && s.chars().all(|c| c.is_ascii_lowercase() || c == '-')
}

/// The page id for a route pattern, or `None` when it is not one: the `/w/<workspace>` prefix is dropped, a trailing
/// slash is ignored, and anything that could carry data (a query, a hash, an id, a space, a digit in a word) is refused.
pub fn normalize_page_id(raw: &str) -> Option<String> {
    let mut p = raw;
    if p.is_empty() || p.len() > MAX_PAGE_ID_LEN + 40 || !p.starts_with('/') {
        return None;
    }
    if let Some(rest) = p.strip_prefix("/w/") {
        let (ws, tail) = match rest.find('/') {
            Some(i) => (&rest[..i], &rest[i..]),
            None => (rest, "/"),
        };
        if ws.is_empty() {
            return None;
        }
        p = tail;
    }
    let p = if p.len() > 1 { p.trim_end_matches('/') } else { p };
    let p = if p.is_empty() { "/" } else { p };
    if p.len() > MAX_PAGE_ID_LEN {
        return None;
    }
    if p == "/" {
        return Some("/".to_string());
    }
    let segs: Vec<&str> = p[1..].split('/').collect();
    if segs.len() > MAX_SEGMENTS || !segs.iter().all(|s| segment_ok(s)) {
        return None;
    }
    Some(p.to_string())
}

/// What to do with one report of a page open.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "action", rename_all = "lowercase")]
pub enum Decision {
    /// Add one to the page's count for today.
    Count {
        /// The normalized page id.
        page_id: String,
    },
    /// Write nothing.
    Refuse {
        /// `off` (the setting is off) or `invalid` (not a route pattern).
        reason: &'static str,
    },
}

/// Off writes nothing: with the setting off nothing is looked at, with it on the id must be a route pattern.
pub fn record_decision(enabled: bool, raw_page_id: &str) -> Decision {
    if !enabled {
        return Decision::Refuse { reason: "off" };
    }
    match normalize_page_id(raw_page_id) {
        Some(page_id) => Decision::Count { page_id },
        None => Decision::Refuse { reason: "invalid" },
    }
}

// ---- calendar days (proleptic Gregorian, UTC dates) ----

fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m as i64 + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// Days since 1970-01-01 for a `YYYY-MM-DD` string; `None` when it is not a real date.
pub fn parse_day(s: &str) -> Option<i64> {
    let b = s.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let y: i64 = s[0..4].parse().ok()?;
    let m: u32 = s[5..7].parse().ok()?;
    let d: u32 = s[8..10].parse().ok()?;
    if !(1..=12).contains(&m) || d == 0 {
        return None;
    }
    let n = days_from_civil(y, m, d);
    (civil_from_days(n) == (y, m, d)).then_some(n)
}

/// `YYYY-MM-DD` for days since 1970-01-01.
pub fn format_day(n: i64) -> String {
    let (y, m, d) = civil_from_days(n);
    format!("{y:04}-{m:02}-{d:02}")
}

/// The first day to KEEP: rows with `day < cutoff` are deleted. `retention_days` is clamped to 1..=[`RETENTION_DAYS`]
/// (the counter never keeps more than 90 days, whatever the caller passes).
pub fn cutoff_day(today: &str, retention_days: u32) -> Option<String> {
    let t = parse_day(today)?;
    Some(format_day(t - i64::from(retention_days.clamp(1, RETENTION_DAYS))))
}

// ---- reading ----

/// One stored row.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct ViewRow {
    /// Route pattern.
    pub page_id: String,
    /// `YYYY-MM-DD`.
    pub day: String,
    /// Opens that day.
    pub count: i64,
}

/// A page's total over the window.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct PageTotal {
    /// Route pattern.
    pub page_id: String,
    /// Opens in the window.
    pub total: i64,
    /// Days with at least one open.
    pub days_seen: u32,
    /// Latest day with an open.
    pub last_day: String,
}

/// The window summed up.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Summary {
    /// First day of the window (inclusive).
    pub from: String,
    /// Last day of the window (today, inclusive).
    pub to: String,
    /// Window length in days.
    pub days: u32,
    /// All opens in the window.
    pub total: i64,
    /// Pages, most opened first (ties by page id).
    pub pages: Vec<PageTotal>,
    /// Opens per day over the window, every day present, oldest first.
    pub daily: Vec<(String, i64)>,
}

/// Sum `rows` over the `days` days ending today (clamped to 1..=[`RETENTION_DAYS`]). Rows outside the window, with a
/// bad day, a non-route page id or a negative count are ignored, never an error: a read must not fail on one bad row.
pub fn summarize(rows: &[ViewRow], today: &str, days: u32) -> Option<Summary> {
    let to = parse_day(today)?;
    let days = days.clamp(1, RETENTION_DAYS);
    let from = to - i64::from(days) + 1;
    let mut per_page: BTreeMap<String, (i64, u32, i64)> = BTreeMap::new();
    let mut per_day: BTreeMap<i64, i64> = (from..=to).map(|d| (d, 0)).collect();
    for r in rows {
        let (Some(d), Some(p)) = (parse_day(&r.day), normalize_page_id(&r.page_id)) else { continue };
        if d < from || d > to || r.count <= 0 {
            continue;
        }
        let e = per_page.entry(p).or_insert((0, 0, i64::MIN));
        e.0 += r.count;
        e.1 += 1;
        e.2 = e.2.max(d);
        *per_day.entry(d).or_insert(0) += r.count;
    }
    let mut pages: Vec<PageTotal> = per_page
        .into_iter()
        .map(|(page_id, (total, days_seen, last))| PageTotal { page_id, total, days_seen, last_day: format_day(last) })
        .collect();
    pages.sort_by(|a, b| b.total.cmp(&a.total).then_with(|| a.page_id.cmp(&b.page_id)));
    Some(Summary {
        from: format_day(from),
        to: format_day(to),
        days,
        total: pages.iter().map(|p| p.total).sum(),
        pages,
        daily: per_day.into_iter().map(|(d, c)| (format_day(d), c)).collect(),
    })
}

/// The pages table of a summary as CSV (`page_id,total,days_seen,last_day`); page ids are route patterns, so nothing needs quoting.
pub fn pages_csv(s: &Summary) -> String {
    let mut out = String::from("page_id,total,days_seen,last_day\n");
    for p in &s.pages {
        out.push_str(&format!("{},{},{},{}\n", p.page_id, p.total, p.days_seen, p.last_day));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn route_patterns_pass_everything_else_is_refused() {
        for ok in ["/", "/runs", "/runs/:runId", "/tool-decisions", "/w/ws_a/budget", "/w/ws1", "/settings/audit/", "/cost/limits"] {
            assert!(normalize_page_id(ok).is_some(), "{ok}");
        }
        assert_eq!(normalize_page_id("/w/ws_a/budget").as_deref(), Some("/budget"));
        assert_eq!(normalize_page_id("/w/ws_a").as_deref(), Some("/"));
        assert_eq!(normalize_page_id("/settings/audit/").as_deref(), Some("/settings/audit"));
        for bad in [
            "", "runs", "/runs?x=1", "/runs#a", "/runs/run_8f3a2c", "/runs/abc123", "/Runs", "/a b", "/a//b", "/-a", "/a-", "/a--b",
            "/runs/:run1", "/runs/:", "/w//x", "/a/b/c/d/e/f", "/x\n", "/runs/%2e", "/é",
        ] {
            assert!(normalize_page_id(bad).is_none(), "{bad:?}");
        }
        assert!(normalize_page_id(&format!("/{}", "a".repeat(80))).is_none());
    }

    #[test]
    fn off_writes_nothing() {
        assert_eq!(record_decision(false, "/runs"), Decision::Refuse { reason: "off" });
        assert_eq!(record_decision(false, "garbage"), Decision::Refuse { reason: "off" });
        assert_eq!(record_decision(true, "/runs"), Decision::Count { page_id: "/runs".into() });
        assert_eq!(record_decision(true, "/runs?x=1"), Decision::Refuse { reason: "invalid" });
        assert_eq!(serde_json::to_string(&record_decision(true, "/w/a/runs")).unwrap(), r#"{"action":"count","page_id":"/runs"}"#);
    }

    #[test]
    fn day_arithmetic_and_the_90_day_cutoff() {
        assert_eq!(parse_day("1970-01-01"), Some(0));
        assert_eq!(format_day(parse_day("2026-11-06").unwrap()), "2026-11-06");
        assert!(parse_day("2026-02-30").is_none());
        assert!(parse_day("2026-13-01").is_none());
        assert!(parse_day("26-1-1").is_none());
        assert!(parse_day("2026/11/06").is_none());
        assert_eq!(parse_day("2024-02-29").map(format_day).as_deref(), Some("2024-02-29"));
        assert!(parse_day("2026-02-29").is_none());
        assert_eq!(cutoff_day("2026-11-06", 90).as_deref(), Some("2026-08-08"));
        assert_eq!(cutoff_day("2026-03-01", 90).as_deref(), Some("2025-12-01"));
        assert_eq!(cutoff_day("2026-11-06", 400).as_deref(), Some("2026-08-08"), "never more than 90 days");
        assert_eq!(cutoff_day("2026-11-06", 0).as_deref(), Some("2026-11-05"));
        assert!(cutoff_day("nope", 90).is_none());
    }

    fn row(p: &str, d: &str, c: i64) -> ViewRow {
        ViewRow { page_id: p.into(), day: d.into(), count: c }
    }

    #[test]
    fn a_window_sums_per_page_and_per_day() {
        let rows = vec![
            row("/runs", "2026-11-06", 5),
            row("/runs", "2026-11-05", 2),
            row("/budget", "2026-11-06", 7),
            row("/old", "2026-08-01", 99),
            row("/runs", "2026-10-01", 4),
            row("/bad?x", "2026-11-06", 9),
            row("/runs", "not-a-day", 9),
            row("/runs", "2026-11-04", -3),
            row("/zzz", "2026-11-04", 7),
        ];
        let s = summarize(&rows, "2026-11-06", 7).unwrap();
        assert_eq!((s.from.as_str(), s.to.as_str(), s.days), ("2026-10-31", "2026-11-06", 7));
        assert_eq!(s.total, 21);
        let ids: Vec<_> = s.pages.iter().map(|p| (p.page_id.as_str(), p.total, p.days_seen)).collect();
        assert_eq!(ids, vec![("/budget", 7, 1), ("/runs", 7, 2), ("/zzz", 7, 1)]);
        assert_eq!(s.pages[1].last_day, "2026-11-06");
        assert_eq!(s.daily.len(), 7);
        assert_eq!(s.daily.iter().find(|(d, _)| d == "2026-11-05").unwrap().1, 2);
        assert_eq!(s.daily.iter().find(|(d, _)| d == "2026-11-01").unwrap().1, 0);
        assert_eq!(summarize(&rows, "2026-11-06", 1000).unwrap().days, 90);
        assert!(summarize(&rows, "x", 7).is_none());
    }

    #[test]
    fn csv_has_only_page_id_and_counts() {
        let s = summarize(&[row("/runs", "2026-11-06", 3)], "2026-11-06", 7).unwrap();
        assert_eq!(pages_csv(&s), "page_id,total,days_seen,last_day\n/runs,3,1,2026-11-06\n");
    }
}
