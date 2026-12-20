# Observe-only ingest: Bedrock Agents and OpenTelemetry

Some agents run where AgentQila cannot sit in front of their model calls: Amazon Bedrock Agents (the model calls run inside
AWS), AgentCore, and any framework that only emits OpenTelemetry. AgentQila still shows them, honestly labelled.

> **Observed only.** Seen after the fact from AWS traces or OpenTelemetry. AgentQila did not sit in front of these model
> calls, so it could not block, redact or compress them. Tool calls checked from your Bedrock action-group Lambda were governed.

Runs and agents from these sources carry the badge **Observed only** (the sentence above is its tooltip). The capability
coverage matrix marks Data guard and Compression *not supported* with the reason `observe_only` for them
([capability-coverage.md](capability-coverage.md#observe-only-sources)).

## OpenTelemetry (AgentCore and others)

Point any OpenTelemetry SDK at the dashboard with an application token (`ccwt_...`):

```
OTEL_EXPORTER_OTLP_ENDPOINT=https://<your dashboard>
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf          # or http/json
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer ccwt_...
```

The SDK appends `/v1/traces`; `/api/otlp/v1/traces` is the same route. Both are live in local and shared mode, and both always
need the token (loopback is not authentication). Protobuf and JSON are accepted, gzip too; gRPC is not (put a collector in front).

GenAI semantic-convention spans become: `chat` / `text_completion` / `generate_content` a model call (tokens and model, priced by
the server; any cost attribute in a span is ignored), `execute_tool` a tool event, `invoke_agent` / `create_agent` (or a root span)
the run. Other spans become part of the run only when their parent chain reaches a GenAI span; the rest are dropped and counted.
The agent is `gen_ai.agent.name`, else `service.name`; an unknown agent becomes a pending proposal, never auto-approved.

Limits: 4 MiB decoded body (413 `too_large`), 10,000 spans per request, 128 attributes per span, 600 requests per minute per
credential. A body that does not parse or breaks a limit is refused whole with a fixed code (`bad_json`, `bad_protobuf`,
`too_many_spans`, `bad_trace_id`, `bad_span_id`, `too_large`), never echoing input. Exporter retries are safe: each
(workspace, trace id, span id) is applied once, so usage is never charged twice. A span whose records the server then
refuses (for example an unpriced model) stays claimed: a retry does not write it again. Refusal codes are counted per minute
in `cc_auth_events` as `observe_<code>` (never as the bare code, which would read as a credential failure); Bedrock tool
checks are counted as `managed_tool_check`.

## Amazon Bedrock Agents

Two independent pieces, both with a `ccwt_` token:

1. **Trace import.** Call `InvokeAgent` with `enableTrace=true` and forward the `trace` events you receive:

   ```python
   from context_compiler.bedrock_agents import forward_trace
   forward_trace(session_id, agent_id, agent_alias_id, trace_events)   # batches under 1 MiB; re-sending is harmless
   ```

   `POST /api/runtime/managed/bedrock/traces` maps orchestration steps to model calls (with their tokens), action-group calls to
   tool events, knowledge-base lookups to `kb:<id>` tool events, AWS guardrail actions to a step labelled `aws_guardrail` (an AWS
   action, not ours) and `failureTrace` to a run error. AgentQila holds no AWS credentials: you push the traces.

2. **Tool check from the action-group Lambda.** The helper is one stdlib-only file, `context_compiler/bedrock_agents.py`:

   ```python
   from context_compiler.bedrock_agents import governed

   @governed
   def handler(event, context):
       ...   # runs only when the tool is allowed
   ```

   Environment: `CC_URL`, `CC_TOKEN`, optional `CC_AGENT`, optional `CC_BEDROCK_FAIL_OPEN=1`. One HTTPS call asks the server (the
   same tool governance engine as the proxy and the SDK: registry and use list) whether the tool may run. A denial is returned to
   Bedrock as a normal action-group response with `responseState: "FAILURE"` and the refusal text, so the agent can explain it;
   nothing is raised. The decision is recorded (tool key and reason code only).

   **Fails closed.** If no verdict can be had (outage, timeout, bad token) the call is denied. `CC_BEDROCK_FAIL_OPEN=1` runs the
   tool instead; use it only if an outage must not stop your agent.

   **Function-style action groups only.** The governed tool is `<actionGroup>.<function>`. An action group defined by an OpenAPI
   schema (`/orders/{id}`) has a path that cannot be a registry key, so its calls are always denied (`invalid_tool`); define the
   action group with functions to govern it.

Model calls inside AWS stay observed only; the tool check governs what your Lambda runs, not what the model decides.

## What is stored

With the workspace content setting off (the default) no prompt, completion, tool input or tool output text is stored: the Rust core
drops every content attribute before the batch is written. See "What is stored" in [security.md](security.md).
