# Connectors

A connector sends something AgentQila already produces (an alert, run telemetry) to a tool you already run, or
(later) reads something in. The first connectors wrap what the product already did: **Webhook**, **Slack**, **Microsoft
Teams** and **OpenTelemetry export**. Their messages and behaviour are unchanged; the connector adds a place to configure
them, a **Test** button, health, and an audit trail. Delivery is live: a worker ships events to every enabled connector
(see [Delivery](#delivery)). The **gallery** offers ready-made presets for the common tools, so you only fill in what is
missing (see [Preset gallery](#preset-gallery)).

Nothing is connected until an administrator adds a connector. Open **Admin > Connections > Integrations**.
Connectors are on by default in a local install and off in a shared one (the `CC_CONNECTORS` setting, see
[Settings](../reference/settings.md)).

## What a connector is

| Part | Meaning |
|---|---|
| Kind | What it connects to: `alert_webhook`, `alert_slack`, `alert_teams`, `alert_pagerduty`, `alert_opsgenie`, `alert_email`, `otlp_export`, `siem_webhook`, `siem_splunk_hec`, `siem_file` |
| Family | The tab it sits in: Telemetry sinks, Alerts and notifications, Audit and SIEM, Identity, Secrets and KMS, FinOps and billing |
| Direction | `out` sends data to a tool; `in` reads from one |
| Scope | One **organization**, or one **workspace** (the OpenTelemetry export is organization-wide) |
| Failure mode | What happens when the destination is down (see below) |

The list of kinds and every field of every kind comes from one definition in the Rust core, served by
`GET /api/connectors/schema`. A field with a fixed set of values (protocol, level, body format) is a dropdown.

## Secrets are references, never values

A field that holds a secret takes a **reference**: `env:NAME` (an environment variable of the server) or
`file:/absolute/path` (a mounted secret file). The value is read when it is used and is never stored in the connector,
the audit log or any answer. A pasted token, URL with a key, or `Bearer ...` text is refused with `secret_value`, and the
refusal does not repeat what you typed. Secret managers (`vault:`, `awssm:`, `azkv:`, `gcpsm:`) are reserved and refused
until their resolvers ship.

A Slack or Teams webhook URL is itself a secret, so those connectors take a reference to it.

## Where a connector may call

Every target is checked by the same outbound rules as the rest of the product, before the first byte is sent and again for
every redirect (a redirect is not followed: it counts as a failure). Cloud metadata names and link-local, unspecified and
multicast addresses are refused everywhere. In a shared install only `https` to a public address is allowed; in a local
install `http` and `localhost` are allowed so you can point at a collector or a stub on the same machine.

## Failure modes

| Mode | When the destination is slow or down |
|---|---|
| `fail_open` (the default) | events wait in a bounded buffer; when it is full the excess is dropped and counted; the product is never slowed or blocked |
| `fail_closed` | only for **audit sinks** (`siem_webhook`, `siem_splunk_hec`, `siem_file`): nothing is ever dropped. A failed batch is held and retried at the slowest pace, the cursor does not move, and while the backlog is at capacity every new audited action (anything that writes an audit entry, except changing a connector, so you can still repair it) is refused |

A connector that is not an audit sink cannot be set to `fail_closed`; the server refuses it. The decision, including when
the gate shuts, is made in the Rust core (`cc-integrations`, `delivery`).

## Retry, dead letters, health

A failed delivery is retried with exponential backoff and a bounded random jitter, up to four attempts. A server error,
`429`, a timeout or a network failure is retried; any other `4xx` and a refused target are not. When the budget is spent the
event becomes a **dead letter**: a record of the connector, the event id, the event class, the error class, the attempt
count and the time. A dead letter never holds the message or any payload.

Each connector shows its health (off, waiting for the first event, healthy, degraded, failing), how many events were sent,
waiting, dropped and given up, and the class of the last error. **Test** sends one synthetic marker message and reports
only whether it worked, how long it took (in buckets) and the error class. It never reads the destination's reply.

## Delivery

A worker in the dashboard process reads the enabled connectors every couple of seconds. It is idle (one small query) until a
connector is turned on, and `CC_CONNECTOR_WORKER=0` turns it off.

* **Audit and SIEM sinks** read the audit log and the guard decisions after a **cursor** kept per connector (`cc_integration_state`).
  The durable rows are the queue, so a restart or an outage loses nothing. A new sink starts after the newest event
  (`start_from: now`) or from the oldest (`beginning`); a sink that was off catches up from its cursor when it is turned on again
  (`POST /api/connectors/{id}/backfill` moves the cursor on purpose). Delivery is **at least once**: the cursor moves only past a
  batch that was delivered (or dead-lettered), and every event has a stable id such as `cc:audit:123` so the receiver can
  de-duplicate. Over the capacity (10,000 events), a fail-open sink sheds the oldest excess and counts it as dropped.
* **Alert connectors** receive every `notify` action of an enforced rule firing, through a bounded in-memory queue per connector
  (a full queue drops and counts). The proxy process runs this part; the dashboard process runs the audit sinks, and a lock keeps
  one process per sink.
* **OpenTelemetry export** is pushed by the exporter itself (see below); its real delivered, dropped and failing counts are written
  to the connector's health every 30 seconds.

Health comes from real deliveries: the counters and the last error class are updated by each attempt, and an enabled connector
that has sent nothing reads "waiting for the first event". Payloads are **metadata only**: an audit event carries the action, actor,
resource id, source address and the (content-free) detail; a guard decision carries its kind, action, cost and run ids, never the
rule's message.

## Audit and SIEM export

Three kinds ship audit events and guard decisions:

| Kind | Sends to | Formats |
|---|---|---|
| `siem_webhook` | any HTTPS endpoint (a URL, or a reference to a secret URL), optional request signature | NDJSON, CEF, JSON array, Elastic `_bulk` |
| `siem_splunk_hec` | a Splunk HTTP Event Collector | HEC envelopes (token from a reference) |
| `siem_file` | a file on this machine (local install only), rotated at a size | NDJSON, CEF |

Every event: `schema`, `event_id`, `class` (`audit` or `guard`), `time`, `time_ms`, then the action fields. CEF lines are
`CEF:0|ContextCompiler|ContextCompiler|<version>|<signature>|<name>|<severity>|<extension>` with the header and extension escaped.
A signature header is `X-CC-Signature: sha256=<HMAC-SHA256 of the body>` with the key read from a reference. OCSF is not built.

## Alerts: PagerDuty, Opsgenie, email

`alert_pagerduty` (Events API v2, a dedup key per rule and run), `alert_opsgenie` (Alert API, `GenieKey` header) and
`alert_email` (SMTP over STARTTLS, SSL or, on a local install only, plain; the user name and password are references). The mail
server is resolved and every address checked by the outbound rules before connecting, and TLS is verified against the name you
configured. The Slack, Teams and webhook bodies are the same bytes the existing alert channels send (tested against the old sender).

## OpenTelemetry: more than one destination

The destination configured in `cc.config.json` (`otel`) or the `OTEL_*` / `CC_OTEL_*` variables is the **primary** and behaves
exactly as before: with no connector the exporter is that same object. Each enabled `otlp_export` connector adds one more
destination with its own endpoint, headers (references), level and service name. A destination has its own guard, queues and
counters; a slow or dead one never delays another. Destinations are read when the proxy starts, so a connector change takes
effect at the next proxy restart.

The spans now carry the standard GenAI attributes where the data exists: `gen_ai.response.model`,
`gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
`gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`, and one `execute_tool <tool>` span per tool call
decision (`gen_ai.tool.name`, `gen_ai.tool.type`). The response model and finish reason are sent only when the request recorded
them; the proxy does not record them yet, so today they are absent rather than guessed. The
telemetry data sheet (`docs/telemetry-datasheet.md` in the repository) lists every field.

## Preset gallery

**Add from gallery** (Integrations page) lists ready-made presets by family, searchable. A preset is a template over a generic
kind: it fills in the endpoint pattern, the auth header style, the body format, the failure mode and a docs link, and asks only for
what is missing: usually a secret **reference** and a region, site or URL. Then **Test**, then turn it on. The same from the
command line:

```
agentqila connectors presets list
agentqila connectors presets show splunk_hec
agentqila connectors presets create splunk_hec --set url=https://splunk.example.com:8088/services/collector/event --set token=env:SPLUNK_HEC_TOKEN
```

Each preset says how far it was verified. **Tested with a stand-in** means the delivery was exercised against a local server that
plays the service. **Not tried live** means the request follows the vendor's documentation and was never sent to the real service.
No preset has been run against a real vendor.

| Preset | Family | Verification |
|---|---|---|
| Splunk, Sumo Logic, CEF over HTTPS, Signed webhook, Archive to a file | Audit and SIEM | stand-in |
| Datadog logs, Elastic, Microsoft Sentinel / Azure Monitor | Audit and SIEM | not tried live |
| OpenTelemetry Collector | Telemetry | stand-in |
| Datadog (OpenTelemetry), Grafana Cloud, New Relic, Honeycomb | Telemetry | not tried live |
| Slack, Teams, PagerDuty, Opsgenie, Email (SMTP), Jira webhook, ServiceNow webhook | Alerts | stand-in |
| Anthropic usage and cost (pull) | Pull usage and billing | stand-in |
| OpenAI usage (pull) | Pull usage and billing | not tried live |

S3, GCS and Azure Blob are not connectors: write the file sink to a folder and sync it with your own tool (rclone, azcopy, a
Filebeat). Recipes: [Splunk](../recipes/splunk.md), [Elastic](../recipes/elastic.md), [Datadog](../recipes/datadog.md),
[Grafana](../recipes/grafana.md), [OpenTelemetry Collector](../recipes/otel-collector.md), [Sentinel](../recipes/sentinel.md).

## Pull usage and billing

A **usage pull** reads a provider's usage totals on a schedule so Reconciliation can compare them with
what was recorded, without anyone downloading an export. It is off until you turn it on, makes GET requests only to the
provider's own host, and reads totals only (day, model, token counts, dollars), never prompts or responses. Presets: **Anthropic
usage and cost** (an Admin API key) and **OpenAI usage** (an organization Admin key; tokens only, the costs report has no per-model
breakdown). Billing keys are powerful: use a read-only or usage-only key where the provider offers one, and give the connector a
reference (`env:` or `file:`), never the key.

Each run reads complete UTC days (the first run 30 days back, later runs the last 3 again, because providers revise recent days)
and replaces them in the connector's standing import, so a repeated run changes nothing. A 429 waits at least as long as the
provider's `Retry-After`; a failed run changes no data, is recorded with a counts-only history (and a metadata-only dead letter)
and is tried again after 15 minutes. **Pull now** runs it outside the schedule. Reconciliation marks these comparisons "Pulled
automatically from <provider>". Azure OpenAI (Cost Management), AWS Bedrock (Cost Explorer) and the Google Cloud Billing export are
listed as **Coming**, with the reason, because their sign-in or signing is not built. Design and decisions:
`docs/superpowers/specs/2026-11-23-usage-pull-connectors.md`.

## Audit

Adding, changing, turning on or off, testing and removing a connector each write an audit entry **first** (action ids
`connector.create`, `connector.update`, `connector.enable`, `connector.disable`, `connector.test`, `connector.delete`, `connector.backfill`, `connector.pull` (Pull now), and `connector.dead_letter` when events are given up). If
the entry cannot be written the change is not made. The entry names the fields that changed, never their values.

Reading the list, the schema or the dead letters needs the administrator permission, because a connector names where data
goes.

## MCP gateway: act as the caller

An MCP server behind the gateway normally uses a **shared credential**: one secret the gateway holds and sends for every caller. A server
can instead be set to **Act as the caller** (Account > Tools > MCP gateway). The gateway then swaps the signed-in user's own token for one
the server accepts (Microsoft Entra on-behalf-of, or standard RFC 8693 token exchange), so the server sees the user and applies that user's
permissions. Use it when the upstream API must know who is asking.

- The calling app sends the user's identity token in the `X-CC-Subject-Token` header, next to its AgentQila credential.
- The shared credential is never a fallback. If the token is missing, invalid, or the identity provider refuses or is down, the call is
  refused (`exchange_subject_missing`, `exchange_subject_invalid`, `exchange_denied`, `exchange_unavailable`).
- The RFC 8693 style sends an `audience`; some identity providers ignore it, and the call then fails closed.
- The server is probed with the gateway's own client token, not a user's, and the secret is entered as a reference (`env:` or `file:`),
  never a value.

This has been tested against a mock token endpoint, not yet a real tenant. The steps for a real Entra tenant are in the
[Entra on-behalf-of checklist](../../../docs/deployment/obo-entra-checklist.md).

## What was verified

The decisions are unit tested in Rust and the delivery path is tested end to end against local stubs that play the vendor (success,
a 5xx that is retried, a dead letter, a fail-closed hold, a refused target). No connector has been run against a real Slack, Teams,
PagerDuty, Opsgenie, SMTP server, Splunk, Elastic, Datadog, Grafana, Sentinel or OpenTelemetry backend.

See also [Build a connector](../guides/build-a-connector.md).
