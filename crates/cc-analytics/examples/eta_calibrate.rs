//! Calibration harness for the run ETA: `cargo run --release -p cc-analytics --example eta_calibrate -- history.json [config.json]`.
//!
//! `history.json` is a JSON array of runs (`origin`, `client`, `agent_type`, `name`, `started_at`, `ts`,
//! `last_latency_s`; durations and labels only). Trains on the older runs, scores the newest share and prints the
//! coverage of the claimed interval per group and overall.

use cc_analytics::eta::{calibrate, EtaConfig, HistRun};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let hist: Vec<HistRun> = serde_json::from_str(&std::fs::read_to_string(&args[1]).expect("read history")).expect("parse history");
    let cfg: EtaConfig = match args.get(2) {
        Some(p) => serde_json::from_str(&std::fs::read_to_string(p).expect("read config")).expect("parse config"),
        None => EtaConfig::default(),
    };
    let c = calibrate(&hist, &cfg);
    println!("runs {} train {} test {} prior {} skipped checks {}", hist.len(), c.train_runs, c.test_runs, c.prior, c.skipped);
    println!("prior tried (prior, overall coverage): {:?}", c.prior_tried);
    let row = |k: &str, g: &cc_analytics::eta::CalEntry| {
        println!(
            "{:<50} checks {:>5} right {:>5} below {:>4} above {:>4} coverage {:>5.1}% width {:>7.0}s median-remaining {:>7.0}s in-band {}",
            k, g.checks, g.hits, g.below, g.above, g.coverage * 100.0, g.median_width_s, g.median_remaining_s, g.calibrated
        )
    };
    row("OVERALL", &c.overall);
    for g in c.groups.values() {
        row(&g.label, g);
    }
}
