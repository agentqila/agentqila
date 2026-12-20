//! Full HTML compiler latency, including safety scan, with cache misses and hits separated.
use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};
use serde_json::json;
use std::{hint::black_box, path::PathBuf, time::Instant};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    let root = PathBuf::from(args.get(1).map(String::as_str).unwrap_or("benchmarks/html"));
    let iterations = args
        .get(2)
        .map(|s| s.parse::<usize>())
        .transpose()?
        .unwrap_or(20)
        .max(1);
    let sources: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(root.join("sources.json"))?)?;
    let mut rows = Vec::new();
    for source in sources.as_array().ok_or("sources must be an array")? {
        if source.get("error").is_some() {
            continue;
        }
        let name = source["name"].as_str().ok_or("missing name")?;
        let input = std::fs::read_to_string(root.join("data").join(format!("{name}.html")))?;
        let config = CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        };
        let mut samples = Vec::new();
        for _ in 0..iterations {
            // New instance each time: no output cache hit. Includes construction + safety.
            let start = Instant::now();
            let cc = ContextCompiler::new(config.clone(), u32::MAX);
            black_box(cc.compile(black_box(&input))?);
            samples.push(start.elapsed().as_secs_f64() * 1000.0);
        }
        samples.sort_by(f64::total_cmp);
        let cc = ContextCompiler::new(config, u32::MAX);
        let normal = cc.compile(&input)?;
        let start = Instant::now();
        let cached = cc.compile(&input)?;
        let hit_ms = start.elapsed().as_secs_f64() * 1000.0;
        assert_eq!(normal.output, cached.output);
        let auto = cc.compile_auto(&input, None, 1.0)?;
        assert_eq!(normal.output, auto.output);
        let p50 = samples[(iterations - 1) / 2];
        let p95 = samples[((iterations as f64 * 0.95).ceil() as usize - 1).min(iterations - 1)];
        std::fs::write(
            root.join("outputs").join(format!("{name}.pipeline.md")),
            normal.output.to_text(),
        )?;
        rows.push(json!({"page":name,"p50_ms":p50,"p95_ms":p95,"cache_hit_ms":hit_ms,
            "iterations":iterations,"safety_enabled":true,"output_bytes":normal.output.to_text().len(),
            "estimated_token_ratio":normal.stats.compression_ratio,"lexical_structural_retention":normal.stats.quality_score}));
        eprintln!(
            "{name}: full pipeline p50 {p50:.3} ms; p95 {p95:.3} ms; cache hit {hit_ms:.3} ms"
        );
    }
    std::fs::write(
        root.join("pipeline_timings.json"),
        serde_json::to_string_pretty(&rows)? + "\n",
    )?;
    Ok(())
}
