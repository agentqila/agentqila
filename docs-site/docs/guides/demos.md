# Demos

Runnable demos for the agent frameworks, the coding agents and the three clouds. They live in the repository under
[`examples/`](../../../examples/README.md); each folder has its own README with the full steps. Every demo runs the real
pipeline (a real dashboard on a throwaway database, the real runtime or proxy) and prints figures read back from the rows it
wrote.

The one stand-in is the model provider. Without `--live` it is a **scripted provider**: a loopback server whose replies start
with `[scripted provider]`, that makes no real model call and costs nothing. Its token counts are its own estimate of the
bytes it was sent, applied the same way to the run without AgentQila and the run with it. With `--live` the same calls
go to the real provider with **your own key**, which is read from the environment and never printed or stored.

## Run one

You need a source checkout with AgentQila installed (see the [quick start](../getting-started/quick-start.md)),
Python 3.10 or newer, and Docker (a throwaway Postgres container is started and removed) or an admin DSN of a throwaway
Postgres server.

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install openai
python examples/run_demo.py --list
python examples/run_demo.py python-openai
```

The runner starts a scratch dashboard on a free loopback port with a temp data directory, runs the demo once without Context
Compiler and once with it, reads the dashboard rows back and prints them with the dashboard address. Add `--keep` to leave the
stack up so you can sign in and look around. It never touches `~/.context-compiler`, the live dashboard (8741) or the live proxy
(8760).

## What you will see

For the framework demos the same two turns run in every demo: an agent calls a tool that returns about 120 records (the request
AgentQila compresses), then a question that carries a secret-shaped string (the guard acts on it). A run prints:

- tokens the provider received without and with AgentQila (about a third fewer on the OpenAI and Anthropic paths);
- the run rows: `requests`, `input_tokens`, `cost_usd`, `compression_tokens_saved`, `blocked` or `warned`;
- the agents in the registry with their `source` (`embedded` or `proxied`) and the pipeline graph per agent;
- the dashboard address. Open **Runs**, **Runs > Topology**, **Guard > Security** and **Cost > Savings**.

## The demos

| Demo | What it shows |
|---|---|
| `python-openai`, `python-anthropic` | The plain SDK clients: one import governs the client |
| `langgraph`, `crewai`, `autogen`, `openai-agents`, `google-adk`, `microsoft-agent-framework`, `semantic-kernel`, `aws-strands`, `pydantic-ai`, `llamaindex` | The agent frameworks, each through its adapter |
| `nodejs` | The Node OpenAI client with the embedded runtime (`sdk/nodejs`) |
| `claude-code`, `codex` | Coding agents through the proxy (a scripted client keyless; the real CLI with `--live`) |
| `hybrid` | Embedded agents and Claude Code through the proxy, in one application |
| `aws-agentcore`, `aws-gateway` | A Bedrock AgentCore Runtime container run locally in its container shape; the Gateway interceptor called as the Gateway calls it |
| `google-agent-runtime` | A Cloud Run / Agent Runtime container with Gemini, run locally in its container shape |
| `azure-foundry`, `copilot-studio` | The Foundry bring-your-own-model route through the proxy; the Copilot Studio threat-detection webhook |

The cloud demos deploy nothing and call no cloud API. They run the agent exactly as the container runs it, locally, against the
scripted provider, and each README lists the real deployment steps marked **not executed by us**. Bedrock and Gemini requests are
governed (guard, budgets, rows) but not compressed: compression covers Anthropic messages and OpenAI chat.

## Against a real provider

```bash
export OPENAI_API_KEY=<your key>       # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py python-openai --live
```

`--live` spends money and skips the run without AgentQila (it would pay twice); compare runs in the dashboard. To use a
demo in your own project run `aq init --embedded` (or `--proxy`, `--hybrid`) once and then run the demo's `demo.py` directly.
See [Autowire](../../../docs/autowire.md) and [Agent frameworks](frameworks.md).

## Adding a demo

Create `examples/<name>/demo.py` that starts with `import context_compiler.autowire`, reads the provider URL from the `DEMO_*`
variables so the runner can point it at the scripted provider, and drives the shared workload. Add a row to
`examples/_common/registry.py`, a `requirements.txt` and a README with the same headings as the others.
