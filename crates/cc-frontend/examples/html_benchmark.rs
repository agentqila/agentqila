//! Reproducible CPU-only HTML extraction benchmark. See benchmarks/html/README.md.
#[allow(dead_code)]
#[path = "../../../benchmarks/html/baseline.rs"]
mod baseline;
use cc_frontend::html_extract::{extract_html_detailed, HtmlContentMode, HtmlExtractConfig};
use serde_json::json;
use std::{hint::black_box, path::PathBuf, time::Instant};

fn measure(mut f: impl FnMut() -> String, iterations: usize) -> (String, f64, f64, f64) {
    let start = Instant::now();
    let output = f();
    let first_ms = start.elapsed().as_secs_f64() * 1000.0;
    for _ in 0..3 {
        black_box(f());
    }
    let mut samples = Vec::with_capacity(iterations);
    for _ in 0..iterations {
        let start = Instant::now();
        black_box(f());
        samples.push(start.elapsed().as_secs_f64() * 1000.0);
    }
    samples.sort_by(f64::total_cmp);
    (
        output,
        first_ms,
        samples[(iterations - 1) / 2],
        samples[((iterations as f64 * 0.95).ceil() as usize - 1).min(iterations - 1)],
    )
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    let root = PathBuf::from(args.get(1).map(String::as_str).unwrap_or("benchmarks/html"));
    let iterations = args
        .get(2)
        .map(|s| s.parse::<usize>())
        .transpose()?
        .unwrap_or(30)
        .max(1);
    let sources: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(root.join("sources.json"))?)?;
    std::fs::create_dir_all(root.join("outputs"))?;
    let mut rows = Vec::new();
    for source in sources.as_array().ok_or("sources must be an array")? {
        let name = source["name"].as_str().ok_or("missing name")?;
        if source.get("error").is_some() {
            continue;
        }
        let url = source["final_url"]
            .as_str()
            .or(source["url"].as_str())
            .ok_or("missing URL")?;
        let html = std::fs::read_to_string(root.join("data").join(format!("{name}.html")))?;
        let config = HtmlExtractConfig {
            source_url: Some(url.into()),
            ..Default::default()
        };
        let details = extract_html_detailed(&html, &config, HtmlContentMode::MainContent);
        for variant in ["baseline_unlimited", "baseline_default", "html5"] {
            let legacy = baseline::HtmlExtractConfig {
                max_chars: if variant == "baseline_default" {
                    8000
                } else {
                    usize::MAX
                },
                include_links: true,
                semantic_tags: false,
                source_url: Some(url.into()),
            };
            let measured = std::panic::catch_unwind(|| {
                measure(
                    || {
                        if variant == "html5" {
                            extract_html_detailed(
                                black_box(&html),
                                &config,
                                HtmlContentMode::MainContent,
                            )
                            .markdown
                        } else {
                            baseline::extract_html(black_box(&html), &legacy)
                        }
                    },
                    iterations,
                )
            });
            match measured {
                Ok((output, first, p50, p95)) => {
                    std::fs::write(
                        root.join("outputs").join(format!("{name}.{variant}.md")),
                        &output,
                    )?;
                    rows.push(json!({"page":name,"variant":variant,"input_bytes":html.len(),"output_bytes":output.len(),
                        "byte_ratio":output.len() as f64/html.len().max(1) as f64,
                        "first_call_ms":first,"p50_ms":p50,"p95_ms":p95,"iterations":iterations,
                        "truncated":if variant=="html5" {details.truncated} else {output.contains("[truncated:")},
                        "selected_main":if variant=="html5" {Some(details.selected_main)} else {None},
                        "warnings":if variant=="html5" {details.warnings.clone()} else {vec![]}}));
                    eprintln!(
                        "{name} {variant}: {} -> {} bytes; p50 {p50:.3} ms, p95 {p95:.3} ms",
                        html.len(),
                        output.len()
                    );
                }
                Err(_) => {
                    rows.push(json!({"page":name,"variant":variant,"error":"extractor panicked"}))
                }
            }
        }
    }
    std::fs::write(
        root.join("timings.json"),
        serde_json::to_string_pretty(&rows)? + "\n",
    )?;
    Ok(())
}
