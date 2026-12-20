# AWS: Bedrock AgentCore Runtime and Gateway

Two independent pieces. Analysis and sources: the cloud agent wiring spec.

| Piece | File | What AgentQila sees |
|---|---|---|
| Runtime container (your agent code) | `agent.py`, `Dockerfile` | every model call the code makes through a governed client (policy, budgets, secret scan; **no compression on Bedrock**), tool checks if you use a framework adapter |
| Gateway REQUEST interceptor | `gateway_demo.py`, `interceptor_lambda.py` | the tool name of every MCP `tools/call` at the gateway, before the target runs |

**Status:** cloud: container shape. `agent.py` ran locally as the AgentCore container runs it (`python agent.py`, serving
`/invocations` and `/ping`), called the way the platform calls it, with the real `bedrock-agentcore` 1.27.0 package, against
the labelled scripted provider (a Bedrock Converse-shaped endpoint). The interceptor was called in-process the way the
Gateway calls it. **Nothing was deployed and no cloud API was called by this demo.** Deployment steps below are marked "not executed by us".

## What it shows

- `@entrypoint(app)` (from `context_compiler.cloud_agentcore`) instead of `@app.entrypoint` boots the embedded runtime and
  scopes each invocation to its AgentCore session, so guards and budgets count one session as one conversation.
- The Bedrock client created after boot is governed before botocore signs the request: the secret guard blocks the secret-shaped
  string. Bedrock requests are not compressed (compression covers Anthropic messages and OpenAI chat), so the token figure
  barely moves here; the rows, the cost and the guard are the point.
- The Gateway interceptor refuses a tool call the workspace has not granted, before the target runs; everything that is not a
  `tools/call` passes through.

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md).
- `pip install -r examples/aws-agentcore/requirements.txt` (`bedrock-agentcore`, `boto3`).

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/aws-agentcore/requirements.txt
```

## Run the runtime container locally, no key and no AWS account

```bash
python examples/run_demo.py aws-agentcore
```

Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`. The runner starts `agent.py` twice (first with `CC_AUTOWIRE=off`, then wired), posts the two prompts to
`/invocations` with a session id header, and reads the dashboard rows back. The model endpoint is the scripted provider
(`DEMO_BEDROCK_ENDPOINT`), the AWS credentials are placeholders (`demo-not-a-key`).

What a run printed:

```text
starting the scratch stack (real dashboard) ...

[1/2] aws-agentcore container WITHOUT AgentQila (CC_AUTOWIRE=off), against the [scripted provider]:
    container up on 127.0.0.1:53690 (/ping answers)
    tool turn   -> POST /invocations -> HTTP 200: {"response": "[scripted provider] received about 5041 input tokens."}
    secret turn -> POST /invocations -> HTTP 200: {"response": "[scripted provider] received about 5067 input tokens."}

[2/2] aws-agentcore container WITH AgentQila, against the [scripted provider]:
    container up on 127.0.0.1:59315 (/ping answers)
    tool turn   -> POST /invocations -> HTTP 200: {"response": "[scripted provider] received about 5041 input tokens."}
    secret turn -> POST /invocations -> HTTP 200: {"response": "[scripted provider] received about 5028 input tokens."}

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10319
  with AgentQila:    10242   saved 77 (1%)
  provider calls: 4 without, 4 with
dashboard rows (read back from the dashboard API):
  path=embedded  runs=4 requests=4 input_tokens=10242 cost_usd=0.0 compression_tokens_saved=0 warned=0 blocked=2
guard rule firings: embedded:blocked, embedded:blocked

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Run the Gateway interceptor locally

```bash
python examples/run_demo.py aws-gateway
```

The runner does what an admin does in the dashboard (registers the MCP server `crm` and adds it to the application's use list;
every other tool is withheld), then calls the real `request_interceptor()` with events shaped like the documented interceptor
input:

```text
starting the scratch stack (real dashboard) ...

admin step (what an admin does in the dashboard): registered ['mcp:crm'] and added it to the application's use list; every other tool is withheld

aws-gateway: AWS AgentCore Gateway REQUEST interceptor (no model call: the platform asks AgentQila about each tool):
    tools/list -                            -> forwarded to the target
    tools/call crm___lookup_customers       -> forwarded to the target
    tools/call finance___delete_invoices    -> REFUSED at the gateway: AgentQila refused this tool call (unregistered).
    tools/call -                            -> REFUSED at the gateway: AgentQila refused this tool call (invalid_tool).

figures read back
------------------------------------------------------------------------------
tool decisions the dashboard stored (rows of cc_tool_decisions in the scratch database):
  tool=<name>  outcome=<allowed|withheld>  count=<n>   (one row per verdict)
  execution events stored: <n>
the dashboard's own summary (GET /api/tool-decisions/summary) counts the same verdicts

dashboard: http://127.0.0.1:<port>/w/<workspace>/guard/tools   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): one row per run, `path=embedded`, with `requests`, `input_tokens`, `cost_usd`, `blocked`.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn and the action taken.
- **Runs > Topology** (`/w/<workspace>/runs/topology`) and the agent registry: the stages that ran per request.
- **Cost > Savings** (`/w/<workspace>/cost/savings`).
- **Account > Tools** (admin): the registered MCP server `crm` and the unregistered-tool policy `withhold`, which is what produced the
  verdicts. Each verdict is stored (tool name and outcome only, never arguments): the Gateway hook opens a minimal run of its own, because the embedded runtime stores a tool decision only under a run, and the dashboard's tool-decision summary counts them.

## Put it in your own project

```python
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from context_compiler.cloud_agentcore import entrypoint

app = BedrockAgentCoreApp()

@entrypoint(app)                      # instead of @app.entrypoint
def handler(payload, context):
    ...                               # create boto3 clients inside (after boot), as agent.py does
```

For the Gateway, package `interceptor_lambda.py` (`lambda_handler = request_interceptor()`) with `context-compiler` into a Lambda.

## Run it against a real provider (still local)

`--live` runs the same container locally with **your own AWS credentials** against real Bedrock; it deploys nothing. Use a
region and model your account can invoke.

```bash
export AWS_PROFILE=<your profile>      # or AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY; PowerShell: $env:AWS_PROFILE = "<your profile>"
export AWS_REGION=us-east-1
export MODEL_ID=<a Bedrock model or inference profile id you can invoke>
python examples/run_demo.py aws-agentcore --live
```

## Real deployment (not executed by us)

These steps follow the AWS documentation and the AgentQila spec. They were **not run**: no image was built, no
secret created, nothing deployed.

1. The container must reach `CC_URL` (https). Runtime network mode PUBLIC has outbound internet; VPC mode needs a NAT gateway (or a
   private path to your AgentQila endpoint) and a security-group rule for 443.
2. Store the service principal credential in Secrets Manager as JSON `{"client_id": "...", "client_secret": "...", "workspace": "..."}`.
   Give the runtime's execution role `secretsmanager:GetSecretValue` on that one secret.
3. Runtime environment (plain configuration, no secrets): `CC_URL=https://cc.example.com`, `CC_SECRET_ID=<secret name>`, `MODEL_ID`.
4. Build an ARM64 image and push it to ECR. AgentQila is not on PyPI, so build a wheel of your checkout for
   `aarch64-unknown-linux-gnu` into `examples/aws-agentcore/wheels/` first (see the comment in the `Dockerfile`), then:
   `docker buildx build --platform linux/arm64 -t <account>.dkr.ecr.<region>.amazonaws.com/cc-agent:latest --push .`
5. Create the runtime with that image (AgentCore starter toolkit, console, or `create_agent_runtime`).
6. In the AgentQila dashboard turn on embedded placement for the workspace and register the service principal.
7. Gateway interceptor: package `interceptor_lambda.py` with `context-compiler` into a Lambda (arm64 or x86_64, Python 3.12), set the
   same `CC_*` variables, attach it as a REQUEST interceptor with `passRequestHeaders` off. Until `CC_URL` and a credential are set the
   interceptor refuses every tool call (fail closed). Assumption not yet verified: the gateway names tools `<target>___<tool>`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The first invocation takes a minute | Boot loads the runtime and fetches the policy bundle; later calls are fast. Keep the runtime warm. |
| `no run rows were written` | The container was stopped before the runtime's uploader drained; the runner waits 15 s after the calls. |
| `cc_not_configured` from the interceptor | `CC_URL` or the credential is missing in the Lambda environment (it fails closed by design). |
| `unregistered` for a tool you expect to work | Register the tool or its MCP server in Account > Tools and add it to the application's use list. |
| `invalid_tool` | The `tools/call` had no tool name. |
| `Partial credentials found in env` | Placeholder AWS variables are set by the runner; with `--live` set a complete credential. |
