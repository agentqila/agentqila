# Capabilities

A switchboard for what an install offers: providers, framework helpers, protocols, gateways, optimizer passes,
dashboard pages, connectors and plugins. Every id is `kind:name`. Zero config changes nothing.

```yaml
# CC_CAPABILITIES_FILE, or the `capabilities:` key of CC_PROVIDERS_FILE
preset: standard
exclude: [provider:deepseek, gateway:a2a, ui:topology]
```

- Levels: install, org, workspace. An exclude at any level holds and cannot be re-added lower down.
- A section that fails validation is refused whole; the previous good set stays in force (`audit()` gives codes only).
- Safety controls (scans, guards, budgets) are not capabilities; naming one is refused (`control_not_configurable`).
- Plugins declare capabilities in the entry-point group `context_compiler.capabilities` (a manifest: `name`,
  `version`, `capabilities`). A manifest has no field for a control or a verdict. An excluded plugin is never imported.
- Enforcement: a call to an excluded provider is refused `provider_excluded`; an excluded framework helper, gateway or
  connector `capability_excluded` (each names the capability and the deciding level); an excluded dashboard page
  answers 404; an excluded `pass:<name>` is dropped from the schedule.
- Inspect: `agentqila capabilities list [--kind K] [--json]`, `capabilities explain <id>`, `GET /api/capabilities`.

The evaluator is Rust (`cc-policy::capabilities`); Python and Node only carry JSON.

## Optional features (`feature:` and the newer `ui:` ids)

Each optional feature is its own capability, so an install, an org or a workspace can switch it off. Everything is on by
default: zero config changes nothing. Excluding one means the feature **does nothing and writes nothing**, and its UI says
"Excluded by policy" (not "No data available" and not "off"). Nothing here is a safety control: scan, redaction,
moderation, guard, tool gate, budget and audit enforcement are identical with every id below excluded (a test pins it).

| Id | What it controls | Default | What excluding does |
|---|---|---|---|
| `feature:compression-shadow` | Compression shadow recorder (lands with the `build-shadow` branch; the id is registered here) | on | The recorder, once merged, records nothing and its table page says excluded. |
| `feature:stale-truncate` | Truncation of old tool output when the provider cache is cold (`CC_STALE_TRUNCATE`) | on (the feature itself defaults off) | The step is skipped: no cut, no trace row, no monthly row. |
| `feature:cache-guard` | Prompt-cache miss prediction, alert and block | on | No check, no cache-miss record, no usage observation. Stale truncation then sees an unknown cache state. |
| `feature:quality-monitor` | The canary and off-switch of stale truncation, and the Guard > Quality monitor tab | on | The monitor thread is never created and `/api/quality-monitor` is refused. Without its off-switch stale truncation does not run either. |
| `feature:anomaly-detector` | The anomaly tick thread and `/api/anomaly/*` | on (the tick itself needs `CC_ANOMALY=on`) | The thread is not even created; `/api/anomaly/*` is refused; the Anomalies nav entry is hidden. |
| `feature:run-eta` | Run ETA (`/api/runs/{id}/eta`, `/api/eta/*`, "Time left") | on | Routes refused; the chips and the Time left card say excluded. |
| `feature:data-sources` | The data sources read (`/api/sources`) | on | Route refused; the header chip says "Sources excluded". |
| `feature:path-label` | Path label and the Overview split by path (`/api/path-split`) | on | Route refused; the split says excluded. |
| `ui:incidents` | Incidents page and `/api/incidents*`, `/api/expectations*` | on | Routes refused (and the page answers 404); nav entry hidden. |
| `ui:connect` | Connect page and `/api/connect*` | on | Same. |
| `ui:sources` | The sources panel in Settings and chip | on | Panel shows the notice; `/api/sources` refused. |
| `ui:debug-setup` | Debug setup page and `/api/debug/setup` | on | Same as `ui:connect`. |
| `ui:tool-decisions` | Tool decisions page, `/api/tool-decisions*` | on | Same. |
| `ui:attachments` | Attachments page, `/api/attachments*` | on | Same. |
| `ui:approvals` | Approvals page (registry approval queue), `/api/approvals*` | on | Same. |
| `ui:compression-reach` | The "what compression could touch" section of Compression, `/api/compression/scope` | on | Section shows the notice; route refused. |

A route refused for an excluded capability answers HTTP 400 with `capability_excluded`, the capability id and the deciding
level (`capabilities.refused`). The dashboard reads what is off from `GET /api/capabilities/effective`
(`{"excluded": [{"id", "kind", "level", "rule"}]}`, read permission, workspace scope) and hides the nav entry or shows the
notice. `audit()` carries `excluded`: the new ids that are in force as excluded. An excluded data source in the sources
verdict has the state `excluded`: never red or amber, and it does not colour the chip.

## How to turn a feature off

```yaml
# install: CC_CAPABILITIES_FILE
exclude: [feature:cache-guard, ui:attachments]
```

```yaml
# org (an org's exclude cannot be undone by a workspace)
exclude: [feature:run-eta, ui:connect]
```

```yaml
# workspace (can only narrow what install and org allow)
exclude: [feature:anomaly-detector, ui:incidents]
```

Several at once: `exclude: ["feature:*"]` switches off every optional feature of the kind. Check the result with
`agentqila capabilities explain feature:cache-guard`.

Merged dashboard pages (Incidents, Debug, Quality; page-consolidation plan) are gated per tab: a tab is refused when any of its ids is excluded, a page root only when every tab is, and the old per-page ids keep working on the new tab URLs (Feed: `feature:anomaly-detector` and `ui:anomalies`; Flagged agent: `ui:rogue`; Debug tabs `ui:debug`, `ui:debug-setup`, `ui:debugger`; Quality tabs `ui:evaluation`, `ui:quality`, `ui:reliability`, `ui:ab-tests`, `ui:ab-compare`, `ui:datasets`). The table is `capabilities.HUB_TABS` (server) and `dashboard/src/ds/hubTabs.js` (SPA); a test keeps them equal.
