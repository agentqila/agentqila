# Judges for your organization

How an organization keeps judges safe, reviewable and affordable: who may do what, what is logged, what a judge may see and
what it may cost. Everything below is decided by the Rust core; the dashboard only asks.

## Lifecycle and separation of duties

A judge version moves through **draft, in review, approved, active, retired**.

* Approving freezes the version and records its hash.
* **The person who wrote or edited a version cannot approve it.** The core refuses with `self_approval`.
* Review is optional by default so the older one-step publish keeps working. An organization turns on **Require approval** in the
  judge policy; a **webhook** judge always needs review because it sends data out.
* Activating pins a version on the judge and retires the one it replaces. A version that an enabled rule still runs cannot be
  retired.
* **Rollback** re-activates a version that was approved once and moves the rules pinned to the version it replaces.
* History shows who created, submitted and approved each version, and the field-level change from the one before.

## Roles

| Permission | Holds |
|---|---|
| `judges.author` | Create, edit, test, submit and activate judges; save test sets; import |
| `judges.approve` | Approve, retire, roll back and set the judge policy |

Both need `quality.view`. The built-in `admin` role holds both. In shared mode, give them to custom roles separately so the author
and the approver are different people.

## Scope, ownership and inheritance

* An org admin can create an organization or department judge. Every workspace under it sees it (inherits it).
* A workspace overrides by creating a judge with the same slug, unless the organization **locks** that slug in the policy.
* A workspace policy can list the inherited judges it will use (an enable list).
* A judge has an owner, a team and tags.

## Policy

Set in Judges > Judge policy. The organization's values are ceilings; a workspace can only tighten them.

| Setting | Effect |
|---|---|
| Require approval | Every judge needs review and approval |
| Allowed providers and models | A judge cannot use anything else. Checked on save, on approval and again before every call |
| Webhooks allowed, allowed hosts | Off by default; a host allowlist narrows it |
| Locked slugs | Workspaces cannot override these judges |
| Keep with each result | `score_only` stops reasons being stored |
| Organization cap, workspace cap, highest judge cap, calls per minute | Enforced by the same hard spend gate as the rule caps |

## Which model a judge uses

A judge never names a model. It follows the **Judge role** in Model connections: the workspace binding, then the organization's. The connection
says which provider, which credential reference (never a key), what the model costs and how much content it may receive. The model
allowlist below is checked against the model the role resolved to, before every call, and a role bound at metadata-only handling
refuses to send content. With no stored binding the model from Settings > Evaluation stays in force.

## Budgets and the kill switch

Every call passes one gate before a client exists, in this order: kill switch, rule, judge active, price known, per-call ceiling,
rule cap, workspace cap, **judge cap, organization cap, rate limit**. A refused call is recorded with its code and a cap refusal
writes an audited cap event. `CC_JUDGES_KILL=on` still stops everything.

## Audit

Every create, edit, submit, withdraw, approve, activate, retire, rollback, dry run, import, test-set save and policy change writes an
audit row **before** it applies; if the row cannot be written the change is refused. The row holds the actor, scope, stage and the
hashes of the body before and after, plus the cap value when a cap changed. It never holds the prompt, and with content capture on
it adds only the names of the fields that changed.

## What a judge may see

A judge reads only the evidence its definition names (input, response, retrieved context, tool calls). Every text goes through the
secret scanner, and the PII scanner unless switched off, before it reaches a model or a webhook. The existing content gate still
applies: judging mode `content`, content storage on, run not Sealed or Encrypted. Stored results are scores; a reason is stored only
when asked for, only with content storage on, only at standard privacy and only if the organization allows it.

## Is the judge itself good?

* **Calibration.** Label test-set examples and the live test returns agreement, precision, recall, F1 and kappa; a judge is called
  calibrated at 20 labelled examples and kappa 0.6.
* **Disagreement.** Two judges on the same runs: the share they agree on, flagged under 80 percent over at least 10 shared runs.
* **Drift.** Score shifts, version shifts and a changed model alias are shown per judge.

## Results and failures

Per judge: pass-rate and score trend, a breach record when the pass rate falls under the minimum you set, and the failures list
with run ids. Trend, failures and the definition export as CSV or JSON. Failed and dead executions stay visible in the Judge log
and can be retried.

## What is not here yet

Blocking a request or a reply on a judge verdict, step and tool-call level judging, and a live webhook caller are not built. A breach is recorded, shown, and sent through the alert connectors the judge names (Connect > Integrations).
