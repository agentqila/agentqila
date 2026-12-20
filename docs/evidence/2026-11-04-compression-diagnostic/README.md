# Why the live proxy saved about 0.46 percent of request bytes (diagnostic, 2026-11-04)

Evidence record for the white paper claims register. **Measured on one developer's coding-agent install** (the project
owner's), by a read-only diagnostic. It is not a benchmark and not a promise about any other workload. Counts, sizes,
ratios and step names only: no prompt content, no secrets, no database credentials were printed or stored.
Recorded from the diagnostic agent's hand-back of 2026-11-04 (its own report file could not be saved at the time);
scripts `shape_stats.py` and `synth_levels.py` are on branch `diag-compress` under `docs/handoff/diag-compress/`.

## Data read

| Source | Size |
|---|---|
| `cc_llm_usage` | 42,323 rows, 2026-10-08 to 2026-11-04 |
| `cc_trace_steps` | 838,918 rows over 41,489 requests, from 2026-10-10 |
| `cc_content` | up to 2026-10-16 |
| Transcript structure (sizes only) | 19 local Claude Code sessions |
| Synthetic payloads | built by the agent and run through `_core.process`, the call the proxy makes |

## Headline

| Measure | Value |
|---|---|
| Requests analysed | 42,263 (30.8 GB of request bytes) |
| Request bytes saved | **0.46 percent** |
| Input tokens saved | 0.44 percent |
| Input cost saved | **0.38 percent** (0.34 including output) |
| Requests within plus/minus 1 percent | 93 percent (39,303) |
| Requests saving more than 5 percent / more than 20 percent | 877 / 60 |
| Requests that grew | 6,984 (580 KB in total) |
| Weekly savings | 0.27, 0.58, 0.19, 0.35, then 1.19 percent in the latest week |
| Average request | 728 KB, 225k tokens (217k cache read, 7.5k cache write) |

## Verdict: mostly by design, not a bug

Nothing was silently failing: 0 compiler error rows, no fail-open or native-error lines in the proxy logs. Three design
facts cap savings near zero:

1. **Tool output is never rewritten by the compiler** (`crates/cc-compiler/src/process.rs`), a deliberate choice after a
   real-traffic trial gave 0.09 percent. Only the separate extractors touch tool output.
2. **On system, user and assistant text the O1 and O2 passes find nothing** (855k items at O2 and 322k at O1 logged as
   "no gain"). The minimum quality is 0.98, so about 2 percent of words may be removed; dictionary and shorthand
   rewording are off for user, assistant, system and tool text.
3. **Prompt-cache safety.** Resent history is replayed byte-identically (3.1M "already compressed" skips); a list
   `system` carrying the cache breakpoints is never compressed; `tools` are scan-only.

## Where the bytes live

| Part (share of final-request bytes; resend-weighted in brackets) | Notes |
|---|---|
| tool_result 22.7 (27.8) | Read 38, Bash 36, Agent 12 percent; p50 305 B, p90 2.7 KB, p99 12.5 KB; results over 8 KB are 6.2 percent of bytes |
| thinking 21.4 | unverified how much old thinking is resent |
| tool_use input 20.0 | |
| image (base64) 18.4 | token cost far below the byte share |
| user text 11.2, assistant text 6.2 | |
| system plus tools | not in transcripts; system items average 3.4 KB, 4.8k items over 10 KB average about 34 KB; roughly 10 to 15 percent of tokens |

Cache mix: **96.7 percent of input tokens are cache reads**, 3.3 percent cache writes, fresh input under 0.03 percent.
In relative cost units (fresh 1, write 1.25, 1-hour write 2, read 0.1): reads 921M (67 percent), writes 447M
(33 percent), fresh 2M.

## What the pipeline steps did (token-estimate units, `cc_trace_steps`)

| Step | Applied rows | Saved |
|---|---|---|
| bm25_select (tool output over 6k tokens) | 3,946 | 24 percent |
| html_extract | 2,430 | 81 percent |
| dedup | 6,492 | 68 percent |
| log_collapse | 7,870 | 28 percent |
| json_toon | 6,622 | 4.5 percent |
| compiler (O1/O2 passes) | 6,770 | 0.17 percent |
| dictionary | 869 | about 2 percent |

## Cache economics

- The cached prefix is not modified (by construction), which costs the compressor roughly 10 to 15 percent of tokens
  (system and tools) but they cost only 0.1 per token per turn.
- A byte removed at first send is worth as much as any other: each token is written once and read about 29 times; the
  observed 0.46 percent of bytes became 0.38 percent of input cost.
- Changing cached history later re-writes everything after the change at 1.25 instead of 0.1 (about 12 times, derived
  from prices, not a measured bill); break-even is about 35 to 40 more turns on a 100k-token suffix.
- Requests with under 20 percent cache read: 1,034 (2.4 percent) carrying **20.7 percent of input cost**.

## Synthetic payloads through the real pipeline (savings, same at every level unless noted)

| Content | Saving |
|---|---|
| Pretty JSON tool_result (16 KB) | 49.4 percent (TOON extractor) |
| HTML page tool_result | 34.8 percent (extractor) |
| Progress-noise log (13 KB) | 37.6 percent at O1 and above |
| Build log with unique timestamps | 0 |
| Source file, grep hits | 0 |
| git diff | 1.1 percent |
| Prose, 14 KB system prompt, pasted code or log in a user message | 0 |
| Filler-heavy prose with dictionary and shorthand on | 39.0 percent (lossy, high quality risk) |

## Honest potential and recommendations

About 1 to 3 percent of input cost from safe measures; about 5 to 8 percent only with lossy steps that need quality
proof. Ranked by cost-weighted saving then risk: (1) truncate stale tool results behind a marker only when the cache is
already cold (2 to 4 percent, needs quality proof); (2) lower the BM25 selection trigger from 6,000 to about 2,000
tokens (1 to 2 percent, needs proof); (3) prune old images and thinking (unknown); (4) wider log collapse (about 0.3
percent, low risk); (5) dedup of re-read files (0.3 to 0.5 percent); (6) JSON minification beyond TOON (under 0.1
percent); (7) dictionary and shorthand on prose (high risk, not recommended); (8) never touch system, tools or
cache-breakpoint blocks.

## Cache-miss predictor calibration (from the cache-miss guard build, 2026-11-05)

Replayed 41,736 real requests across 884 runs (last 30 days of `cc_llm_usage`) with real timing and models and
synthetic constant bodies through the real Rust predictor. This measures only the TTL and model-change causes.
Result: TP 397, FP 270, FN 181, TN 40,004: **precision 0.60, recall 0.69**. Of 578 real misses, 397 were explained by
TTL (387) or model change (10); the other 181 would be system, tools or history changes this replay cannot see. Most
false positives are gaps just past the TTL with no miss (another request or session refreshing the cache, or the usage
table recording response end rather than request start).

## Not verified

The proxy process environment values and any `cc.config.json` overrides (code defaults and `/__cc_status` only); the
per-request split of system and tools after 2026-10-16; whether the 19-session transcript sample is representative;
whether Claude Code resends old thinking and images in full; cost units are relative (no model price table applied,
output weighted 5x by assumption); the recommendation estimates are projections, not measurements.
