# Agent evaluation demo (incident-triage agent on LangGraph)

Generates real agentic runs (plan, tool calls, agent trace, final answer) and evaluates them, so the dashboard has agent
data to show. It builds on the existing framework bench: same embedded runtime
(`Runtime.wrap`, `tool_call`, `exec_scope`, `record_evaluation`), same isolated-dashboard pattern as its
dashboard lab, and the product's outcome-evaluation runner
(`python/context_compiler/eval_runner.py`, `eval_datasets.py`).

**Cost: zero by default.** The default `scripted` provider is a deterministic fixture model with no network access.
Ollama is optional and local. Anthropic is optional, paid, and refused unless you pass `--yes-spend`.

## What it shows

* `agent.py`: a LangGraph graph (`plan` -> `decide` <-> `tool` -> end) with four fixture tools (`search_runbook`,
  `query_logs`, `check_service_status`, `open_ticket`). The explicit PLAN text is recorded per run (and is the
  `metadata.plan` of the golden item).
* `scenarios.json`: 20 golden scenarios (input, reference goal, expected tools, expected steps, allowed topics, plan).
  10 of them declare a deliberate imperfection, applied for `--imperfect-fraction` (default 0.5 = all 10):
  `redundant_step` (s03, s13), `wrong_tool` (s05, s15), `tool_failure_recovered` (s07, s17),
  `tool_failure_unrecovered` (s09, s18), `plan_deviation` (s11, s20). Regenerate with `make_scenarios.py`.
* Mechanical metrics find them: `tool_call_correctness`, `trajectory_match`, `step_efficiency`. Judged metrics
  (`plan_adherence`, `task_completion`, `agent_goal_accuracy`) need a judge: the offline scripted judge for scripted runs,
  or a real one via `CC_EVAL_JUDGE_*`. Scripted scores prove the pipeline, not model quality.

## Run it (Windows, from the repository root)

Python: `C:/Python312/python.exe` (has langgraph, langchain-core, openai, psycopg, fastapi, uvicorn). The repository's
`.venv` does not have LangGraph. The native extension must be built (`python/dev_build_core.py`).

```powershell
$env:PYTHONPATH = "$PWD;$PWD/python"
# 1. second dashboard on http://127.0.0.1:8743, database cc_agent_demo (created on first start, schema only)
./demo/agent_eval_demo/start_demo_dashboard.ps1
# 2. golden dataset into the demo database
& C:/Python312/python.exe -m demo.agent_eval_demo.seed_eval_dataset
# 3. run the 20 scenarios through the agent; recorded in the demo DB via the embedded runtime
& C:/Python312/python.exe -m demo.agent_eval_demo.run_demo --fresh
# 4. score them
& C:/Python312/python.exe -m demo.agent_eval_demo.run_eval
# 5. read the dashboard APIs back (counts and per-metric means)
& C:/Python312/python.exe -m demo.agent_eval_demo.verify_dashboard
# stop (database kept)
./demo/agent_eval_demo/start_demo_dashboard.ps1 -Stop
```

Open http://127.0.0.1:8743 (it redirects to the demo workspace Runs page): Runs shows the 20 agent runs, Quality shows
the recorded checks and the six-metric evaluation run. Sign in as `admin`; the generated password is the
`CC_ADMIN_PASSWORD` value in the ignored `demo/agent_eval_demo/.workspace/state.json` (do not paste or commit it).

Offline, no dashboard and no database: `run_demo --offline` then `run_eval --store memory`.

## Safety

* The live proxy (8760), dashboard (8741) and database `ccdb` are never used. `guard.py` refuses any DSN whose
  database is `ccdb` (or not `cc_agent_demo*`), any live port, and never reads `CC_METRICS_DSN` from the environment.
  The demo DSN is derived from the credentials in `C:\contextcompiler\.env.local` with only the database name replaced;
  nothing is printed.
* `--proxy URL` routes model traffic through a proxy; live proxy ports are refused unless `--allow-live-proxy`.
* Providers: `--provider ollama` (local, model `--ollama-model`); `--provider anthropic --yes-spend [--cost-cap 0.25]`
  uses `claude-haiku-5-5` at $0.10 / $0.50 per 1M tokens in/out (list price, checked 2026-11-18), with a pre-call
  worst-case reservation against the cap. It reads `ANTHROPIC_API_KEY` and never prints it. Not exercised in development.
* Judged metrics with a real judge: set `CC_EVAL_JUDGE_MODEL`, `CC_EVAL_JUDGE_BASE_URL` (and `_API`, `_KEY_ENV`,
  `_PRICE_IN`, `_PRICE_OUT`); the runner's spend cap `CC_EVAL_RUN_CAP_USD` applies.

## Tests

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
& C:/Python312/python.exe -m pytest demo/agent_eval_demo/tests -q
```

Offline end-to-end over six scenarios (plan, tool calls and the expected findings), the `ccdb` guard, and the
paid-provider refusal.

## Known limits

* Scripted runs are labelled synthetic; imperfections are scripted, so the metrics find what was put there.
* Runs are recorded through the embedded runtime (model calls, tool decisions, workflow/agent trace, checks) but the
  plan text and tool arguments are stored in the evaluation dataset and `runs.jsonl`, not as dashboard run fields.
* `agent_goal_accuracy` has no product rubric yet; the demo ships `rubrics/agent_goal_accuracy.json`.
