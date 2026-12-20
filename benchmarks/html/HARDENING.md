# Pipeline hardening follow-up

The follow-up addresses concrete ordering, information-loss, accounting, and runtime defects. It does not turn heuristic language analysis into a general semantic equivalence checker.

## Changes and their evidence

| Defect | Change | Regression evidence |
|---|---|---|
| Priority sorting changed chronology and instruction order | Select chunks by priority, emit selected chunks in source order | Ordered budget selection test |
| Normal, automatic, manifest and traced compilation used different schedules | Shared compiler path and pass executor; actual accepted pass names are reported; traced compilation forwards the task | Normal/auto/manifest parity and forced O2-at-O0 tests |
| Semantic pass merged separated prose and omitted qualifiers | Process nodes independently; retain original when a candidate cannot preserve every lexical token in order | Negation, numbers, attribution, conditions and ordering fixtures |
| Similarity deleted contradictory variants | Remove only exact duplicates, scoped by source and type; preserve conversations, code and graph-connected nodes | Contradictory 50/500 ms and positive/negative statement tests |
| Whole code was miscounted and residual lines moved before functions | Store complete original source; parsed functions are analysis metadata; lower source once | Exact code content, multiplicity and ratio test |
| Markdown code comments became headings | Track fences and valid ATX headings; retain heading depth and source labels | Fenced Python comment and heading-depth test |
| Older messages had greater recency weight; relevance overwrote it | Correct recency direction, preserve conversation priority and repeated turns; retain unlabelled preambles | Repeated conversation chronology test |
| Quality counted surviving IDs, ignoring content changes | Bound structural score by ordered lexical retention against original graph and final output | Same-ID negation, number and actor-swap tests |
| Constraints were validated but not consistently enforced | Roll back protected/floor/quality violations; check ceiling, final packing, finite quality and compression bounds | Invalid quality, protected omission and post-packing quality tests |
| Manifest contained snapshots but no actual changes | Record accepted content changes and final packing omissions | Manifest budget-omission test |
| URLs depended on a footer in another droppable node | Keep references within their content chunk, skip code, accept only smaller candidates | Per-node implementation; conservative retention guard |
| Span tables displayed literal Markdown; ordinary tables flattened code blocks | Sanitize and render table cells as HTML, including nested tables, code blocks and safe links | Span-table rendering test |
| Overlapping redactions leaked the later match's suffix | Redact the union of overlapping intervals; construct output in one forward pass | Overlapping PII/secret test |
| Safety scanning dominated large documents | Up to three workers scan independent PII pattern groups; preserve detection ordering and offsets | Unicode offset equality test and alternating serial/parallel benchmark |
| Graph relevance repeatedly rescanned every node and edge | Precompute degrees; propagate once per edge per hop; rank without default percentile deletion | Existing relevance tests and pipeline tests |
| Unbounded compiler input | Check a configurable raw-input byte ceiling before scanning/parsing | Limit test across compilation modes |

## Behaviour changes

Compiler optimization candidates use a retention floor of 1.0 by default. Set `constraints.min_quality` or use `compile_auto` to request a lower heuristic floor deliberately. A lexical floor is not a semantic proof. Normal compilation can still omit whole chunks to fit a budget and reports the resulting retention loss; use an explicit quality floor or protected content to make such omissions an error. Automatic compilation errors if its retained graph cannot fit.

The semantic compression API now falls back to the original when rule-based extraction would discard information. Similar-looking functions and repeated conversation turns are no longer treated as redundant. Expect less apparent compression than destructive heuristics produced. HTML savings still come primarily from removing markup and selected page chrome.

The compiler defaults to a 16 MiB raw-input limit, configurable with `with_max_input_bytes`. Large safety scans use at most three workers; `with_safety_workers(1)` keeps scanning serial when the caller already parallelizes requests. These are operational bounds, not a proof of maximum DOM memory usage.

The workspace now declares Rust 1.88 because locked ICU dependencies require it; verification used Rust 1.98.1. Rebuild an installed Python native extension to receive the Rust changes; the Python bindings were checked from source.

## Reproduce validation

```powershell
cargo test --workspace --exclude cc-python --target-dir demo/build-html -- --test-threads=1
cargo check -p cc-python --target-dir demo/build-html
python -B benchmarks/html/fetch_extended.py
cargo run --release -p cc-frontend --example html_benchmark --target-dir demo/build-html -- benchmarks/html/extended 10
python -B benchmarks/html/score.py benchmarks/html/extended
cargo run --release -p cc-compiler --example safety_benchmark --target-dir demo/build-html -- benchmarks/html
```

The extended corpus is selected from links in the original frozen pages, then additional frozen linked pages as necessary. It contains 20 pages per site family, with hashes and retrieval metadata in `extended/sources.json`. Reference regions follow each site's existing convention. Unlike the original five pages, the extended pages have no manually selected gold fact anchors. Passage and code retention are independent structural checks, not answer-accuracy measurements. Downloaded bodies remain local and ignored by Git.

One debug timing assertion failed under concurrent machine load (102.9 ms against a 100 ms threshold); it passed in isolation without changing the threshold. Functional tests were subsequently run serially. A machine suspension also affected one benchmark attempt; those timings were replaced. Cross-run comparisons remain sensitive to machine load. `safety_timings.json` alternates serial and parallel execution in the same process and checks every detection for equality, providing a stronger comparison for that specific optimization.

## Limits that remain research or broader validation work

- The extended corpus adds URLs, not held-out site families. News, commerce, multilingual sites and browser-rendered applications still need independently reviewed evaluation sets.
- The 500 generated malformed-HTML cases are deterministic stress regressions, not coverage-guided fuzzing. No claim of exhaustive parser coverage or a proven memory bound is made.
- HTML parsing does not execute JavaScript or compute external CSS/layout. Browser acquisition would be a separate component.
- Human-reviewed question answering and fact/relationship equivalence remain necessary before claiming meaning-preserving compression generally. Retention scores cannot prove those properties.
- Standalone analysis/extraction APIs outside the compiler may intentionally summarize data. They must not be presented as lossless translation.

Measured results for this follow-up are recorded in the accompanying JSON files and the result summary below.

## Follow-up measurements

- Release workspace: **502 tests passed**, including 500 generated HTML cases within one stress test. Python bindings pass `cargo check`.
- **105 real pages**: 9,396/9,397 normalized passages and 2,942/2,942 rendered code blocks retained. The one omitted passage is the documented Wikipedia navigation box.
- Corpus totals: **6,742,111 input tokens -> 2,120,855 output tokens**, **68.54% fewer tokens** (`cl100k_base`). This is HTML markup/content selection reduction, not equivalent compression of clean prose.
- The 100 added pages retain all 7,812 reference passages and all 2,685 code blocks. These pages are now a regression set because their failures informed the table fix; they are not a blind held-out evaluation.

| Page | Serial scan p50 ms | Bounded parallel scan p50 ms | Reduction |
|---|---:|---:|---:|
| python_control | 17.44 | 17.38 | 0.3% |
| rust_ownership | 9.14 | 8.95 | 2.1% |
| mdn_table | 34.33 | 34.34 | -0.0% |
| rfc9110 | 164.47 | 108.14 | 34.2% |
| wikipedia_earth | 248.42 | 164.16 | 33.9% |

All paired safety results matched exactly. Small pages use the serial path in both configurations; their differences are measurement noise. See `results.json`, `extended/results.json`, `pipeline_timings.json` and `safety_timings.json` for per-page results and p95 values. Original pre-follow-up measurements remain in `results.before-gaps.json` and `pipeline.before-gaps.json`.

