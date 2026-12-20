# CI tiers

The Python suite is large (7,300+ tests, about 330 test files), so a pull request does not run all of it. CI has two tiers.

| Tier | When | What runs |
|------|------|-----------|
| Selected | pull request, push to any branch except `main` | the smoke set plus the test files the changed paths select; target 5 to 10 minutes |
| Full | push to `main`, nightly (02:17 UTC), `workflow_dispatch`, a tag (release.yml), a pull request labelled `full-ci` | every test file, the C3 demo scripts and the scaling demo |

The required check keeps its name, `Python (pytest, browser tests, C3 demos)`. It passes when every shard job succeeded;
a shard with no selected file reports success with "skipped by selection", so a subset run is a valid pass.

## Forcing the full suite

Add the `full-ci` label to the pull request (CI reruns on label changes), or run the workflow by hand
(Actions > CI > Run workflow). The full suite also runs on every push to `main`, so a merge that slipped past the selection
is caught right after the merge, and nightly.

## How the selection works

`scripts/ci_select.py` takes the changed files (`git diff --name-only BASE...HEAD`; the PR base sha, or the merge base with
`main` for a branch push) and reads `python/tests/ci_map.json`:

- `smoke`: fast invariant tests that always run (boot, route census and scope classification, RLS ownership, the
  telemetry datasheet, the guard rules docs, the Rust/Python/Node parity and conformance checks, version drift).
- `full`: paths that select everything (workflows, `scripts/ci_*`, `conftest.py`, `Cargo.lock`, `Cargo.toml`,
  `pyproject.toml`, `schema.sql`, the shard and map files).
- `rules`: path globs to test-file globs (relative to `python/tests`). `"scaling": true` also runs the scaling demo
  (`test_c3_demos.py::test_scaling_demo_passes`, about 22 minutes, 3 replicas): only scale, checkpoint and scaling-demo paths set it.
- `convention`: `python/context_compiler/<stem>.py` selects `test_<stem>*.py` (shortening the stem one `_word` at a time).
- `docs_only`: a change made only of these paths builds no Rust, Node, Dashboard or Docker job (a skipped job passes its
  required check) and runs only the docs tests plus the smoke set.
- `full_only`: test files no rule reaches; they run in the full tier only (or when their own file changes).

A changed test file always runs itself. **Safe fallback:** a changed path that no rule matches, and that the convention finds
no test for, selects the full suite, so adding code in a new area never silently skips tests.

The `select` job publishes `full`, `files`, `shards`, `scaling`, `demos` and `native`. Shards still start (so the
matrix and the aggregate do not change) but skip every step when none of their files is selected.

## Maintaining the map

Add a rule when you add a crate or a module family: its paths, the tests that cover it. `python/tests/test_ci_select.py`
fails when a test file is reachable by no rule (list it in `full_only` or add a rule), when a map entry names a test file that
does not exist, or when the golden examples change. Preview a selection locally:

    python scripts/ci_select.py select --base origin/main --human

- `quality_gate` (a key in `ci_map.json`): paths (compressor / classifier crates, the harness) that switch on the `quality-gate` job, which runs the offline compression-quality gate; always on in a full run. The `select` job publishes it as `quality_gate`.


## Nightly quality run

`scripts/quality_nightly.py [HISTORY_FILE]` runs the offline compression gate and the session-set dry run, and ONLY when
`CC_QUALITY_ANTHROPIC_KEY` is in the environment a small real run (Haiku, `session-v2`, `--per-family 4`, `k 3`, cap
`CC_QUALITY_NIGHTLY_CAP_USD`, default 0.25 USD; model and price come from `CC_QUALITY_MODEL_HAIKU` and
`CC_QUALITY_PRICE_HAIKU_IN/_OUT`, as for the harness). It appends one counts-only JSON line (`ts`, `date`, `status`
`ok|loss|failed`, `offline_gate`, `session_dry_run`, `real`) to the history file (default
`~/.context-compiler/quality-history.jsonl`) and exits 1 on a loss beyond tolerance and noise or on a failed run. No key,
prompt or answer is ever written.

- **CI**: the `quality-gate` job runs the offline parts on the nightly schedule (02:17 UTC) and keeps the history line as an
  artifact. CI has no key, so the real run is never started there.
- **Real run, Windows Task Scheduler** (a host you trust, key in a user-level environment variable):
  `schtasks /Create /SC DAILY /ST 03:00 /TN "cc-quality-nightly" /TR "python C:\path\to\scripts\quality_nightly.py"`
- **Real run, cron**: `0 3 * * * CC_QUALITY_ANTHROPIC_KEY=... python /path/to/scripts/quality_nightly.py` (put the key in a
  root-only env file, not in the crontab line).
- **What reads the history**: the proxy's quality monitor (`CC_QUALITY_HISTORY` points it at the same file) trips
  stale-truncation to off when the last line is `loss` and newer than the last admin re-enable; the dashboard's Quality
  monitor panel shows the last 14 lines. A table was not added: the file is local to the host that runs the script, so
  run the script on the proxy host (follow-up if the dashboard and proxy are on different hosts).

## Gating on an outcome evaluation

The compression gate above answers whether our compression hurt the answer. To gate a pull request on whether *your* system's outcomes got worse on your own golden set, use `agentqila eval run` (exit 0 pass, 1 gate failed, 2 configuration or privacy refusal, 3 capped by the budget); see [eval.md](eval.md) and the ready workflow in [examples/github-actions-eval.yml](examples/github-actions-eval.yml).


## Blocking a bad prompt, model or agent change

`agentqila eval gate` compares a candidate eval run with a pinned baseline, per metric, and exits non-zero when the change made things significantly worse, when a metric is under its floor, or when the two runs cannot be compared (different judge, rubric or dataset). It prints a table, and writes JSON, JUnit XML and a GitHub-flavoured markdown summary for the pull-request comment. How the verdicts are decided, the policy file and the exit codes (0 pass, 1 regressed, 2 invalid or not comparable, 3 capped, 4 not enough data) are in the "Regression gate" section of [eval.md](eval.md).

Ready pipelines, each running the golden dataset against the change, gating it against the baseline pinned in `evals/baseline-pin.json` (committed, so CI needs no database), and keeping the reports:

* GitHub Actions: [examples/ci/github-actions-eval-gate.yml](examples/ci/github-actions-eval-gate.yml) (comments the verdict on the pull request and updates it in place, uploads the reports, fails the job with the gate's exit code)
* GitLab CI: [examples/ci/gitlab-ci-eval-gate.yml](examples/ci/gitlab-ci-eval-gate.yml) (publishes the JUnit report)
* any other CI: [examples/ci/eval-gate.sh](examples/ci/eval-gate.sh)
* the policy: [examples/ci/eval-gate-policy.json](examples/ci/eval-gate-policy.json) or [.yml](examples/ci/eval-gate-policy.yml)

Keys are never written into a pipeline: a judge key is read from the environment variable named by `--judge-key-env` (a repository secret), and the gate's output carries ids, metric names and numbers only. A pull request from a fork gets no secrets and no comment.

## Timing gates on a slower machine

The responses-api demo (RM9 latency) and the scaling demo (three replicas under load) are calibrated for the CI runner and are never relaxed. On a laptop below that class they can fail for speed alone; set `CC_SKIP_PERF_GATES=1` to skip just those two tests locally. CI does not set it.
