# Compression matrix: content type x technique, first real-model pass (Haiku, 2026-11-05)

Evidence record. **SYNTHETIC** tasks, one model (`claude-haiku-5-5`), the offline harness. It is evidence about which
techniques destroy information a question needs; it is not a measurement of real traffic and not a policy.
Raw counts are the four `phase*.json` files beside this one (counts, rates and costs only: no prompts, answers or keys).

## Setup

| Item | Value |
|---|---|
| Task sets | `matrix-v1` (phase 0), `matrix-v2` (phase 0b and phase 1): 780 tasks each, 13 content types, hash-pinned |
| Command (phase 1) | `quality_matrix_experiment.py --family haiku --phase 1 --cells all-first --set matrix-v2 --k 2 --n-full 40 --n-cheap 16` |
| Samples | 2 per task and arm; 40 tasks per full cell, 16 per cheap cell |
| Calls | 3,392 planned prompts, 620 reused (identical to the original), 2,772 sent |
| Cost | phase 0 0.70, K1 0.03, phase 0b 0.90, phase 1 **3.60** (estimate 3.64 base, 4.19 with the 15 percent margin): about 5.2 USD in total |
| Query for BM25 | the task's own question (a pointed retrieval question), as the harness provides it |

## Calibration path (why the final design looks as it does)

| Pass | Original arm pass rate | Finding |
|---|---|---|
| phase 0, matrix-v1 | J1 80, L1 and L2 67.5, others 92 to 100 | the low rates were TASK BUGS, not model weakness: the log "which failed first" question disagreed with the planted timestamps; J1 asked for an index in hundreds of unnumbered records |
| phase 0b, matrix-v2 (bugs fixed, harder) | 100 percent on 10 of 12 types; J2 and D1 95 | the model reads 12,500 to 22,500 token synthetic context almost perfectly, so tasks cannot be tuned into an 85 to 95 percent band at affordable size |

Consequence: most cells are labelled `blind` (original at 100 percent). A blind cell can still show LOSS when information
is deleted (the positive control and the lossy cells prove that), but it cannot show subtle degradation.

## Validity checks

- All 26 positive-control families (the needed span deleted) lost between 90 and 100 points: every family can see
  deleted information.
- Estimator: within 1 percent of the base estimate at the end (3.60 against 3.64).
- Each delta has a 95 percent range of about plus or minus 7.5 points at n=40, so a loss of 5 points is NOT detectable.

## Results (n tasks, tokens saved, quality change in points versus the original, verdict, proposed default)

| Content | Technique | n | Saved | Change | Verdict | Default |
|---|---|---|---|---|---|---|
| JSON pretty | whitespace/minify | 40 | 64.05% | -2.5 | blind | shadow only |
| JSON pretty | JSON to TOON | 40 | 64.05% | -5.0 | blind | shadow only |
| JSON pretty | BM25 | 40 | 95.45% | -75.0 | loss | never |
| JSON pretty | head and tail | 40 | 97.19% | -82.5 | loss | never |
| JSON array | whitespace/minify | 16 | 49.89% | +6.25 | unproven | shadow only |
| JSON array | **JSON to TOON** | 40 | 49.91% | +5.0 | **safe** | **always on** |
| JSON array | BM25 | 40 | 97.11% | -70.0 | loss | never |
| JSON array | head and tail | 40 | 97.06% | -95.0 | loss | never |
| HTML | whitespace/minify | 16 | 31.86% | 0.0 | blind | shadow only |
| HTML | HTML extract | 40 | 31.76% | 0.0 | blind | shadow only |
| HTML | BM25 | 40 | 90.34% | 0.0 | blind | shadow only |
| HTML | head and tail | 40 | 97.53% | -100.0 | loss | never |
| Log, repeats | whitespace/minify | 16 | 0.0% | 0.0 | blind | never |
| Log, repeats | dedup | 40 | 0.0% | 0.0 | blind | never |
| Log, repeats | log collapse | 40 | 31.23% | 0.0 | blind | shadow only |
| Log, repeats | BM25 | 40 | 87.41% | -7.5 | blind | shadow only |
| Log, repeats | head and tail | 40 | 96.97% | -100.0 | loss | never |
| Log, unique | whitespace, dedup, log collapse | 16 | 0.0% | 0.0 | blind | never |
| Log, unique | BM25 | 40 | 86.51% | 0.0 | blind | shadow only |
| Log, unique | head and tail | 40 | 96.81% | -100.0 | loss | never |
| Stack trace | whitespace, dedup, log collapse | 16 to 40 | 0.0% | 0.0 | blind | never |
| Stack trace | BM25 | 40 | 91.96% | 0.0 | blind | shadow only |
| Stack trace | head and tail | 40 | 97.8% | -100.0 | loss | never |
| Source code | whitespace, dedup, BM25 | 16 to 40 | 0.0% | 0.0 | blind | never |
| Source code | head and tail | 40 | 97.84% | -100.0 | loss | never |
| Grep hits | whitespace, dedup | 16 to 40 | 0.0% | 0 to -5.0 | unproven | never |
| Grep hits | BM25 | 40 | 82.87% | -77.5 | loss | never |
| Grep hits | head and tail | 40 | 95.82% | -97.5 | loss | never |
| Diff | whitespace, dedup, BM25 | 16 to 40 | 6.5% | 0.0 | unproven | shadow only |
| Diff | head and tail | 40 | 96.33% | -97.5 | loss | never |
| Table (CSV) | whitespace, TOON | 40 | 0.0% | 0.0 | blind | never |
| Table (CSV) | BM25 | 40 | 87.71% | -87.5 | loss | never |
| Table (CSV) | head and tail | 40 | 97.44% | -100.0 | loss | never |
| Prose | whitespace, dedup, textrank | 16 to 40 | 0.0% | 0.0 | blind | never |
| Prose | BM25 | 40 | 90.52% | 0.0 | blind | shadow only |
| Prose | head and tail | 40 | 97.11% | -50.0 | loss | never |
| Filler prose | whitespace, textrank | 16 to 40 | 0.0% | 0.0 | blind | never |
| Filler prose | BM25 | 40 | 90.65% | 0.0 | blind | shadow only |
| Filler prose | dictionary and shorthand | 40 | 0.88% | 0.0 | blind | never |
| History turns | stale-result truncation | 40 | 51.97% | -50.0 (range -65.5 to -34.5) | loss | never |

## What it shows

1. One cell earned always-on: JSON to TOON on JSON arrays (49.9 percent fewer tokens, no loss).
2. Other lossless savings are real but narrow: whitespace on pretty JSON 64 percent, HTML extraction about 32,
   log collapse about 31 (all shadow only); every lossless technique saves 0 on code, tables, prose, grep hits,
   stack traces and logs with unique lines.
3. BM25 selection saves 83 to 97 percent. It lost nothing on HTML, logs, stack traces, prose and filler prose for
   pointed retrieval questions, and lost 70 to 87 points on JSON, grep hits and tables.
4. Head-and-tail truncation loses almost every answer (up to 100 points) and must not be a default anywhere.
5. Stale-result truncation loses 50 points on history tasks, consistent with the session experiment of 2026-11-04.

## What it does not show

- Real traffic, other models, or subtle degradation (most cells are blind).
- That BM25 works when its query is the user's latest prompt rather than a pointed question about the needed content;
  aggregate questions ("how many") failed on every format where the needle was not selected (JSON, grep, tables).
- Any policy: each default still needs a canary on real traffic (`feat-quality-monitor`) before it is applied.
- Whether a technique pays at all: cache-miss cost is not in these numbers (a cut inside a warm prefix cost more than it
  saved in the offline measurement, up to -111 percent for diffs).

## Next

1. Shadow-record would-save per (content type, technique) on real traffic.
2. Test BM25 with the real query (the user's latest prompt) on a canary slice, for the text-like cells only.
3. A multi-step (reasoning) task family to test subtle harm on the cells that look safe here.
4. Feed the surviving cells into the per-content-type policy in the compression config.
