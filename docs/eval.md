# Outcome evaluation

This is the guide to scoring *your* agent or RAG system against *your own* golden set, comparing two versions of it,
and gating CI on the result. It is separate from the compression harness (`quality_ab`), which answers a different
question: did *our compression* hurt the answer? That harness, its gate and its tables are unchanged.

The design and decisions are in `docs/superpowers/plans/2026-11-07-outcome-evaluation.md`.

## What it answers

1. **Did this prompt, model or config change make outcomes better or worse on my golden set?** Run both versions on the
   same dataset and compare them (below). This is built.
2. **Is my RAG answer faithful to what was retrieved, relevant, and did retrieval find the right chunks?** Not built yet
   (plan Part B: faithfulness, context precision and recall).
3. **Did my agent finish the task, call the right tools with the right arguments, and how many wasted steps?** Not built
   yet (plan Part B: tool-call correctness, trajectory match, step efficiency).
4. **Is production quality drifting, per client and per agent?** Not built yet (plan Part C). The existing
   estimate-based drift alerts (CBE, below) keep working.
5. **Can I trust the judge?** Built: the judge model and the rubric version are stored with every score, and agreement
   with human labels is reported as raw agreement AND Cohen's kappa (quadratic-weighted for 1-5 labels) with the label
   count, per judge model and rubric version. Under 30 labels the status is `too_few_labels`; kappa of 0.6 or more is
   `judge_ok`; otherwise `needs_human_review`. A new rubric version or judge model starts uncalibrated.
   `--require-calibrated-judge` exits 2 unless every judged metric's judge is `judge_ok` (it needs `--store postgres`,
   where the labels live). The labelling queue and the dashboard view are not built yet.
6. **What did evaluating cost, and whose budget paid?** Built for runs: every judge call records tokens and cost
   against a named budget, and a run stops when the cap would be passed.

## Quick start

```bash
# 1. a dataset: canonical JSONL, or import DeepEval / Ragas / LangSmith / OpenAI evals files
agentqila eval import ragas_export.jsonl --out evals/golden.jsonl --name support-faq

# 2. score outputs your system already produced (any language), with mechanical reference checks only
agentqila eval run --dataset evals/golden.jsonl --target recorded:evals/outputs.jsonl \
    --metrics reference_check --fail-under 0.8 --report-json eval-report.json --junit eval-junit.xml

# 3. after a change, compare to the earlier report; the report file is the baseline, no database needed
agentqila eval run --dataset evals/golden.jsonl --target recorded:evals/outputs-v2.jsonl \
    --metrics reference_check --baseline eval-report.json --max-regression 0.02
```

A target is `module:function` (called with the item input; returns text or `{output, context, context_ids, tool_calls,
steps}`), `http(s)://endpoint` (POST `{item_id, input}`; the reply has the same shape), or `recorded:outputs.jsonl` (one
`{item_id, output, ...}` per line; we only score). `docs/examples/github-actions-eval.yml` is a ready workflow.

## Datasets

One canonical JSONL item per line after a header line `{"schema": "cc-eval-dataset", "version": 1}`:
`item_id`, `input`, and optionally `expected_output`, `context`, `context_ids`, `relevant_context_ids`,
`expected_tools`, `expected_steps`, `check` (the same mechanical checks as the compression harness), `metadata`, `tags`.
Unknown fields go to `metadata`, so an import then export loses nothing. A dataset's version is derived from its
content (`v-` plus the start of its set hash): a changed set is a new version of the same name, and two runs are only
ever compared on the same set hash. Validation, hashing and ordering are done by the Rust core.

`eval import` and `eval export` convert to and from DeepEval, Ragas, LangSmith examples and OpenAI evals JSONL;
`eval datasets FILE` shows a file's name, version, size and set hash.

## Datasets from traces, synthetic cases and human review

Quality > Datasets has two admin actions and Quality > Review is the queue. Everything they make is a DRAFT: a dataset with a draft or rejected item cannot start a run (approve or reject first).

- **Create dataset from traces** (`POST /api/eval/datasets/from-traces`, config, audited first) samples recent runs that recorded their steps (filters: client, agent, window, failed only, at most 200). Tier `metadata`: tool-call sequence, outcome, error classes, plan counts if recorded, an input size class, provenance; no text. Tier `content`: also the user request, scrubbed first; allowed only when the judging switch of the workspace is effectively `content` (Rust `eval_judging_effective`), and a client whose profile keeps no content, unreadable text or a scrub failure skips the run.
- **Generate cases** (`POST /api/eval/datasets/generate`, config, audited first): engine `template` (deterministic, seeded, free) or `judge_llm` (the configured judge through HttpJudge; refused with an unknown price, in Sealed mode, over the cap, or without an admin spend confirmation when the switch is not `content`; `preview: true` shows price and cap). At most 50 per call, 200 per dataset. Source text is scrubbed and fenced as data.
- **Review** (`GET /api/eval/review/queue?mode=golden|label|disagreements`): j/k move, a/x approve/reject, p/f or 1-5 label, s skip with a reason. A reviewer holds an item for 15 minutes; two reviewers never label one output twice unless the dataset's double-label switch is on. The judge's score is hidden until the label is saved. Labels carry a required reason (`cc_eval_labels.reason`).
- **Judge agreement** (`GET /api/eval/review/calibration`, `labels.csv`): Rust's kappa, raw agreement, confusion table and status per metric and judge; agreement between people on double-labelled outputs; the largest disagreements.

## Comparing two versions

The comparison is paired by `item_id`: only items scored in both runs count, items present in one run only are
reported, and a different dataset hash is refused (exit 2) rather than compared. Per metric you get the mean
difference with a bootstrap 95% interval and an exact sign test, and a verdict:

* `better` or `worse`: the interval excludes zero **and** the sign test is below 0.05;
* `within noise`: the data cannot tell a real change from chance. This is reported as *within noise*, never as "no
  change" and never as "safe";
* `too few pairs`: fewer than `--min-pairs` (default 10) items were scored in both runs.

`--max-regression X` fails the gate only for a `worse` verdict whose drop is larger than X. A bigger drop inside the
noise passes, with a note saying so. `--fail-under X` (and `--metric-fail-under NAME=X`) gate the aggregate mean. A
metric with a threshold but no scored items fails as *not measurable*: nothing scored never passes. A score of
`unscored` (a judge reply that did not parse, a missing reference, a target that failed) is excluded from the mean,
counted and shown, and is never 0 and never 1. `--metric-threshold NAME=X` sets when an *item* counts as passed (JUnit
failures, pass rate); the default is 0.5.

## Regression gate

`eval compare` answers "is this run different?". The gate answers the CI question: **can this change be merged?** It compares a
candidate run with a baseline, per metric, decides whether each change is more than noise and big enough to matter, applies
your policy, and exits with a code a pipeline can act on. Every statistic and verdict is computed in the Rust core
(`cc-observe`, `eval::gate`); the CLI, the routes and the dashboard format its answer.

```bash
# once, from a run you trust: keep it as the baseline (a file in the repository, so CI needs no database)
agentqila eval run --dataset evals/golden.jsonl --target evals.target:answer --report-json main-report.json
agentqila eval baseline pin --dataset golden --report main-report.json --baseline-file evals/baseline-pin.json
# on every change: score the candidate, then gate it
agentqila eval run --dataset evals/golden.jsonl --target evals.target:answer --report-json eval-report.json
agentqila eval gate --dataset golden --baseline pinned --baseline-file evals/baseline-pin.json --candidate eval-report.json --policy evals/gate-policy.json --out-junit eval-gate-junit.xml --out-markdown eval-gate.md
```

**DeepEval test runs.** A finished DeepEval run (`.deepeval/.latest_test_run.json`) can be the gate or compare input without
re-scoring: `--baseline deepeval:run-main.json --candidate deepeval:run-pr.json` (also `eval compare --base/--candidate`), or
`agentqila eval import-run run.json --out report.json` to write a report file the gate takes as `--baseline`/`--candidate`.
Recorded gateway runs can be exported as DeepEval / Confident AI test cases with `eval export-traces`; see
[eval-deepeval-interop.md](eval-deepeval-interop.md).
Metric names map to catalog ids (`Answer Relevancy` is `answer_relevancy`, `G-Eval (Correctness)` is `g_eval:correctness`); a
null score stays unscored, never a pass, and DeepEval's own `success` flag is kept as the row's pass. DeepEval scores bias,
toxicity, misuse, non-advice, role violation, PII leakage and hallucination lower-is-better, the opposite of the catalog, so those are
left unmapped (listed with the reason `lower_is_better`) and their rows carry `1 - score` so the higher-is-better gate reads a rise as a regression. Two runs compare only when they cover the same
case names (duplicate names become `name`, `name#2`); a DeepEval run never compares with a native run (exit 2). Conversational
test cases are counted and not imported. Bad input is refused with a named code (`invalid_score`, `invalid_threshold`,
`duplicate_metric`, `no_cases`, `no_rows`, `invalid_json`, `input_too_large`).

With a database (`--store postgres`, `CC_METRICS_DSN`) `eval baseline pin --dataset D --run RUN_ID` keeps the pin in
`cc_eval_baselines` (per workspace, dataset and `--target` name; the dashboard's **Pin candidate as baseline** does the
same, audited), and `--baseline` and `--candidate` also accept run ids. `eval baseline show` and `eval baseline clear`
read and remove it. Only a complete run can be pinned, and only a run of that dataset.

### How a metric gets its verdict

Items are paired by `item_id`; only items scored in **both** runs enter a metric's test (the others are counted, not used).
Deltas are candidate minus baseline.

* **Interval:** percentile bootstrap of the mean delta, 1000 resamples, 95%, fixed seed. The same inputs always give the same answer.
* **Test:** exact two-sided sign test on the non-zero deltas. A metric is significant only when its interval excludes zero **and** its sign-test p-value is below `alpha` after a Holm-Bonferroni correction across the metrics compared (so checking ten metrics does not give ten chances at a false alarm). The interval itself is not widened by the correction.
* **Effect size:** a significant change counts only when it is larger than `effect_size` (default 0.05 on the 0 to 1 scale); a regression must exceed the metric's `max_regression` (default: the effect size). A real but tiny change is `unchanged`.
* **Minimum items:** fewer than `min_items` pairs (default 10) is `not_enough_data`: no verdict is claimed.
* **Comparable:** a judge-scored metric is compared only when both runs used the same set of (judge model, rubric id, rubric version), and both runs used the same dataset content. Otherwise the metric is `not_comparable` and says why. Scores from two judges are never mixed silently.

| Verdict | When | Gate effect |
|---|---|---|
| `improved` | significant gain larger than the effect size | none |
| `unchanged` | no significant change larger than the effect size (this does not prove equality) | none |
| `regressed` | significant drop larger than the allowed regression | exit 1 |
| `not_enough_data` | fewer than `min_items` items scored in both runs | exit 4 only for a required metric |
| `not_comparable` | judge, rubric or dataset differs, or the metric is missing on one side | exit 2 unless `fail_on_not_comparable` is false (a required metric always exits 2) |

A metric whose candidate mean is under its `floors` entry also fails the gate (exit 1, reason `below_floor`), whatever its
verdict. The overall verdict is the worst outcome in this order: capped (3), not comparable (2), regressed (1), not enough data (4), pass (0).

| Exit | Overall verdict |
|---|---|
| 0 | `pass` |
| 1 | `regressed`: a significant drop, or a floor missed |
| 2 | invalid input (unreadable file, unknown policy key, a run that is not complete) or `not_comparable` |
| 3 | `capped`: a run stopped at its budget, so no pass or fail is claimed |
| 4 | `not_enough_data`: a required metric had too few items |

### Policy file

JSON, or YAML when PyYAML is installed (see `docs/examples/ci/eval-gate-policy.json`). The core validates it and refuses
unknown keys, so a typo cannot quietly weaken the gate: `min_items`, `effect_size`, `alpha`, `floors` (metric to minimum
candidate mean), `max_regression` (metric to largest tolerated significant drop, `"*"` for the rest),
`required_metrics` (names, or `"*"` for every metric seen), `fail_on_not_comparable`, `small_sample_guard` (default `false`; when `true`, fewer than 6 paired items, where no sign test can be significant, count as regressed on a pass-to-fail flip or a mean drop of at least `effect_size`; `min_items` still applies first), and `version: 1`. Without the guard the gate cannot flag a regression on fewer than 6 paired items.

### Output

`--format console|json|junit|markdown` picks what is printed; `--out-json`, `--out-junit` and `--out-markdown` write files.
JUnit has one test case per metric and one failing test case per regressed item. The markdown is GitHub-flavoured, for a
pull-request comment: the verdict, the metric table, why the gate failed, and the regressed items by id. Reports hold ids,
metric names, numbers and reason codes only: never an input, an output, a judge reason or a key.

### Dashboard

Quality > Compare setups > **Compare two eval runs**: choose a dataset, a baseline (the pinned one by default) and a
candidate. The page shows the verdict banner, the metric table with change, interval and a verdict badge (a shape and a
word), the regressed items, the method and policy, **Pin candidate as baseline** (workspace admin) and the markdown and
JUnit downloads. Routes: `GET|PUT /api/eval/baseline` (PUT pins, or clears with `run_id: null`; the audit row is written first)
and `POST /api/eval/gate` (computes, writes nothing; `?format=markdown|junit` downloads).

Ready pipelines are in `docs/examples/ci/`: GitHub Actions, GitLab CI and a plain shell script (see [ci.md](ci.md)).

## Judges, privacy and cost

* **Heuristic versus judged.** The online quality figures on the dashboard (CBE groundedness, relevancy, hallucination)
  are cheap word-overlap *estimates* and stay labelled so. A score from `eval run` with a judge is labelled *judged by
  MODEL, rubric ID vN*. A reference check is a mechanical comparison and says *reference checks only*.
* **No default judge.** A judge is only used when you name it: `--judge openai:MODEL` or `anthropic:MODEL` with
  `--judge-base-url`, and a key through the *name* of an environment variable (`--judge-key-env`). The recommended
  base URL is the proxy, so the call is recorded in your usage ledger (`x-cc-harness: eval-judge`) and counted in the
  workspace's budgets. A local OpenAI-compatible server works the same way. The judge may not be the model under test
  unless `--allow-same-model` is given.
* **Content leaves only with your opt-in.** Judging sends prompts and answers to a model, so it is off until the
  workspace sets `eval.judge_content = on` (CLI: `--judge-content on` or `CC_EVAL_JUDGE_CONTENT=on`). Sealed mode never
  judges (`judge_refused_sealed`); a client profile with content storage off is never judged. The refusal happens
  before any network connection is opened (exit 2). The install's privacy floor (`CC_PRIVACY_MODE`) wins over a looser `--privacy-mode`, and `--client NAME` applies that client profile's content-storage limit. Everything that is sent first goes through the secret and PII
  scrub: a planted API key reaches the judge as `[REDACTED_SECRET_1]`, not as the key. If the scrub cannot run, nothing
  is sent.
* **What is stored.** Scores always. The system's outputs and the judge's one-sentence reasons are content: they go
  through the privacy core and are not stored at all in Sealed mode or for a client profile with content storage off.
  Every score row carries the judge model and provider, the rubric id and version, the dataset name and version and the
  cost; a row without them cannot be written.
* **Cost and budget.** Live judge calls reserve their estimated cost before each call and a run stops with status
  `capped` (exit 3, partial results, no pass or fail claimed) instead of passing its cap. The cap is `--budget-usd`,
  cut to `CC_EVAL_RUN_CAP_USD` (default 5) and what is left of `CC_EVAL_MONTH_CAP_USD` (default 50). Supply
  `--judge-price-in` and `--judge-price-out` (USD per million tokens) so cost is known: a live judge with no prices is refused unless
  `--allow-unmetered` is given, and then its calls are labelled *unmetered* in the report (cost unknown, the cap cannot bind). A judge reached through the proxy is also recorded in
  that workspace's own usage and budgets.
* **Embedded mode.** An embedded app can run `eval run` in-process against its own data. What an embedded app may
  upload is numbers only (scores, pass/fail, counts, judge model id, rubric version, cost): never input, output,
  context or reasons. That upload path is not built yet.

## Exit codes and reports

| Exit | Meaning |
|---|---|
| 0 | passed (or no gate was requested) |
| 1 | the quality gate failed |
| 2 | configuration or privacy refusal: bad dataset, judge refused, no budget left to start, unmetered judge without `--allow-unmetered`, unreadable or mismatched baseline, a database error, unsupported option |
| 3 | capped by the budget after the run started: partial results, neither pass nor fail is claimed |

`--report-json` writes `run`, `aggregates`, `comparisons`, `gate`, `cost`, a `labelling` line and the content-free score
rows (so the file works as a baseline anywhere). `--junit` writes one `<testcase>` per scored cell (`classname` is the
metric, `name` the item id), one `<failure>` per failed item and a `<skipped>` for an unscored cell. Neither file contains
prompt, output or reason text.

The compression gate is separate and unchanged: `python -m context_compiler.quality_ab gate --levels O1,O2`.

## Network rules

The judge and an `http(s)` target talk to http and https URLs only. A host name is resolved once, every address it
resolves to is checked (one refused address refuses the name), and the connection goes to the checked address, with the
original host name in `Host`, SNI and certificate verification. Link-local and cloud-metadata addresses are refused in
every spelling (169.254.0.0/16, decimal, octal and hex forms, fe80::/10, 100.64.0.0/10 including 100.100.100.200,
fd00:ec2::254, `metadata.*`). Loopback and private addresses are allowed on a local install, because the base URL may be
the local proxy, and refused on a shared install (`CC_INSTALL_MODE=shared`) unless `CC_EVAL_ALLOW_PRIVATE_URLS=1`.
Redirects are not followed, so a key is never re-sent to another host. A reply is read up to 1 MiB, and a judge call or a
target call has one total time budget (90 seconds at most, retries included), so a slow reply cannot outlast it.

## Dashboard API

`/api/eval/*` (workspace scoped; the tables also carry row level security in shared mode): `GET datasets`,
`GET datasets/{name}/versions`, `POST datasets/import` (write), `POST datasets/{name}/items/from-trace` (content: copies
a stored production trace into a new dataset version, with the secret guard, audited), `GET runs`, `GET runs/{id}`
(aggregates, gate, the budget charged; the judge reasons only with the content permission), `GET compare?base=&cand=`,
`GET production?clients=&agent=&hours=` (judged means per client and agent beside the CBE estimate; unknown client names
give nothing, and the per-client counts add up to the unfiltered count), `GET calibration`, `GET|POST labels` (the blind
queue, content permission). `clients=` uses the Rust client filter; a build without it answers 503 only when a filter is
given. Production sampling is built (`eval_traces.sample_and_judge`, run by a worker, never in the proxy request path): a deterministic 2% sample per client and agent, at least one a day for each, at most 200 a day per workspace, only from stored readable content, behind the same privacy gate; the run does not copy production prompts or answers into the eval tables. Sampled judging has a per-workspace per-day dollar cap (`CC_EVAL_PROD_DAY_CAP_USD`, default 1.00 USD, zero switches it
off), a client with no content-storage entry in the profile table is skipped (fail closed), and a stored packet with no run
cannot be attributed to a workspace and is skipped and counted. Production runs keep NO stored outputs (the prompts and answers
are not copied), so a judge on production traces cannot be labelled from them: calibrate the judge on golden runs (the labelling
queue covers those), and read production scores with that calibration in mind. The optional proxy header that carries retrieved-chunk ids (`x-cc-eval-context`) is NOT built: it needs a proxy change that is deploy-gated, so context precision and recall are reported as not measurable for production traces.

## Dashboard mount points

The sections are components that need no new route and no new top-level navigation (decision D38: Quality tabs only).
They live in `dashboard/src/components/` (`EvalDatasets`, `EvalCompare`, `EvalProduction`, `EvalCalibration`; `EvalHub`
bundles all four and re-exports them) with their copy and formatting in `dashboard/src/ds/evalView.js` (tested by
`src/ds/evalView.test.js`). Each reads only the `/api/eval/*` routes above, so a host mounts them wherever it likes.

Mount points in the consolidated Quality hub (`dashboard/src/pages/hubs/QualityHub.jsx` on the consolidation branch; the
old Quality pages are not edited by this work):

| Tab (id) | Mount | What it shows |
|---|---|---|
| Evaluation (`overview`, first; the bare `/quality`) | `<EvalFrontDoor read base />`, fed by `GET /api/eval/overview` (counts only, cached 15 s) | the front door: story headline, one next action (with the `eval run` command to copy), a card per section below, links to the last run, datasets and drift alerts; same capability id as Results (`ui:evaluation`) |
| Datasets (`datasets`) | `element: <><Datasets /><EvalDatasets /></>` | eval datasets, their versions, import |
| Compare setups (`setups`) | in `CompareSetups`, after `<ABTests />` as `<EvalCompare />` (it is a collapsed section) | compare two eval runs, gate, cost and the budget charged |
| Results (`results`) | `element: <><Evaluation /><EvalProduction /></>` | judged production quality per client and agent beside the CBE estimate |
| Checks (`checks`) | `element: <><Quality /><EvalCalibration /></>` | judge calibration and the blind labelling queue |

`EvalProduction` takes optional `clients`, `onClientsChange` and `filterSlot` props: pass the hub's `ClientFilter` chips
through `filterSlot` and its selection as `clients`; with no props it keeps the selection in `?clients=` itself. If a host
prefers one new tab instead, mount `<EvalHub />` as the body of a new `eval` tab (add `eval` to `HUB_TABS.quality` in
`ds/hubTabs.js` and to `capabilities.py` HUB_TABS at the same time: they are kept equal by a test). The old landing of
Quality (Results) is `/quality/results`; `/evaluation` and the other old URLs still redirect to their old tabs. The sections
have stable anchors (`#eval-datasets`, `#eval-compare`, `#eval-calibration`, `#eval-production`) that the front door links to;
a collapsed section opens itself when it is the target of the address. No static bundle is rebuilt by this work.

### Reading the front door's figures

`GET /api/eval/overview` answers counts for the request workspace only. It takes no parameters and ignores `clients=` (the
client filter belongs to `/api/eval/production`). `last_run.gate_default` is always true: stored runs carry no thresholds, so
the gate shown is the one with default settings, and `gate_pass` is null unless the run completed (a failed, capped or running
run has no verdict). Production "today" is the UTC date; the day is a parameter of the sampling job (nothing in this repo
calls it yet), so the read assumes UTC and says "today (UTC)". `drift.alerts_7d` is null when the alert table cannot be read,
and the page then says drift alerts are unknown. A successful dataset import, label or trace promotion clears the 15 s cache.

## Storing runs

`--store postgres` (with `--dsn` or `CC_METRICS_DSN`) keeps datasets, runs, outputs and scores in the `cc_eval_*`
tables (`python/context_compiler/metrics/schema.sql`, the `eval:begin` block) and lets `--baseline` take a run id. The
default store is in memory, which is what CI wants. A run is resumable through the library (`context_compiler.eval_runner.run` on the
same run id): outputs and scores that exist are never recomputed or charged again. The CLI always starts a new run.
# Quality and observability hardening (2026-11-11)

Live evaluation calls reserve estimated spend atomically across all runs in a workspace before calling a judge.
Postgres reservations use a workspace advisory transaction lock, so separate replicas share the monthly cap.
Actual known cost settles the reservation; a crash or ambiguous call failure retains the estimate conservatively.
Unknown-cost calls retain their reservation. Provider charges above an estimate can exceed that reservation;
prices and token limits must be configured accurately. Runs from a previous UTC month must be restarted.

Production drift compares scores only within the same workspace, judge provider/model and rubric id/version.
Changing an evaluator starts a separate comparison group and must meet the sample minimum independently.

Judged production results, their CBE comparison and quality-monitor run aggregates follow the permission-resolved
catalog namespaces and inherited run workspace/namespace assignment. A child follows its nearest assigned ancestor.
An empty visible namespace set returns no results. Unassigned runs follow the catalog's Unassigned rules.
The automatic quality switch remains installation-wide and is labeled separately from the selected scope's figures;
installation-wide harness history and trip sample counts are omitted from scoped views.

Offline evaluation datasets and runs now persist namespace ownership. Imports use the selected namespace;
workspace-level imports default to Unassigned. CLI runs accept `--namespace`. Runs inherit their dataset's
namespace, and promotion preserves that ownership. The idempotent migration places legacy records in Unassigned
without changing their results or guessing ownership from agent names. Namespace assignment requires a writable
workspace binding. Existing dataset versions cannot be reassigned by importing a conflicting version.

Dataset inventories, runs, reports, comparisons, labels and overview caches respect the permission-resolved
namespace set. Switching catalog scope clears the dashboard's previous results and discards late responses.
Verification on November 12: 94 evaluation/API/CLI checks and 298 migration/access-control checks passed.

Verification: 161 focused Python/runtime/telemetry/CI-selection checks passed (one performance case deselected),
61 API/Postgres/scope checks passed, plus separate regressions for concurrent Postgres budget reservation and
catalog inheritance/hidden-sibling exclusion. Fifteen dashboard helper checks and the production build passed.
Postgres checks ran against a disposable loopback-only database, not the deployed application database.

Multi-turn conversations against your own routes, scored with the conversational metrics: see [eval-simulation.md](eval-simulation.md).
