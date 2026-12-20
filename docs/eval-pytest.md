# Evals in pytest

The agentqila pytest plugin scores a test case with the eval runner and fails the test below threshold. It is registered
through the `pytest11` entry point `agentqila` (a light shim, `agentqila_pytest`, that imports nothing from the package
until a test uses it). Disable it with `-p no:agentqila`.

```python
from agentqila_pytest import assert_eval, eval_dataset

@pytest.mark.parametrize("case", eval_dataset("evals/golden.jsonl"))
def test_answers(case):
    assert_eval(case, ["exact_match"], {"exact_match": 1.0})
```

With no judge configured a judged metric fails with `judge_unavailable`; it never skips. `judge="stub"` (or
`AQ_EVAL_JUDGE=stub`) is the offline judge for tests.

## Session gate

Options turn a session into a regression gate:

| Option | Meaning |
|---|---|
| `--aq-report FILE` | Write the session report. A name ending `.xml` is JUnit (the gate's JUnit when `--aq-gate` is on); anything else is the JSON report, which is also a valid baseline. It is written even when the gate fails early, with `complete: false` and the failure code (such a report is refused as a baseline). |
| `--aq-baseline FILE` | The baseline: an earlier `--aq-report` JSON file, or an `agentqila eval baseline pin` file (dataset `pytest`, target `default`). A path you pass that is missing (`baseline_missing`), a directory (`baseline_not_file`), over 32 MiB (`baseline_too_large`), not a report (`invalid_baseline`) or a pin file with no pin (`baseline_pin_missing`) fails the session. |
| `--aq-require-baseline` | With `--aq-gate`: no `--aq-baseline` at all is `baseline_required` (exit 1) instead of the first-run notice. Use it in CI. |
| `--aq-gate POLICY` | Compare this session with the baseline. `POLICY` is a gate policy file (see `docs/eval.md`, "Regression gate") or the word `default` (a policy file literally named `default` is shadowed: pass `./default`). |

```
pytest tests/evals --aq-report evals/pytest-baseline.json          # once, from a run you trust
pytest tests/evals --aq-gate default --aq-baseline evals/pytest-baseline.json --aq-require-baseline --aq-report junit.xml
```

The `default` policy is `{"min_items": 2, "small_sample_guard": true, "required_metrics": ["*"]}`. Verdicts come from the
same Rust gate as `agentqila eval gate`, with one difference: the gate cannot flag a regression on fewer than 6 paired
cases (no sign test is significant there), so unless `small_sample_guard` is on (policy field, default off in the CLI; the
pytest `default` turns it on) a drop on 2-5 cases passes. With the guard, a pass-to-fail flip or a mean drop of at least
`effect_size` counts as regressed (reason `small_sample_guard`); `min_items` still applies first, and with
`required_metrics: ["*"]` fewer than `min_items` pairs (including a single case) is exit 4, not a pass. A policy file may
set the same field for the CLI gate; the same data then gives the same verdict in both.

Exit status: any gate exit code (1 regressed, 2 not comparable or invalid, 3 capped, 4 too few items) sets pytest's exit
status to 1, but only when pytest would have exited 0 or 5; a failing session keeps its own status. The line
`agentqila gate: <VERDICT> (exit N)` carries the gate's own code.

First run: with no `--aq-baseline` the gate is skipped with a notice and passes. Anything else without a usable baseline
fails, named.

### What "the same set" means

The "dataset" of a session is the set of test ids that called `assert_eval` (the node id, `#2` for a second call in one
test). A baseline over a different set is `NOT COMPARABLE` (exit 1), so deselecting tests cannot make a gate pass. The
output says how many ids were added and removed (up to five of each) and what to do. A new eval test, a removed one, a
conditionally skipped or xfailed one, `-k`/`--lf` selections all change the set: refresh the baseline from a trusted run, or
run the same selection. `--collect-only` with a baseline is `no_eval_results` (exit 1).

### Ids and content

Report rows carry the test node id, clipped to 80 characters (a longer id keeps its start plus a short hash) with control
characters replaced; no prompt or output text is written by the plugin. But pytest's automatic ids for `parametrize` use
the parameter value, so `parametrize("case", prompts)` puts prompt text in the id. For sensitive prompts give explicit
`ids=[...]` or `pytest.param(..., id="case-7")`.

### xdist and unsupported modes

Under pytest-xdist each worker hands its records to the controller when it shuts down; only the controller gates and
writes the report. A worker that ends early (crash, replaced) is `aq_worker_lost` (exit 1): the report is written with
`complete: false` and is not a usable baseline. `--dist each` and rerun plugins (`--reruns`) score a test more than once,
so ids repeat as `#2` and the set will not match a clean baseline; both print a named `warning aq_dist_each_unsupported` /
`aq_reruns_unsupported` and are unsupported. Reports and JUnit are written atomically (temp file and replace), keeping an
existing file's mode; concurrent writers leave one complete file (the last). Use different report paths for independent
processes.

### Other failures, all named

`invalid_policy`, `no_eval_results` (a baseline exists but nothing scored), `invalid_comparison`, `aq_report_unwritable`,
`aq_gate_error`. A case that fails before it is scored (no judge, unknown metric) is recorded as an unscored row with its
code. If the package cannot be imported while a gate or report is requested, the session fails with
`aq_eval_unavailable: ...`; without those options a broken install never affects pytest.

## CI

`docs/examples/ci/github-actions-pytest-eval.yml` runs the suite, gates it against a committed baseline and uploads the
JUnit report even when the gate fails the job.
