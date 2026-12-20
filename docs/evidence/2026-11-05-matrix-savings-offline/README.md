# Compression matrix: offline savings per (content type x technique)

Date 2026-11-05. **SYNTHETIC** inputs (seeded generators, `python/context_compiler/matrix_inputs.py`), the real Rust pipeline (`_core.process`, the call the proxy makes per item, and the stale-result step), **savings only: no model was called and no quality is measured here.** Inputs: 3 sizes (1k, 4k, 16k tokens) x 3 seeds per type = 9 per cell. Counts-only data: `savings.json`. Reproduce: `python scripts/quality_matrix_savings.py --out savings.json`.

Cells measured: 41 full + 12 cheap = 53 (the plan text says 26 + 14, its table has 41 + 12; the table is encoded as data in `quality_goldens/matrix-spec.json`).

| type | technique | cell | tokens saved | bytes saved | changed inputs | cost saved, fresh | cost saved, cut in cached prefix (10 turns) |
|---|---|---|---|---|---|---|---|
| J1 | X1 BM25 select | F | 98.4% | 98.4% | 9/9 | 98.4% | 96.3% |
| J1 | X3 head+tail cut | F | 98.2% | 98.2% | 9/9 | 98.2% | 95.8% |
| C1 | X3 head+tail cut | F | 98.0% | 98.0% | 9/9 | 98.0% | 95.6% |
| J2 | X1 BM25 select | F | 97.8% | 97.9% | 9/9 | 97.8% | 95.2% |
| H1 | X3 head+tail cut | F | 97.8% | 97.8% | 9/9 | 97.8% | 95.0% |
| T1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.9% |
| L1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.9% |
| D1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.9% |
| P1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.9% |
| J2 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.8% |
| L2 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.8% |
| G1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.8% |
| B1 | X3 head+tail cut | F | 97.7% | 97.7% | 9/9 | 97.7% | 94.8% |
| L1 | X1 BM25 select | F | 87.7% | 87.7% | 9/9 | 87.7% | 72.3% |
| H1 | X1 BM25 select | F | 87.2% | 87.2% | 9/9 | 87.2% | 71.2% |
| P2 | X1 BM25 select | F | 86.1% | 86.1% | 9/9 | 86.1% | 68.6% |
| P1 | X1 BM25 select | F | 86.0% | 86.0% | 9/9 | 86.0% | 68.5% |
| L2 | X1 BM25 select | F | 86.0% | 86.0% | 9/9 | 86.0% | 68.5% |
| B1 | X1 BM25 select | F | 86.0% | 86.0% | 9/9 | 86.0% | 68.4% |
| T1 | X1 BM25 select | F | 85.9% | 85.9% | 9/9 | 85.9% | 68.3% |
| G1 | X1 BM25 select | F | 85.7% | 85.7% | 7/9 | 85.7% | 67.8% |
| J1 | Z0 whitespace/O1 | F | 73.6% | 73.6% | 9/9 | 73.6% | 40.6% |
| J1 | Z1 TOON | F | 73.6% | 73.6% | 9/9 | 73.6% | 40.6% |
| J2 | Z1 TOON | F | 59.8% | 59.8% | 9/9 | 59.8% | 9.5% |
| J2 | Z0 whitespace/O1 | c | 59.8% | 59.8% | 9/9 | 59.8% | 9.5% |
| K1 | S1 stale cut | F | 53.4% | 53.4% | 9/9 | 53.4% | -4.9% |
| H1 | Z0 whitespace/O1 | c | 27.3% | 27.3% | 9/9 | 27.3% | -63.6% |
| H1 | Z4 HTML extract | F | 27.3% | 27.3% | 9/9 | 27.3% | -63.6% |
| L1 | Z3 log collapse | F | 27.0% | 27.0% | 9/9 | 27.0% | -64.2% |
| D1 | X1 BM25 select | F | 6.2% | 6.2% | 9/9 | 6.2% | -111.0% |
| D1 | Z0 whitespace/O1 | F | 6.2% | 6.2% | 9/9 | 6.2% | -111.0% |
| D1 | Z2 dedup O2 | c | 6.2% | 6.2% | 9/9 | 6.2% | -111.0% |
| P2 | R1 dict+shorthand | F | 1.7% | 1.7% | 9/9 | 1.7% | -121.1% |
| L1 | Z0 whitespace/O1 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| L1 | Z2 dedup O2 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| L2 | Z0 whitespace/O1 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| L2 | Z2 dedup O2 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| L2 | Z3 log collapse | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| T1 | Z0 whitespace/O1 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| T1 | Z2 dedup O2 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| T1 | Z3 log collapse | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| C1 | Z0 whitespace/O1 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| C1 | Z2 dedup O2 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| C1 | X1 BM25 select | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| G1 | Z0 whitespace/O1 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| G1 | Z2 dedup O2 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| B1 | Z0 whitespace/O1 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| B1 | Z1 TOON | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| P1 | Z0 whitespace/O1 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| P1 | Z2 dedup O2 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| P1 | X2 textrank O3 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| P2 | Z0 whitespace/O1 | c | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |
| P2 | X2 textrank O3 | F | 0.0% | 0.0% | 0/9 | 0.0% | 0.0% |

## Detector agreement with the generator's label (Rust `sub_kind`)

| type | agree | expected label |
|---|---|---|
| J1 | 9/9 | json |
| J2 | 9/9 | json_records |
| H1 | 9/9 | html |
| L1 | 9/9 | log_repeats |
| L2 | 9/9 | log_unique |
| T1 | 9/9 | stack_trace |
| C1 | 9/9 | code |
| G1 | 9/9 | grep_hits |
| D1 | 9/9 | diff |
| B1 | 9/9 | table |
| P1 | 9/9 | text, document |
| P2 | 9/9 | filler_prose |

## Reading the table (what to trust, what not)

- The lossless extractors fire on the type they were built for and nowhere else: JSON to TOON (J1 74%, J2 60%), HTML extract (H1 27%), log collapse (L1 27%, only on progress-noise lines such as successful requests; repeated heartbeats and retries are not collapsed), diff header lines (D1 6%). Everything else the compiler does on these inputs is 0%: stack traces, grep hits, source code, tables, unique logs and prose are not shortened by O1, O2, O3 or by dictionary and shorthand (P2 1.7%, against 39% claimed on real filler prose: the synthetic filler here is lighter).
- Z0 is not a clean 'whitespace only' column: the structural extractors run at every level and every source type, so Z0 repeats the extractor saving where one exists (J1, J2, H1, D1). Z1, Z3 and Z4 are the same call (extraction by content type); the cell only says which extractor is expected to fire.
- X1 (BM25 selection) and X3 (head and tail cut) save 82% to 98% because they throw away most of the input. They are lossy by construction; the quality half of the matrix decides whether that is acceptable. X1 does not act on code or diffs (the pipeline refuses), X3 acts on everything over 2 KB.
- Z0, Z2, X2 and R1 are the compiler's TEXT path (`source_type=llm_call`). The pipeline never rewrites tool output with them, so on tool results (most of real traffic) those cells are not reachable in the proxy today; they matter for user and system text.
- Cost-weighted columns come from the Rust `matrix_cost` op. 'Fresh' is the block compressed before its first send (same percentage as the token saving). 'Cut in cached prefix' prices the case where the block was already cached: the smaller block must be re-written at 1.25x and then read at 0.1x for 10 turns, against reading the original; small savings turn negative (H1 Z4 -64%, L1 Z3 -64%, D1 -111%). K1 S1 (-4.9%) shows why a cold-cache gate matters.
- Existing detector behaviour found while building the generators (not changed): a log whose lines carry `name[pid]: message` within the first 50 characters is typed `yaml`, not `logs`, so log collapse never sees it. The generators use the `name[pid] - message` shape that the detector types as logs.
- Caveat for all figures: tokens are the pipeline's own estimate (`cc_hir::estimate_tokens`), inputs are machine-made. Real traffic saved 0.46% of bytes; none of these numbers predict that.
