//! LLM spend from `cc_llm_usage` rows: the one place a dashboard figure (cost, requests, billed requests, cache
//! misses, tokens) is computed.
//!
//! Hosts aggregate rows in the database by `(key, model, miss)` and pass the sums here; cost is linear in tokens
//! for one model (the price table has no size-dependent tier, and the 5-minute / 1-hour write split is summed per
//! row after clamping the 1-hour part to the row's writes), so pricing `SUM(tokens)` per model equals the sum of
//! the per-row prices. A tier, if one is ever added, must become part of the group key.
//!
//! # The cache-miss rule (the only one)
//! A request is a cache miss when it read nothing from the cache (`cache_read = 0`), paid for input
//! (`input + cache_write > 0`) and the cache should still have been warm: an earlier request of the same
//! conversation (`run_id`) **and model** wrote to the cache within its lifetime (a 1-hour write within the last
//! hour, or any write within the last 5 minutes). The first request of a conversation, the first request on a
//! model (a model switch) and a request after the cache expired are cold, not misses. Requests with no run
//! (unattributed) are never misses. Proxy restarts do not matter: the rule only reads stored rows.
//! [`misses`] applies it in memory; [`MISS_SQL`] is the same rule as a window expression over the rows.
use crate::cost::{ModelPrice, Prices};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap};

/// Cache lifetime of a 5-minute write, seconds.
pub const TTL_5M_S: f64 = 300.0;
/// Cache lifetime of a 1-hour write, seconds.
pub const TTL_1H_S: f64 = 3600.0;
/// Usage rows written before this instant (UTC) did not record the 1-hour part of their cache writes, so their
/// 1-hour writes are priced as 5-minute writes: totals that include such a row are approximate.
pub const SPLIT_RECORDED_FROM: &str = "2026-10-11T01:07:00Z";

/// Normalized row columns the SQL below expects (`inp, cr, cw, cw1h, out` are >= 0 and `cw1h <= cw`).
pub const NORMALIZED_COLUMNS_SQL: &str = "GREATEST(COALESCE(input_tokens, 0), 0) AS inp, \
GREATEST(COALESCE(cache_read_tokens, 0), 0) AS cr, \
GREATEST(COALESCE(cache_write_tokens, 0), 0) AS cw, \
LEAST(GREATEST(COALESCE(cache_write_1h_tokens, 0), 0), GREATEST(COALESCE(cache_write_tokens, 0), 0)) AS cw1h, \
GREATEST(COALESCE(output_tokens, 0), 0) AS out";

/// The window the miss rule reads: earlier rows of the same conversation and model.
pub const MISS_WINDOW_SQL: &str =
    "w AS (PARTITION BY run_id, model ORDER BY created_at, id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)";

/// The cache-miss rule over normalized rows with `WINDOW w` ([`MISS_WINDOW_SQL`]); a boolean, never NULL.
pub const MISS_SQL: &str = "COALESCE(run_id IS NOT NULL AND cr = 0 AND inp + cw > 0 AND (\
created_at - MAX(created_at) FILTER (WHERE cw1h > 0) OVER w <= INTERVAL '3600 seconds' \
OR created_at - MAX(created_at) FILTER (WHERE cw > 0) OVER w <= INTERVAL '300 seconds'), FALSE)";

/// A row whose 1-hour write split was not recorded (see [`SPLIT_RECORDED_FROM`]); over normalized rows.
pub const APPROX_SQL: &str =
    "(created_at < TIMESTAMPTZ '2026-10-11 01:07:00+00' AND cw > 0 AND cw1h = 0)";

/// A billed request: the provider reported any tokens (an errored request with no usage costs nothing).
pub const BILLED_SQL: &str = "(inp + cr + cw + out > 0)";

/// One usage row, for the in-memory rule.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct Call {
    /// The conversation (cc_runs run id); None = unattributed.
    #[serde(default)]
    pub run_id: Option<String>,
    /// Model id.
    #[serde(default)]
    pub model: String,
    /// Unix seconds.
    pub t: f64,
    /// Uncached input tokens.
    #[serde(default)]
    pub input_tokens: i64,
    /// Cache-read tokens.
    #[serde(default)]
    pub cache_read_tokens: i64,
    /// All cache-write tokens.
    #[serde(default)]
    pub cache_write_tokens: i64,
    /// The 1-hour part of the cache writes.
    #[serde(default)]
    pub cache_write_1h_tokens: i64,
}

/// (time of the last cache write, time of the last 1-hour cache write) of one conversation and model.
type LastWrites = (Option<f64>, Option<f64>);

/// The miss rule over `calls` in time order (ties in the given order): one flag per call.
pub fn misses(calls: &[Call]) -> Vec<bool> {
    // (run, model) -> (last write, last 1-hour write)
    let mut warm: HashMap<(&str, &str), LastWrites> = HashMap::new();
    calls
        .iter()
        .map(|c| {
            let Some(run) = c.run_id.as_deref() else {
                return false;
            };
            let (inp, cr, cw) = (
                c.input_tokens.max(0),
                c.cache_read_tokens.max(0),
                c.cache_write_tokens.max(0),
            );
            let cw1h = c.cache_write_1h_tokens.max(0).min(cw);
            let st = warm.entry((run, c.model.as_str())).or_insert((None, None));
            let within = |last: Option<f64>, ttl: f64| last.is_some_and(|l| c.t - l <= ttl);
            let miss =
                cr == 0 && inp + cw > 0 && (within(st.1, TTL_1H_S) || within(st.0, TTL_5M_S));
            if cw > 0 {
                st.0 = Some(c.t);
            }
            if cw1h > 0 {
                st.1 = Some(c.t);
            }
            miss
        })
        .collect()
}

/// Token sums of usage rows sharing `(key, model, miss)`, as the database aggregates them.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct Group {
    /// The scope the rows belong to (a run, a turn, "unattributed", ...).
    #[serde(default)]
    pub key: String,
    /// Model id.
    #[serde(default)]
    pub model: String,
    /// Whether these rows are cache misses.
    #[serde(default)]
    pub miss: bool,
    /// Rows.
    #[serde(default)]
    pub requests: i64,
    /// Rows with any tokens.
    #[serde(default)]
    pub billed: i64,
    /// Rows whose 1-hour split was not recorded.
    #[serde(default)]
    pub approx: i64,
    /// Uncached input tokens.
    #[serde(default)]
    pub input_tokens: i64,
    /// Cache-read tokens.
    #[serde(default)]
    pub cache_read_tokens: i64,
    /// All cache-write tokens.
    #[serde(default)]
    pub cache_write_tokens: i64,
    /// The 1-hour part (each row clamped to its writes before summing).
    #[serde(default)]
    pub cache_write_1h_tokens: i64,
    /// Rows the proxy recorded as unpriced (plan 2026-11-08 S6: `cc_llm_usage.unpriced`): never priced here.
    #[serde(default)]
    pub unpriced: bool,
    /// Output tokens.
    #[serde(default)]
    pub output_tokens: i64,
}

/// Tokens and cost of some usage rows.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Totals {
    /// Rows (LLM calls with a usage record).
    pub requests: i64,
    /// Rows with any tokens.
    pub billed_requests: i64,
    /// Cache misses (the rule above).
    pub cache_misses: i64,
    /// Cost of the miss rows.
    pub miss_cost_usd: f64,
    /// Rows whose model has no price: counted, cost 0 (never another model's price).
    pub unpriced_requests: i64,
    /// Rows priced without their 1-hour split (pre-[`SPLIT_RECORDED_FROM`]).
    pub approx_requests: i64,
    /// Uncached input tokens.
    pub input_tokens: i64,
    /// Cache-read tokens.
    pub cache_read_tokens: i64,
    /// All cache-write tokens.
    pub cache_write_tokens: i64,
    /// 1-hour cache-write tokens.
    pub cache_write_1h_tokens: i64,
    /// Output tokens.
    pub output_tokens: i64,
    /// Input + cache read + cache write.
    pub total_input_tokens: i64,
    /// Cost of uncached input.
    pub cost_input: f64,
    /// Cost of cache reads.
    pub cost_cache_read: f64,
    /// Cost of cache writes.
    pub cost_cache_write: f64,
    /// Cost of output.
    pub cost_output: f64,
    /// Total cost.
    pub cost_usd: f64,
    /// Cost if nothing were cached.
    pub cost_without_cache: f64,
    /// cost_without_cache - cost_usd.
    pub cache_savings: f64,
}

impl Totals {
    fn add_group(&mut self, g: &Group, price: Option<ModelPrice>) {
        let (inp, cr, cw, out) = (
            g.input_tokens.max(0),
            g.cache_read_tokens.max(0),
            g.cache_write_tokens.max(0),
            g.output_tokens.max(0),
        );
        let w1 = g.cache_write_1h_tokens.max(0).min(cw);
        self.requests += g.requests;
        self.billed_requests += g.billed;
        self.approx_requests += g.approx;
        self.input_tokens += inp;
        self.cache_read_tokens += cr;
        self.cache_write_tokens += cw;
        self.cache_write_1h_tokens += w1;
        self.output_tokens += out;
        self.total_input_tokens += inp + cr + cw;
        let Some(p) = price else {
            self.unpriced_requests += g.requests;
            if g.miss {
                self.cache_misses += g.requests;
            }
            return;
        };
        let (w5p, w1p) = p.cache_write_prices();
        let parts = [
            inp as f64 * p.input / 1e6,
            cr as f64 * p.cached_input / 1e6,
            ((cw - w1) as f64 * w5p + w1 as f64 * w1p) / 1e6,
            out as f64 * p.output / 1e6,
        ];
        let cost: f64 = parts.iter().sum();
        let without = ((inp + cr + cw) as f64 * p.input + out as f64 * p.output) / 1e6;
        self.cost_input += parts[0];
        self.cost_cache_read += parts[1];
        self.cost_cache_write += parts[2];
        self.cost_output += parts[3];
        self.cost_usd += cost;
        self.cost_without_cache += without;
        self.cache_savings += without - cost;
        if g.miss {
            self.cache_misses += g.requests;
            self.miss_cost_usd += cost;
        }
    }
}

/// The spend of one scope: its totals and the same per model.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Spend {
    /// Totals over every model.
    #[serde(flatten)]
    pub totals: Totals,
    /// True when a row was priced without its 1-hour split: show the cost as approximate (≈).
    pub approximate: bool,
    /// Per model.
    pub by_model: BTreeMap<String, Totals>,
}

/// Prices aggregated usage groups: one [`Spend`] per group key.
pub fn usage_cost(prices: &Prices, groups: &[Group]) -> BTreeMap<String, Spend> {
    let mut out: BTreeMap<String, Spend> = BTreeMap::new();
    for g in groups {
        // a row the proxy recorded as unpriced is never priced here (plan 2026-11-08 S6)
        let price = if g.unpriced { None } else { prices.lookup(&g.model).map(|(p, _)| p) };
        let s = out.entry(g.key.clone()).or_default();
        s.totals.add_group(g, price);
        s.by_model
            .entry(g.model.clone())
            .or_default()
            .add_group(g, price);
        s.approximate = s.totals.approx_requests > 0;
    }
    out
}

/// [`usage_cost`] over JSON: `groups_json` is a list of [`Group`]; returns `{key: Spend}`.
pub fn usage_cost_json(prices_json: &str, groups_json: &str) -> Result<String, String> {
    let prices = Prices::from_json(prices_json)?;
    let groups: Vec<Group> =
        serde_json::from_str(groups_json).map_err(|e| format!("invalid groups: {e}"))?;
    serde_json::to_string(&usage_cost(&prices, &groups)).map_err(|e| e.to_string())
}

/// [`misses`] over JSON: a list of [`Call`] in time order; returns a list of booleans.
pub fn misses_json(calls_json: &str) -> Result<String, String> {
    let calls: Vec<Call> =
        serde_json::from_str(calls_json).map_err(|e| format!("invalid calls: {e}"))?;
    serde_json::to_string(&misses(&calls)).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cost::UsageRow;

    fn prices() -> Prices {
        Prices::from_json(crate::cost::BUNDLED_PRICES).unwrap()
    }

    fn call(run: Option<&str>, model: &str, t: f64, inp: i64, cr: i64, cw: i64, cw1h: i64) -> Call {
        Call {
            run_id: run.map(str::to_string),
            model: model.into(),
            t,
            input_tokens: inp,
            cache_read_tokens: cr,
            cache_write_tokens: cw,
            cache_write_1h_tokens: cw1h,
        }
    }

    #[test]
    fn first_request_and_model_switch_are_cold() {
        let calls = [
            call(Some("r"), "a", 0.0, 10, 0, 5000, 5000), // first: cold
            call(Some("r"), "b", 10.0, 10, 0, 5000, 5000), // first on model b: cold
            call(Some("r"), "a", 20.0, 10, 0, 5000, 5000), // a was written 20 s ago: miss
            call(Some("r"), "a", 30.0, 10, 4000, 100, 100), // read: hit
        ];
        assert_eq!(misses(&calls), vec![false, false, true, false]);
    }

    #[test]
    fn expiry_is_cold_and_ttl_follows_the_write() {
        let calls = [
            call(Some("r"), "a", 0.0, 10, 0, 5000, 0), // 5-minute write
            call(Some("r"), "a", 301.0, 10, 0, 5000, 0), // 301 s later: expired, cold
            call(Some("r"), "a", 600.0, 10, 0, 5000, 0), // 299 s after the last write: miss
            call(Some("r"), "a", 700.0, 10, 0, 5000, 5000), // 100 s: miss; writes 1h
            call(Some("r"), "a", 4299.0, 10, 0, 50, 0), // 3599 s after the 1h write: miss
            call(Some("r"), "a", 7900.0, 10, 0, 50, 0), // > 1 h after the 1h write, > 5 min after the 5m: cold
        ];
        assert_eq!(misses(&calls), vec![false, false, true, true, true, false]);
    }

    #[test]
    fn unattributed_and_zero_usage_never_miss() {
        let calls = [
            call(None, "a", 0.0, 10, 0, 5000, 5000),
            call(None, "a", 1.0, 10, 0, 5000, 5000),
            call(Some("r"), "a", 2.0, 10, 0, 5000, 5000),
            call(Some("r"), "a", 3.0, 0, 0, 0, 0), // errored request, no tokens
            call(Some("s"), "a", 4.0, 10, 0, 5000, 5000), // another conversation: cold
        ];
        assert_eq!(misses(&calls), vec![false, false, false, false, false]);
    }

    #[test]
    fn grouped_cost_equals_the_sum_of_row_costs() {
        let p = prices();
        let rows = [
            (
                "claude-opus-5-5",
                UsageRow {
                    input: 3,
                    cache_read: 120_000,
                    cache_write: 4000,
                    cache_write_1h: 4000,
                    output: 900, ..Default::default()
                },
            ),
            (
                "claude-opus-5-5",
                UsageRow {
                    input: 7,
                    cache_read: 0,
                    cache_write: 90_000,
                    cache_write_1h: 30_000,
                    output: 50, ..Default::default()
                },
            ),
            (
                "claude-opus-5-5",
                UsageRow {
                    input: 1,
                    cache_read: 10,
                    cache_write: 700,
                    cache_write_1h: 0,
                    output: 5, ..Default::default()
                },
            ),
            (
                "claude-sonnet-5-5",
                UsageRow {
                    input: 2,
                    cache_read: 50_000,
                    cache_write: 1000,
                    cache_write_1h: 1000,
                    output: 70, ..Default::default()
                },
            ),
        ];
        let per_row: f64 = rows.iter().map(|(m, r)| p.cost(m, r)).sum();
        let mut groups: Vec<Group> = Vec::new();
        for (m, r) in &rows {
            match groups.iter_mut().find(|g| g.model == *m) {
                Some(g) => {
                    g.requests += 1;
                    g.input_tokens += r.input;
                    g.cache_read_tokens += r.cache_read;
                    g.cache_write_tokens += r.cache_write;
                    g.cache_write_1h_tokens += r.cache_write_1h;
                    g.output_tokens += r.output;
                }
                None => groups.push(Group {
                    key: "k".into(),
                    model: m.to_string(),
                    requests: 1,
                    billed: 1,
                    input_tokens: r.input,
                    cache_read_tokens: r.cache_read,
                    cache_write_tokens: r.cache_write,
                    cache_write_1h_tokens: r.cache_write_1h,
                    output_tokens: r.output,
                    ..Group::default()
                }),
            }
        }
        let s = &usage_cost(&p, &groups)["k"];
        assert!(
            (s.totals.cost_usd - per_row).abs() < 1e-9,
            "{} vs {per_row}",
            s.totals.cost_usd
        );
        assert_eq!(s.totals.requests, 4);
        assert_eq!(s.by_model.len(), 2);
        let parts = s.totals.cost_input
            + s.totals.cost_cache_read
            + s.totals.cost_cache_write
            + s.totals.cost_output;
        assert!((parts - s.totals.cost_usd).abs() < 1e-12);
    }

    #[test]
    fn misses_unpriced_and_approx_are_counted() {
        let p = prices();
        let g = |key: &str, model: &str, miss: bool, approx: i64| Group {
            key: key.into(),
            model: model.into(),
            miss,
            requests: 2,
            billed: 2,
            approx,
            input_tokens: 10,
            cache_write_tokens: 1_000_000,
            ..Group::default()
        };
        let out = usage_cost(
            &p,
            &[
                g("a", "claude-opus-5-5", true, 0),
                g("a", "claude-opus-5-5", false, 1),
                g("a", "", false, 0),
                g("b", "no-such-model", true, 0),
            ],
        );
        let a = &out["a"];
        assert_eq!(
            (
                a.totals.requests,
                a.totals.cache_misses,
                a.totals.unpriced_requests,
                a.totals.approx_requests
            ),
            (6, 2, 2, 1)
        );
        assert!(a.approximate);
        assert!((a.totals.miss_cost_usd - (10.0 * 4.0 + 1e6 * 5.0) / 1e6).abs() < 1e-9);
        let b = &out["b"];
        assert_eq!(
            (
                b.totals.cost_usd,
                b.totals.cache_misses,
                b.totals.unpriced_requests
            ),
            (0.0, 2, 2)
        );
        assert!(!b.approximate);
    }

    #[test]
    fn json_round_trip() {
        let groups = r#"[{"key":"x","model":"claude-opus-5-5","miss":false,"requests":1,"billed":1,"approx":0,
            "input_tokens":1000000,"cache_read_tokens":0,"cache_write_tokens":0,"cache_write_1h_tokens":0,"output_tokens":0}]"#;
        let out: serde_json::Value =
            serde_json::from_str(&usage_cost_json(crate::cost::BUNDLED_PRICES, groups).unwrap())
                .unwrap();
        assert_eq!(out["x"]["cost_usd"], 4.0);
        assert_eq!(out["x"]["by_model"]["claude-opus-5-5"]["requests"], 1);
        let m = misses_json(r#"[{"run_id":"r","model":"a","t":0,"cache_write_tokens":5},{"run_id":"r","model":"a","t":1,"input_tokens":1}]"#).unwrap();
        assert_eq!(m, "[false,true]");
    }

    #[test]
    fn rows_recorded_unpriced_are_never_priced() {
        let p = prices();
        let mut g = Group { key: "k".into(), model: "claude-opus-5-5".into(), requests: 3, billed: 3, input_tokens: 1000,
                            output_tokens: 10, ..Group::default() };
        g.unpriced = true;
        let s = &usage_cost(&p, &[g])["k"];
        assert_eq!((s.totals.unpriced_requests, s.totals.cost_usd), (3, 0.0));
        assert_eq!(s.totals.input_tokens, 1000);
    }

}
