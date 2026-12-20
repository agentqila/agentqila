# AgentQila

AgentQila, formerly Context Compiler.

**See, govern and evaluate every LLM call your AI agents make.** A Rust core that adds microseconds, not a hop you have to trust.

[![License](https://img.shields.io/badge/license-MIT%20OR%20Apache--2.0-blue)](LICENSE-MIT)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](python/pyproject.toml)
[![Rust](https://img.shields.io/badge/rust-1.89%2B-orange)](Cargo.toml)
[![Status](https://img.shields.io/badge/status-pre--release%200.2.0--alpha.1-yellow)](CHANGELOG.md)

AgentQila sits between your agents and their model providers. It compresses what is safe to compress and truncates
oversized tool output to a token budget (errors, stack frames and the first and last line kept first), scans for
secrets and personal data, applies your rules and budgets, and records every run so you can see what your agents did and
what it cost. No model is called to compress; the optional judges are off by default.

## Quick start

```bash
pip install "agentqila[local]"
aq quickstart
```

Until the first PyPI release, install from a wheel instead: see [docs/releasing.md](docs/releasing.md).

That is the whole setup. `aq quickstart` starts the stack (database, dashboard, proxy), shows **one diff** of every file it
will touch (your Claude Code / Codex settings and a few lines in this project), asks once, sends one request through the proxy
and prints the proof:

```text
governed: yes  mode: observe  run: http://127.0.0.1:8741/runs/<id>
```

It then prints a one-time sign-in link (valid 5 minutes, opens only on this machine) that lands on that run. The default is
**observe only**: nothing is blocked, you see what a rule would have done. `aq quickstart --dry-run` shows the diff and changes
nothing; `aq quickstart --undo` restores every file byte for byte and stops the stack; `aq doctor` checks every link and says
how to fix the one that is not working.

You need Python 3.9+, and your own LLM provider key or a Claude Code / Codex login: AgentQila supplies none. The key your client
sends is forwarded to the provider, and when a request carries none the proxy adds the one in its own environment
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`); it is not stored in the database (see [security](docs/security.md)). `pip install agentqila`
is not published yet: build the wheel once with `python python/build_wheel.py` (see the
[prerequisites](docs-site/docs/getting-started/install.md)). Want to see it with no key and no spend first? `aq demo`.

More: [Quick start](docs-site/docs/getting-started/quick-start.md); `aq status` shows what is running, `aq down` stops it.
For a Python app, `import context_compiler.autowire` is the whole integration (see the modes below).
Wiring LangChain, CrewAI, the OpenAI / Anthropic / Claude Agent SDKs, Codex or any HTTP client, with a runnable demo: [Integrate any framework](docs/integrate-any-framework.md).

## Before and after

On 105 real web pages (6.74 million raw HTML tokens), the Rust core cut input tokens by **68.5%** while keeping
9,396 of 9,397 paragraphs and all 2,942 code blocks exactly. Tokens are counted with `cl100k_base`, raw HTML against the
extracted Markdown.

| Page | Raw HTML tokens | After | Saved |
|---|---:|---:|---:|
| Python docs page | 41,307 | 10,594 | 74.4% |
| MDN table reference | 69,318 | 15,090 | 78.2% |
| Wikipedia, Earth | 574,898 | 105,611 | 81.6% |
| RFC 9110 | 376,166 | 207,650 | 44.8% |

Source: [`benchmarks/html/`](benchmarks/html/README.md) (`summary.json`, reproduction steps included).

**Read this before you quote it.** Most of that saving is removing markup and page chrome; clean prose compresses far
less. On one developer's real Claude Code traffic the proxy saved 0.46% of request bytes
([evidence](docs/evidence/2026-11-04-compression-diagnostic/README.md)), because tool output is not rewritten and tight
text has little to remove. Tool output over its budget (6,000 tokens by default) is **truncated**, not compressed: on a
150 KB tool result that cut is ~84% of the tokens (about 37,500 to 6,000) and drops the lines it does not keep. What
each level does, and what it loses, is in [docs/compression.md](docs/compression.md). AgentQila is as much about seeing and governing traffic as shrinking it. More in the
[FAQ](docs-site/docs/faq.md).

## Three ways to connect

| Mode | What it is | Use it when |
|---|---|---|
| **Proxy** | Your client's base URL points at a local or central proxy (port 8760) | You cannot change the app (Claude Code, Codex), or the owner of the app must be held to the rules |
| **Embedded** | A library in your Python or Node process governs each call and uploads metadata only | The app is yours and a network hop matters. Needs a shared-mode dashboard |
| **Hybrid** | In-app embedded agents plus Claude Code through the proxy, reporting to one dashboard | A team with both. Same workspaces, budgets and rules |

Details: [Choose a mode](docs-site/docs/getting-started/modes.md).

## What it does

**Observe**

- Every run recorded with steps, tokens, cache use, latency and cost, content-free by default
- Pipeline graph of what the proxy did to each request; compare two runs side by side
- OpenTelemetry export, live event stream, incident detector with webhook or Slack alerts

**Evaluate**

- Quality scores for compression, A/B tests of compressed against raw, datasets and batch runs
- Judges, rules and metric collections that score live traffic (off by default, spend capped per day)

**Govern**

- Guard rules in one Rust engine: spend, turns, loop and no-progress limits, model downgrades, blocks
- Workspace budgets with warn or block, tool allow-lists, content moderation
- PII and secret redaction, a vault with audited restore, privacy modes (Standard, Encrypted, Sealed)
- Organization, department, workspace, application, agent hierarchy with roles and single sign-on

**Connect**

- Claude Code and Codex through the proxy; the Anthropic and OpenAI APIs
- Python and Node SDKs; embedded adapters for LangChain and LangGraph, CrewAI, AutoGen, Google ADK, Semantic Kernel,
  OpenAI Agents SDK, Strands, Microsoft Agent Framework, Pydantic AI, LlamaIndex and the Claude Agent SDK
- Governed remote MCP servers and agent-to-agent (A2A) calls, Portkey and LiteLLM gateways, Docker and Postgres

## Documentation

The docs site source is in [`docs-site/`](docs-site/docs/index.md) and builds with MkDocs Material
(`mkdocs build`, see [Contributing](docs-site/docs/contributing.md)).

- Getting started: [install](docs-site/docs/getting-started/install.md), [quick start](docs-site/docs/getting-started/quick-start.md), [first run](docs-site/docs/getting-started/first-run.md)
- [Concepts](docs-site/docs/concepts/hierarchy.md), [guides](docs-site/docs/guides/claude-code.md), [reference](docs-site/docs/reference/settings.md)
- [Security model](docs-site/docs/security/model.md), [troubleshooting](docs-site/docs/troubleshooting.md), [FAQ](docs-site/docs/faq.md)
- [Contributing](CONTRIBUTING.md), [Code of Conduct](CODE_OF_CONDUCT.md), [Security policy](SECURITY.md), [Changelog](CHANGELOG.md)

Licensed under MIT or Apache-2.0, at your option ([MIT](LICENSE-MIT), [Apache-2.0](LICENSE-APACHE)).

---

# Detailed reference

The sections below are the long-form notes for each feature.

## Feature notes

### Compression Engine (Rust)
- **LLVM-inspired 3-stage pipeline** -- Frontend (Jev classifier + parsers), Middle-end (dedup, relevance, summarization), Backend (budget packing)
- **4 optimization levels** -- O0 (passthrough), O1 (whitespace + boilerplate), O2 (semantic), O3 (aggressive + lossy)
- **Jev classifier** -- automatic content-type detection (HTML, JSON, code, prose, logs, CSV, conversation)
- **Lossless compression dictionary** -- 2,046-entry phrase replacement for additional token savings
- **Multi-source compilation** -- `compile_v2` / `compile_hybrid` for combining multiple sources with budget allocation
- **Compilation manifest** -- full audit trail of every transform applied, with per-pass stats

### Safety & Guardrails (Rust-native)
- **PII detection & redaction** -- emails, SSNs, API keys, phone numbers, credit cards
- **Prompt injection blocking** -- pattern-based and heuristic detection of injection attacks
- **Configurable guardrail engine** -- YAML rule definitions, custom patterns, block/warn/log actions
- **Monitoring policy** -- per-source-type rules (compress, scan_pii, guardrails, log_content)
- **Secret scanning** -- API keys, tokens, passwords detected before reaching the LLM

### Python SDK
- **Universal interception** -- `@cc.intercept` decorator for tools, `cc.wrap()` for LLM clients
- **Middleware** -- `install()` one-liner that patches OpenAI/Anthropic clients globally
- **Budget tracking** -- per-category token budgets with overflow strategies (truncate, summarize, drop)
- **Deduplication** -- skip duplicate content across conversation turns
- **Progressive summaries** -- multi-resolution content (full -> summary -> headline)
- **Cache alignment** -- stabilize message prefixes for provider prompt caching
- **Time travel** -- rewind and replay any compression step
- **Context sharing** -- export/import compressed context packages between agents
- **Anomaly detection** -- alert on unusual compression patterns or quality drops
- **Compliance mode** -- cryptographic lossless restore proofs
- **Content lineage** -- track origin and transformations of every piece of context
- **Cost estimation** -- per-model dollar savings calculation
- **A/B testing** -- compare compressed vs raw with quality evaluation
- **MCP server** -- Model Context Protocol integration for tool-based agents

### Node SDK (`sdk/nodejs`, package `context-compiler`)
One native addon (`crates/cc-node`) holds the Rust decisions; each entry point checks the core's contract and fails
closed (a missing or older core is a denial, never a pass):
- `context-compiler/rules` -- the guard rule engine (`cc-rules`)
- `context-compiler/catalog` -- workspace access, tokens, the failure limiter and the tool gate (`cc-catalog`
  contracts 1-3; `CatalogSnapshot.build(...)` returns a Promise, every other call is synchronous)
- `context-compiler/handoff` -- governed handoffs (`loadHandoff`, `HandoffGovernance`; `cc-handoff-gov`)
- `context-compiler/telemetry` -- the governed telemetry export guard (`loadTelemetry`, `ExportGuard`,
  `DecisionTracker`, `loadOrCreateKey`; `cc-telemetry`)

Every conformance case of these crates runs on Rust, Python and Node (`scripts/check_parity.py`).

### Observability
- **Structured telemetry** -- every interception emits packet_id, tokens, ratio, quality, latency, PII count
- **OpenTelemetry export** -- spans and metrics to any OTLP-compatible backend
- **PostgreSQL storage** -- full content store with audit log and retention policies
- **WebSocket real-time events** -- live streaming to the dashboard
- **Human annotations** -- thumbs up/down on span quality
- **Session and user grouping** -- aggregate metrics by session_id or user_id

Client profiles (per-client level, storage and tool-policy settings on one proxy; the proxy still has one upstream per process): [docs/client-profiles.md](docs/client-profiles.md).

Guard rules: [docs/guard-rules.md](docs/guard-rules.md) explains how to write your own rules for the proxy, Python and Node apps, and edge workers.

## Dashboard

A React dashboard ships in the wheel; the `dashboard` extra adds its web stack (`pip install "agentqila[dashboard]"`; `context-compiler` is not published to PyPI yet: build the wheel from source with `python python/build_wheel.py` and install that file (see [Quick start](#quick-start))):

```bash
cc-dashboard --port 8741
```

The dashboard prints a one-time admin password on its first start, refuses to serve a non-loopback address without
`CC_ADMIN_PASSWORD` and `CC_SECRET_KEY`, and the proxy stores no full prompt or reply text unless you ask it to (only a redacted run title and a redacted
preview of up to 200 characters). See
[docs/security.md](docs/security.md). Agent-to-agent context handoffs (signed, policy-checked, audited) are covered in
[docs/governed-handoff.md](docs/governed-handoff.md).

| Page | Description |
|------|-------------|
| **Overview** | Live stats, token savings, quality scores, event stream |
| **Traces** | Span tree with nested LLM/tool calls, collapsible hierarchy |
| **Span Detail** | Per-span budget timeline, message exchange, content preview |
| **Quality** | Completeness, redundancy, structure preservation metrics |
| **Security** | PII detections, guardrail blocks, secret scanning summary |
| **Budget** | Context window chart (stacked area), per-source breakdown, pressure alerts |
| **A/B Tests** | Side-by-side compressed vs raw comparison with quality evaluation |
| **A/B Compare** | Aggregate A/B summary across all tests |
| **Playground** | Interactive compression with dictionary toggle, decompress, A/B mode |
| **Datasets** | Upload test datasets, batch-run compression, compare across levels |
| **Debugger** | Breakpoint conditions, pause/resume/edit compression in flight |
| **Dictionary** | Browse and search the 2,046-entry compression dictionary |
| **Lineage** | Content origin tracking and transformation graph |
| **Compliance** | Lossless restore proofs, audit log viewer |
| **Settings** | Guardrail config, monitoring policy, OTEL config, feature flags |

## Workspaces and tokens

On a shared install (`CC_INSTALL_MODE=shared`, the default off loopback) teams work in **workspaces**. A workspace
has members (users and groups, as `user` or `admin`), the catalogs bound to it (read-write or read-only) and a runs
schema. Its pages live under `/w/<workspace>/` and the top-bar switcher lists your workspaces. Every access decision
is made in Rust (`crates/cc-catalog`); a run, token or workspace you cannot see answers 404, exactly like one that
does not exist. Local mode is unchanged: no switcher, no sign-in, the same URLs.

An existing install moves into one **Default** workspace, bound to every existing catalog, with every existing user
as a member. Users created later are not added to any workspace on their own: an org admin adds them.

**Create a workspace** (org admins): Account console (`/account/workspaces`) > Create workspace, then bind catalogs and
add members. The Account console also holds users, groups, every token, the org settings (unattributed requests,
client provider keys, token lifetimes, the proxy's public URL) and the audit log.

**Connect a client in three steps:**

1. Start the proxy with a database and the provider key: `metrics_dsn` in `cc.config.json` (or `CC_PROXY_DSN`) and
   `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` on the proxy host. Shared mode does not start without a database, or when
   its tool filter or budget book cannot start. Teams never hold provider keys.
2. In your workspace, open Settings > Tokens (`/w/<workspace>/settings/tokens`) > Create token. The token
   (`ccwt_...`) is shown once; it always expires (default and maximum lifetimes are org settings) and acts only in
   that workspace, only while you are an active member. An org admin who is not a member of a workspace cannot hold a token in it.
3. Paste one of the snippets shown with it. They contain the proxy URL and the token, never a provider key:

```text
Claude Code (settings.json)          {"env": {"ANTHROPIC_BASE_URL": "<proxy_url>", "ANTHROPIC_API_KEY": "<token>"}}
Claude Code, subscription login      {"env": {"ANTHROPIC_BASE_URL": "<proxy_url>",
                                              "ANTHROPIC_CUSTOM_HEADERS": "X-CC-Token: <token>"}}
Python (anthropic)                   client = anthropic.Anthropic(base_url="<proxy_url>", api_key="<token>")
Node (@anthropic-ai/sdk)             const client = new Anthropic({ baseURL: "<proxy_url>", apiKey: "<token>" })
```

The proxy reads the token from `x-api-key`, `Authorization: Bearer` or `X-CC-Token`, removes it, injects the provider
key and records the run with its workspace and person (subagents follow their root run). Without a token a shared
proxy answers 401 `credential_required`, unless an org admin sets unattributed requests to `flag`. Revoking a token,
removing a member, disabling a user or archiving a workspace stops the next request on every proxy replica; when the
proxy cannot check a token (database down, no usable cache) it answers 503 and forwards nothing. Codes and limits:
[docs/security.md](docs/security.md).

**See the isolation for yourself:** with a throwaway Postgres (never `ccdb`; the demo creates and drops its own
scratch database), run

```bash
docker run -d --rm --name cc-c3-pg -e POSTGRES_PASSWORD=cc_throwaway -p 55441:5432 postgres:16-alpine
export CC_TEST_POSTGRES_DSN=postgresql://postgres:cc_throwaway@localhost:55441/postgres
python demo/c3/workspace_isolation.py     # or --base-dsn postgresql://user:pw@host:5432/postgres
```

It sets up Finance and Support workspaces with two users each, makes 3 runs per user through the proxy over a fake
upstream (no provider is called), then checks every workspace-scoped route for each user: 0 rows of the other team,
and a foreign run, token or workspace id answers like a missing one. It ends with `PASS: workspaces are isolated`
(exit code 0) or exit code 1.

### Projects and conversations

In shared mode every request made with a workspace token runs inside a **project** of that workspace. Without a
header it is your **personal project** (created on first use, visible only to you; org admins do not see into it). The first listing or request that needs it creates it, so even a GET writes one row.
To work in a team project, send its id; to group requests into a conversation, send any id of up to 64 characters
from `A-Z a-z 0-9 _ . : -`:

    X-CC-Project: prj_…
    X-CC-Conversation: ticket-4711

Claude Code: add them to `ANTHROPIC_CUSTOM_HEADERS` next to `X-CC-Token`. The proxy checks the project in the Rust
core: you must be able to enter it (a member, or a workspace admin), it must be active, and it must belong to the
workspace of your token. A team project's catalog bindings are decided by `prj_decide` (available in the API), but
they are not yet applied to request-time catalog reads or the tool gate; that is a later slice. The proxy removes both headers before forwarding, and records the run's project and
conversation (ids only, table `cc_run_projects`). Workspace admins create team projects and manage their members and
catalogs with `/api/w/{workspace}/projects`.

### Exploring the catalog

The explorer (Catalog in local mode, `/catalog`; Explore in a workspace, `/w/<workspace>/explore`) shows what your
team can use and where it is registered. Every list and access label in it is Rust's answer; you see only the
catalogs bound to the workspace and, inside them, what your grants allow.

- **Tree** (left): the organization, its catalogs and their schemas; expanding a schema loads its assets. Catalogs
  start collapsed except the path to the open page. Type in the filter box to narrow the loaded names (a match keeps
  its parents open); keys: Up / Down, Right expands, Left collapses or goes to the parent, Enter opens, Home / End.
  "(path only)" marks a node you see only on the way to one you were granted; `read only` marks a catalog bound
  read-only to this workspace.
- **Search** ("Search all assets", or Enter in the filter box): asset names and descriptions in every schema you can
  read (at least 2 characters, optional kind filter, up to 50 hits); a hit opens the asset page.
- **Pages and tabs** (the tab is the last URL segment, so a link opens the same tab):

| Page | Tabs |
|---|---|
| Organization | Catalogs: each catalog's schemas, assets, runs, spend this month and your access ("Create catalog" for org admins; in a workspace it is bound to it) |
| Catalog | Schemas (same columns); Overview (summary tiles); Permissions |
| Schema | Assets: name, kind, description, created, and in a workspace the Tool access verdict for tools and MCP servers ("Register asset" for org admins); Overview (runs, spend, budget, assets by kind); Permissions |
| Asset | Overview: kind, description, schema, who registered it and when, your access and why, what a tool governs and its verdict for you; Usage (tools and MCP servers in a workspace): 7-day counts; Permissions: the schema's grants, since an asset takes its schema's access |

Permissions lists every grant on the node and its ancestors and where each is held; it appears only with `manage`
on the node, and grants and revokes stay with org admins. A node you may only browse shows that it exists, without
tabs; an asset you cannot read answers "Not found, or not visible to you", the same as a missing one. Assets have no
versions yet (R5).

### Governing tools

In shared mode the proxy decides which tools a request may offer the model, per workspace and person. Local mode is
unchanged (no gate is built).

**Register a tool** (org admins): Account console > Tools (`/account/tools`) > Register tool, pick a schema and give

- kind `tool` and the tool's exact name as the model sees it (`refund_payment`; `A-Z a-z 0-9 _ . : -`, up to 128
  characters, case-sensitive), or
- kind `mcp_server` and the server name as it appears in Claude Code tool names (`github` governs every
  `mcp__github__*` tool, unless that exact name is also registered as a `tool`).

API: `POST /api/account/tools` `{namespace_id, kind, name, description}`; `DELETE /api/account/tools/<asset_id>`.

**Grant it:** a registered tool is usable by whoever has `read` on its schema (or an ancestor) in a workspace bound to
its catalog: Account console > Catalogs > grants. To give different people different tools, register them in
different schemas.

**Policy:** Account > Tools > Policy. `allow` (default): unregistered tools pass and are counted, and the Access tab
lists the most-seen ones with a "Register" action. `withhold`: the registry becomes an allow-list.

**What a client sees:**

| Situation | Client sees |
|---|---|
| Every tool permitted, or nothing registered and policy `allow` | the same bytes as without AgentQila |
| Some tools not permitted | a normal reply; the provider never received those tool definitions |
| The model calls a tool that is not permitted (a tool the request never declared, too) | a text notice in place of the call, and a stop reason that ends the turn |
| `tool_choice` forces a tool that is not permitted | 403 `tool_not_permitted`; nothing is forwarded |
| The proxy cannot check the policy or the reply | 503 `tool_policy_unavailable` / 502 `tool_gate_error`; nothing is forwarded |

Each member sees their verdicts on the workspace's Tools page (`/w/<workspace>/tools`) with 7-day withheld counts; the
Run page shows `tool_filter` and `tool_withhold` steps. Registering, unregistering, a revoke or lowered grant and the
policy switching to `withhold` take effect on the next request on every proxy replica once the write answers
`pending: 0`. Every refusal code and limit: [docs/security.md](docs/security.md#tool-filtering-shared-mode).

**See it for yourself** (same throwaway Postgres as above):

```bash
python demo/c3/tool_filtering.py     # or --base-dsn postgresql://user:pw@host:5432/postgres
```

Finance and Support, each with a member and a token; `refund_payment` registered for Finance, the MCP server `github`
for Support, `get_weather` unregistered. Over two proxy replicas and a fake upstream, Anthropic and OpenAI Chat,
streamed and not, it checks that each team's provider request carries only its tools, that a model call to a
withheld tool reaches the client only as a notice, that a forced withheld tool is refused, that the `withhold` policy
and a grant revoke hold on both replicas, and that every decision row is content-free. It ends with
`PASS: tools are governed` (exit code 0) or exit code 1.

### Cost and budgets

In shared mode an org admin sees what every workspace spends and can give each workspace a monthly budget in US
dollars. Every budget decision (the period, the price of a reply, warn or block, staleness, the forecast) is made in
Rust (`cc-rules`, `budget.rs`); the proxy and the dashboard only carry it out. Local mode is unchanged: no budget
step, no sync thread, no Cost page.

**See the spend:** Account console > Cost (`/account/cost`). The Overview tab shows, for this month or the last 7, 30
or 90 days, each workspace's spend, budget use with a badge (`ok`, `warning`, `exceeded`, `blocked`), forecast,
provider cache savings and AQ compression savings (kept apart, never added into one claim), requests and blocked
requests, plus an unattributed row and a daily chart. Open a workspace for its spend by person, by model and by day,
and the ledger vs usage reconciliation. Every member sees their workspace's budget on its Overview (Budget tile).

**Set a budget** (org admins): Account > Cost > Budgets > Set budget, or
`PUT /api/account/budgets/<workspace_id>` with `{"limit_usd": "500.00", "warn_pct": 80, "enforce": "warn"}`
(`DELETE` removes it). The period is the UTC calendar month and starts at $0 on the 1st. A new budget warns
(`enforce: "warn"`); `"block"` is opt-in. Changes reach every proxy replica within about 2 s; every change is in the
audit log. Workspace admins and members see their budget read-only.

**What the client sees:**

| Situation | Client sees |
|---|---|
| No budget, or below `warn_pct` | the same bytes as without budgets |
| At `warn_pct`, or past the limit with `warn` | the same bytes; one warning per replica per month (Guard event, live toast, Overview tile) |
| Limit reached with `block` | 400 `invalid_request_error`, code `budget_exhausted`, `x-should-retry: false`, a message naming the workspace, the amounts, the reset time and who can raise it (Anthropic and OpenAI shapes); nothing is forwarded, so Claude Code stops instead of retrying |
| `count_tokens` | never refused, never charged |

A reply already streaming when the limit is reached completes and is charged; the next request is refused. A
blocking budget can be overshot by the cost of requests already in flight plus the other replicas' traffic since
their last flush: about 2 s of it on a fast database (1.8 s plus each replica's tick), and more for a replica whose
flushes keep failing, since the others admit without its unflushed spend (it still counts it itself; see
[Known limits](docs/security.md#known-limits)). Raising the limit above the spend unblocks within about 2 s.

**The fail switch** (Account > Cost > Settings, `PUT /api/account/cost-settings` `{"cost_rules_fail": ...}`): when a
replica cannot read the shared counters for more than 5 s, `open` (the default) forwards the request and records
`budget_unknown`; `closed` answers 503 `budget_unavailable` (`Retry-After: 5`). In both modes a workspace already known
to have reached a blocking limit stays blocked for the rest of the month. Codes, records and limits:
[docs/security.md](docs/security.md#workspace-budgets-shared-mode).

### Run the R2 pilot demo

The closing demo of R2: several teams, budgets, governed tools and measured savings on one install (same throwaway
Postgres as above; no provider is called):

```bash
python demo/c3/pilot.py     # or --base-dsn postgresql://user:pw@host:5432/postgres; --keep to walk through it
```

Finance, Support and Research, two members each, on two proxy replicas over a fake upstream with fixed usage.
`refund_payment` is granted to Finance only; Support has a $0.50 `block` budget, Finance $50 `warn`, Research none.
It checks that each member sees only its workspace's runs, that Support's requests reach the provider without
`refund_payment`, that Support is warned once per replica at $0.40 and refused by both replicas within 2 s of $0.50
(overshoot within the bound) while the others keep working, that raising the budget lets Support through again, that
each workspace's spend, cache savings and compression savings on Account > Cost equal their sources and the ledger
reconciles with usage, and that no budget, trace or tool record holds request content. It prints a summary table per
workspace and ends with `PASS: R2 pilot ready` (exit code 0) or exit code 1. `--keep` leaves the database, both proxies
and a dashboard running until Ctrl-C. What R2 has and lacks for a pilot: docs/pilot-readiness.md.

## Single sign-on and provisioning

Shared installs can sign people in with Microsoft Entra, Okta or Google (OpenID Connect), provision users and groups
over SCIM, map provider groups to workspace and organization roles, issue short-lived tokens to service principals
(`POST /oauth/token`), and sign developers in from a terminal with `agentqila login --dashboard https://...`.
A break-glass admin keeps password access when the provider is down. Step-by-step Entra setup, the rules, and the
checks to run against a real tenant are in [docs/identity.md](docs/identity.md).

## Connectors: mirror Databricks Unity Catalog

A shared install can mirror a Databricks Unity Catalog metastore into a read-only catalog: schemas, tables, views,
volumes, functions and registered models with their owners, comments, tags (as labels) and the grants of principals
that match by identity-provider object id. The mirror is read-only toward Databricks and never grants more than
Databricks does (`browse` and `read` only); a failed sync keeps the last mirror and marks the connector stale. The
schema-level `browse` shows a schema; a per-object `read` (asset-scoped grant) opens exactly that object and names
its schema, never the rest of it. Mirrored functions are never LLM tools. Service
principal setup, the privilege mapping, Entra provisioning and the checks to run against a real workspace are in
[docs/connectors.md](docs/connectors.md).

## MCP gateway: governed remote MCP servers

A shared install can put a **remote MCP server** (Streamable HTTP) behind the proxy. Agents connect to
`https://<proxy>/mcp/<workspace id>/<server>` with their workspace token or a service principal's access token; the
proxy lists and forwards only the tools the same grants as for LLM tool calls allow (`mcp__<server>__<tool>`), holds
the server's credential as a reference (the agent never has it, and the AQ token never reaches the server), and
**quarantines the server on every replica when a tool definition or its instructions change**, until an org admin
approves the new definitions. Resources and prompts are available only when the whole server is allowed; a server can
never ask the client's model or user for anything. Decisions are recorded content-free next to the tool decisions.
Org admins register servers in Account console > Tools > MCP gateway; members find the URL and the `claude mcp add`
command on the workspace's Tools page. Servers on an internal network and stdio servers are not supported yet.
Client setup, approval, the detection window and every limit are in [docs/mcp-gateway.md](docs/mcp-gateway.md); try it
with `python demo/c3/mcp_permissions.py` (ends with `PASS: MCP tools are governed`).

## A2A gateway: governed agent-to-agent calls

A shared install can put a **remote A2A agent** (A2A 1.0, JSON-RPC over HTTP with SSE) behind the proxy. Callers
connect to `https://<proxy>/a2a/<workspace id>/<agent>` with a AQ credential and read a card republished with the
gateway as its only endpoint, signed by the install. Every link of the caller's delegation chain (the person and each
agent acting for them) must hold `read` on the agent's asset; depth is capped and cycles are refused. AQ carries the
chain from hop to hop in a ticket bound to the next agent's own credential, so that agent's own LLM, MCP and A2A calls
are decided for the person behind it. Messages and artifacts pass the secret guard and moderation in both directions,
and sealed handoff packages are imported and redacted at the gateway, or blocked for an agent without access to their
namespace. Tasks have message, byte, time and spend budgets, and their ids are the gateway's. A changed card
**quarantines the agent on every replica** until it is approved again. Push notifications go through a AQ relay that
never connects to a non-public address, and records hold ids only. Org admins register agents in Account console >
Agents > A2A gateway; members find the URL and client snippets on the workspace's Agents page. Setup, delegation, push,
settings and every limit are in [docs/a2a-gateway.md](docs/a2a-gateway.md). Tested against a fake agent only; demo 2
is still to come.

## Gateways: Portkey and LiteLLM

A shared install works with a [LiteLLM](https://docs.litellm.ai) proxy or a [Portkey](https://portkey.ai) gateway in both
directions. **AQ in front of the gateway:** the proxy decides (identity, tool filter, budget, guard), then forwards to the
gateway with the organization's gateway key (a virtual key per workspace if you like) from a secret reference; a AQ token
or AQ's provider key never reaches the gateway, and a request no AQ token identified is refused. **AQ behind the
gateway:** the gateway calls AQ as its provider with a `gateway_key`, and the person behind the call is proven by their own
AQ token or by an HMAC assertion from AQ's LiteLLM hook; there is no unsigned user header, and access is the intersection of
the person and the gateway. A relay (AQ → gateway → AQ) is charged once. A reconciliation job compares AQ's cost with each
gateway's own log every 15 minutes and says `ok` within 1% or `drift` with the reason per request (Account console >
Cost > Reconciliation); gateway budgets and AQ budgets stay independent. Registration, the config snippets, the identity
modes and what each trusts, replay limits, and every limit are in [docs/gateways.md](docs/gateways.md); try it with
`python demo/c3/gateway_integration.py` (ends with `PASS: gateway integration`). Verified against fakes of the two gateways,
not against real ones.

## Restarting the proxy without losing the provider cache

The proxy saves how it compressed each item (a level and sentence positions, as keyed digests; never prompt text), so
after a restart it sends the same bytes and the provider's prompt cache keeps working. On by default (local mode: a
folder under `~/.context-compiler/checkpoint/`; shared mode: the proxy's database, with `CC_CHECKPOINT_KEY` set on every
replica); `CC_PROXY_CHECKPOINT=0` turns it off. A crash loses at most about the last second. Check it with
`agentqila checkpoint status` or `/__cc_status` > `checkpoint`. How it works, its limits and the measured result:
[docs/cache-recovery.md](docs/cache-recovery.md).

## Embedded SDK: governance inside your application

Instead of routing an application through the proxy, a shared install can let it run the same request-path decisions in
its own process. The application wraps its `anthropic` or `openai` client (`Runtime.from_env()`, `rt.wrap(client)`, and
`rt.acting_as(user_token=...)` to act for a person; Python and Node). A signed policy bundle from the dashboard carries
only that caller's facts; a 15-second poll carries revocations; a budget is a short signed lease the server charges once;
the records it uploads are content-free. Nothing is ever sent to the provider ungoverned in shared mode: no valid bundle
means a refusal. It is **off by default**: an org admin turns it on per workspace (Account > Workspaces > Runtime).
**The application holds its own provider key, so it can bypass the SDK: to enforce rules against the application's owner,
use the proxy and give the application no key.** When to choose which, setup, failure behaviour, leases, what is uploaded
and every limit are in [docs/embedded-sdk.md](docs/embedded-sdk.md); try it with `python demo/c3/embedded_sdk.py` (ends
with `PASS: embedded SDK`).

Which one to run, where to put the proxy, what each agent framework needs and what only the proxy does today:
[docs/where-to-run.md](docs/where-to-run.md). Check an install with `agentqila doctor`.

To pause live requests at breakpoints (debug mode, off by default, switched on only by starting the proxy with
`CC_PROXY_DEBUG=1`), see [docs/debugging.md](docs/debugging.md) or **Debug setup** in the console menu.

## Benchmarks

The measured numbers, their source and the caveats are in [Before and after](#before-and-after) at the top of this
file; the scripts and results are in [`benchmarks/html/`](benchmarks/html/README.md). An older table that stood here
gave figures with no reproducible source and has been removed.

## Configuration

### Optimization Levels

| Level | Text (prompts, messages) | Tool output |
|-------|------------------------|-------------|
| O0 | Passthrough (no compression) | Kept whole (lossless JSON re-encoding only) |
| O1 | Whitespace normalization, boilerplate removal | Noise collapse; over 6,000 tokens **truncated** to the budget |
| O2 (default) | Semantic compression, dedup, relevance scoring | O1 plus folds of large code, tables, JSON records, documents |
| O3 | Aggressive lossy compression | O2 with half the tool budget |

Truncation keeps errors, their stack frames, warnings and the first and last line before other lines. See
[docs/compression.md](docs/compression.md).

### Stale-result truncation (off by default)

`CC_STALE_TRUNCATE=off|shadow|on` (default `off`). Cuts OLD tool results and old Write/Edit tool inputs over 2 KB to a
short marker (tool, id, size, hash, first and last 200 bytes, how to re-fetch), but only when the provider cache is
already cold; a cut in a warm cache would re-write everything after it at 1.25x instead of reading it at 0.1x, which is
why it is off by default. `shadow` records what it would cut and changes nothing. Anthropic Messages only (OpenAI chat
is not covered yet). A risk (cache state unknown, unpriced model, per-request or monthly extra-cost cap, failed
invariant) forwards the request unchanged and records why (`CC_STALE_TRUNCATE_ON_RISK=warn`, default) or answers 422
`stale_truncate_risk` (`block`; never in shadow). Caps: `CC_STALE_TRUNCATE_MAX_EXTRA_USD` (default 0.05 per request,
`0` = none), `CC_STALE_TRUNCATE_MONTH_EXTRA_USD` (running monthly estimate; alert at 80% and at the cap). Tunables:
`CC_STALE_TRUNCATE_THRESHOLD` (2048), `_KEEP` (200), `_RECENT_TURNS` (4), `_HORIZON` (10). Quality is checked offline
on synthetic tasks only; a real-model run is required before enabling `on`. Plan:
`docs/superpowers/plans/2026-11-04-stale-result-truncation.md`.

### Model Tiers & Context Windows

Budget tracking supports model profiles with different context limits:

```python
cc = ContextInterceptor(
    level="O2",
    model="gpt-4o",          # auto-selects 128K context window
    budget_strategy="summarize",  # overflow strategy: truncate | summarize | drop
)
```

### Feature Flags

Enable optional features via the interceptor or YAML config:

```python
cc = ContextInterceptor(
    level="O2",
    safety=True,              # PII scanning
    guardrails=True,          # prompt injection detection
    dedup=True,               # cross-turn deduplication
    cache_align=True,         # prefix caching optimization
    compression_dict=True,    # lossless phrase replacement
    ab_mode=True,             # A/B testing
    compliance_mode=True,     # lossless restore proofs
    lineage=True,             # content origin tracking
)
```

### Monitoring Policy (YAML)

```yaml
sources:
  user_message:
    compress: false
    scan_pii: true
    guardrails: true
  tool:
    compress: true
    min_tokens: 50
    scan_pii: true
    guardrails: true
    log_content: true
  llm_response:
    compress: false
    scan_pii: true
    guardrails: true
```

## Architecture

```
Agent Runtime
+--------------------------------------------------+
|  User Input -----+                               |
|  Tool Result ----+     +------------------+      |
|  MCP Response ---+---->| AGENTQILA |      |
|  RAG Chunks -----+     | * Compress       |      |
|  System Prompt --+     | * PII Scan       |      |
|  Memory ---------+     | * Guardrails     |      |
|                        | * Log Metrics    |      |
|                        +--------+---------+      |
|                                 |                |
|                        +--------v---------+      |
|                        |     LLM Call     |      |
|                        +--------+---------+      |
|                                 |                |
|                        +--------v---------+      |
|                        | AGENTQILA |      |
|                        | * Evaluate       |      |
|                        | * Scan Outbound  |      |
|                        +-----------------+       |
+--------------------------------------------------+
                         |
                    PostgreSQL --> Dashboard
```

**Rust core** (44 workspace crates under `crates/`; the compression pipeline ones are):
- `cc-jev` -- content classifier (hybrid regex + neural)
- `cc-frontend` -- HTML, JSON, code, CSV, log, conversation parsers
- `cc-hir` -- semantic tree representation
- `cc-middleend` -- dedup, relevance, summarization, prose/structured compaction
- `cc-mir` / `cc-lir` -- intermediate representations and lowering
- `cc-backend` -- budget packing, linearization, formatting
- `cc-safety` -- PII scanner, guardrail engine, monitoring policy
- `cc-observe` -- telemetry entities, ROUGE scoring, inline metrics
- `cc-budget` -- allocation, overflow, LLM profiles
- `cc-algebra` -- query optimization, AST folding
- `cc-store` -- segment store, windowing, TOON/TSV renderers
- `cc-manifest` -- compilation audit trail
- `cc-compiler` -- pipeline orchestration, caching
- `cc-python` -- PyO3 bindings

**Python SDK** -- package `context-compiler` (not on PyPI yet; build from source, see [Installation](#installation))
- Layer 1: Core Rust bindings (`_core`)
- Layer 2: Utility helpers (compress_messages, compress_files, compress_rag)
- Layer 3: Middleware, Interceptor, MCP server

**React Dashboard** -- real-time monitoring UI

## Installation

**Not published to PyPI yet; build from source.** The `pip install agentqila` commands below describe the
package and its extras, but they only work once you have built the wheel yourself: run
`python python/build_wheel.py` in a clone (see the [prerequisites](docs-site/docs/getting-started/install.md)), then
replace `context-compiler` in each command with the path of the wheel it writes, for example
`pip install "path/to/context_compiler-<version>-<tags>.whl[postgres]"`.

```bash
# Core (after building the wheel; not on PyPI yet)
pip install agentqila

# With extras
pip install agentqila[openai]        # OpenAI adapter
pip install agentqila[anthropic]     # Anthropic adapter
pip install agentqila[postgres]      # PostgreSQL metrics
pip install agentqila[dashboard]     # Real-time dashboard
pip install agentqila[all]           # Everything
```

## Docker Quick Start

```bash
git clone https://github.com/agentqila/agentqila
cd agentqila
export OPENAI_API_KEY=sk-...  # or ANTHROPIC_API_KEY

docker compose up

# Demo:      http://localhost:8000
# Dashboard: http://localhost:8741
```

## License

Dual-licensed under [MIT](LICENSE-MIT) and [Apache 2.0](LICENSE-APACHE).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and guidelines.

**CI and releases.** `.github/workflows/ci.yml` runs every suite on each push and pull request: version drift and
Python / Node parity, Rust clippy and tests, the Python suite with Postgres and browser tests plus the C3 demos, the
Node addon and WASM conformance runs, and the dashboard with its committed bundle. `.github/workflows/release.yml`
runs on a `v*` tag: it checks the tag equals the application version (`scripts/check_versions.py`), runs the CI
workflow, then builds wheels (Linux, macOS, Windows), the sdist, the dashboard bundle, SBOMs and `SHA256SUMS`. Open
risk before the first tag: the macOS and Windows wheel jobs use `--find-interpreter`, so they build for whichever
interpreters the runner has, including versions CI never tests (CI runs the suite on Python 3.13 only).
