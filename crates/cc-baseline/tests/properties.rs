//! Property tests over seeded synthetic series (no rand dependency: a splitmix64 generator).
use cc_baseline::*;

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E3779B97F4A7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58476D1CE4E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D049BB133111EB);
        z ^ (z >> 31)
    }
    fn unit(&mut self) -> f64 {
        ((self.next() >> 11) as f64 + 0.5) / (1u64 << 53) as f64
    }
    fn normal(&mut self) -> f64 {
        let (u, v) = (self.unit(), self.unit());
        (-2.0 * u.ln()).sqrt() * (2.0 * std::f64::consts::PI * v).cos()
    }
}

const HOUR: i64 = 3600;

fn hourly(values: impl Iterator<Item = f64>) -> Vec<Bucket> {
    values.enumerate().map(|(i, v)| Bucket { t: i as i64 * HOUR, value: v, count: 100.0 }).collect()
}

fn hourly_params() -> Params {
    Params { window: 14 * 24, min_history: 7 * 24, grain_secs: HOUR, min_scale: 0.02, ..Params::default() }
}

#[test]
fn constant_series_never_alerts() {
    for c in [0.0, 0.3, 5.0, 1e6] {
        for lg in [false, true] {
            let p = Params { log_scale: lg, ..hourly_params() };
            let h = hourly((0..24 * 30).map(|_| c));
            assert!(replay("s", "", &h, &p).is_empty(), "constant {c} log={lg}");
        }
    }
}

#[test]
fn step_change_alerts_within_k_buckets() {
    for seed in 0..40u64 {
        let mut r = Rng(seed);
        let step_at = 24 * 14;
        let h = hourly((0..24 * 20).map(|i| {
            let base = if i >= step_at { 300.0 } else { 100.0 };
            base * (0.1 * r.normal()).exp()
        }));
        for k in [1usize, 3] {
            let p = Params { log_scale: true, consecutive: k, min_scale: 0.05, ..hourly_params() };
            let a = replay("s", "", &h, &p);
            let first = a.iter().find(|x| x.index >= step_at).expect("step must alert");
            assert!(first.index < step_at + k + 1, "seed {seed} k {k}: raised at {}", first.index - step_at);
            // a single 4-sigma bucket can occur by chance in 336 gaussian buckets; two in a row cannot
            assert!(k == 1 || a.iter().all(|x| x.index >= step_at), "seed {seed}: false alert before the step");
        }
    }
}

#[test]
fn one_bucket_spike_below_consecutive_rule_does_not_alert() {
    for seed in 0..40u64 {
        let mut r = Rng(seed + 1000);
        let mut vals: Vec<f64> = (0..24 * 20).map(|_| 100.0 * (0.1 * r.normal()).exp()).collect();
        vals[24 * 15] = 5000.0;
        let h = hourly(vals.into_iter());
        let single = Params { log_scale: true, consecutive: 1, ..hourly_params() };
        assert!(replay("s", "", &h, &single).iter().any(|a| a.index == 24 * 15), "k=1 sees the spike");
        let triple = Params { consecutive: 3, ..single };
        assert!(replay("s", "", &h, &triple).is_empty(), "seed {seed}: k=3 must ignore a one-bucket spike");
    }
}

#[test]
fn heavy_tailed_noise_stays_under_false_positive_budget() {
    // Log-normal body with sigma 0.6 plus a 3% Pareto-ish tail; 30 days hourly, default sensitivity 4, k = 2.
    let mut fired_series = 0;
    let mut total = 0usize;
    let seeds = 60u64;
    for seed in 0..seeds {
        let mut r = Rng(seed + 5000);
        let h = hourly((0..24 * 30).map(|_| {
            let tail = if r.unit() < 0.03 { r.unit().powf(-0.5) } else { 1.0 };
            100.0 * (0.6 * r.normal()).exp() * tail
        }));
        let p = Params { log_scale: true, consecutive: 2, min_scale: 0.05, ..hourly_params() };
        let n = replay("s", "", &h, &p).len();
        total += n;
        if n > 0 {
            fired_series += 1;
        }
    }
    // 60 series x 23 judged days: well under one alert per series-week on average, and most series stay silent.
    assert!(total as f64 / (seeds as f64 * 23.0 / 7.0) < 0.5, "alerts per series-week too high: {total}");
    assert!(fired_series < seeds as usize / 2, "{fired_series} of {seeds} series fired");
}

#[test]
fn floors_are_respected() {
    let mut r = Rng(7);
    let mut vals: Vec<f64> = (0..24 * 20).map(|_| 0.05 + 0.002 * r.normal()).collect();
    for v in vals.iter_mut().skip(24 * 15).take(6) {
        *v = 0.12; // huge in sigma, small in absolute terms
    }
    let h = hourly(vals.into_iter());
    let p = Params { min_scale: 0.001, ..hourly_params() };
    assert!(!replay("s", "", &h, &p).is_empty(), "no floor: alerts");
    let abs = Params { floor_abs: 0.10, ..p.clone() };
    assert!(replay("s", "", &h, &abs).is_empty(), "floor_abs 0.10 blocks a 0.07 move");
    let val = Params { floor_value: 0.5, ..p };
    assert!(replay("s", "", &h, &val).is_empty(), "floor_value 0.5 blocks a 0.12 level");
}

#[test]
fn minimum_history_and_quiet_buckets() {
    let mut vals = vec![1.0; 24 * 3];
    vals.push(100.0);
    let p = hourly_params();
    assert!(replay("s", "", &hourly(vals.into_iter()), &p).is_empty(), "3 days is under the 7-day minimum");

    // quiet buckets (count below minimum) are skipped, not zero: a day of silence does not make the next bucket a spike
    let mut r = Rng(3);
    let mut h = hourly((0..24 * 20).map(|_| 100.0 + r.normal()));
    for b in h.iter_mut().skip(24 * 12).take(24) {
        b.count = 0.0;
        b.value = 0.0;
    }
    let p = Params { min_count: 5.0, ..hourly_params() };
    assert!(replay("s", "", &h, &p).is_empty());
}

#[test]
fn quantile_mode_needs_count_floor() {
    let mut vals = vec![0.0; 24 * 20];
    vals[24 * 15] = 3.0;
    vals[24 * 16] = 9.0;
    let spec = spec("guard_blocks").unwrap();
    let a = replay("guard_blocks", "", &hourly(vals.into_iter()), &spec.params);
    assert_eq!(a.len(), 1);
    assert_eq!(a[0].index, 24 * 16);
}

#[test]
fn deterministic_and_order_independent() {
    let mut r = Rng(11);
    let mut vals: Vec<f64> = (0..24 * 20).map(|_| 100.0 * (0.1 * r.normal()).exp()).collect();
    vals[24 * 16] = 9000.0;
    let h = hourly(vals.into_iter());
    let p = Params { log_scale: true, ..hourly_params() };
    let a = replay("s", "x", &h, &p);
    let mut rev = h.clone();
    rev.reverse();
    assert_eq!(a, replay("s", "x", &h, &p));
    assert_eq!(a, replay("s", "x", &rev, &p));
}

#[test]
fn catalogue_covers_the_plan_series() {
    let ids: Vec<&str> = catalogue().iter().map(|s| s.id).collect();
    for want in [
        "cost_per_run",
        "tokens_per_request",
        "latency_ms",
        "cache_miss_rate",
        "compression_ratio",
        "guard_blocks",
        "tool_error_rate",
    ] {
        assert!(ids.contains(&want), "{want}");
    }
    assert!(catalogue().iter().all(|s| s.params.sensitivity == 4.0));
    assert_eq!(sensitivity_preset("low"), Some(5.0));
    assert_eq!(sensitivity_preset("high"), Some(3.0));
}

#[test]
fn signature_and_grouping() {
    assert_eq!(signature("cache_miss_rate", "ws1"), "cache_miss_rate|ws1");
    let mk = |s: &str, start: i64| Anomaly {
        series: s.into(),
        scope: "w".into(),
        window_start: start,
        window_end: start + HOUR,
        observed: 1.0,
        baseline: 0.0,
        robust_z: 9.0,
        mad: 0.0,
        index: 0,
    };
    let a = vec![mk("a", 0), mk("a", 5 * HOUR), mk("a", 20 * HOUR), mk("b", 0)];
    let g = group(&a, GROUP_GAP_SECS);
    assert_eq!(g.len(), 3, "a: two incidents (gap over 6 h), b: one");
    assert_eq!(g.iter().find(|x| x.signature == "a|w" && x.first_seen == 0).unwrap().anomalies, 2);
}

#[test]
fn json_entry_points_fail_closed() {
    use cc_baseline::json::*;
    assert_eq!(replay_json("nope", "", "[]", "").unwrap_err(), Error::BadSeries);
    assert_eq!(replay_json("latency_ms", "", "not json", "").unwrap_err(), Error::BadHistory);
    assert_eq!(replay_json("latency_ms", "", "[]", "{").unwrap_err(), Error::BadParams);
    assert_eq!(replay_json("latency_ms", "", "[]", "{\"sensitivity\": -1}").unwrap_err(), Error::BadParams);
    assert_eq!(replay_json("latency_ms", "", "[]", "").unwrap(), "[]");
    assert_eq!(resolve_params("latency_ms", "{\"sensitivity\":3}").unwrap().sensitivity, 3.0);
}

#[test]
fn trailing_in_baseline_counts_quiet_buckets_since_the_last_hit() {
    use cc_baseline::{trailing_in_baseline, Bucket, Params};
    let p = Params { window: 10, min_history: 5, grain_secs: 3_600, ..Params::default() };
    let mut h: Vec<Bucket> = (0..30).map(|i| Bucket { t: i * 3_600, value: 10.0 + (i % 3) as f64 * 0.1, count: 1.0 }).collect();
    h[25].value = 500.0; // a hit
    assert_eq!(trailing_in_baseline(&h, &p, 0), 4, "24..=29 minus the hit at 25 breaks the count at 4");
    assert_eq!(trailing_in_baseline(&h[..25], &p, 0), 25 - 5, "before the hit everything is in baseline");
    assert_eq!(trailing_in_baseline(&h, &p, 27 * 3_600), 3, "only buckets since the given time count");
}
