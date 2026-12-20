# Azure: Foundry Agent Service (bring your own model) and Microsoft Agent Framework

Foundry Agent Service runs the agent loop inside Microsoft's service and calls the model itself. The only supported hook is its
**bring your own model** feature: a model connection whose base URL is your gateway. Point that connection at AgentQila
proxy. Analysis and sources: the cloud agent wiring spec.

**Status:** cloud: route shape. `demo.py` is a client that sends the same kind of request a Foundry model connection sends (OpenAI
Chat Completions to `<proxy>/openai/v1` with the static header `X-CC-Token`) to the **real proxy**, against the labelled scripted
provider. It is not Foundry and nothing here calls Azure. **Nothing was deployed and no cloud API was called by this demo.** Deployment steps below are marked "not executed by us".

## What it shows

- What the proxy records for a Foundry agent: guard, budgets, compression and secret scan on the **model call**.
- Not available through this route (Microsoft and the proxy design): tool-call checks (tools run inside the service), BYOM with the
  Copilot harness, Bing grounding and agent memory search with connected models.
- For code you run yourself (Microsoft Agent Framework, Azure OpenAI client) use the embedded route:
  [microsoft-agent-framework](../microsoft-agent-framework/README.md). Azure OpenAI over Entra tokens is signed by the client, so
  the proxy cannot replace the credential there; the `azure_openai` provider profile is status `claimed`, never exercised against a
  live API (`docs/providers.md`).

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md).
- The proxy is `proxy/cc_proxy.py` in the checkout; the runner starts it on a free port.

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/azure-foundry/requirements.txt
```

## Run it locally, no key and no Azure account

```bash
python examples/run_demo.py azure-foundry
```

Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`.

What a run printed:

```text
starting the scratch stack (real dashboard, real proxy) ...

[1/2] without AgentQila (straight to the [scripted provider]):
  client session:
    tool turn   -> answered: [scripted provider] received about 5045 input tokens.
    secret turn -> answered: [scripted provider] received about 5071 input tokens.

[2/2] with AgentQila (against the [scripted provider]):
  client session through the proxy:
    tool turn   -> answered: [scripted provider] received about 3304 input tokens.
    secret turn -> answered: [scripted provider] received about 3291 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10339
  with AgentQila:    6780   saved 3559 (34%)
dashboard rows (read back from the dashboard API):
  path=proxy     runs=2 requests=4 input_tokens=6780 cost_usd=0.001074 compression_tokens_saved=2222 warned=0 blocked=2
guard rule firings: proxy:blocked, proxy:blocked
agent registry (source = how the agent reaches the control plane):
  unknown                  source=proxied   runs=2 requests=4 cost_usd=0.001075
pipeline graph: unknown: 42 nodes

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): rows with `path=proxy`, `requests`, `input_tokens`, `cost_usd`, `compression_tokens_saved`, `blocked`.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn.
- **Connect > Applications** (`/w/<workspace>/connect/applications`) and **Cost > Savings** (`/w/<workspace>/cost/savings`).

## Put it in your own project

The Foundry side is a connection, not code (see the steps below). To see the same request from your own machine, run
`python examples/azure-foundry/demo.py` with `OPENAI_BASE_URL=<proxy>/openai/v1` and `CC_PROXY_TOKEN=<workspace token>`.

## Run it against a real provider

`--live` starts the proxy forwarding to the real OpenAI API and sends the scripted client's requests through it with your own key
(it never calls Azure):

```bash
export OPENAI_API_KEY=<your key>      # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py azure-foundry --live
```

## Real deployment (not executed by us)

These steps follow Microsoft's page ["Bring Your Own Model to Foundry Agent Service"](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/ai-gateway)
(read 2026-11-21). They were **not run**.

1. Run the proxy in shared mode behind HTTPS, reachable from the **managed Agent Service inference plane** (a self-hosted gateway in
   your delegated agent subnet is not enough; Microsoft states this).
2. Foundry portal > project > Connections > Add connection > Model > the non-Azure gateway source. Base URL:
   `https://cc.example.com/openai/v1` (Foundry appends `chat/completions`, or `responses` when "Use the Responses API" is on).
   Authentication: add a static header `X-CC-Token: ccwt_...` (a workspace token; the proxy removes it and injects the provider key).
   Add the model name your upstream accepts.
3. Create the agent with model `<connection-name>/<model-name>` (the connection name prefix is Microsoft's naming).

The proxy routes any path ending `/v1/chat/completions` or `/v1/responses` as OpenAI traffic and accepts a workspace token in
`X-CC-Token` (read from `crates/cc-policy/src/lib.rs`, exercised here only with the scripted client).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| HTTP 401 from the proxy | The `X-CC-Token` header is missing or wrong. |
| Foundry cannot reach the proxy | It must be reachable from the managed inference plane over HTTPS, not only from your subnet. |
| `unknown_client_profile` creating the application | Only `claude_code`, `codex` and `embedded_sdk` profiles exist; the demo uses `embedded_sdk`. |
| `no Postgres for the scratch database` | Start Docker or pass `--dsn`. |
