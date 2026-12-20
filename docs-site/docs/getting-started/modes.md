# Choose a mode

There are three ways to connect an application. All three report to the same dashboard.

| | Proxy | Embedded | Hybrid |
|---|---|---|---|
| What it is | A local or central HTTP service your client points at | A library inside your application's process | Embedded agents in your own apps plus Claude Code (or any proxy client) through the proxy |
| Works with | Any client or language that can set a base URL | Python and Node applications using the `anthropic` or `openai` SDKs, and the supported [frameworks](../guides/frameworks.md) | Both at once |
| Provider key | Held by the proxy; the client never has one | Your application's own | Each side as above |
| Can the app's owner bypass it? | No, if the app has no provider key | Yes: code in the process can skip the SDK | The proxy side enforces; the embedded side is for apps you trust |
| Added latency | A network hop | None on the call path once a policy is cached | Mixed |
| Install mode | Local or shared | **Shared only** | Shared |

## Proxy

Use it when you cannot change the application's code (Claude Code, Codex, a third-party tool), when the application's
owner must be held to the rules, or when the language is not Python or Node. You start the proxy, set the client's base
URL to it, and the client keeps working unchanged. See [Claude Code](../guides/claude-code.md) and
[Codex](../guides/codex.md).

## Embedded

Use it when the application is yours, a network hop matters, and you want policy, attribution and budgets applied where
the call is made. The application wraps its provider client (or calls one helper for a framework) and uploads
content-free records. Because the dashboard decides who the caller is and signs the policy the application holds, the
embedded mode needs a **shared-mode** dashboard. In local mode the helpers return your object unchanged, so the same
code runs everywhere. See [Python SDK](../guides/python-sdk.md).

Embedded is off by default on a shared install: an organization admin allows it per workspace. On a laptop, `aq up` already does
that for the Default workspace (it sets the runtime signing key and the placement "proxy or embedded"), so there is nothing to click.

## Hybrid: one dashboard for both

A team typically runs both. Embedded agents in your own services report their runs; developers using Claude Code go
through the proxy; one shared dashboard shows all of it, with the same workspaces, budgets and rules. Register the
application with the connection method "proxy and embedded" and it gets both sets of rules.

## Which one?

- Single developer, trying it out: proxy, local mode.
- Your own Python agent, same machine: the in-process helpers described in the [Python SDK guide](../guides/python-sdk.md).
- A team: shared mode with [Docker](../guides/docker.md), then proxy for shared tools and embedded for services.
