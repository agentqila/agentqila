# Enforcement coverage

Enforcement coverage answers one question: **what share of our model calls actually went through governance?**
It is read-only, spends nothing, and is **on by default** (`CC_ENFORCEMENT_COVERAGE`, Feature map id
`enforcement_coverage`). It sits in the **Govern** group of the sidebar as **Enforcement coverage**.

## The figure

Every recorded model call lands in exactly one bucket:

| Bucket | What it means |
|---|---|
| Governed | The call went through the proxy or a governed client, with a decision. |
| Bypass | A `bypass:` record from the egress tripwire: a provider call that skipped governance. |
| Degraded | A `degraded:` record: governance was unavailable and the call ran fail-open. |
| Unsigned | A shadow or unsigned batch: not attributable to a verified identity. |
| Unknown | Recorded, but the classifier does not recognise it. It counts against coverage and is shown separately. |

`coverage = governed / (governed + bypass + degraded + unsigned + unknown)`. The classification is one versioned table
in the Rust core, and the classifier version is stored with every daily row, so a change of rules is visible.

## What the page shows

- **Tiles** for the workspace: governed share, share attributed to a verified identity, bypass, and calls that ran
  while governance was down.
- **A table per application**, lowest first: coverage, status, calls, bypass and a trend line. Choose a window of 7,
  30 or 90 days.
- **A detail page per application**: the trend, what did not go through governance (with the node names behind it),
  how to fix it (route the application through the proxy or a governed client; see the Autowire guide) and its target.

## Honest by design

- An application with no calls is **No traffic**, never 100% and never 0%.
- Where the egress tripwire is not reporting, bypass is **Not measured**, never zero.
- A day without calls is a gap in the trend, not a zero.
- Coverage measures what governance can **see**. A call that bypasses everything leaves no trace, so a high figure
  is not proof that nothing slipped past.

## Targets and alerts

Targets are **none by default** and alerts are **off until you turn them on**. A workspace administrator can set a
target for an application: the percentage to reach, the minimum calls a day for a day to be judged, how many days in a
row below target before an alert, and the margin above target needed to clear it. An alert fires once per breach and
clears once, with that margin, through the existing alert feed and notification channels. Every target change is
written to the audit log before it is applied.

## Turning it off

Switch `enforcement_coverage` off under **Admin > Features**, for the whole install, an organization or one workspace,
or set `CC_ENFORCEMENT_COVERAGE=off`. The page and its routes disappear (the routes answer 404) and nothing else
changes. The data is a small daily summary recomputable from execution records, so nothing is lost.

## Routes

| Route | Use |
|---|---|
| `GET /api/governance/coverage?days=&group_by=application\|workspace` | The report (viewer of the workspace). |
| `GET /api/governance/coverage/{application}` | One application's detail. |
| `GET /api/governance/coverage/targets` | The targets and their defaults. |
| `PUT /api/governance/coverage/targets` | Set or remove (`target_pct: null`) a target (workspace admin, audited). |

Only counts, bounded node labels and ids are stored or returned, never prompt or response content.
