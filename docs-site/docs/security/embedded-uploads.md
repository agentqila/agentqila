# What embedded uploads contain

An embedded application uploads **metadata and token counts only**. Never content.

## What is sent

Batched every 2 seconds or 200 records, compressed, at most 1 MiB per batch, each with an idempotency key that is kept
across retries:

- run begin and end, with the run's client label
- usage: model name and token counts, and the budget lease id
- the decision summary
- trace steps: component, action, durations and token counts
- tool decisions: tool key, outcome and reason
- guard, budget and moderation events
- per-minute outcome counts
- agent heartbeats (every 30 seconds)

## What is never sent

Prompts, replies, tool inputs or outputs, vault originals, headers, tokens, keys and cost figures. Cost is priced on the
server from the token counts, not reported by the application.

## How the server enforces it

The server binds every record to the credential that uploaded it and refuses a record that names another workspace or
principal, or whose strings have the shape of content. Uploading content from an embedded host is not supported.

## Local queues

The process holds two bounded queues: telemetry (10,000 records; the oldest are dropped and counted) and usage (50,000
rows; usage rows are never dropped). When the usage queue backs up the runtime reports backpressure.

## Your provider key

The application's provider key is its own. AgentQila never sends one to the SDK, and a credential is never
logged, uploaded or written to the disk cache.

The field-by-field list is `docs/telemetry-datasheet.md` in the repository, and the command
`agentqila telemetry datasheet` prints the data sheet of what may leave a machine.
