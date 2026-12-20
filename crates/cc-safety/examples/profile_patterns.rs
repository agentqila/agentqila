//! Profile individual built-in safety patterns without printing matched content.
use std::{hint::black_box, time::Instant};
fn main() {
    let input = std::fs::read_to_string(std::env::args().nth(1).expect("HTML file")).unwrap();
    for (name, re) in cc_safety::patterns::built_in_pii_patterns()
        .into_iter()
        .chain(cc_safety::patterns::built_in_secret_patterns())
    {
        let start = Instant::now();
        let count = black_box(re.find_iter(&input).count());
        println!(
            "{name}: {count} matches, {:.3} ms",
            start.elapsed().as_secs_f64() * 1000.0
        );
    }
}
