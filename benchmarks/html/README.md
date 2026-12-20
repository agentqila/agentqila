# Rust HTML extraction benchmark

This benchmark measures HTML-to-Markdown extraction, not general English understanding. All production changes are in Rust. Python downloads snapshots and independently scores output; no LLM or ML model is used.

## Results after hardening on September 28, 2026

See [HARDENING.md](HARDENING.md) for the sequencing fixes, 100 additional pages, and paired scanner measurements.

Windows, rustc 1.98.1, release build. Extraction: 50 warm measured iterations after three warmups, in-memory input, no output cache, no network or tokenization inside timed sections. Full compiler: 20 iterations with a fresh compiler per iteration, O2 and safety scanning enabled; a process-wide scanner is reused. Full compiler timing includes construction and scanning. These are single-machine measurements, not production service latency guarantees.

| Page | Raw HTML tokens | Markdown tokens | Tokens saved | Extract p50 / p95 ms | Full compiler p50 / p95 ms | Passages retained | Exact code blocks |
|---|---:|---:|---:|---:|---:|---:|---:|
| python_control | 41,307 | 10,594 | 74.4% | 7.82 / 9.78 | 29.55 / 51.85 | 120/120 | 57/57 |
| rust_ownership | 17,351 | 6,748 | 61.1% | 2.30 / 3.85 | 14.08 / 18.26 | 74/74 | 15/15 |
| mdn_table | 69,318 | 15,090 | 78.2% | 9.40 / 14.16 | 49.57 / 62.72 | 70/70 | 24/24 |
| rfc9110 | 376,166 | 207,650 | 44.8% | 64.14 / 82.75 | 201.84 / 234.51 | 1227/1227 | 161/161 |
| wikipedia_earth | 574,898 | 105,611 | 81.6% | 59.83 / 70.25 | 244.56 / 287.11 | 93/94 | 0/0 |

Token counts use `cl100k_base`, including links, against raw HTML. Savings include removal of markup and navigation. They do **not** measure compression of already-clean prose. The compiler's built-in token counts remain estimates; the independent benchmark uses actual tokenizer counts.

All 25 selected anchors and all 257 code blocks were retained. Exact normalized passage coverage is 1,584/1,585. The omitted Wikipedia passage is a Solar System hierarchy in a `role="navigation"` box. Main-content extraction excludes that box; use `HtmlContentMode::AllContent` when navigation is part of the desired content. The reference scorer excludes explicit hidden content, including an invisible Wikipedia update link, but deliberately leaves ARIA navigation in its reference region so this selection loss remains visible.

The old extractor, with its character cap removed for comparison, retained 1,013/1,585 passages and 29/257 code blocks. Its default 8,000-character cap made reductions look better by deleting most long documents. The new extractor has no default truncation. Consequently it can emit more tokens than the old extractor while preserving substantially more content.

Latency is a tradeoff: compared with the uncapped old implementation, extraction improved on Python, RFC 9110, and Wikipedia in this run, but was slower on Rust and MDN. Full compilation is considerably slower than extraction because it scans the raw input for safety. Reusing compiled default safety regexes removes repeated setup, but scanning remains the major cost on large pages. Cache-hit measurements in `pipeline_timings.json` still include safety scanning; do not present them as extraction latency.

## What changed

- HTML5 tree parsing replaces the string/regex tag scanner. The renderer preserves lists, code whitespace, links, headings, empty table cells, superscripts and subscripts. Tables with spans use sanitized HTML instead of guessed columns.
- Complete content is retained by default. Explicit character limits keep whole blocks, count Unicode characters, and report truncation through `extract_html_detailed`.
- Main-content selection uses explicit main/article regions and explicit chrome markers. It does not delete paragraphs merely because they mention privacy, cookies, or other policy words.
- The compiler carries extracted HTML as a single WebContent chunk, preserving order and bypassing destructive prose optimizations at O0/O1/O2 and auto/manifest paths. Over-budget HTML fails explicitly instead of silently dropping the document.
- Cached output preserves the original TokenStream and its metadata. Auto compilation respects disabled passes and budget. Reported ratios allow expansion; final-output lexical coverage prevents an empty packed output receiving a perfect quality score.

Compatibility changes: `HtmlExtractConfig::default()` now has unlimited `max_chars` and disables heuristic semantic tags. Set them explicitly to opt back in. `CachedEntry.output` now stores `TokenStream` instead of `String`. Python bindings compile against these changes; an existing installed native extension must be rebuilt to use them.

## Reproduce

Run from the repository root in PowerShell:

```powershell
python -m pip install -r benchmarks/html/requirements.txt
python -B benchmarks/html/fetch.py
cargo run --release -p cc-frontend --example html_benchmark --target-dir demo/build-html -- benchmarks/html 50
cargo run --release -p cc-compiler --example html_pipeline_benchmark --target-dir demo/build-html -- benchmarks/html 20
python -B benchmarks/html/score.py
cargo test --workspace --exclude cc-python --target-dir demo/build-html
cargo check -p cc-python --target-dir demo/build-html
```

`sources.json` records final URLs, retrieval timestamps, byte counts and SHA-256 hashes. `baseline.rs` is the working-tree extractor saved before this change, including pre-existing local edits. Its hash is in `results.json`. Downloaded pages and generated Markdown are ignored by Git; they remain locally in `data/` and `outputs/`. Re-fetching changing websites is a new experiment, not an exact replay of these snapshots. Preserve the snapshots for an exact rerun. The benchmark uses the same link and semantic-tag settings for both implementations and compares both capped and uncapped baselines.

`timings.json`, `pipeline_timings.json`, and `results.json` contain per-page measurements. Quality checks use an independent BeautifulSoup/MarkdownIt rendering path: normalized whole-passage containment, token-multiset coverage, code text with indentation inside rendered code blocks (outer newlines ignored), and explicit anchors validated against the source. These checks can detect deletion and corruption but do not establish semantic equivalence or downstream answer accuracy. The full compiler also asserts equality between normal, automatic, and cached outputs; quality scores are relative to extracted content, not all raw HTML.

## Remaining limits and concrete next steps

1. Expand beyond the 105-page regression corpus to held-out site families: news, commerce, multilingual text and accessibility markup. Keep these sites out of tuning and publish per-page failures, not only averages.
2. Add human-reviewed fact checks covering numbers with units, negation, attribution, conditions, table relationships, and ordering. Measure answer correctness using raw versus extracted input on identical questions. Lexical retention alone cannot prove meaning preservation.
3. Measure concurrent request throughput with one versus three safety workers. The paired benchmark now verifies detection equivalence and large-page latency savings; evaluate alternative multi-pattern algorithms with the same checks.
4. Add fuzzing and memory/allocation benchmarks for malformed and deeply nested documents, plus parallel throughput and cold-start measurements. The current compiler has a configurable input-byte limit and 500 generated malformed-HTML regression cases; these are not exhaustive memory or fuzzing guarantees.
5. Treat JavaScript-rendered pages as a separate browser acquisition path. This parser does not execute JavaScript, compute stylesheets, reconstruct visual layouts, or preserve image pixels. Complex tables require a Markdown consumer that supports the sanitized HTML fallback. General prose compression and rule-based language understanding remain separate work.

For a public claim today: **tested structural retention and measured HTML token savings on 105 documented pages**. Do not claim universal parsing, lossless semantic compression, or model-level English understanding from this benchmark.
