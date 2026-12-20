//! Quality monitoring for lossy features (plan 2026-11-05-quality-monitoring): content-free rework signals read from
//! the request body, the sticky canary arm, rate statistics with minimum sample sizes, and the trip switch with
//! hysteresis. No I/O: the host passes bodies and time in and stores the returned rows.
//!
//! Only hashes (never leaving the process), counts and rates exist here. A "call" is a NEW `tool_use` block of a
//! request (the client resends the whole history every turn, so newness is decided by the block id).
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};

/// The arm of a conversation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, PartialOrd, Ord, Hash)]
#[serde(rename_all = "UPPERCASE")]
pub enum Arm {
    /// The feature is on for this conversation.
    Main,
    /// The control slice: treated the original way.
    Canary,
    /// Shadow mode, not the control slice: would-cut recorded, request unchanged.
    Shadow,
}

impl Arm {
    /// Stored word.
    pub fn as_str(self) -> &'static str {
        match self {
            Arm::Main => "MAIN",
            Arm::Canary => "CANARY",
            Arm::Shadow => "SHADOW",
        }
    }
}

fn h64(parts: &[&[u8]]) -> u64 {
    let mut h = Sha256::new();
    for p in parts {
        h.update(p);
        h.update([0u8]);
    }
    let d = h.finalize();
    u64::from_be_bytes([d[0], d[1], d[2], d[3], d[4], d[5], d[6], d[7]])
}

/// Canary percent clamped to 0..=50 (NaN = the default 5).
pub fn clamp_pct(pct: f64) -> f64 {
    if pct.is_nan() {
        5.0
    } else {
        pct.clamp(0.0, 50.0)
    }
}

/// The arm of a conversation for a feature `mode` (`on` / `shadow`; anything else: `None`, no arm). Deterministic in
/// (workspace, conversation) only, so a conversation never changes arm, across requests, restarts and replicas.
/// An empty conversation id has no stable identity: always the non-canary arm.
pub fn arm_of(mode: &str, workspace: &str, conv: &str, pct: f64) -> Option<Arm> {
    let main = match mode {
        "on" => Arm::Main,
        "shadow" => Arm::Shadow,
        _ => return None,
    };
    if conv.is_empty() {
        return Some(main);
    }
    let bucket = h64(&[workspace.as_bytes(), conv.as_bytes()]) % 10_000;
    if (bucket as f64) < clamp_pct(pct) * 100.0 {
        Some(Arm::Canary)
    } else {
        Some(main)
    }
}

/// The mode a feature really runs in: a tripped switch, or a switch state that cannot be read, is `off` (the safe
/// direction); a canary conversation runs the original way in `on` (and changes nothing in `shadow` anyway).
pub fn effective_mode<'a>(mode: &'a str, tripped: bool, state_known: bool, arm: Option<Arm>) -> &'a str {
    if mode == "off" {
        return "off";
    }
    // shadow changes nothing, so neither the switch nor the arm matters to it
    if mode == "on" && (tripped || !state_known || arm == Some(Arm::Canary)) {
        return "off";
    }
    mode
}

/// What one request contributed.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Observation {
    /// The identical request was sent before (a retry): nothing else is counted.
    pub retry: bool,
    /// New tool calls.
    pub calls: u64,
    /// New calls that repeat an earlier call or re-read a path within the window (includes `refetch`).
    pub rework: u64,
    /// New calls that re-run a call whose earlier result we cut.
    pub refetch: u64,
    /// New tool results.
    pub results: u64,
    /// New tool results flagged as errors.
    pub errors: u64,
    /// Ids of the calls whose result was cut on this request (as given by the host), counted once.
    pub cuts: u64,
}

const READ_TOOLS: [&str; 6] = ["read", "view", "cat", "open", "read_file", "notebookread"];

#[derive(Debug, Default)]
struct Conv {
    seen_calls: HashSet<String>,
    seen_results: HashSet<String>,
    calls: HashMap<u64, i64>,
    paths: HashMap<u64, i64>,
    cut: HashMap<u64, i64>,
    cut_ids: HashSet<String>,
    last_req: Option<u64>,
}

/// The bounded per-conversation ledger of what was seen.
#[derive(Debug)]
pub struct Ledger {
    convs: HashMap<String, Conv>,
    order: VecDeque<String>,
    max_convs: usize,
    max_entries: usize,
    window: i64,
}

fn call_key(name: &str, input: &Value) -> u64 {
    // serde_json maps are ordered by key, so equal inputs serialise equally
    h64(&[name.as_bytes(), input.to_string().as_bytes()])
}

fn path_of(input: &Value) -> Option<&str> {
    ["file_path", "path", "filepath", "notebook_path"].iter().find_map(|k| input.get(*k).and_then(|v| v.as_str()))
}

impl Ledger {
    /// A ledger bounded to `max_convs` conversations and `max_entries` hashes per conversation; a repeat counts
    /// as rework when it comes within `window_turns` turns (one turn = a user and an assistant message).
    pub fn new(max_convs: usize, max_entries: usize, window_turns: i64) -> Ledger {
        Ledger { convs: HashMap::new(), order: VecDeque::new(), max_convs: max_convs.max(1), max_entries: max_entries.max(16), window: window_turns.max(1) }
    }

    /// Conversations remembered.
    pub fn conversations(&self) -> usize {
        self.convs.len()
    }

    /// Reads one request body. `cut_ids`: the tool_use ids whose results the host cut (or would cut, in shadow) on
    /// this request.
    pub fn observe(&mut self, body: &Value, conv: &str, cut_ids: &[String]) -> Observation {
        let mut obs = Observation::default();
        if conv.is_empty() {
            return obs;
        }
        if !self.convs.contains_key(conv) {
            if self.order.len() >= self.max_convs {
                if let Some(old) = self.order.pop_front() {
                    self.convs.remove(&old);
                }
            }
            self.order.push_back(conv.to_string());
            self.convs.insert(conv.to_string(), Conv::default());
        }
        let window = self.window;
        let cap = self.max_entries;
        let c = self.convs.get_mut(conv).expect("inserted above");
        let msgs: &[Value] = body.get("messages").and_then(|m| m.as_array()).map(|v| v.as_slice()).unwrap_or(&[]);
        let turn = (msgs.len() / 2) as i64;
        let req = h64(&[
            &(msgs.len() as u64).to_be_bytes(),
            msgs.last().map(|m| m.to_string()).unwrap_or_default().as_bytes(),
        ]);
        if c.last_req == Some(req) {
            obs.retry = true;
            return obs;
        }
        c.last_req = Some(req);
        let mut id_key: HashMap<&str, u64> = HashMap::new();
        for (i, m) in msgs.iter().enumerate() {
            let t = (i / 2) as i64;
            let Some(blocks) = m.get("content").and_then(|b| b.as_array()) else { continue };
            for b in blocks {
                match b.get("type").and_then(|t| t.as_str()) {
                    Some("tool_use") => {
                        let Some(id) = b.get("id").and_then(|x| x.as_str()) else { continue };
                        let name = b.get("name").and_then(|x| x.as_str()).unwrap_or("");
                        let input = b.get("input").cloned().unwrap_or(Value::Null);
                        let key = call_key(name, &input);
                        id_key.insert(id, key);
                        if !c.seen_calls.insert(id.to_string()) {
                            continue;
                        }
                        obs.calls += 1;
                        let refetch = c.cut.contains_key(&key);
                        let mut rework = refetch || c.calls.get(&key).is_some_and(|&p| t - p <= window);
                        if let Some(p) = path_of(&input) {
                            if READ_TOOLS.contains(&name.to_ascii_lowercase().as_str()) {
                                let pk = h64(&[b"path", p.as_bytes()]);
                                if c.paths.get(&pk).is_some_and(|&q| t - q <= window) {
                                    rework = true;
                                }
                                c.paths.insert(pk, t);
                            }
                        }
                        if refetch {
                            obs.refetch += 1;
                        }
                        if rework {
                            obs.rework += 1;
                        }
                        c.calls.insert(key, t);
                    }
                    Some("tool_result") => {
                        let Some(id) = b.get("tool_use_id").and_then(|x| x.as_str()) else { continue };
                        if !c.seen_results.insert(id.to_string()) {
                            continue;
                        }
                        obs.results += 1;
                        if b.get("is_error").and_then(|e| e.as_bool()) == Some(true) {
                            obs.errors += 1;
                        }
                    }
                    _ => {}
                }
            }
        }
        for id in cut_ids {
            if let Some(&k) = id_key.get(id.as_str()) {
                if c.cut_ids.insert(id.clone()) {
                    obs.cuts += 1;
                }
                c.cut.insert(k, turn);
            }
        }
        // bounded: past the cap, keep the newest cap/2 by turn
        for m in [&mut c.calls, &mut c.paths, &mut c.cut] {
            if m.len() > cap {
                let mut v: Vec<i64> = m.values().copied().collect();
                v.sort_unstable();
                let cutoff = v[v.len() - cap / 2 - 1];
                m.retain(|_, t| *t > cutoff);
            }
        }
        for s in [&mut c.seen_calls, &mut c.seen_results, &mut c.cut_ids] {
            if s.len() > cap * 4 {
                s.clear(); // ids are re-counted once after this; rare and bounded
            }
        }
        obs
    }
}

/// Counts of one arm (all additive).
#[derive(Debug, Clone, Copy, Default, PartialEq, Serialize)]
pub struct Counts {
    /// Requests seen.
    pub requests: u64,
    /// Retried requests.
    pub retries: u64,
    /// New tool calls.
    pub calls: u64,
    /// Rework calls.
    pub rework: u64,
    /// After-cut re-fetch calls.
    pub refetch: u64,
    /// New tool results.
    pub results: u64,
    /// Error results.
    pub errors: u64,
    /// Cuts made or, in shadow, that would be made.
    pub cuts: u64,
    /// Price-weighted input-token equivalents of the requests (input + 1.25 cache write + 0.1 cache read + 5 output): relative, model-agnostic.
    pub cost_units: u64,
}

impl Counts {
    /// Adds an observation (a retry adds a request and a retry only).
    pub fn add(&mut self, o: &Observation, cost_units: u64) {
        self.requests += 1;
        self.cost_units += cost_units;
        if o.retry {
            self.retries += 1;
            return;
        }
        self.calls += o.calls;
        self.rework += o.rework;
        self.refetch += o.refetch;
        self.results += o.results;
        self.errors += o.errors;
        self.cuts += o.cuts;
    }
    /// Adds another count.
    pub fn merge(&mut self, o: &Counts) {
        self.requests += o.requests;
        self.retries += o.retries;
        self.calls += o.calls;
        self.rework += o.rework;
        self.refetch += o.refetch;
        self.results += o.results;
        self.errors += o.errors;
        self.cuts += o.cuts;
        self.cost_units += o.cost_units;
    }
}

/// Key of an aggregate row: window start (epoch seconds), scope (`workspace` / `run`), workspace (always set,
/// `""` in local mode), run id (`""` for the workspace scope), arm.
pub type RowKey = (i64, String, String, String, Arm);

/// Hour-window accumulator of counts, drained by the host into `cc_quality_signals`.
#[derive(Debug, Default)]
pub struct Accumulator {
    rows: BTreeMap<RowKey, Counts>,
}

/// Window length in seconds.
pub const WINDOW_SECS: i64 = 3600;

/// Start of the window containing `now`.
pub fn window_start(now: f64) -> i64 {
    (now as i64).div_euclid(WINDOW_SECS) * WINDOW_SECS
}

impl Accumulator {
    /// Adds one observation under both the workspace scope and (when given) the run scope.
    pub fn add(&mut self, now: f64, workspace: &str, run_id: &str, arm: Arm, o: &Observation, cost_units: u64) {
        let w = window_start(now);
        self.rows.entry((w, "workspace".into(), workspace.into(), String::new(), arm)).or_default().add(o, cost_units);
        if !run_id.is_empty() {
            self.rows.entry((w, "run".into(), workspace.into(), run_id.into(), arm)).or_default().add(o, cost_units);
        }
    }
    /// Adds cost units to a window row without counting a request (the usage arrives after the request).
    pub fn add_cost(&mut self, now: f64, workspace: &str, run_id: &str, arm: Arm, units: u64) {
        let w = window_start(now);
        self.rows.entry((w, "workspace".into(), workspace.into(), String::new(), arm)).or_default().cost_units += units;
        if !run_id.is_empty() {
            self.rows.entry((w, "run".into(), workspace.into(), run_id.into(), arm)).or_default().cost_units += units;
        }
    }
    /// Takes every row (the host writes them additively) and empties the accumulator.
    pub fn drain(&mut self) -> Vec<(RowKey, Counts)> {
        std::mem::take(&mut self.rows).into_iter().collect()
    }
    /// Rows held.
    pub fn len(&self) -> usize {
        self.rows.len()
    }
    /// True when nothing is held.
    pub fn is_empty(&self) -> bool {
        self.rows.is_empty()
    }
}

// ---- statistics ----

fn erf(x: f64) -> f64 {
    // Abramowitz-Stegun 7.1.26, |error| < 1.5e-7
    let s = x.signum();
    let x = x.abs();
    let t = 1.0 / (1.0 + 0.327_591_1 * x);
    let y = 1.0 - (((((1.061_405_429 * t - 1.453_152_027) * t) + 1.421_413_741) * t - 0.284_496_736) * t + 0.254_829_592) * t * (-x * x).exp();
    s * y
}

/// Standard normal CDF.
pub fn normal_cdf(z: f64) -> f64 {
    0.5 * (1.0 + erf(z / std::f64::consts::SQRT_2))
}

/// 95% Wilson interval of k of n (both 0 when n is 0).
pub fn wilson(k: u64, n: u64) -> (f64, f64) {
    if n == 0 {
        return (0.0, 0.0);
    }
    let (k, n, z) = (k as f64, n as f64, 1.96_f64);
    let p = k / n;
    let d = 1.0 + z * z / n;
    let c = (p + z * z / (2.0 * n)) / d;
    let h = z * (p * (1.0 - p) / n + z * z / (4.0 * n * n)).sqrt() / d;
    ((c - h).max(0.0), (c + h).min(1.0))
}

/// Result of comparing the rate of `a` (the arm under test) with `b` (the comparator).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Compare {
    /// Rate of a and b.
    pub rate_a: f64,
    /// Rate of b.
    pub rate_b: f64,
    /// `rate_a - rate_b` in percentage points.
    pub delta_pts: f64,
    /// 95% interval of the difference in points (Wald).
    pub ci_lo_pts: f64,
    /// Upper end.
    pub ci_hi_pts: f64,
    /// One-sided p-value of "a is higher than b" (pooled two-proportion z-test); 1 when undefined.
    pub p_worse: f64,
}

/// Two-proportion comparison of k_a of n_a against k_b of n_b.
pub fn compare(k_a: u64, n_a: u64, k_b: u64, n_b: u64) -> Compare {
    let ra = if n_a == 0 { 0.0 } else { k_a as f64 / n_a as f64 };
    let rb = if n_b == 0 { 0.0 } else { k_b as f64 / n_b as f64 };
    let d = ra - rb;
    let mut p = 1.0;
    let (mut lo, mut hi) = (d, d);
    if n_a > 0 && n_b > 0 {
        let pool = (k_a + k_b) as f64 / (n_a + n_b) as f64;
        let se0 = (pool * (1.0 - pool) * (1.0 / n_a as f64 + 1.0 / n_b as f64)).sqrt();
        if se0 > 0.0 {
            p = 1.0 - normal_cdf(d / se0);
        } else {
            p = if d > 0.0 { 0.0 } else { 1.0 };
        }
        let se = (ra * (1.0 - ra) / n_a as f64 + rb * (1.0 - rb) / n_b as f64).sqrt();
        lo = d - 1.96 * se;
        hi = d + 1.96 * se;
    }
    Compare { rate_a: ra, rate_b: rb, delta_pts: d * 100.0, ci_lo_pts: lo * 100.0, ci_hi_pts: hi * 100.0, p_worse: p }
}

/// Thresholds of the evaluation.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct EvalConfig {
    /// Worse by more than this many points trips (default 5).
    pub max_delta_pts: f64,
    /// Minimum denominator per arm before any verdict (default 200).
    pub min_calls: u64,
    /// One-sided significance level (default 0.05).
    pub alpha: f64,
}

impl Default for EvalConfig {
    fn default() -> Self {
        EvalConfig { max_delta_pts: 5.0, min_calls: 200, alpha: 0.05 }
    }
}

/// One compared metric.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MetricResult {
    /// Metric name: `rework`, `refetch`, `tool_error` or `retry`.
    pub name: &'static str,
    /// Counts and denominators (main = arm under test, base = comparator).
    pub k_main: u64,
    /// Denominator of main.
    pub n_main: u64,
    /// Count of the comparator.
    pub k_base: u64,
    /// Denominator of the comparator.
    pub n_base: u64,
    /// Wilson interval of main.
    pub main_ci: (f64, f64),
    /// Wilson interval of the comparator.
    pub base_ci: (f64, f64),
    /// The comparison.
    pub cmp: Compare,
    /// Both denominators reach the minimum.
    pub enough: bool,
    /// Enough data, worse by more than the threshold, with statistical support.
    pub worse: bool,
    /// This metric can trip the switch (retry is shown only).
    pub gates: bool,
}

/// Verdict word.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Verdict {
    /// Not enough data on one side: no verdict.
    NotEnoughData,
    /// Enough data and nothing worse.
    Ok,
    /// At least one gating metric is worse.
    Worse,
}

/// The evaluation of the arm under test against a comparator.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Evaluation {
    /// Verdict.
    pub verdict: Verdict,
    /// Metrics.
    pub metrics: Vec<MetricResult>,
    /// Cost units per request (main, base); shown, never tripped on.
    pub cost_per_request_units: (f64, f64),
    /// Reason code, e.g. `refetch_worse`, `insufficient_data`.
    pub reason: String,
}

/// Compares `main` against `base` on rework, re-fetch, tool errors and retries.
pub fn evaluate(main: &Counts, base: &Counts, cfg: &EvalConfig) -> Evaluation {
    let spec: [(&'static str, fn(&Counts) -> (u64, u64), bool); 4] = [
        ("rework", |c| (c.rework, c.calls), true),
        ("refetch", |c| (c.refetch, c.calls), true),
        ("tool_error", |c| (c.errors, c.results), true),
        ("retry", |c| (c.retries, c.requests), false),
    ];
    let mut metrics = Vec::new();
    for (name, f, gates) in spec {
        let (km, nm) = f(main);
        let (kb, nb) = f(base);
        let cmp = compare(km, nm, kb, nb);
        let enough = nm >= cfg.min_calls && nb >= cfg.min_calls;
        let worse = enough && cmp.delta_pts > cfg.max_delta_pts && cmp.p_worse < cfg.alpha;
        metrics.push(MetricResult { name, k_main: km, n_main: nm, k_base: kb, n_base: nb, main_ci: wilson(km, nm), base_ci: wilson(kb, nb), cmp, enough, worse, gates });
    }
    let gating: Vec<&MetricResult> = metrics.iter().filter(|m| m.gates).collect();
    let (verdict, reason) = if let Some(m) = gating.iter().find(|m| m.worse) {
        (Verdict::Worse, format!("{}_worse", m.name))
    } else if gating.iter().any(|m| m.enough) {
        (Verdict::Ok, "within_threshold".to_string())
    } else {
        (Verdict::NotEnoughData, "insufficient_data".to_string())
    };
    let per = |c: &Counts| if c.requests == 0 { 0.0 } else { c.cost_units as f64 / c.requests as f64 };
    Evaluation { verdict, metrics, cost_per_request_units: (per(main), per(base)), reason }
}

/// The trip switch of one feature, with hysteresis.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Switch {
    /// True once tripped; only [`Switch::reset`] clears it.
    pub tripped: bool,
    /// Consecutive worse evaluations.
    pub strikes: u32,
    /// Strikes needed.
    pub need: u32,
    /// Trip reason code.
    pub reason: String,
    /// When it tripped (epoch seconds), 0 when not.
    pub tripped_at: f64,
    /// When an admin last re-enabled it, 0 = never. Evaluations use only data newer than this.
    pub reset_at: f64,
}

impl Switch {
    /// A switch needing `need` (>= 1) consecutive worse evaluations.
    pub fn new(need: u32) -> Switch {
        Switch { tripped: false, strikes: 0, need: need.max(1), reason: String::new(), tripped_at: 0.0, reset_at: 0.0 }
    }
    /// Restores persisted state.
    pub fn load(&mut self, tripped: bool, reason: &str, tripped_at: f64, reset_at: f64) {
        self.tripped = tripped;
        self.reason = reason.to_string();
        self.tripped_at = tripped_at;
        self.reset_at = reset_at;
        self.strikes = 0;
    }
    /// Feeds an evaluation; returns the reason when this call trips the switch. Not enough data leaves strikes alone
    /// (neither trips nor clears); an ok evaluation clears them; a tripped switch stays tripped.
    pub fn feed(&mut self, ev: &Evaluation, now: f64) -> Option<String> {
        if self.tripped {
            return None;
        }
        match ev.verdict {
            Verdict::Worse => {
                self.strikes += 1;
                if self.strikes >= self.need {
                    self.tripped = true;
                    self.reason = ev.reason.clone();
                    self.tripped_at = now;
                    return Some(self.reason.clone());
                }
            }
            Verdict::Ok => self.strikes = 0,
            Verdict::NotEnoughData => {}
        }
        None
    }
    /// Trips at once for an external gate failure (the offline harness result).
    pub fn trip_now(&mut self, reason: &str, now: f64) -> bool {
        if self.tripped {
            return false;
        }
        self.tripped = true;
        self.reason = reason.to_string();
        self.tripped_at = now;
        true
    }
    /// An admin re-enabled the feature.
    pub fn reset(&mut self, now: f64) {
        self.tripped = false;
        self.strikes = 0;
        self.reason.clear();
        self.tripped_at = 0.0;
        self.reset_at = now;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn call(id: &str, name: &str, input: Value) -> Value {
        json!({"role": "assistant", "content": [{"type": "tool_use", "id": id, "name": name, "input": input}]})
    }
    fn result(id: &str, err: bool) -> Value {
        json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": id, "content": "x", "is_error": err}]})
    }
    fn body(msgs: Vec<Value>) -> Value {
        json!({"messages": msgs})
    }

    #[test]
    fn arm_is_deterministic_sticky_and_at_the_percent() {
        for i in 0..50 {
            let c = format!("conv-{i}");
            assert_eq!(arm_of("on", "ws", &c, 10.0), arm_of("on", "ws", &c, 10.0));
        }
        let n = 20_000;
        let canary = (0..n).filter(|i| arm_of("on", "ws", &format!("c{i}"), 5.0) == Some(Arm::Canary)).count();
        let share = canary as f64 / n as f64;
        assert!((share - 0.05).abs() < 0.008, "share {share}");
        // growing the percent only moves conversations into the canary, never out
        for i in 0..500 {
            let c = format!("k{i}");
            if arm_of("on", "w", &c, 5.0) == Some(Arm::Canary) {
                assert_eq!(arm_of("on", "w", &c, 20.0), Some(Arm::Canary));
            }
        }
    }

    #[test]
    fn arm_modes_and_bounds() {
        assert_eq!(arm_of("off", "w", "c", 5.0), None);
        assert_eq!(arm_of("on", "w", "", 50.0), Some(Arm::Main));
        assert_eq!(arm_of("shadow", "w", "", 5.0), Some(Arm::Shadow));
        assert!((0..2000).all(|i| arm_of("on", "w", &format!("c{i}"), 0.0) == Some(Arm::Main)));
        assert_eq!(clamp_pct(99.0), 50.0);
        assert_eq!(clamp_pct(-3.0), 0.0);
        assert_eq!(clamp_pct(f64::NAN), 5.0);
        let sh = (0..2000).filter_map(|i| arm_of("shadow", "w", &format!("c{i}"), 5.0)).collect::<Vec<_>>();
        assert!(sh.iter().all(|a| matches!(a, Arm::Shadow | Arm::Canary)));
    }

    #[test]
    fn effective_mode_is_fail_safe() {
        assert_eq!(effective_mode("on", false, true, Some(Arm::Main)), "on");
        assert_eq!(effective_mode("on", true, true, Some(Arm::Main)), "off");
        assert_eq!(effective_mode("on", false, false, Some(Arm::Main)), "off");
        assert_eq!(effective_mode("on", false, true, Some(Arm::Canary)), "off");
        assert_eq!(effective_mode("shadow", false, true, Some(Arm::Canary)), "shadow", "shadow changes nothing in either arm");
        assert_eq!(effective_mode("shadow", true, false, Some(Arm::Shadow)), "shadow");
        assert_eq!(effective_mode("shadow", false, true, Some(Arm::Shadow)), "shadow");
        assert_eq!(effective_mode("off", false, true, None), "off");
    }

    #[test]
    fn ledger_counts_new_calls_only_and_finds_rework() {
        let mut l = Ledger::new(10, 100, 8);
        let b1 = body(vec![json!({"role": "user", "content": "go"}), call("a", "Bash", json!({"cmd": "ls"})), result("a", false)]);
        let o = l.observe(&b1, "c", &[]);
        assert_eq!((o.calls, o.rework, o.results, o.errors), (1, 0, 1, 0));
        // the next request resends history and adds an identical call and an error
        let mut m = vec![json!({"role": "user", "content": "go"}), call("a", "Bash", json!({"cmd": "ls"})), result("a", false)];
        m.push(call("b", "Bash", json!({"cmd": "ls"})));
        m.push(result("b", true));
        let o = l.observe(&body(m), "c", &[]);
        assert_eq!((o.calls, o.rework, o.refetch, o.results, o.errors), (1, 1, 0, 1, 1));
    }

    #[test]
    fn rework_window_and_path_reread() {
        let mut l = Ledger::new(10, 100, 2);
        let mut m = vec![json!({"role": "user", "content": "go"}), call("a", "Read", json!({"file_path": "/x.rs"})), result("a", false)];
        l.observe(&body(m.clone()), "c", &[]);
        // different args, same path, within the window
        m.push(call("b", "Read", json!({"file_path": "/x.rs", "limit": 10})));
        m.push(result("b", false));
        let o = l.observe(&body(m.clone()), "c", &[]);
        assert_eq!(o.rework, 1);
        // far later (outside the 2 turn window) an identical call is not rework
        for i in 0..6 {
            m.push(call(&format!("f{i}"), "Bash", json!({"n": i})));
            m.push(result(&format!("f{i}"), false));
        }
        m.push(call("z", "Read", json!({"file_path": "/x.rs"})));
        let o = l.observe(&body(m), "c", &[]);
        assert_eq!(o.rework, 0);
    }

    #[test]
    fn refetch_after_our_cut_and_cuts_counted_once() {
        let mut l = Ledger::new(10, 100, 8);
        let m1 = vec![json!({"role": "user", "content": "go"}), call("a", "Read", json!({"file_path": "/big"})), result("a", false)];
        let o = l.observe(&body(m1.clone()), "c", &["a".to_string()]);
        assert_eq!(o.cuts, 1);
        let mut m2 = m1.clone();
        m2.push(json!({"role": "assistant", "content": [{"type": "text", "text": "hm"}]}));
        let o = l.observe(&body(m2.clone()), "c", &["a".to_string()]);
        assert_eq!(o.cuts, 0, "a replayed cut is not a new cut");
        m2.push(call("b", "Read", json!({"file_path": "/big"})));
        let o = l.observe(&body(m2), "c", &[]);
        assert_eq!((o.refetch, o.rework), (1, 1));
    }

    #[test]
    fn identical_request_is_a_retry_and_counts_nothing_else() {
        let mut l = Ledger::new(10, 100, 8);
        let b = body(vec![json!({"role": "user", "content": "go"}), call("a", "Bash", json!({})), result("a", true)]);
        let first = l.observe(&b, "c", &[]);
        assert_eq!(first.errors, 1);
        let again = l.observe(&b, "c", &[]);
        assert!(again.retry);
        assert_eq!((again.calls, again.errors), (0, 0));
    }

    #[test]
    fn ledger_is_bounded() {
        let mut l = Ledger::new(3, 16, 8);
        for i in 0..10 {
            l.observe(&body(vec![json!({"role": "user", "content": "x"}), call("a", "T", json!({"i": i})), result("a", false)]), &format!("c{i}"), &[]);
        }
        assert_eq!(l.conversations(), 3);
        let mut m = vec![json!({"role": "user", "content": "x"})];
        for i in 0..200 {
            m.push(call(&format!("i{i}"), "T", json!({"i": i})));
            m.push(result(&format!("i{i}"), false));
        }
        l.observe(&body(m), "big", &[]);
        let c = &l.convs["big"];
        assert!(c.calls.len() <= 16, "calls kept {}", c.calls.len());
    }

    #[test]
    fn accumulator_adds_per_scope_and_drains() {
        let mut a = Accumulator::default();
        let o = Observation { calls: 3, rework: 1, results: 3, errors: 1, ..Default::default() };
        a.add(7200.5, "ws", "run1", Arm::Main, &o, 100);
        a.add(7300.0, "ws", "run1", Arm::Main, &o, 50);
        a.add(7300.0, "ws", "", Arm::Canary, &o, 0);
        let rows = a.drain();
        assert!(a.is_empty());
        assert_eq!(rows.len(), 3);
        let ws_main = rows.iter().find(|(k, _)| k.1 == "workspace" && k.4 == Arm::Main).unwrap().1;
        assert_eq!((ws_main.requests, ws_main.calls, ws_main.rework, ws_main.cost_units), (2, 6, 2, 150));
        assert_eq!(rows[0].0 .0, 7200);
    }

    #[test]
    fn stats_known_values() {
        assert!((normal_cdf(1.96) - 0.975).abs() < 1e-3);
        let (lo, hi) = wilson(50, 100);
        assert!(lo < 0.5 && hi > 0.5 && (lo - 0.404).abs() < 0.01);
        let c = compare(60, 200, 30, 200);
        assert!((c.delta_pts - 15.0).abs() < 1e-9);
        assert!(c.p_worse < 0.001 && c.ci_lo_pts > 5.0);
        let same = compare(30, 200, 30, 200);
        assert!((same.p_worse - 0.5).abs() < 1e-6);
        assert_eq!(compare(1, 0, 1, 0).p_worse, 1.0);
    }

    fn counts(calls: u64, rework: u64, results: u64, errors: u64) -> Counts {
        Counts { requests: calls, calls, rework, results, errors, ..Default::default() }
    }

    #[test]
    fn evaluate_needs_minimum_samples() {
        let cfg = EvalConfig::default();
        let ev = evaluate(&counts(199, 150, 199, 0), &counts(500, 5, 500, 0), &cfg);
        assert_eq!(ev.verdict, Verdict::NotEnoughData);
        assert_eq!(ev.reason, "insufficient_data");
        let ev = evaluate(&counts(500, 150, 500, 0), &counts(150, 1, 150, 0), &cfg);
        assert_eq!(ev.verdict, Verdict::NotEnoughData, "the control is too small");
    }

    #[test]
    fn evaluate_flags_worse_only_with_delta_and_significance() {
        let cfg = EvalConfig::default();
        let ev = evaluate(&counts(400, 120, 400, 4), &counts(400, 40, 400, 4), &cfg);
        assert_eq!(ev.verdict, Verdict::Worse);
        assert_eq!(ev.reason, "rework_worse");
        // a 3 point difference is below the threshold
        let ev = evaluate(&counts(400, 52, 400, 4), &counts(400, 40, 400, 4), &cfg);
        assert_eq!(ev.verdict, Verdict::Ok);
        // a big rate on a small control is noise-limited: 12 of 200 vs 2 of 200 is 5 points, not above it
        let ev = evaluate(&counts(200, 12, 200, 0), &counts(200, 2, 200, 0), &cfg);
        assert_eq!(ev.verdict, Verdict::Ok);
        // errors can trip it
        let ev = evaluate(&counts(400, 10, 400, 80), &counts(400, 10, 400, 10), &cfg);
        assert_eq!(ev.reason, "tool_error_worse");
        // retry is shown, never gates
        let mut m = counts(400, 10, 400, 4);
        m.retries = 300;
        let ev = evaluate(&m, &counts(400, 10, 400, 4), &cfg);
        assert_eq!(ev.verdict, Verdict::Ok);
        assert!(ev.metrics.iter().find(|x| x.name == "retry").unwrap().worse);
    }

    #[test]
    fn switch_hysteresis_stays_tripped_and_resets_with_a_cut_off() {
        let cfg = EvalConfig::default();
        let bad = evaluate(&counts(400, 120, 400, 0), &counts(400, 40, 400, 0), &cfg);
        let ok = evaluate(&counts(400, 40, 400, 0), &counts(400, 40, 400, 0), &cfg);
        let none = evaluate(&counts(10, 9, 10, 0), &counts(10, 0, 10, 0), &cfg);
        let mut s = Switch::new(2);
        assert_eq!(s.feed(&bad, 1.0), None);
        assert_eq!(s.feed(&none, 2.0), None, "no data does not clear the strike");
        assert_eq!(s.strikes, 1);
        assert_eq!(s.feed(&ok, 3.0), None);
        assert_eq!(s.strikes, 0, "a good evaluation clears it: no flapping on one bad sample");
        assert_eq!(s.feed(&bad, 4.0), None);
        assert_eq!(s.feed(&bad, 5.0).as_deref(), Some("rework_worse"));
        assert!(s.tripped && s.tripped_at == 5.0);
        assert_eq!(s.feed(&bad, 6.0), None, "trips once");
        assert!(!s.trip_now("x", 7.0));
        s.reset(10.0);
        assert!(!s.tripped && s.reset_at == 10.0 && s.strikes == 0);
        assert!(s.trip_now("harness_loss", 11.0));
    }
}
