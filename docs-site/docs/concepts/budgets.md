# Budgets

Budgets are a shared-mode feature. In local mode there is no budget step and one total cost figure.

## Workspace budgets

An organization admin can give each workspace a monthly budget in US dollars. The period is the UTC calendar month and
starts at $0 on the 1st. Every budget decision is made in the Rust core; the proxy and dashboard only carry it out.

| Setting | Meaning |
|---|---|
| `limit_usd` | the monthly limit |
| `warn_pct` | the percentage at which a warning fires |
| `enforce` | `warn` (the default) or `block` |

What the client sees:

| Situation | Client sees |
|---|---|
| No budget, or below the warning percentage | exactly what it would see without AgentQila |
| At the warning percentage, or past the limit with `warn` | the same response; one warning per replica per month appears in the dashboard |
| Limit reached with `block` | HTTP 400, code `budget_exhausted`, `x-should-retry: false`, naming the workspace, the amounts, the reset time and who can raise it. Nothing is forwarded |

A reply already streaming when the limit is reached completes and is charged; the next request is refused. A blocking
budget can be overshot by the cost of requests already in flight plus other replicas' traffic since their last flush
(about 2 seconds on a fast database).

If a replica cannot read the shared counters for more than 5 seconds, the **fail switch** decides: `open` (the default)
forwards the request and records it as unknown, `closed` refuses with 503 `budget_unavailable`.

## Embedded budgets

An embedded application gets a short signed **lease** of budget that the server charges once, so a process cannot
spend more than it was leased. The largest lease is a workspace setting (default $2).

## Judge spend

Judges that run on live traffic have their own daily caps, separate from workspace budgets. See
[Judges and rules](../guides/judges-and-rules.md).
