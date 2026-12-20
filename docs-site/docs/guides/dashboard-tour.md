# Dashboard tour

The dashboard (port 8741) is a React app served by `cc-dashboard`. There is a Classic interface, which is always
available, and an optional Modern interface (`CC_MODERN_UI`, off by default; each person can switch). Page names below
are the Classic ones.

## Overview

Live totals: requests, tokens, savings, quality and an event stream. Start here to see whether traffic is flowing.

## Runs

The list of [runs](../concepts/runs.md), with filters for client, workspace, status and time. Open a run to see its steps,
the decisions made on it, usage and cost. Content is shown only if you stored it and your role may read it.

## Compare runs

**Runs > Compare** puts two runs side by side. The numbers, the deltas, which side is better, the alignment of stages
and steps, and a text diff (when content is stored) are computed in the Rust core; the page only picks the runs. The two
run ids are kept in the address (`?a=&b=`), so a comparison can be shared as a link.

## Pipeline graph

The request path from the client through the pipeline to the provider, and the response path back. Each edge's width is
how often that stage ran; its glow is how often it acted. It answers "which stage changed my request?" at a glance.

## Quality

Whether compression kept what mattered: completeness, redundancy and structure preservation, as radar and trend charts.
Quality scores are heuristics about retained content, not proof of answer correctness.

## Safety

The rule builder for [guard rules](../concepts/guard-rules.md): pick a template, choose metrics and actions from
dropdowns, read the plain-words summary, and preview the last 7 days against recorded traffic. Tabs for channels and
firings show where notifications go and what fired.

## Security

PII detections, guardrail blocks and secret-scan summaries.

## Budget and cost

Context window use per source in local mode. In shared mode, **Admin console > Organization > Cost and budgets** shows each workspace's spend against its
[budget](../concepts/budgets.md).

## Connect

The sidebar group is called **Build** (what is wired in). Its **Connect** row is one expandable menu (the Connect page itself, whose Sources, Routing and Playground are tabs of that page, not sidebar rows) over Applications, Explore, Agents (workspace), Tools (workspace; only when Explore is not shown) and Projects. **Compare runs** is a tab of Runs (it has no sidebar row; Ctrl+K and `/runs/compare` still open it), **Debug** is the one child of Runs (held requests and step through are views of runs), and the workspace **Control tower** sits in the Admin area under Organization (Classic: the Admin group); all old URLs still work. **Connect** sets up a client; **Applications** are the wired software systems (embedded, proxy or hybrid) and the unit
that cost and runs are attributed to; **Explore** browses Organization > Catalog > Namespace > Asset, and its **Tools and MCP servers**
link opens the tool directory (tool and MCP-server assets) with who may use each, the MCP gateway and what was withheld (the page at
`/tools`, still open by URL and in search; tool allow and block decisions stay under Safety); **Agents** lists the A2A agents; **Projects**
(shared mode) groups runs and decides which members and catalogs a project uses.

## Workspace settings

The settings of the workspace you are in: general details, members, catalogs, tokens and evaluation. In a local
install with no workspaces it is the page for the one implicit workspace: connection status, the API key and the
guardrail configuration. Everyone who can see a workspace can open it by its address or with Ctrl+K; the install-wide
settings are in the Admin console below.

In Modern the workspace settings live **inside Admin**, and Admin shows what your role can use: a **workspace admin**
sees one **Admin** entry with only the **Workspace** section (General, Members, Workspace catalogs, Workspace tokens,
Workspace evaluation) for the workspace you are in; an **organization admin** sees that Workspace section first and the
console groups below it; members and viewers have no Admin entry. The small gear on the workspace card at the top of
the sidebar opens the Workspace section. Addresses (`/w/<workspace>/settings`, `/settings`) and the server's checks are
unchanged: only the navigation moved.

## Admin console

One console for everything that sets up and governs the install. It is the **Admin** tab in Classic and the **Admin
console** row in Modern, and it opens on a home page that lists every page by task. Each page carries a scope tag:
**Organization**, **Instance**, **Workspace** or **Personal** (only you).

| Group | Pages | What you do there |
|---|---|---|
| Get started | Get started | Follow the setup checklist (a single row above the groups) |
| People and access | Identity, Users, Groups, Roles, Grants, Tokens, Access reviews (a plain local install: Users, Grants) | Connect single sign-on, decide who can sign in and what they may do, and review it |
| Organization | Setup, Departments, Workspaces, Catalog settings (the organization Tree is the group's own link; Control tower and Cost and budgets open from its tabs; a plain local install: Namespaces, Budgets) | Shape the organization and watch what it spends |
| Connections | Model connections, Connectors, Integrations, Gateways | Connect the models, data sources, alert destinations and gateways this organization uses |
| Directories and policy | Agents, Tools, Capabilities, Namespaces, Budgets | See what is listed in the organization and the policy that governs it |
| Platform settings | Incident detector, Instance settings (Configuration, Evaluation settings, Telemetry export, Telemetry schema, My telemetry, Content privacy and Re-identification as tabs), Features, Extensions, Debug setup | Set how this install behaves. Configuration is the [instance settings](../reference/settings.md) |
| Security, data and compliance | Agentic security posture, Compliance frameworks, Organization audit, Admin activity, Data plane, Reconciliation, Dictionary | Check agent risks, enable compliance frameworks, read the audit trail, see where data is stored |

### One word per thing, one row per page

- **Catalogs** are the Organization > Catalog > Namespace > Asset level (the Admin page that was called Collections). The judges' **Collections** (named sets of judges and metrics, under Quality) keep their name.
- **Data connectors** are inbound mirrors of outside data (the Admin page that was called Connectors); **Integrations** is the whole area of things you plug in; **Connect** is how you onboard an agent.
- **CapMesh registry** is the Admin page for the external capability sync (it was called Capabilities; its address `/account/capabilities` is unchanged, and `/account/capmesh` also opens it). **Feature switches** (the Features page, the `capabilities` CLI commands) say what is on or off. **Permissions** are what a role may do. The word "Registry" alone is not used: it is the Tool directory, the Agent directory, the Approval queue, a Catalog or the CapMesh registry.
- A page that exists for the workspace you are in and for the whole organization carries its scope: **Actions** (the workspace roll-up, formerly Control tower (workspace)) and **Control tower** (the organization), **Agents (workspace)** and **Agents (organization)**, **Tools (workspace)** and **Tools (organization)**; Cost and Audit already differ in name (Cost and savings / Cost and budgets, Audit / Organization audit). The Admin console's home page is **Admin home**; the two comparisons are **Compare runs** (two runs side by side) and **Compare evaluated runs** (Quality).
- The sidebar has one row per page. The tabs inside a page (Runs: Heatmap, Topology; Quality: Results, Checks; Cost: Savings, Limits, and so on) are drawn by the page, not repeated as sidebar rows; Ctrl+K (the palette) still finds every tab. Classic's top strip lists areas only (Dashboard, Admin): Explore, the old Catalog area, is a row of the Dashboard sidebar and `/catalog` still opens it.

### Model connections

**Admin console > Connections > Model connections** (scope: workspace; a shared or workspace-shell install, not the plain single-user app). It is the one page for the models the product uses. Top to bottom:

1. **Model roles.** One card for each of the six jobs: Upstream, Judge, Compressor, Classifier, Router, Embedder. A card shows the **model in force today**, the setting that decided it, its data class, what it may be sent, a cost line, what happens if it fails, a status (*In force*, *Content not allowed*, *Not bound*), a **Recommended** badge when the core recommends the choice, and **Explain**, which says all of that in plain words. The cost line is worked out from the model's price and the traffic you type in the box above the cards (an assumption you set, not measured traffic); an unknown price is shown as unknown.
2. **Model connections.** The connections you added, each with a **Test** button. The test sends one synthetic word and shows only *Works* or *Did not work* with the reason in words and a speed band; it never shows a reply or a key.
3. **Add a model connection.** Three doors: *Local small model (Ollama)*, *Hosted API (bring your key)* and *My own endpoint (OpenAI-compatible)*. The local door can look for models on this machine (one fixed address, nothing is scanned). The credential field takes a **reference** (`env:NAME` or `file:/path`); pasting a key is refused and the page shows the core's reason. Data class and content allowed are dropdowns, and the lists they offer come from the server.
4. **Bind a role to a model.** Choose a role, a connection and a model, then **Check what would happen**: nothing is written, and a refusal says why (for example a third-party model receives no content unless its connection allows it). Then **Store this binding**, optionally with a daily spend cap and a fallback.
5. **Is a small model worth it?** Two helpers: the cost of a model at your traffic, and the verdict *keep*, *not worth it on your traffic* or *not enough information* for a small model on the Compressor role.

Read the two labels carefully. **In force today** is what each role really uses now: it is read from the settings that already decide (the evaluation judge, the prompt clarity model, `CC_UPSTREAM`), and those settings still win. **Stored** is a binding you recorded here; it applies when roles are switched on, which is coming, and the judges, the proxy and the compressor do not follow it yet. The page says this on every card that has a stored binding. See [Model connections](../concepts/model-connections.md).

Only administrators see the console (a delegated department administrator sees the pages they administer). The same
pages exist in every mode; a local install lists the ones that apply to it. The old addresses still work, for example
`/settings/privacy` opens Content privacy.

## Connect

Registered applications, client routing and upstreams, and how to connect Claude Code, Codex, MCP servers and agents.

## Also in the dashboard

Playground (try compression interactively), Datasets (batch-run compression across levels), A/B tests, Debugger
(breakpoints on live requests, a proxy start-up setting that is off by default), Lineage, Compliance and an audit log.

## Behind feature flags

- [Judges and rules](judges-and-rules.md): off by default; spends model money within caps.
- [Roles](roles.md): role-based views, off by default.
