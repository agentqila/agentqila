# How it fits together

AgentQila is a handful of parts that hand work to each other. The **Admin console home** (Admin in the sidebar) has a
**How it fits together** guide: the recommended order of setup, what each step unlocks, and for each page what it needs
first and what it feeds, with a small diagram and a done or not done state where this install can tell. The order and the
links come from the Rust core (`cc-policy::admin_flow`); you see only the pages your role can open.

The separate **System map** page was removed (its old URL opens the Overview). The layers below are kept as a description of
how the parts relate. The state behind them is computed by the Rust core from the same state the rest of the product uses
(the [Feature Map](../reference/features.md), the proxy's status, your applications, your connectors, your model roles). A
part whose state could not be read is shown as **Unknown**, never as fine.

## The six layers

Read it left to right. On a narrow screen the layers stack from top to bottom.

| Layer | The question it answers | What is in it |
|---|---|---|
| **Sources** | Who sends requests? | Applications and agents (by how they connect: proxy, embedded or hybrid), coding clients such as Claude Code and Codex, upstream gateways (MCP and agent-to-agent) |
| **Enforce** | What runs before a request leaves? | The proxy, the embedded runtime, guards (secrets, personal data, guardrails), budgets, compression, and the model roles in force (upstream, judge, compressor, classifier) |
| **Record** | What is kept about it? | Runs, traces and cost, trust labels, the audit record, and content capture (off unless you turn it on) |
| **Review** | How is it judged and watched? | Evaluation and judges, incidents, governance (workspaces), and enforcement coverage |
| **Integrate** | Where is it sent on? | Connectors with their health (telemetry, alerts, audit and SIEM sinks), identity, telemetry export |
| **Extend** | What else can be switched on? | The feature map (how many features are on), and extensions when any are installed |

Each part shows a status in words: **On**, **Off**, **Idle** (on, but nothing is using it), **Unknown** (could not be read),
**Degraded** (working, with a problem such as a bypass or dropped deliveries) or **Problem** (for example, the proxy does
not answer). When a part is not on, it says why in plain words (the same "why disabled" text as the Features page: turned
off in settings, switched off by an administrator, needs another feature first, needs a shared install) and links to the
page that changes it.

## What flows between layers

Every arrow says what crosses it and under which [privacy mode](privacy-modes.md):

- **Metadata only**: counts, cost, decisions, labels and timings. This is all that is recorded, sent to evaluation and
  carried by alerts and exports by default.
- **Metadata and content**: prompt and response text. This appears only when content capture is on (and then under the
  privacy mode shown on the arrow). The arrow between Sources and Enforce always carries content, because the request
  itself passes through; the arrow shows that it is checked there, not kept.

## Gaps

Below the map, **Gaps** lists what is missing or broken, each with a link to the page that fixes it. Examples: no
application is connected yet; the proxy is unreachable; an embedded application had provider requests outside the governed
path (a bypass); runs recorded before the path label existed have no trust label; no connectors are configured; a connector
is failing. Nothing is listed that was not seen, and nothing is hidden because it could not be read.

## Diagram and list

The map has two views. **Diagram** draws the layers and arrows. **List** is the same content as plain text, one section per
layer, for screen readers and for copying. Both are keyboard accessible, in light and dark themes.

## Scope

In a local install the map describes the whole install. In a shared install it describes the workspace you are in; the
install-wide parts (features, connectors) are the organization's. It needs only the **read** permission and shows figures
and names, never content, secrets or connector settings.

The same map is available to tools as `GET /api/system/map`.
