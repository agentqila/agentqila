# Runbook: an AWS AgentCore Runtime agent, wired to AgentQila

For a platform engineer who deploys an agent to Amazon Bedrock AgentCore Runtime and wants it governed and visible.

> **Verification status.** Everything below follows the code and the fixtures in this repository. None of it has been run against a
> real AWS account, the real `bedrock-agentcore` package, or a live Bedrock model. Do the first run in a non-production workspace
> and check each step's "You should see" line.

## Choose a route

| | A. Embedded (recommended) | B. OpenTelemetry (observe only) |
|---|---|---|
| Code change | Add the library and one import (or a decorator) | None, environment variables only |
| Model calls | Governed: data guard, tool and budget policy, cost, compression for Converse | Seen after the fact only |
| Blocking, redaction, compression | Yes | **No**, never (labelled *Observed only*) |
| Coverage matrix | Per angle, from real evidence | Data guard and compression show *not supported* (`observe_only`) |

Use A when the agent calls Bedrock through `boto3` (`converse` or `converse_stream`). Use B when you cannot change the code, or as a
second view alongside A. Bedrock `InvokeModel` is not governed (refused); use Converse.

## Before you start (both routes)

1. **A control plane the container can reach.** A loopback address (`127.0.0.1`) means nothing from inside AWS. Run a shared-mode
   deployment with an HTTPS URL, called `<dashboard URL>` below. See [where-to-run.md](where-to-run.md).
2. **A workspace and an application.** In the dashboard, Connect > Applications: create the application for this agent and note its
   application token (`ccwt_...`). Keep it in AWS Secrets Manager; never put it in the image.
3. **Runtime placement.** An organization administrator must allow embedded agents for the workspace (Account > Workspaces >
   Runtime: "proxy or embedded"). Route B does not need this.
4. **Model access in AWS.** The agent's IAM role needs `bedrock:InvokeModel*` / Converse access for its model. AgentQila
   never holds AWS credentials.

## Route A: embedded

1. **Add the library to the image.** `pip install agentqila` in the agent's `requirements.txt`.
2. **Set environment variables on the runtime** (from Secrets Manager where marked):
   - `CC_URL=<dashboard URL>`
   - `CC_WORKSPACE=<workspace id>`
   - credential: the application token (secret)
   - `CC_APPLICATION=<application name>`
   - `CC_AGENT=<stable agent id>`, for example `researcher` (`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`)
   - optional `CC_AUTOWIRE_REGISTER_AGENTS=propose` (the default)
   `aq init --embedded` writes the same names into a `.env` for local runs; use it to check the names against your version.
3. **Wire the code.** Either one import at the top of the entry module:
   ```python
   import context_compiler.autowire   # before boto3 clients are created, or they are adopted in place
   ```
   or, with the AgentCore SDK, the decorator:
   ```python
   from context_compiler.cloud_agentcore import entrypoint

   @entrypoint(app, agent="researcher")
   def handler(payload, context): ...
   ```
   The decorator sends presence only while an invocation runs, so a scaled-to-zero runtime is not kept awake.
4. **Deploy** the agent to AgentCore as usual and invoke it once.
5. **Approve the agent.** The first invocation shows the agent as *Awaiting approval* under Workspace > Agents (auto-registration
   is off by default). An administrator approves it in one click. It connects within about a minute, no restart.
6. **Verify.**
   - Workspace > Agents: the row shows *Connected* during an invocation and *Not seen recently* between sessions (true, because
     nothing is running).
   - Runs: the invocation appears with its Bedrock model call, tokens and cost.
   - Govern > Coverage: the agent has a row; each of the nine angles shows covered, gap, or not supported with a reason. A new
     agent starts with gaps (no evaluation, no budget, no owner): the matrix tells you what to configure next.
   - Compression on Converse is recorded as tokens saved on large tool results; expect little on short prompts.

### If the control plane is unreachable
The default for any non-loopback control plane is **block**: governance outranks availability, so ungoverned calls are refused.
Set the fail mode explicitly if your agent must keep running through an outage (see "fail mode" in [autowire.md](autowire.md));
every ungoverned call is then counted and logged.

## Route B: OpenTelemetry only

1. On the runtime set:
   ```
   OTEL_EXPORTER_OTLP_ENDPOINT=<dashboard URL>
   OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
   OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer <application token>
   ```
   Enable GenAI semantic-convention spans in the agent framework (AgentCore's own observability, or OpenInference / OpenLLMetry
   style instrumentation). gRPC is not accepted; put an OpenTelemetry collector in front if your exporter only speaks gRPC.
2. Invoke the agent. The first span from an unknown agent name (`gen_ai.agent.name`, else `service.name`) creates a pending
   proposal; an administrator approves it.
3. **Verify.** The run appears with the badge *Observed only*; tokens are priced by the server (cost attributes in spans are
   ignored); Govern > Coverage shows data guard and compression as *not supported* (`observe_only`). Prompts and completions are
   stored only if the workspace content setting allows it (off by default).
4. Limits: 4 MiB per request, 10,000 spans, 600 requests per minute per token. A malformed or over-limit request is refused whole
   with a fixed code and is safe to retry.

## Tools called by a Bedrock Agent (not AgentCore Runtime)

For a managed Bedrock Agent, the model loop runs in AWS and cannot be intercepted. Two optional pieces (see
[observe-only-ingest.md](observe-only-ingest.md)): forward the `InvokeAgent` trace events with `forward_trace(...)`, and wrap the
action-group Lambda with `@governed`. Only function-style action groups are governable; OpenAPI path groups (`/orders/{id}`) are
always denied.

## What can go wrong

| Symptom | Likely cause |
|---|---|
| Nothing appears | `CC_URL` or the credential is missing: autowire prints one warning to stderr and patches nothing. Set `CC_AUTOWIRE_STRICT=1` to make that an error. |
| Agent stays *Awaiting approval* | Expected until an administrator approves; or turn on the workspace setting `agents.auto_register` and set `register_agents="auto"` |
| `unsupported_framework_version` at start | An installed agent framework version the adapters reject. Autowire skips only that framework (one warning naming it, its installed version and the version needed) and keeps the provider clients governed; upgrade it to govern it |
| Calls refused with 503 or connection errors | The container cannot reach `<dashboard URL>`, or the fail mode is `block` during an outage |
| 401 on OTLP | Token missing from the header, or not an application token |
| Bedrock `InvokeModel` refused | Not governed: switch to Converse |
| Row says *Not seen recently* between sessions | Normal for a runtime that scales to zero |

Last updated 2026-12-04.
