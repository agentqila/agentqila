# Judges and rules

!!! warning "Off by default, and it spends money"
    Judges call a model on your live traffic. That model is billed by the provider you configure. The feature is
    **off by default** (`CC_JUDGES_RULES`) and every judge call is bounded by daily caps. Read this page before turning
    it on.

## What it is

- A **Judge** is a named, versioned evaluation: criteria, evidence, a model and a scale.
- A **Rule** says when a judge runs on live traffic: sampling, filters and a daily cap.
- A **Metric collection** groups judges and free metrics with pass bars.
- The **Judge log** records every execution.

To define your own judge (checks, thresholds, actions, caps) see [Configurable judges](configurable-judges.md); for review, roles, policy and
audit see [Judges for your organization](judges-for-your-organization.md).

## What leaves

A judge reads the question, the answer and the retrieved context of a finished run. Each text is scrubbed (secrets and
personal data become markers) and sent only to the judge model named in the judge version. It runs only when the
workspace evaluation setting is **content**, content storage is on, and the run is not Sealed or Encrypted. Judged text
is used in memory and dropped; the judge tables hold ids, hashes, counts, tokens and money only.

## Money safety

- The build ships no provider client and no key. You name the environment variable that holds the key.
- Every call passes a hard spend gate before a client is built: global kill switch, rule enabled and not paused, judge
  active, price known, a per-call ceiling, the rule's daily cap, then the workspace's daily cap.
- Defaults: $2 per rule per day and $5 per workspace per day. `CC_JUDGES_WORKSPACE_CAP_CENTS` sets the workspace cap.
- A rule that spends more than three times its hourly share in one hour is paused automatically.
- `CC_JUDGES_KILL=on` stops every judge call at once.

## Turning it on

1. Workspace settings > Evaluation: set the judge provider, model, prices and the **name** of the environment variable holding the
   key; set the workspace to `content`.
2. Admin console > Platform settings > Configuration: switch the judges setting on (or set `CC_JUDGES_RULES=on` for the dashboard). No restart.
3. Create a judge, publish it, create a rule, and read the live preview: runs per day, judged per day and expected cost
   per day, with no model call.
4. Enable the rule only when the preview is acceptable and watch the Judge log.

To undo, switch the setting off; data is kept. An organization can cap the whole thing with `CC_EVAL_JUDGING_CEILING`
(`off`, `metadata` or `content`).

## Example cost

At $3 and $15 per million input and output tokens, a 6,000-character run costs about $0.015 to judge. With 140
eligible runs a day at 5% sampling, that is about $0.10 a day. The caps bound the worst case whatever the traffic.
