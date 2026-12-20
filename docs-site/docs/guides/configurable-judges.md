# Configurable judges

A judge is a definition you can edit: what it reads, how it scores, what counts as a pass, what happens on a fail, and how
much it may spend. Built-in judges stay as templates: fork one and change it.

!!! warning "Off by default, and a model judge spends money"
    The whole feature is off until `CC_JUDGES_RULES` is on (see [Judges and rules](judges-and-rules.md)). A model judge calls a
    model you pay for; a check and a dry run never do.

## Pick a kind

| Kind | What it does | Cost |
|---|---|---|
| Model judge (`llm`) | A prompt with `{{input}}`, `{{output}}`, `{{context}}` and `{{tool_calls}}` is scored 1 to 5 or pass/fail by the model bound to the Judge role in Model connections | Priced, capped |
| Built-in clone (`builtin_clone`) | A fork of a built-in judge | Priced, capped |
| Check (`deterministic`) | A rule run inside the dashboard: regular expression, contains words, length, JSON valid, JSON schema, PII found, secret found | None |
| Webhook | Asks your own https service for a verdict | None here |

!!! note "Webhook judges are defined but not called yet"
    You can define, review, policy-check and dry-run a webhook judge. The shipped engine has no webhook caller, so a live
    run of one records `webhook_unavailable`. See the deferred list in the design.

## What you can set

Everything that is a fixed choice (kind, check type, scale, action, model, scope) is a dropdown filled from the Rust core, so it
cannot drift from what the server accepts.

| Setting | Meaning |
|---|---|
| Pass threshold | A score at or above it passes (0 to 1) |
| On a fail / on a pass | `flag`, `tag` and `alert`. Blocking an input or an output is listed as not available: nothing waits for a judge yet |
| Applies to | Only these agents or applications (a rule's filters still apply on top) |
| Daily cap, timeout, retries | A per-judge cap in the same hard gate as the rule and workspace caps; a timeout; up to 3 retries |
| If the judge fails | Fail open (the default: a failure is not a fail) or fail closed (a failure counts as a fail and runs the fail actions) |
| Fallback | The fallback set on the Judge role in Model connections; tried once if the main model fails, reserved and capped like any call |
| When live | Live, or test: a test-mode judge scores but takes no action |
| Data handling | PII removal (secrets are always removed) and whether a reason is kept with the score |
| Alert on pass rate | Records a breach when the 24-hour pass rate falls under a minimum and sends it through the alert connectors you tick (Slack, Teams, webhook) |

## Try it before it runs

* **Dry run.** Paste one sample and pretend the judge said 2. You see the evidence a judge would receive after redaction, the
  rendered prompt, the score and what the core would do (verdict, actions). No model call, no webhook call, no spend, nothing stored.
  A check runs for real because it is local.
* **Cost forecast.** Sample percent times runs a day times the model price, against the tightest cap.
* **Test sets.** Save examples and label each as should pass or should fail. The live test of a set (the one capped call
  path) reports agreement, precision, recall, F1 and kappa. Saved text has secrets and PII replaced, and saving is refused unless
  content storage is on.

## Move a judge between workspaces or into version control

A judge exports as one JSON document (`format: cc.judge/1`): the definition, checks, thresholds and actions; no ids and no run text.

```bash
agentqila judge check my-judge.json
agentqila judge fields
```

`judge check` validates a file with the dashboard's rules, offline. In the dashboard, Judges > Import creates a draft from a
document; `GET /api/judges/{id}/export` produces one.
