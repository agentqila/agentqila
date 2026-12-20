# Capability coverage

Govern > Coverage answers, per workspace: of my agents and registered tools, which have compression, evaluation, observability,
data protection, FinOps and the rest, "from every angle", the way a test-coverage report answers it for code. Every cell of the matrix
is one of the states below, with a reason code. Nothing in it contains content: ids, counts, timestamps and reason codes only.

All decisions (every cell state, reason and percentage) are made by the Rust core (`cc-observe`, `capability_coverage.rs`). Python
gathers the evidence rows and serves the result; the dashboard words it.

## Reading a cell

| State | Meaning |
|---|---|
| **covered** | The capability ran or was recorded in the window. Coverage needs evidence; configuration alone is never enough. |
| **gap** | Fixable. The reason code says what is missing (`no_evidence`, `no_activity`, `incomplete`, `not_configured`, `off`, `bypass_recorded`). |
| **not supported** | Cannot be fixed today (for example compression on a provider whose request body it cannot read, a managed agent loop whose tool calls are not visible, or an observe-only source: reason `observe_only`). |
| **not applicable** | The angle does not apply to this row. Tool rows are not applicable for data guard, compression, evaluation and FinOps. |

Percentage per angle = covered / (covered + gap). Not-supported and not-applicable cells never enter it, so a limit of the platform
cannot lower your score; they are counted and shown separately so nothing is hidden. When nothing is measurable (no covered and no gap
cell) the page shows "No data" instead of 0% or 100%. A percentage above 99 is shown as 99% while any gap exists, and one below 1 is
shown as 1% when anything is covered, so a rounded figure never claims full or zero coverage falsely.

"No evidence" (a gap) means the system could not attribute any fact to that subject. It is not proof the capability is off.

## The nine angles

The evidence window is the last `days` days (default 30, 1 to 90), UTC days.

| Angle | Covered when | Gap when | Not supported when |
|---|---|---|---|
| Observability | The agent has runs or tool events in the window; embedded and hybrid agents also need a heartbeat in the window (an observe-only agent needs none). | No evidence, no activity, or a heartbeat missing (`incomplete`). | Never. |
| Data guard | Calls were evaluated by the guard and no bypass is recorded. | A bypass is recorded, no guarded calls, or no roll-up evidence. | The guard cannot see the provider path, or the agent is observe-only (`observe_only`). |
| Tool governance | Decisions were made in the window and the tools are registered and on the application's use list. A registered tool row: registered, on some application's use list, with decisions. | No decisions, or registration or use list missing. | The agent loop is managed (tool calls not visible; not wired today), or the agent is observe-only and no Bedrock tool check was recorded (`observe_only`). |
| Compression | Compression ran on the agent's calls (tokens saved recorded). | Eligible but never ran, or no evidence. | The provider's request body is not supported (none among the governed paths today; Bedrock `InvokeModel` is refused as ungoverned and `countTokens` calls are never compressed), or the agent is observe-only (`observe_only`). |
| Evaluation | Evaluation is enabled (effective setting) and results were recorded in the window. | Disabled (`off`), or enabled with no results. | Never. |
| FinOps | All three: cost attributed in the window, an owner, and a budget that applies. | Any of the three missing (`incomplete`, or `not_configured` when none). | Never. |
| Audit and compliance | Audit events in the window and a retention period set. | Either missing. | Never. |
| Identity and access | Calls carried an acting identity and the agent's application holds an explicit role assignment. | Either missing. | Never. |
| Reliability and incidents | Incident detection is on and an alert route reaches the workspace. | Either missing (`off` when both). | Never. |

## Observe-only sources

An agent whose every run in the window came from an OpenTelemetry (OTLP) export or a Bedrock `InvokeAgent` trace import is
**observe-only**: its model calls ran outside AgentQila (inside AWS, or in any emitter's own process), so they could be
seen after the fact but never blocked, redacted or compressed. The matrix says so instead of showing a gap you cannot fix:

| Angle | Observe-only agent |
|---|---|
| Observability | covered when runs exist; no heartbeat needed |
| Data guard | not supported, reason `observe_only` |
| Compression | not supported, reason `observe_only` |
| Tool governance | covered under the normal rules for a Bedrock agent whose action-group Lambda made tool checks (`managed_tool_check` > 0); otherwise not supported, `observe_only` |
| Evaluation, FinOps, Audit, Identity, Reliability | the normal rules (imported usage counts as cost for FinOps) |

The reason reads: "Observe-only source: model calls run outside AgentQila and cannot be blocked, redacted or compressed."
An agent with even one proxied or embedded run in the window is **mixed**, not observe-only, and follows the normal rules.
Not-supported cells never enter the percentage, so these sources cannot lower a score.

Tool checks carry no agent name in their count, so a check count is credited to an agent only when its application has exactly
one observe-only agent; with several, the count is not attributed and the agent's tool governance reads not supported. Tool
checks only govern **function-style** action groups (`group.function`); an API-path action group is always denied (`invalid_tool`).

## Known limits

These follow from what the stores record today. They are limits of the evidence, not settings you can change on the page.

- **Run-level facts go to single-agent runs only.** Compression (tokens saved) and the acting identity of a call are recorded per run,
  not per agent. They are credited to an agent only for runs where it is the only agent. An agent whose runs are all multi-agent shows
  `no_evidence` for compression and identity; it is never credited with a sibling's facts. Tool events are attributed through the
  execution tree (the agent's node and its descendants) plus all tool events of runs it ran alone.
- **Guard counts are per application.** Agents of one application share them. An agent linked to no application (a proxied client)
  never gets guard facts: the roll-up's unattributed bucket is the workspace's, not that agent's. A proxied request that carries
  `X-CC-Agent` and an application token, for an agent the application registers, is recorded under that agent (the run is attributed to the
  application, whose guard counts are per application as above); without the header the client label stays unlinked as described.
- **Identity's role policy** means an explicit role assignment at the workspace node for the application's principal. The plain
  workspace membership every application gets does not count, and an access policy attached some other way (tool policy, per-agent
  roles) is not seen.
- **Reliability.** `detection_on` is the install-wide incident-detector setting. `alert_route` counts a channel scoped to the
  workspace or its department, or an organization-wide channel; in an install with more than one organization an org-scope channel
  cannot be placed, so `alert_route` is then left out (a gap with `no_evidence`) unless a workspace or department channel reaches this
  workspace.
- **Workspace-wide facts count for every agent.** An audit event naming the workspace and the workspace budget are credited to every
  agent in the workspace.
- **Department is always empty today.** No store holds a department per agent or tool, so the department filter matches nothing
  except an empty value and is inert.
- **Retention** counts as set only when the workspace settings hold an explicit positive whole number of days (at most 999,999,999);
  the built-in default is not a setting.
- Unlinked agents (no application) get no evaluation facts and no use-list facts; evaluation and the use list are per application.
- Tool governance's "an unregistered tool was seen" is not used: the decision log also holds a client's built-in tools, so it is not a
  reliable source.

## The route

`GET /api/w/{workspace_id}/governance/capability-coverage`, read-only; needs viewer permission and membership of the workspace in
the path, and the same feature flag as enforcement coverage (404 `coverage_disabled` when off, 503 without a database).

| Parameter | Meaning |
|---|---|
| `days` | Window, 1 to 90 (default 30); otherwise 422. |
| `application` | Keep only agents linked to this application id. Tool rows (no application) drop out. |
| `mode` | `proxy`, `embedded`, `hybrid` (`both` is accepted as hybrid) or `observe_only` (agents seen only through OTLP or Bedrock traces); otherwise 422. |
| `department` | Inert today (see above). |

Response:

```
{ "days": 30, "generated_at": <unix ms>,
  "filters": {"application": null, "mode": null, "department": null},
  "subjects": [ {"id", "kind": "agent"|"tool", "application_id", "application_name", "mode", "department", "environment",
                 "cells": {"<angle>": {"state", "reason"}, ...nine angles}} ],
  "totals":   { "<angle>": {"covered", "gap", "not_supported", "not_applicable", "pct": number|null, "status": "ok"|"no_data"} },
  "trend":    [ {"day", "angle", "covered", "gap", "not_supported", "pct"} ] }
```

An agent linked to several applications appears once per application, with the id `name@application_id`. Filters narrow the rows
before any evidence is read, so the totals are those of the filtered set.

## The trend

The first request of each UTC day per workspace (on a writable database) stores that day's per-angle totals, over the default 30-day
window, in `cc_capability_coverage_daily` (one row per workspace, day and angle; a second run the same day overwrites it). `trend` returns up to the last
90 days, oldest first. `pct` is null for a day with no covered or gap cell. The trend always reflects the unfiltered workspace
matrix, whatever filters the page uses.
