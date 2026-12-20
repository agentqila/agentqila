# API routes

An overview of the HTTP surface, grouped by who serves it. This page names the groups and a few anchor routes. The
dashboard does not serve an interactive OpenAPI page (it is switched off on purpose); the route modules under
`python/context_compiler/dashboard/` are the complete list.

Every dashboard route declares exactly one permission, and a route without one is refused for everyone. Errors use
stable codes (for example `below_floor`, `capability_required`, `budget_exhausted`).

## Proxy (port 8760)

The proxy is a pass-through for provider APIs, so clients use the provider's own paths: the Anthropic Messages API, the
OpenAI Chat Completions API and the OpenAI Responses API (`/v1/responses` and `/v1/responses/compact`). It adds:

| Path | Purpose |
|---|---|
| `/__cc_status` | Status of the proxy. Loopback only |
| `/__cc_ready` | Readiness, used by replicas and balancers |
| `/mcp/<workspace>/<server>` | The governed remote MCP gateway (shared mode) |
| `/a2a/<workspace>/<agent>` | The governed agent-to-agent gateway (shared mode) |

## Dashboard (port 8741)

Route groups under `/api/`:

| Group | What it covers |
|---|---|
| `auth` | Sign-in, users, permissions (`GET /api/auth/permissions`) |
| `runs` | The run list, a run, `GET /api/runs/compare` |
| `spans`, `trace` | Steps of a run and the execution trace |
| `quality-ab`, `playground`, `datasets` | A/B tests, the playground and batch runs |
| `connectors` | Connector instances: schema, create, update, turn on or off, Test, dead letters (admin only; 404 while the `connectors` setting is off) |
| `eval`, `judges`, `judge-rules`, `judge-collections` | Evaluation and judges (judge routes answer 404 while the feature flag is off) |
| `governance` | [Enforcement coverage](../guides/enforcement-coverage.md): `/api/governance/coverage` (reads: viewer of the workspace; target change: workspace admin, audited; 404 while the feature is off) |
| `models` | [Model connections](../concepts/model-connections.md): connections, role bindings, the content-free Test, model discovery, explain (workspace admin to change) |
| `extensions` | [Extensions](../concepts/extensions-and-safety.md): schema, install, review, enable per scope, disable, remove, kill, approvals (admin; off until the `extensions` feature is on) |
| `compliance/frameworks`, `compliance/scan`, `compliance/attest`, `compliance/report` | Compliance frameworks: enable per scope, scan, attest a manual control, export JSON, CSV or a printable page (off until the `compliance_frameworks` feature is on; readiness, not certification) |
| `guard`, `rules`, `alerts`, `incidents`, `anomaly` | Guard rules, channels, firings, alerts and the incident detector |
| `settings`, `config`, `privacy` | Instance settings, configuration and `/api/privacy-mode` |
| `connect`, `catalog`, `monitor` | Clients and routing, the catalog and monitoring. The Context catalog page's endpoints (level picker, roll-up, policy locks and exceptions, withhold and retire) are documented route by route in `docs/api/catalog.md` of the repository |
| `account` | The Admin console (API name `account`): organization, departments, workspaces, users, groups, tokens, tools, budgets, cost, audit |
| `w/{workspace}` | Workspace-scoped pages and data in shared mode |
| `runtime` | The embedded SDK control plane (`/api/runtime/*`): signed policy bundles, keys, leases and record upload |
| `telemetry`, `audit` | Governed telemetry export and the audit log |
| `/api/events` | Server-sent events for the live view |
| `actions` | The Action Center: ranked actions with verify target, expected range, pilot status and assets; state, preview, pilot, promote, apply and the example request. Full reference with examples: `docs/api/actions.md` in the repository |

Other endpoints:

| Path | Purpose |
|---|---|
| `POST /oauth/token` | Short-lived tokens for service principals |
| `/api/me/view` | Navigation and landing for the signed-in person (with role views on) |

Workspace tokens (`ccwt_...`) are accepted from clients in `x-api-key`, `Authorization: Bearer` or `X-CC-Token`.
