//! Per-agent duration, token and cost statistics.

use crate::analysis::{model_prices, Prices};
use crate::transcript::{Session, UsageRow};
use serde::Serialize;
use std::collections::HashMap;

/// Statistics for one agent.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct AgentStats {
    /// Agent id.
    pub agent: String,
    /// Agent label.
    pub label: String,
    /// Parent agent id.
    pub parent: Option<String>,
    /// Most frequent model.
    pub model: String,
    /// First timestamp.
    pub start: String,
    /// Last timestamp.
    pub end: String,
    /// Seconds between start and end.
    pub duration_s: f64,
    /// Assistant messages with usage.
    pub turns: u32,
    /// Tool calls made.
    pub tool_calls: u32,
    /// Fresh input tokens.
    pub input_tokens: u64,
    /// Cache read tokens.
    pub cache_read_tokens: u64,
    /// Cache write tokens (all lifetimes).
    pub cache_write_tokens: u64,
    /// Subset of cache write tokens written to the 1-hour cache.
    pub cache_write_1h_tokens: u64,
    /// Output tokens.
    pub output_tokens: u64,
    /// Cost in dollars (sum of the four components below).
    pub cost: f64,
    /// Cost of fresh input tokens.
    pub cost_input: f64,
    /// Cost of cache writes (5-minute and 1-hour).
    pub cost_cache_write: f64,
    /// Cost of cache reads.
    pub cost_cache_read: f64,
    /// Cost of output tokens.
    pub cost_output: f64,
}

/// Model name Claude Code gives locally generated messages (no API call).
pub const SYNTHETIC_MODEL: &str = "<synthetic>";

/// Dollar cost of one usage row split into (input, cache write, cache read, output).
///
/// Cache writes in `cache_write_1h` are priced at the 1-hour rate, the rest
/// at the 5-minute rate.
pub fn row_costs(p: &Prices, u: &UsageRow) -> [f64; 4] {
    let w1 = u.cache_write_1h.min(u.cache_write);
    let w5 = u.cache_write - w1;
    [
        u.input as f64 * p.input / 1e6,
        (w5 as f64 * p.cache_write + w1 as f64 * p.cache_write_1h) / 1e6,
        u.cache_read as f64 * p.cache_read / 1e6,
        u.output as f64 * p.output / 1e6,
    ]
}

/// Parse `YYYY-MM-DDTHH:MM:SS(.fff)Z` into seconds since the Unix epoch.
pub fn parse_rfc3339(t: &str) -> Option<f64> {
    let b = t.as_bytes();
    if b.len() < 20 || !t.is_ascii() || b[4] != b'-' || b[7] != b'-' || b[10] != b'T' || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let n = |r: std::ops::Range<usize>| t[r].parse::<i64>().ok();
    let (y, m, d) = (n(0..4)?, n(5..7)?, n(8..10)?);
    let (h, mi, s) = (n(11..13)?, n(14..16)?, n(17..19)?);
    let mut frac = 0.0;
    let mut rest = &t[19..];
    if let Some(r) = rest.strip_prefix('.') {
        let digits = r.len() - r.trim_start_matches(|c: char| c.is_ascii_digit()).len();
        if digits == 0 {
            return None;
        }
        frac = format!("0.{}", &r[..digits]).parse::<f64>().ok()?;
        rest = &r[digits..];
    }
    if rest != "Z" || !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    let (yy, mm) = if m <= 2 { (y - 1, m + 9) } else { (y, m - 3) };
    let era = yy.div_euclid(400);
    let yoe = yy - era * 400;
    let doy = (153 * mm + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    Some((days * 86400 + h * 3600 + mi * 60 + s) as f64 + frac)
}

/// Compute per-agent statistics for a session, in agent order.
pub fn agent_stats(session: &Session) -> Vec<AgentStats> {
    session
        .agents
        .iter()
        .map(|a| {
            let rows: Vec<_> = session.usage.iter().filter(|u| u.agent == a.id).collect();
            let turns: Vec<_> = session.turns.iter().filter(|t| t.agent == a.id).collect();
            let end = turns
                .iter()
                .map(|t| t.time.as_str())
                .chain(rows.iter().map(|u| u.time.as_str()))
                .filter(|t| !t.is_empty())
                .max()
                .unwrap_or(a.first_time.as_str())
                .to_string();
            let duration_s = match (parse_rfc3339(&a.first_time), parse_rfc3339(&end)) {
                (Some(s), Some(e)) => (e - s).max(0.0),
                _ => 0.0,
            };
            let real = || rows.iter().filter(|u| u.model != SYNTHETIC_MODEL);
            let mut counts: HashMap<&str, u32> = HashMap::new();
            for u in real().filter(|u| !u.model.is_empty()) {
                *counts.entry(u.model.as_str()).or_default() += 1;
            }
            let model = counts
                .iter()
                .max_by(|x, y| x.1.cmp(y.1).then_with(|| y.0.cmp(x.0)))
                .map(|(m, _)| m.to_string())
                .unwrap_or_default();
            let mut parts = [0.0f64; 4];
            for u in &rows {
                let c = row_costs(&model_prices(&u.model), u);
                for (p, x) in parts.iter_mut().zip(c) {
                    *p += x;
                }
            }
            AgentStats {
                agent: a.id.clone(),
                label: a.label.clone(),
                parent: a.parent.clone(),
                model,
                start: a.first_time.clone(),
                end,
                duration_s,
                turns: real().count() as u32,
                tool_calls: turns.iter().map(|t| t.calls.len() as u32).sum(),
                input_tokens: rows.iter().map(|u| u.input).sum(),
                cache_read_tokens: rows.iter().map(|u| u.cache_read).sum(),
                cache_write_tokens: rows.iter().map(|u| u.cache_write).sum(),
                cache_write_1h_tokens: rows.iter().map(|u| u.cache_write_1h.min(u.cache_write)).sum(),
                output_tokens: rows.iter().map(|u| u.output).sum(),
                cost: parts.iter().sum(),
                cost_input: parts[0],
                cost_cache_write: parts[1],
                cost_cache_read: parts[2],
                cost_output: parts[3],
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::transcript::load_session;
    use serde_json::Value;
    use std::path::Path;

    fn stats() -> Vec<AgentStats> {
        let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/session/s1.jsonl");
        agent_stats(&load_session(&p).unwrap())
    }

    fn get<'a>(v: &'a [AgentStats], id: &str) -> &'a AgentStats {
        v.iter().find(|a| a.agent == id).unwrap()
    }

    #[test]
    fn main_dedupes_streaming_rewrites_keeping_last() {
        let v = stats();
        let m = get(&v, "main");
        assert_eq!((m.turns, m.tool_calls), (2, 3));
        assert_eq!(
            (m.input_tokens, m.cache_read_tokens, m.cache_write_tokens, m.output_tokens),
            (1100, 2200, 3300, 550)
        );
        assert_eq!(m.model, "claude-opus-5-5");
        assert!((m.cost - 0.03234).abs() < 1e-12, "{}", m.cost);
        assert_eq!(m.duration_s, 3.0);
    }

    #[test]
    fn mixed_models_price_per_row_and_pick_most_frequent() {
        let v = stats();
        let a = get(&v, "a1");
        assert_eq!(a.model, "claude-sonnet-5-5");
        assert_eq!((a.turns, a.tool_calls), (3, 3));
        assert_eq!((a.input_tokens, a.output_tokens), (16, 45));
        assert!((a.cost - 0.0005571).abs() < 1e-12, "{}", a.cost);
        assert_eq!(a.duration_s, 51.0);
        assert_eq!(a.parent.as_deref(), Some("main"));
    }

    #[test]
    fn agent_without_usage_is_zero() {
        let v = stats();
        let b = get(&v, "b1");
        assert_eq!((b.turns, b.input_tokens, b.cost), (0, 0, 0.0));
        assert_eq!(b.model, "");
        assert_eq!(b.duration_s, 1.0);
    }

    #[test]
    fn parses_timestamps() {
        assert_eq!(parse_rfc3339("1970-01-01T00:00:00Z"), Some(0.0));
        assert_eq!(parse_rfc3339("2026-01-01T00:00:01.500Z"), Some(1767225601.5));
        assert_eq!(parse_rfc3339("garbage"), None);
        assert_eq!(parse_rfc3339(""), None);
    }

    #[test]
    fn model_families() {
        assert_eq!(model_prices("claude-sonnet-5-5").output, 10.0);
        assert_eq!(model_prices("claude-haiku-5").cache_read, 0.01); // the table prices claude-haiku-5-5 at 0.01
        assert_eq!(model_prices("fable-x").input, 10.0);
        assert_eq!(model_prices("mystery"), Prices::anthropic_opus());
        assert_eq!(Prices::anthropic_opus().output, 20.0);
    }

    #[test]
    fn price_table_is_the_one_shared_table() {
        // (model, input, cache read, output): rows of cc-rules data/prices.json (python/tests/data/price_table_golden.json)
        for (m, i, r, o) in [
            ("claude-opus-5-5", 4.0, 0.20, 20.0),
            ("claude-sonnet-5-5", 2.0, 0.10, 10.0),
            ("claude-haiku-4-5", 1.0, 0.10, 5.0),
            ("claude-fable-5-1", 10.0, 0.25, 50.0),
            ("claude-opus-4-20250514", 15.0, 1.50, 75.0),
            ("claude-sonnet-4-20250514", 3.0, 0.30, 15.0),
            ("claude-opus-4-6", 5.0, 0.50, 25.0),
            ("claude-sonnet-4-6", 3.0, 0.30, 15.0),
        ] {
            let p = model_prices(m);
            assert_eq!((p.input, p.cache_read, p.output), (i, r, o), "{m}");
            assert!((p.cache_write - 1.25 * i).abs() < 1e-12 && (p.cache_write_1h - 2.0 * i).abs() < 1e-12, "{m}");
        }
    }

    #[test]
    fn every_priced_model_equals_the_shared_table() {
        let table: Value = serde_json::from_str(cc_rules::cost::BUNDLED_PRICES).unwrap();
        for entry in table["models"].as_array().unwrap() {
            let (name, row) = (entry[0].as_str().unwrap(), &entry[1]);
            if !name.starts_with("claude") {
                continue;
            }
            let p = model_prices(name);
            let f = |k: &str| row[k].as_f64().unwrap();
            assert_eq!((p.input, p.cache_read, p.output), (f("input"), f("cached_input"), f("output")), "{name}");
        }
    }

    fn session_from(lines: &[&str]) -> Vec<AgentStats> {
        let d = std::env::temp_dir().join(format!("cc-handoff-tier-{}-{}", std::process::id(), lines.len()));
        std::fs::create_dir_all(&d).unwrap();
        let p = d.join("m.jsonl");
        std::fs::write(&p, lines.join("\n")).unwrap();
        let v = agent_stats(&load_session(&p).unwrap());
        let _ = std::fs::remove_dir_all(&d);
        v
    }

    #[test]
    fn tiered_cache_writes_synthetic_rows_and_cost_components() {
        let v = session_from(&[
            // 1h breakdown: 600 at 5m ($5/M), 400 at 1h ($8/M)
            r#"{"timestamp":"2026-01-01T00:00:00.000Z","message":{"role":"assistant","id":"m1","model":"claude-opus-5-5","usage":{"input_tokens":100,"cache_read_input_tokens":1000,"cache_creation_input_tokens":1000,"cache_creation":{"ephemeral_5m_input_tokens":600,"ephemeral_1h_input_tokens":400},"output_tokens":10}}}"#,
            // no breakdown: all 1000 at the 5m rate
            r#"{"timestamp":"2026-01-01T00:00:01.000Z","message":{"role":"assistant","id":"m2","model":"claude-opus-5-5","usage":{"input_tokens":0,"cache_creation_input_tokens":1000,"output_tokens":0}}}"#,
            // synthetic: not a turn, not a model vote
            r#"{"timestamp":"2026-01-01T00:00:02.000Z","message":{"role":"assistant","id":"m3","model":"<synthetic>","usage":{"input_tokens":0,"output_tokens":0}}}"#,
            r#"{"timestamp":"2026-01-01T00:00:03.000Z","message":{"role":"assistant","id":"m4","model":"<synthetic>","usage":{"input_tokens":0,"output_tokens":0}}}"#,
        ]);
        let m = get(&v, "main");
        assert_eq!(m.model, "claude-opus-5-5");
        assert_eq!(m.turns, 2);
        assert_eq!((m.cache_write_tokens, m.cache_write_1h_tokens), (2000, 400));
        let close = |a: f64, b: f64| assert!((a - b).abs() < 1e-12, "{a} != {b}");
        close(m.cost_input, 100.0 * 4.0 / 1e6);
        close(m.cost_cache_write, (600.0 * 5.0 + 400.0 * 8.0 + 1000.0 * 5.0) / 1e6);
        close(m.cost_cache_read, 1000.0 * 0.20 / 1e6);
        close(m.cost_output, 10.0 * 20.0 / 1e6);
        close(m.cost, m.cost_input + m.cost_cache_write + m.cost_cache_read + m.cost_output);
    }

    #[test]
    fn components_sum_to_cost_on_fixture() {
        for a in stats() {
            let s = a.cost_input + a.cost_cache_write + a.cost_cache_read + a.cost_output;
            assert!((a.cost - s).abs() < 1e-12, "{}", a.agent);
        }
    }
}
