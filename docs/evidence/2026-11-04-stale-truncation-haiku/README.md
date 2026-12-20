# Stale-result truncation: first real-model experiment (Haiku, 2026-11-04)

Evidence record for the feature `CC_STALE_TRUNCATE` (`crates/cc-rules/src/stale.rs`). **SYNTHETIC** sessions, one model
family, offline harness (no tool execution). It is evidence about the mechanism, not a measurement of real traffic.

## Setup

| Item | Value |
|---|---|
| Task set | `session-v2` (`python/context_compiler/quality_goldens/session-v2.json.gz`, 156 tasks in 6 families, hash-verified) |
| Tasks used | the first 12 of each family (72 tasks) |
| Model | `claude-haiku-5-5`, Messages API, `max_tokens` 2048 (the model thinks before it answers; 256 left an empty answer) |
| Samples | 3 per task and arm |
| Arms | ORIGINAL; STALE_TRUNCATE (the real Rust step, cold cache forced, threshold 2 KB, last 4 assistant turns kept, marker as shipped) |
| Check | the value must be the first line of the answer (a correct value followed by an unprompted paragraph is correct) |
| Calls / cost | 432 calls, $0.637 in total (prices $0.10 / $0.50 per million tokens in / out) |
| Command | `python scripts/quality_session_experiment.py --family haiku --k 3 --set session-v2 --families <family> --per-family 12` |
| Raw counts | the six `full_session_*.json` files beside this one (counts, rates and costs only: no prompts, no answers, no keys) |

## Result

| Family | The answer needs | Original | Truncated | Input tokens saved | Verdict |
|---|---|---|---|---|---|
| session_recent | the newest content | 100% | 100% | 52% | safe |
| session_edge | the first or last 200 bytes of an old result (kept by the marker) | 100% | 100% | 52% | safe |
| session_latest | the newest tool result (never cut) | 100% | 100% | 55% | safe |
| session_dupes | duplicate re-reads | 100% | 100% | 60% | safe |
| session_old_middle | the middle of an old result (cut) | 100% | **0%** | 56% | loss |
| session_old_write | an old Write or Edit input (cut) | 100% | **0%** | 56% | loss |

No answer changed between repeated samples of the same prompt in any family (flip rate 0).

## What it shows

1. When the needed content is recent, in the kept head or tail, or duplicated, truncation changed no answer and cut
   input tokens by 52 to 60% on these sessions.
2. When the needed content exists only in the cut part, the model cannot answer (0 of 72 samples). It did not guess.
3. The offline harness has no tools, so the marker's instruction to re-run the tool cannot be followed. The loss
   families are a worst case, not a forecast for real agents.

## What it does not show

- Real traffic. These sessions are built to be mostly cuttable; real savings will be much smaller (the live proxy
  saves 0.46% of bytes overall).
- Other models. Only Haiku was run.
- Whether real agents re-fetch when they meet a marker, and what that costs in extra turns.
- Whether the step pays: the cost gate was opened (`min_saved_tokens` 1, horizon 1000) so this measured quality loss only.

## Mistakes found on the way (all fixed in the harness)

- `temperature` is refused by this model: the provider now drops it on that exact 400 and remembers.
- Transient network errors are retried with backoff.
- `max_tokens` 256 left only a thinking block and an empty answer: now 2048.
- Exact-match scoring failed correct answers that were followed by extra text: the set (now v2) accepts the value
  as the first line.
- The first full run could not show progress and stalled for hours: progress and a per-call counts-only log were added.

## Decision

Keep `CC_STALE_TRUNCATE=shadow` on the live proxy. Review the shadow data after a few days. Enable only with the
canary, the rework monitor and the automatic off-switch (branch `feat-quality-monitor`), and a first real-agent test.
