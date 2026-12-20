# Span SDK: trace the steps that are not LLM calls

AgentQila's execution trace shows what the gateway did to each request. The span SDK adds the steps of **your own code**
(a retrieval, a parser, a tool wrapper, a model call made outside AgentQila) so they show next to it.

```python
from context_compiler import trace_step
from context_compiler import tracing

tracing.configure(token="<application token>")   # or set AQ_TOKEN

@trace_step()                          # named after the function
def load_order(order_id): ...

@trace_step("rank", kind="llm_ext")    # a model call made outside AgentQila
async def rank(items): ...

tracing.flush()                        # also runs at exit
```

- `trace_step(name=None, *, kind="app", capture_args=False)` works on sync and async functions. `kind` is `app` or
  `llm_ext`. A call inside another traced call becomes its child (the parent id is carried across `await`).
- An exception marks the step `error` with the exception **type name** only (never the message) and is re-raised.
- Argument values are not recorded. With `capture_args=True` they are sent as `app.arg.<name>` attributes, and the
  server drops them again unless the workspace stores content.
- `configure(endpoint="http://127.0.0.1:8741/api/otlp/v1/steps", token=None)`; `flush(timeout=2.0)` returns how many
  spans the route accepted. Spans are batched (at most 512 per request) and kept for the next flush if the route is
  unreachable. The SDK never raises into your code.

## The route

`POST /api/otlp/v1/steps` takes an OTLP/HTTP **JSON** `ExportTraceServiceRequest`, so any OpenTelemetry exporter can send
to it too. It is separate from `POST /v1/traces` (the observe-only run importer, which keeps only traces that contain a
GenAI span): this route keeps every span.

| | |
|---|---|
| Auth | the application token (`Authorization: Bearer ...`), same credential and rate limit as the other OTLP route |
| Body | JSON only (`application/json`; protobuf answers 415), at most 1 MiB (gzip allowed, limit applies decoded) and 512 spans (413 otherwise) |
| Answer | `{"accepted": n, "rejected": m, "duplicates": d}`; `rejected` counts spans with an invalid trace or span id |
| Replay | a span already received for the workspace is counted in `duplicates` and written once |

A span with a `gen_ai.*` attribute is an `llm_ext` step (input tokens in `tokens_before`; the output count stays in the
step detail; never read as a compression saving), any other span an `app` step. Steps are numbered by start time within
the trace; the parent span id and the service name are in the step detail.

## Privacy

The core drops attributes that carry content whatever the workspace setting: prompts, completions, messages, tool
arguments and results, SQL text, request and response bodies, exception messages and stack traces, and anything named
like a credential. Values kept are bounded scalars (strings cut at 200 characters, at most 32 attributes per span).
Errors the route returns are fixed codes (`too_large`, `too_many_spans`, `bad_json`, `bad_body`) that never echo input.

**Content off (the default).** When the workspace does not store content, the core keeps only an allowlist of attributes:
the model, usage counts, finish reason, operation and provider names (`gen_ai.system`, `gen_ai.provider.name`,
`gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.finish_reason(s)`,
`gen_ai.usage.*`), `error.type`, and the SDK's own `app.*` keys that are not arguments. The span name, the duration, the
status and the exception type name are kept as before. Everything else is dropped and counted in `attrs_dropped`: for
example `traceloop.entity.input` and `.output`, `url.full` and `http.url` (they can carry a query string), `user.*`,
`enduser.*`, HTTP headers and bodies, and any key the list does not know. **Content on:** the denylist above applies, so
other scalar attributes are kept, and `app.arg.*` is kept except arguments whose name contains `password`, `api_key`,
`token`, `secret`, `authorization`, `credential` or `cookie`.

## Order, and who can see the steps

Each step records its start time (`detail.start_unix_nano`); the trace viewer orders steps by it, then by `seq`. The SDK
may send one trace in several requests (it flushes at 64 spans while the trace is still open, so children can arrive
before their parent), and `seq` is only the rank inside one request, so the start time is what keeps the order.

**Known gap: row-level security.** Steps written by this route have no matching `cc_spans` row, and the table's row
policy decides visibility through that row. A viewer whose reads are scoped by row-level security (shared or multi-org
mode with the tenant role) therefore sees **no** SDK steps yet: zero rows, never an error and never another
workspace's steps. Unscoped readers (a local install, an admin outside the tenant role) see them. If you run a shared
install and the Execution Trace page shows no SDK steps, this is why; ingestion is working.

## Seeing the steps

Open **Execution Trace**, pick the request (the trace's id), and the step table lists the steps as "App step" and
"External LLM call". They are not stages of the gateway pipeline, so they are not boxes in the flow graph.
