# Judges, rules and metric collections

What it is: a named, versioned **Judge** (criteria, evidence, model, scale), a **Rule** that says when a judge runs on live traffic
(sampling, filters, daily cap), a **Metric collection** (a set of judges and free metrics with pass bars) and the **Judge execution
log**. Design: `docs/superpowers/specs/2026-11-21-judges-rules-collections-design.md`; calls made: `docs/superpowers/decisions/2026-11-21-judges-rules-collections.md`.

## Security statement (what leaves, what is kept)

* A judge reads the question, the answer and the retrieved context of a finished run. Every text is scrubbed (secrets and PII
  become markers) and fenced as data before it is sent, and it is sent only to the judge model named in the judge version.
* It runs only when Settings > Evaluation is set to **content** for the workspace (and the organization ceiling allows it), content
  storage is on for the run's scope, the run is not Sealed or Encrypted and the client profile stores content. Otherwise the
  execution is skipped with a code and nothing is sent.
* Judged text is used in memory and dropped. The `cc_judge_*` tables hold ids, hashes, counts, codes, tokens and money only; the
  execution log API and CSV never return text. A judge's reason text is stored in `cc_eval_scores.reason` only when content storage
  is on and privacy is Standard. Judge criteria are configuration: stored, secret-scrubbed on save, never in telemetry exports.
* A canary test plants a string in a run and scans every judge table and API answer for it.

## Money safety (read before turning it on)

* The feature is **off by default** (`judges_rules`). With it off no rule is scanned, no judge runs, every judge route answers 404.
* The build ships **no provider client and no key**. The only place a provider can be reached is `judge_engine.default_client_factory`,
  which uses the judge settings of Settings > Evaluation (provider, base URL, the NAME of the environment variable holding the key, prices).
* Every call passes a hard gate in Rust (`judge_op("decide_spend")`) BEFORE the client is built, in this order: global kill switch,
  rule enabled, rule not paused, judge active, price known, per-call ceiling ($0.50 estimate), **rule daily cap**, **workspace daily cap**.
  Settled spend plus money reserved by calls in flight plus this call's estimate must fit under the cap; the check and the reservation
  run under one advisory lock per workspace. A denied call is recorded (`skipped_budget` with `rule_cap` or `workspace_cap`), a cap
  denial writes an audited `cc_judge_cap_events` row and pauses the rule (banner in the UI) until someone resumes it.
* Defaults: **$2 per rule per day**, **$5 per workspace per day** (`CC_JUDGES_WORKSPACE_CAP_CENTS`, default 500), per-rule sampling
  ceiling 25% unless the preview is under $1/day, breaker pauses a rule that spends more than 3x its hourly share in one hour.
* The reservation is the estimate (UTF-8 bytes of the prompt, full output allowance) x 1.25; a timeout counts against the cap at the full reservation; the kill switch and the flag are re-read before every single call; an org- or department-scoped rule has its daily cap per workspace it runs in.
* **Kill switch**: `CC_JUDGES_KILL=on` (environment, or Settings > Instance). All queued and new work is skipped with `kill_switch`.
* Judge test and collection apply (the only routes that make a call by hand) pass the same gates and the same caps.

## Turning it on (the owner's decision)

1. Settings > Evaluation: set the judge provider, model, prices and the key environment variable NAME; set the workspace to **content**.
   The key itself is only ever an environment variable on the dashboard host; nothing in this repository holds one.
2. Settings > Instance: switch `judges_rules` on (or `CC_JUDGES_RULES=on` in the dashboard's environment). The dashboard then shows
   Judges, Rules, Collections and Judge log under Quality (Classic) and Evaluate > Quality (Modern). Restart not required.
3. Create a judge, publish it, create a rule (sampling %, filters, daily cap) and read the live preview: it shows runs per day,
   judged per day and the expected cost per day with **no model call**. Enable the rule only when the preview is acceptable.
4. Watch Judge log: spend per rule against its cap, queue depth, error rate, cap events and drift alerts.
5. To stop everything at once: `CC_JUDGES_KILL=on`. To undo: switch `judges_rules` off (data is kept).

## What it costs

Cost per judged run is `input tokens x input price + output tokens x output price`, bounded by the estimate (1 token per 2.5 input
characters, 512 output tokens). Example at $3 / $15 per million tokens for a 6,000-character run: about $0.0072 in + $0.0077 out, so
roughly **$0.015 per judged run**; with 140 eligible runs a day at 5% sampling that is 7 judged runs, about **$0.10 a day**. The caps
bound the worst case: at most $2 a day per rule and $5 a day per workspace, whatever the traffic. The judge call goes to the provider
you configured and is billed there; judge spend is also recorded in the execution log (`judge_spend_usd` metric).

## Configurable and governed judges (2026-11-22)

A judge version can carry a `config` object: kind (model, built-in clone, deterministic check, webhook), a pass threshold, what
happens on a fail (flag, tag, alert), a per-judge daily cap and timeout, retries and a fallback model, fail-open or fail-closed,
what it may see and whether a reason is kept, an "applies to" filter, owner, team and tags. Design, the Portkey / Langfuse /
LangSmith / Braintrust / OpenAI comparison and every decision: `docs/superpowers/specs/2026-11-22-configurable-judges.md`. User
guides: `docs-site/docs/guides/configurable-judges.md` and `judges-for-your-organization.md`.

* **Where it decides.** `crates/cc-observe/src/eval/judges/config.rs` (validation, deterministic checks, outcome, redaction, import and
  export, diff) and `govern.rs` (lifecycle, policy, forecast, calibration quality, breach, audit detail). The spend gate in `exec.rs`
  gained the judge cap, organization cap and rate limit. Python stores rows and applies Rust's answer.
* **A body with no `config`** is a model judge with every default and behaves as before.
* **Lifecycle** draft, in review, approved, active, retired; the author cannot approve; `judges.author` and `judges.approve` are
  registry actions and role capabilities. Review is required when the policy says so and always for a webhook judge.
* **Policy** per organization and workspace (`GET/PUT /api/judge-policy`): approval, provider and model allowlists, webhook rules,
  locked slugs, caps, rate limit, reason storage. Checked on save, on approval and before every call.
* **Audit** rows are written before every change and hold ids, stage and body hashes, never the prompt.
* **Dry run** (`POST /api/judges/{id}/versions/{v}/dry-run`) uses a scripted reply: no model, no webhook, no spend, no row.
* **Not built:** a webhook caller (a webhook judge records `webhook_unavailable`), block actions, sync mode, step and tool-call level
  judging, delivery of a breach to a channel.

Switches the owner must turn on: nothing new. `CC_JUDGES_RULES` stays the one flag (default off) and `CC_JUDGES_KILL` still stops
everything. Review is off until an org admin ticks Require approval in Judges > Judge policy.

## Tests

`python/tests/test_judge_engine_pg.py` (caps, kill switch, content gate, canary, concurrency, store), `test_judge_config_pg.py` (configuration,
lifecycle, policy, spend-gate additions, test sets), `test_judge_routes_pg.py` (routes,
access, hard stop over HTTP), `test_metric_sql_judges_pg.py` (the eight catalogue metrics), `test_rls_inventory_pg.py` (tenant shapes),
and the Rust unit tests in `crates/cc-observe/src/eval/judges/`. All use a stub judge client; none can reach a provider.
