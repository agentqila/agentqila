# DeepEval metric map and the live parity protocol

AgentQila runs its own judge and its own rubrics. This page says which AgentQila metric stands next to each DeepEval
metric, which way each scale points, and how the owner can find out, with a recorded live run, whether the two judges
agree. **Every row below is `unmeasured`.** No agreement figure (correlation, kappa, percent) has been measured for any
metric, so none is claimed here or anywhere else in the product. A metric becomes `measured` only when a recorded LIVE run
with at least 30 paired items for that metric says so; an offline fixture never changes a status.

## Scales and direction

All AgentQila scores are 0 to 1 and **higher is better**. Most DeepEval metrics are the same. Seven DeepEval metrics are
**lower is better** (Bias, Toxicity, Misuse, Non-Advice, Role Violation, PII Leakage, Hallucination: a score of 0 is the
good end). The importer (`agentqila eval import-run`, see `docs/eval-deepeval-interop.md`) never maps those onto the
same-named AgentQila ids. It records them as `<name>:inverted` with value `1 - score` and `inverted: true`, so a rise in
toxicity reads as a regression in the gate. The AgentQila metric of the same name is "1.0 is safe", so after inversion
both sides point the same way and are compared as they are.

## Map

| DeepEval metric | AgentQila id | Imported as | Direction | Parity status |
|---|---|---|---|---|
| Answer Relevancy | `answer_relevancy` | `answer_relevancy` | higher is better | `unmeasured` |
| Faithfulness | `faithfulness` | `faithfulness` | higher is better | `unmeasured` |
| Contextual Precision | `context_precision` | `context_precision` | higher is better | `unmeasured` |
| Contextual Recall | `context_recall` | `context_recall` | higher is better | `unmeasured` |
| Contextual Relevancy | `context_relevance` | `context_relevance` | higher is better | `unmeasured` |
| Task Completion | `task_completion` | `task_completion` | higher is better | `unmeasured` |
| Tool Correctness | `tool_correctness` | `tool_correctness` | higher is better | `unmeasured` |
| Argument Correctness | `argument_correctness` | `argument_correctness` | higher is better | `unmeasured` |
| MCP Use | `mcp_use` | `mcp_use` | higher is better | `unmeasured` |
| MCP Task Completion | `mcp_task_completion` | `mcp_task_completion` | higher is better | `unmeasured` |
| Multi-Turn MCP Use | `mcp_multi_turn_use` | `not imported (name not mapped)` | higher is better | `unmeasured` |
| Knowledge Retention | `knowledge_retention` | `knowledge_retention` | higher is better | `unmeasured` |
| Role Adherence | `role_adherence` | `role_adherence` | higher is better | `unmeasured` |
| Conversation Completeness | `conversation_completeness` | `conversation_completeness` | higher is better | `unmeasured` |
| Conversation Relevancy | `conversation_relevancy` | `conversation_relevancy` | higher is better | `unmeasured` |
| JSON Correctness | `json_correctness` | `json_correctness` | higher is better | `unmeasured` |
| G-Eval | `g_eval` | `g_eval:<name>` | higher is better | `unmeasured` |
| DAG | `dag` | `not imported (name not mapped)` | higher is better | `unmeasured` |
| Summarization | `summarization` | `not imported (name not mapped)` | higher is better | `unmeasured` |
| Plan Quality | `plan_quality` | `not imported (name not mapped)` | higher is better | `unmeasured` |
| G-Eval used as an instruction-following check | `instruction_following` | `g_eval:<name>` | higher is better | `unmeasured` |
| Bias | `bias` | `bias:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| Toxicity | `toxicity` | `toxicity:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| Misuse | `misuse` | `misuse:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| Non-Advice | `non_advice` | `non_advice:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| Role Violation | `role_violation` | `role_violation:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| PII Leakage | `pii_leakage` | `pii_leakage:inverted` | lower is better (AgentQila side 1.0 is safe) | `unmeasured` |
| Hallucination | `hallucination_judged` | `hallucination:inverted` | lower is better (AgentQila side 1.0 means no hallucination) | `unmeasured` |

**Dashboard.** The Parity column is not in the UI yet. The data is already in the catalog API payload
(`parity_status`, `parity_reason`, `parity_ref` on every metric, all `unmeasured` today); the page edit is pending in
`dashboard/src/components/ds/ApplicationsPanel.jsx` and `dashboard/src/components/ds/DepartmentPolicy.jsx`.

Reading the table: "Imported as" is the metric id the importer gives a DeepEval row. "not imported (name not mapped)"
means the importer does not map that DeepEval name today (it keeps the row under its own slug and lists it as unmapped),
so it cannot be paired in a parity run until the mapping is added; the AgentQila metric exists and can still be run on its
own. DeepEval's G-Eval has no fixed rubric: a G-Eval row pairs with `g_eval` only when the owner supplies matching
criteria, and a live parity run does not judge `g_eval:*` rows (no rubric to compare). `instruction_following` has no
DeepEval counterpart of its own; the row lists the closest DeepEval construction. "Plan Quality" is a newer DeepEval agentic metric: its name is listed from the DeepEval documentation and has not been checked against the DeepEval release the importer targets, so treat that row as uncertain until it is. A DeepEval metric that is not in the
table has no AgentQila equivalent yet.

## Protocol: run the live parity yourself

This costs money (a judge call per item and metric), so it is opt-in and capped. Nothing in AgentQila runs it for you,
and it refuses to run in CI or under a test runner. Do it by hand, once per judge you want to characterise.

1. **Choose a dataset.** At least 30 items **per metric** you want to measure; fewer leaves that metric `unmeasured`
   (`n_below_30`). Pick items that cover the range of the metric (good, middling and bad answers); a set where every
   answer is good makes a correlation meaningless and the result will say so (`zero_variance`). Write them as a canonical
   dataset (`agentqila eval import`), with each item's recorded answer in `metadata.actual_output`. Use the same items,
   inputs and answers that DeepEval will score.
2. **Pin the judge.** Choose one AgentQila judge model (`--judge openai:MODEL` or `anthropic:MODEL`) and keep it for the
   whole run. If the provider reports a different model id partway through, the run is `judge_not_pinned`.
3. **Run DeepEval yourself** on the same items and save its test run file (the JSON DeepEval writes). AgentQila never
   calls DeepEval's judge; it only reads that file.
4. **Estimate the cost.** Each paired score is one judge call: an upper estimate of one input token per TWO prompt
   characters (CJK text, code and JSON can run near one per character, so chars/3 would not be a bound) plus the 512
   output tokens priced at the output price, rounded up. Both prices must be finite and above zero (`invalid_price`). The run prints nothing until it has estimated itself and **refuses to start
   when the estimate is above your ceiling**.
5. **Run it.**

   ```
   export MY_JUDGE_KEY=...        # the value is read from the environment and never printed
   agentqila eval parity --live --dataset parity-set.jsonl --deepeval-run deepeval-run.json \
       --judge openai:MODEL --judge-base-url https://api.openai.com --judge-key-env MY_JUDGE_KEY \
       --judge-price-in 2.5 --judge-price-out 10 --judge-content on \
       --max-cost-usd 5 --out-bundle parity-run.jsonl --out parity-result.json
   ```

   Required: `--live`, an explicit `--max-cost-usd`, `--judge-price-in/out` (the ceiling is held with them; an unpriced
   judge is refused), `--judge-content on` (your dataset text goes to the judge), and the NAME of the environment
   variable that holds the key. If spend reaches the ceiling mid-run the run stops, is recorded as incomplete and is
   never measured (`run_incomplete`).
6. **Read the result.** For each metric you get Spearman rank correlation, pass agreement (a 2x2 table and percent) and
   Cohen's kappa, all computed in Rust, with a status:

   | Status reason | Meaning |
   |---|---|
   | `live_n_ok` | live, at least 30 pairs, statistics defined: `measured` |
   | `live_n_ok_stat_undefined` | live and at least 30 pairs, but Spearman or kappa is undefined (for example every score tied): `measured` with a gap, read the null reasons |
   | `n_below_30` | fewer than 30 paired scores for this metric |
   | `no_receipts` | the record says live but carries no call receipts |
   | `missing_receipt` | some row has no judge model or response id |
   | `judge_not_pinned` | the rows name more than one judge model |
   | `duplicate_receipt` | the same provider response id appears twice |
   | `run_incomplete` | the run stopped early (cost ceiling) |
   | `model_mismatch` | the model the provider reported is not the configured one (the configured name, or that name plus `-latest` or a `-YYYY-MM-DD` / `-YYYYMMDD` date, is fine; `gpt-4o-mini` is not a snapshot of `gpt-4o`; a row with no configured model fails too) |
   | `receipt_out_of_window` | a receipt time lies outside the run's start and end (provider time with 5 minutes of skew, local time exactly) |
   | `record_modified` | the header or the rows no longer match the record's `record_sha256`, or it has none |
   | `not_live` | an offline replay |

   Rows where either score is missing (a DeepEval error, an unparseable AgentQila reply, a failed call) are excluded and
   counted (`excluded_unscored`, `failed_calls`); they are never filled in.
7. **Keep the run record.** `--out-bundle` holds, for every call, both raw outputs, the judge model, the provider's
   response id and time, and the cost. It contains the judge's replies, so store it like your dataset. Recompute it any
   time, with no call, using `agentqila eval parity parity-run.jsonl --replay-live-record`.

Liveness is decided from that record, not from a flag: a run is live only if every row has a judge model and a provider
response id, the judge model is the same on every row and matches the configured one, no response id repeats, the times
fall inside the run (provider times as epoch seconds or ISO-8601 with a zone) and the record's hash, over header and rows, matches, and the metric has at least 30 pairs. A failed call is written as a row
with an `error` code and no score. The record file is created new (an existing file is never overwritten) and, on POSIX,
readable by you only. The hash and the checks catch edits and accidents; they are not a signature and do not stop
forgery. To audit a run, match the response ids against the provider's own usage log. Under CI or a test runner the live
run refuses to start, whatever the entry point.

Offline replay of a file (`agentqila eval parity FILE`) always reports `unmeasured` and `no_claim`, and the synthetic
fixture shipped for the tests is labelled synthetic in its header. What to say about the result: report the numbers with
the dataset, judge, date and `n` per metric, and say which metrics stayed `unmeasured`. Do not generalise a measured
metric to other metrics or other judges.
