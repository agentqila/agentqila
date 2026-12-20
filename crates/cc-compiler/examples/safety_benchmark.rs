//! Alternating serial/parallel scans of identical snapshots, with exact result checks.
use cc_safety::SafetyScanner;
use serde_json::json;
use std::{hint::black_box, path::PathBuf, time::Instant};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let root = PathBuf::from(std::env::args().nth(1).unwrap_or("benchmarks/html".into()));
    let sources: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(root.join("sources.json"))?)?;
    let serial = SafetyScanner::new().with_max_workers(1);
    let parallel = SafetyScanner::new().with_max_workers(3);
    let mut rows = Vec::new();
    for source in sources.as_array().unwrap() {
        if source.get("error").is_some() {
            continue;
        }
        let name = source["name"].as_str().unwrap();
        let input = std::fs::read_to_string(root.join("data").join(format!("{name}.html")))?;
        let expected = serial.scan(&input);
        black_box(parallel.scan(&input));
        let mut samples = [Vec::new(), Vec::new()];
        for iteration in 0..20 {
            for index in if iteration % 2 == 0 { [0, 1] } else { [1, 0] } {
                let scanner = if index == 0 { &serial } else { &parallel };
                let start = Instant::now();
                let actual = black_box(scanner.scan(black_box(&input)));
                samples[index].push(start.elapsed().as_secs_f64() * 1000.0);
                assert_eq!(expected.pii, actual.pii);
                assert_eq!(expected.secrets, actual.secrets);
                assert_eq!(expected.flags, actual.flags);
                assert_eq!(expected.blocked, actual.blocked);
            }
        }
        for sample in &mut samples {
            sample.sort_by(f64::total_cmp);
        }
        rows.push(
            json!({"page": name, "iterations_each":20, "exact_results_equal":true,
            "serial_p50_ms":samples[0][9],"serial_p95_ms":samples[0][18],
            "parallel_p50_ms":samples[1][9],"parallel_p95_ms":samples[1][18]}),
        );
        eprintln!(
            "{name}: serial {:.2} ms, parallel {:.2} ms",
            samples[0][9], samples[1][9]
        );
    }
    std::fs::write(
        root.join("safety_timings.json"),
        serde_json::to_string_pretty(&rows)? + "\n",
    )?;
    Ok(())
}
