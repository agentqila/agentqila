#!/usr/bin/env bash
# Any CI system: run the golden dataset against the candidate and gate it against the pinned baseline.
# Usage: eval-gate.sh [LABEL]    The exit code is the gate's: 0 pass, 1 regressed, 2 invalid input or not comparable,
#                                3 a run was capped, 4 a required metric had too few items.
# Environment: EVAL_DATASET (default evals/golden.jsonl), EVAL_DATASET_NAME (default golden),
#              EVAL_TARGET (default evals.target:answer), EVAL_PIN (default evals/baseline-pin.json),
#              EVAL_POLICY (default evals/gate-policy.json), EVAL_OUT (default eval-out).
# A judge key, when you use a judge, is read from the variable NAMED by --judge-key-env; it is never printed.
set -u
label="${1:-candidate}"
export PYTHONPATH="${PYTHONPATH:-$PWD}"
out="${EVAL_OUT:-eval-out}"
mkdir -p "$out"

agentqila eval run \
  --dataset "${EVAL_DATASET:-evals/golden.jsonl}" \
  --target "${EVAL_TARGET:-evals.target:answer}" \
  --target-label "$label" \
  --metrics tool_call_correctness,trajectory_match,step_efficiency \
  --report-json "$out/eval-report.json" || exit $?

agentqila eval gate \
  --dataset "${EVAL_DATASET_NAME:-golden}" \
  --baseline pinned \
  --baseline-file "${EVAL_PIN:-evals/baseline-pin.json}" \
  --candidate "$out/eval-report.json" \
  --policy "${EVAL_POLICY:-evals/gate-policy.json}" \
  --out-json "$out/eval-gate.json" \
  --out-junit "$out/eval-gate-junit.xml" \
  --out-markdown "$out/eval-gate.md"
code=$?
[ -f "$out/eval-gate.md" ] && cat "$out/eval-gate.md"
exit "$code"
