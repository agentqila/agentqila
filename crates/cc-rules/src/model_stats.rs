//! Per-model derived figures for the LLM usage table: share of spend, the concentration flag,
//! unpriced marking, cache hit rate, average cost per call and the negative-savings note.

use serde::{Deserialize, Serialize};

/// Share of total priced spend above which a model is flagged as concentrated (strictly greater).
pub const CONCENTRATION: f64 = 0.60;

/// One model's raw totals, as aggregated by the host.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ModelRow {
    /// Model name.
    pub model: String,
    /// Number of requests.
    pub requests: u64,
    /// Total cost in USD.
    pub cost: f64,
    /// Cache savings in USD (negative when writes cost more than reads saved).
    pub cache_savings: f64,
    /// Uncached input tokens.
    pub input_tokens: u64,
    /// Output tokens.
    pub output_tokens: u64,
    /// Cache read tokens.
    pub cache_read_tokens: u64,
    /// Cache write tokens.
    pub cache_write_tokens: u64,
    /// Requests that could not be priced.
    #[serde(default)]
    pub unpriced_requests: u64,
    /// Median latency in ms, if timed.
    #[serde(default)]
    pub p50_ms: Option<f64>,
    /// 95th percentile latency in ms, if timed.
    #[serde(default)]
    pub p95_ms: Option<f64>,
    /// Requests with a measured latency.
    #[serde(default)]
    pub timed_requests: u64,
}

/// Derived figures for one model.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ModelStats {
    /// Model name.
    pub model: String,
    /// Share of total priced cost; `None` for unpriced models or when nothing is priced.
    pub share: Option<f64>,
    /// True when `share` is strictly above [`CONCENTRATION`].
    pub concentrated: bool,
    /// True when the model has unpriced requests and no cost.
    pub unpriced: bool,
    /// `cache_read / (input + cache_read + cache_write)`, 0 when there are no tokens.
    pub cache_hit_rate: f64,
    /// Cost divided by priced requests (requests minus unpriced ones); `None` when unpriced or none were priced.
    pub avg_cost_per_call: Option<f64>,
    /// Explanation for negative cache savings.
    pub savings_note: Option<&'static str>,
    /// Median latency in ms.
    pub p50_ms: Option<f64>,
    /// 95th percentile latency in ms.
    pub p95_ms: Option<f64>,
}

const NEVER_READ: &str =
    "cache written but never read: the write premium was paid and no later call reused it";
const WRITES_COST_MORE: &str = "cache writes cost more than the reads saved";

/// Compute the derived figures for each row, in input order.
pub fn model_stats(rows: &[ModelRow]) -> Vec<ModelStats> {
    let unpriced_of = |r: &ModelRow| r.unpriced_requests > 0 && r.cost == 0.0;
    let total: f64 = rows.iter().filter(|r| !unpriced_of(r)).map(|r| r.cost).sum();
    rows.iter()
        .map(|r| {
            let unpriced = unpriced_of(r);
            let share = if unpriced || total <= 0.0 { None } else { Some(r.cost / total) };
            let denom = r.input_tokens + r.cache_read_tokens + r.cache_write_tokens;
            let cache_hit_rate =
                if denom == 0 { 0.0 } else { r.cache_read_tokens as f64 / denom as f64 };
            let priced_requests = r.requests.saturating_sub(r.unpriced_requests);
            let avg_cost_per_call =
                if unpriced || priced_requests == 0 { None } else { Some(r.cost / priced_requests as f64) };
            let savings_note = if r.cache_savings < 0.0 {
                Some(if r.cache_read_tokens == 0 { NEVER_READ } else { WRITES_COST_MORE })
            } else {
                None
            };
            ModelStats {
                model: r.model.clone(),
                share,
                concentrated: share.is_some_and(|s| s > CONCENTRATION),
                unpriced,
                cache_hit_rate,
                avg_cost_per_call,
                savings_note,
                p50_ms: r.p50_ms,
                p95_ms: r.p95_ms,
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(model: &str, requests: u64, cost: f64, savings: f64, read: u64, write: u64, unpriced: u64) -> ModelRow {
        ModelRow {
            model: model.into(),
            requests,
            cost,
            cache_savings: savings,
            input_tokens: 1000,
            cache_read_tokens: read,
            cache_write_tokens: write,
            unpriced_requests: unpriced,
            ..Default::default()
        }
    }

    fn observed() -> Vec<ModelRow> {
        vec![
            row("sonnet-5-5", 444, 10.98, 1.0, 5000, 100, 0),
            row("opus-5-5", 147, 8.48, 0.5, 3000, 100, 0),
            row("gpt-6.1-sol", 7, 0.0, 0.0, 0, 0, 7),
            row("sonnet-5", 1, 0.26, -0.13, 0, 400, 0),
        ]
    }

    #[test]
    fn observed_rows() {
        let s = model_stats(&observed());
        assert!((s[0].share.unwrap() - 0.5545).abs() < 0.005);
        assert!(!s[0].concentrated);
        assert!((s[1].share.unwrap() - 0.4282).abs() < 0.005);
        assert!(s[2].unpriced && s[2].share.is_none() && s[2].avg_cost_per_call.is_none());
        assert!(s[3].savings_note.unwrap().starts_with("cache written but never read"));
        assert!(s[0].savings_note.is_none());
        assert!((s[0].avg_cost_per_call.unwrap() - 10.98 / 444.0).abs() < 1e-12);
        assert!((s[0].cache_hit_rate - 5000.0 / 6100.0).abs() < 1e-12);
    }

    #[test]
    fn avg_cost_divides_by_priced_requests_only() {
        // 10 calls, 4 unpriced, $0.60 spent on the 6 priced ones: $0.10 a call, not $0.06.
        let s = model_stats(&[row("m", 10, 0.60, 0.0, 0, 0, 4)]);
        assert!(!s[0].unpriced);
        assert!((s[0].avg_cost_per_call.unwrap() - 0.10).abs() < 1e-12);
        // Every request unpriced but a stray cost: no divisor, no figure.
        let all = model_stats(&[row("n", 3, 0.5, 0.0, 0, 0, 3)]);
        assert!(all[0].avg_cost_per_call.is_none());
    }

    #[test]
    fn negative_with_reads_gets_generic_note() {
        let s = model_stats(&[row("m", 1, 1.0, -0.1, 10, 5, 0)]);
        assert_eq!(s[0].savings_note, Some("cache writes cost more than the reads saved"));
    }

    #[test]
    fn concentration_is_strict() {
        let hi = model_stats(&[row("a", 1, 0.61, 0.0, 0, 0, 0), row("b", 1, 0.39, 0.0, 0, 0, 0)]);
        assert!(hi[0].concentrated && !hi[1].concentrated);
        let eq = model_stats(&[row("a", 1, 6.0, 0.0, 0, 0, 0), row("b", 1, 4.0, 0.0, 0, 0, 0)]);
        assert!(!eq[0].concentrated);
    }

    #[test]
    fn all_unpriced_has_no_shares() {
        let s = model_stats(&[row("a", 3, 0.0, 0.0, 0, 0, 3), row("b", 2, 0.0, 0.0, 0, 0, 2)]);
        assert!(s.iter().all(|m| m.share.is_none() && m.unpriced && !m.concentrated));
    }

    #[test]
    fn zero_requests_and_tokens_do_not_panic() {
        let mut r = row("a", 0, 0.0, 0.0, 0, 0, 0);
        r.input_tokens = 0;
        let s = model_stats(&[r]);
        assert_eq!(s[0].cache_hit_rate, 0.0);
        assert!(s[0].avg_cost_per_call.is_none() && s[0].share.is_none());
        assert!(model_stats(&[]).is_empty());
    }

    #[test]
    fn json_round_trip() {
        let j = serde_json::to_string(&observed()).unwrap();
        let back: Vec<ModelRow> = serde_json::from_str(&j).unwrap();
        assert_eq!(back, observed());
    }
}
