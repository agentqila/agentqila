//! Per-rule firing activity over time: the buckets behind the Guard rules table's sparklines and the expanded rule chart.
//!
//! The database counts firings per rule per UTC hour (the only grouping it does). This module owns everything else: the range
//! (24h hourly, 7d and 30d daily, UTC-aligned, the newest bucket is the current hour or day), dense zero-filled series, totals,
//! the peak bucket, and the caps (at most [`MAX_RULES`] rules and [`MAX_BUCKETS`] buckets per call). Counts only: no message,
//! rule text or run leaves it. Python supplies the rows and the clock and calls [`activity_json`].

use serde::Deserialize;
use serde_json::{json, Map, Value};

/// Most rules one call answers for (the rest are dropped and `capped` says so).
pub const MAX_RULES: usize = 24;
/// Most buckets in any range.
pub const MAX_BUCKETS: usize = 30;
const HOUR: i64 = 3600;
const DAY: i64 = 86_400;

/// One database row: a rule's count of one kind in one UTC hour (`hour` = epoch seconds at the start of that hour).
/// `kind`: `fired` (enforced, an action took effect), `would_fire` (shadow) or `blocked` (fired, and a block was among the actions).
#[derive(Debug, Deserialize)]
pub struct HourRow(pub String, pub i64, pub String, pub i64);

/// The window of a range: (bucket seconds, bucket count, unit name).
pub fn window(range: &str) -> Option<(i64, usize, &'static str)> {
    match range {
        "24h" => Some((HOUR, 24, "hour")),
        "7d" => Some((DAY, 7, "day")),
        "30d" => Some((DAY, 30, "day")),
        _ => None,
    }
}

fn floor_to(t: i64, step: i64) -> i64 {
    t.div_euclid(step) * step
}

/// The answer for `ids` (capped) over `range` at `now` (epoch seconds), from the hourly `rows`. Err names a bad range.
pub fn activity(rows: &[HourRow], ids: &[String], range: &str, now: i64) -> Result<Value, String> {
    let (step, n, unit) = window(range).ok_or_else(|| format!("unknown range {range:?}; use 24h, 7d or 30d"))?;
    debug_assert!(n <= MAX_BUCKETS);
    let end = floor_to(now, step);              // start of the newest bucket
    let start = end - step * (n as i64 - 1);    // start of the oldest bucket
    let capped = ids.len() > MAX_RULES;
    let ids: Vec<&String> = ids.iter().take(MAX_RULES).collect();
    let mut series: Vec<(Vec<i64>, Vec<i64>, Vec<i64>)> = ids.iter().map(|_| (vec![0; n], vec![0; n], vec![0; n])).collect();
    for HourRow(rule, hour, kind, count) in rows {
        let Some(at) = ids.iter().position(|i| *i == rule) else { continue };
        let b = floor_to(*hour, step);
        if b < start || b > end || *count <= 0 {
            continue;
        }
        let idx = ((b - start) / step) as usize;
        let s = &mut series[at];
        match kind.as_str() {
            "fired" => s.0[idx] += count,
            "would_fire" => s.1[idx] += count,
            "blocked" => s.2[idx] += count,
            _ => {}
        }
    }
    let mut rules = Map::new();
    for (id, (fired, would, blocked)) in ids.iter().zip(series) {
        let peak = fired.iter().enumerate().max_by_key(|(i, v)| (**v, std::cmp::Reverse(*i))).filter(|(_, v)| **v > 0);
        let last = fired.iter().rposition(|v| *v > 0);
        rules.insert((*id).clone(), json!({
            "fired": fired, "would_fire": would, "blocked": blocked,
            "total_fired": fired.iter().sum::<i64>(), "total_would_fire": would.iter().sum::<i64>(), "total_blocked": blocked.iter().sum::<i64>(),
            "peak": peak.map(|(i, v)| json!({"index": i, "fired": v})),
            "last_bucket": last,
        }));
    }
    let starts: Vec<i64> = (0..n as i64).map(|i| start + i * step).collect();
    Ok(json!({"range": range, "unit": unit, "bucket_seconds": step, "buckets": n, "starts": starts, "rules": rules, "capped": capped, "max_rules": MAX_RULES}))
}

/// The JSON entry point Python calls: `rows_json` = `[[rule_id, hour_epoch, kind, count], ...]`, `ids_json` = `["rule", ...]`.
pub fn activity_json(rows_json: &str, ids_json: &str, range: &str, now: i64) -> Result<String, String> {
    let rows: Vec<HourRow> = serde_json::from_str(rows_json).map_err(|e| format!("rows: {e}"))?;
    let ids: Vec<String> = serde_json::from_str(ids_json).map_err(|e| format!("ids: {e}"))?;
    activity(&rows, &ids, range, now).map(|v| v.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: i64 = 1_700_000_000 + 1234; // some moment inside an hour and a day
    fn row(rule: &str, hour: i64, kind: &str, n: i64) -> HourRow { HourRow(rule.into(), hour, kind.into(), n) }
    fn ids(v: &[&str]) -> Vec<String> { v.iter().map(|s| s.to_string()).collect() }

    #[test]
    fn seven_days_are_seven_dense_daily_buckets_ending_today() {
        let day = floor_to(NOW, DAY);
        let rows = vec![row("a", day + 3600, "fired", 2), row("a", day + 7200, "fired", 3), row("a", day - DAY, "would_fire", 4), row("a", day - 6 * DAY, "fired", 1)];
        let v = activity(&rows, &ids(&["a"]), "7d", NOW).unwrap();
        assert_eq!(v["buckets"], 7);
        assert_eq!(v["starts"].as_array().unwrap().len(), 7);
        assert_eq!(v["starts"][6], day);
        let a = &v["rules"]["a"];
        assert_eq!(a["fired"], json!([1, 0, 0, 0, 0, 0, 5]));
        assert_eq!(a["would_fire"], json!([0, 0, 0, 0, 0, 4, 0]));
        assert_eq!(a["total_fired"], 6);
        assert_eq!(a["peak"], json!({"index": 6, "fired": 5}));
        assert_eq!(a["last_bucket"], 6);
    }

    #[test]
    fn day_24h_is_hourly_and_ignores_rows_outside_the_window() {
        let hour = floor_to(NOW, HOUR);
        let rows = vec![row("a", hour, "fired", 1), row("a", hour - 23 * HOUR, "fired", 2), row("a", hour - 24 * HOUR, "fired", 9), row("a", hour + HOUR, "fired", 9)];
        let v = activity(&rows, &ids(&["a"]), "24h", NOW).unwrap();
        assert_eq!(v["unit"], "hour");
        let f = v["rules"]["a"]["fired"].as_array().unwrap();
        assert_eq!(f.len(), 24);
        assert_eq!(f[0], 2);
        assert_eq!(f[23], 1);
        assert_eq!(v["rules"]["a"]["total_fired"], 3);
    }

    #[test]
    fn thirty_days_sum_hours_into_days_and_a_quiet_rule_is_all_zero_with_no_peak() {
        let day = floor_to(NOW, DAY);
        let rows = vec![row("a", day - 29 * DAY + 5 * HOUR, "blocked", 2), row("a", day - 29 * DAY + 6 * HOUR, "blocked", 1)];
        let v = activity(&rows, &ids(&["a", "quiet"]), "30d", NOW).unwrap();
        assert_eq!(v["rules"]["a"]["blocked"][0], 3);
        let q = &v["rules"]["quiet"];
        assert_eq!(q["fired"].as_array().unwrap().len(), 30);
        assert_eq!(q["total_fired"], 0);
        assert!(q["peak"].is_null() && q["last_bucket"].is_null());
    }

    #[test]
    fn caps_the_rule_count_and_rejects_a_bad_range() {
        let many: Vec<String> = (0..30).map(|i| format!("r{i}")).collect();
        let v = activity(&[], &many, "7d", NOW).unwrap();
        assert_eq!(v["rules"].as_object().unwrap().len(), MAX_RULES);
        assert_eq!(v["capped"], true);
        assert!(activity(&[], &[], "90d", NOW).is_err());
        // a rule that was not asked for is ignored; a negative count never subtracts
        let v = activity(&[row("zzz", floor_to(NOW, DAY), "fired", 5), row("a", floor_to(NOW, DAY), "fired", -3)], &ids(&["a"]), "7d", NOW).unwrap();
        assert!(v["rules"].get("zzz").is_none());
        assert_eq!(v["rules"]["a"]["total_fired"], 0);
    }

    #[test]
    fn json_entry_point_round_trips() {
        let day = floor_to(NOW, DAY);
        let rows = format!("[[\"a\",{},\"fired\",4]]", day + 10);
        let out = activity_json(&rows, "[\"a\"]", "7d", NOW).unwrap();
        let v: Value = serde_json::from_str(&out).unwrap();
        assert_eq!(v["rules"]["a"]["total_fired"], 4);
        assert!(activity_json("nope", "[]", "7d", NOW).is_err());
    }
}
