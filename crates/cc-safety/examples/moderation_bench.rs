//! Moderation scan cost on about 1 MB of developer text (the design's Q8 budget: at most 10 ms per MB).
//! Run: `cargo run --release -p cc-safety --example moderation_bench`.
fn main() {
    let dev = include_str!("../tests/fixtures/moderation/developer.tsv");
    let mut t = String::new();
    while t.len() < 1_000_000 {
        t.push_str(dev);
        t.push_str(" héllo wörld 日本語 ");
    }
    let m = cc_safety::moderation::Moderator::builtin();
    let _ = m.scan("warm up");
    let n = 20;
    let start = std::time::Instant::now();
    let mut hits = 0;
    for _ in 0..n {
        hits += m.scan(&t).len();
    }
    let per_mb = start.elapsed().as_secs_f64() * 1000.0 / n as f64 * 1_000_000.0 / t.len() as f64;
    println!("moderation: {per_mb:.2} ms per MB ({hits} hits)");
    let scanner = cc_safety::SafetyScanner::new();
    let start = std::time::Instant::now();
    let _ = scanner.scan_pii_and_secrets(&t);
    let pii = start.elapsed().as_secs_f64() * 1000.0 * 1_000_000.0 / t.len() as f64;
    println!("pii + secrets, for comparison: {pii:.2} ms per MB");
}
