# AgentQila demos

Runnable demos for the agent frameworks, the coding agents and the three clouds. Each one runs the **real pipeline**:
a real dashboard on a throwaway Postgres database, the real embedded runtime or the real proxy, the real compiler, secret
guard, tool checks and ingest. What you see at the end is read back from the dashboard rows that were actually written.

The only stand-in is the model provider, and it is labelled everywhere it appears: without `--live` the model is the
**scripted provider** (a loopback server that answers `[scripted provider] ...`, makes no real model call and costs
nothing). Its token counts are its own estimate of the bytes it was sent (`len / 4`), applied the same way to the run without
AgentQila and the run with it, so the difference is real bytes that did not reach the provider. Every demo also
runs against a real provider with **your own key** (`--live`); a key is never part of this repository, never printed and
never stored.

## Quick start

You need a source checkout with AgentQila installed (it is not on PyPI yet), Python 3.10 or newer, and Docker (a
throwaway Postgres container is started and removed) or an admin DSN of a throwaway Postgres server (`--dsn`).

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install openai
python examples/run_demo.py python-openai
```

That prints the tokens the provider received without and with AgentQila, the dashboard rows that were written, the
guard acting on a secret-shaped string, the agents in the registry, and the address of the scratch dashboard.
`python examples/run_demo.py --list` lists every demo. Add `--keep` to leave the stack up so you can open the dashboard.

## The demos

Status: **verified run** means it was executed offline on 2026-11-22 against the scripted provider on a real scratch
dashboard (figures in the folder's README). **cloud: container shape** means the agent ran locally exactly as the cloud
container runs it, called the way the platform calls it; **nothing was deployed and no cloud API was called**, and the
real deployment steps in its README are marked "not executed by us".

| Demo | Folder | Shows | Status |
|---|---|---|---|
| `python-openai` | [python-openai](python-openai/README.md) | OpenAI Python client, one import | verified run |
| `python-anthropic` | [python-anthropic](python-anthropic/README.md) | Anthropic Python client, one import | verified run |
| `langgraph` | [langgraph](langgraph/README.md) | LangChain / LangGraph agent | verified run |
| `crewai` | [crewai](crewai/README.md) | CrewAI crew | verified run |
| `autogen` | [autogen](autogen/README.md) | AutoGen (AgentChat) agent | verified run |
| `openai-agents` | [openai-agents](openai-agents/README.md) | OpenAI Agents SDK | verified run |
| `google-adk` | [google-adk](google-adk/README.md) | Google Agent Development Kit | verified run |
| `microsoft-agent-framework` | [microsoft-agent-framework](microsoft-agent-framework/README.md) | Microsoft Agent Framework | verified run |
| `semantic-kernel` | [semantic-kernel](semantic-kernel/README.md) | Microsoft Semantic Kernel | verified run |
| `aws-strands` | [aws-strands](aws-strands/README.md) | AWS Strands Agents SDK | verified run |
| `pydantic-ai` | [pydantic-ai](pydantic-ai/README.md) | Pydantic AI | verified run |
| `llamaindex` | [llamaindex](llamaindex/README.md) | LlamaIndex FunctionAgent | verified run |
| `nodejs` | [nodejs](nodejs/README.md) | Node.js OpenAI client with the embedded runtime (`sdk/nodejs`) | verified run |
| `claude-code` | [claude-code](claude-code/README.md) | Claude Code through the proxy | verified run (scripted client; the real CLI is the `--live` path) |
| `codex` | [codex](codex/README.md) | Codex through the proxy (Responses API) | verified run (scripted client; the real CLI is the `--live` path) |
| `hybrid` | [hybrid](hybrid/README.md) | Embedded agents and Claude Code through the proxy, one application | verified run |
| `aws-agentcore` | [aws-agentcore](aws-agentcore/README.md) | Bedrock AgentCore Runtime container | cloud: container shape |
| `aws-gateway` | [aws-agentcore](aws-agentcore/README.md#gateway-interceptor) | AgentCore Gateway REQUEST interceptor | cloud: called as the Gateway calls it |
| `google-agent-runtime` | [google-agent-runtime](google-agent-runtime/README.md) | Cloud Run / Agent Runtime (Agent Engine) container with Gemini | cloud: container shape |
| `azure-foundry` | [azure-foundry](azure-foundry/README.md) | Foundry Agent Service bring-your-own-model route through the proxy | cloud: route shape |
| `copilot-studio` | [copilot-studio](copilot-studio/README.md) | Copilot Studio threat-detection webhook | cloud: called as Copilot Studio calls it |

Also in this directory, from earlier work: [external-agent-replay](external-agent-replay/README.md) (replay of an external
agent's recorded run) and [workbench](workbench/context-case.json) (a case file for the workbench).

## What every folder has

```
examples/<target>/
  README.md          what it shows, prerequisites, install, env vars, step-by-step run, what to look at in the dashboard,
                     how to put it in your own project, how to run against a real provider, troubleshooting
  demo.py            the runnable script (demo.js for Node; cloud folders have their container entry file)
  requirements.txt   what the framework needs (AgentQila comes from your checkout)
  Dockerfile         only for the container-shaped cloud demos
```

The integration lines in each script are marked `<- the integration`. Everything else is an ordinary agent.

## How the runner works

`python examples/run_demo.py <name> [--live]` (see [_common/harness.py](_common/harness.py)):

1. starts a throwaway Postgres container (or uses `--dsn` / `CC_DEMO_DSN`) and creates a database whose name starts `cc_test`;
2. starts the real dashboard on a free loopback port with a private HOME and data directory (and the real proxy for the
   proxy demos); it never uses `~/.context-compiler`, port 8741 or port 8760, and removes `CC_METRICS_DSN` from every process it starts;
3. registers an application, issues a credential (or a workspace token) the way `aq init` does;
4. runs the script with `CC_AUTOWIRE=off` (the application as it is today), then wired, against the scripted provider;
5. reads the rows back through the dashboard API and prints them, with the dashboard address;
6. stops everything and removes the container.

The workload is the same in every demo ([_common/workload.py](_common/workload.py)): a tool call whose result is a large JSON
list (about 120 records, the request AgentQila compresses) and a second question that carries a **secret-shaped**
string (the guard acts on it). `lookup_customers` is plain application code: copy it into your own agent.

## Running against a real provider

```bash
export OPENAI_API_KEY=<your key>        # or ANTHROPIC_API_KEY; PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py python-openai --live
```

`--live` sends the same calls to the real provider and spends money. There is no "without AgentQila" run in live
mode (it would pay twice); compare runs in the dashboard. Each folder's README names the variable it needs and the model
variable it honours. For the cloud demos `--live` runs the container locally with **your own cloud credentials** from the
environment; it still deploys nothing.

To use a demo in your own project instead of through the runner: run `aq init --embedded` (or `--proxy`, `--hybrid`) once,
then `python examples/<target>/demo.py`. The `DEMO_*` variables are only set by the runner; without them the client talks to
the real provider.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `no Postgres for the scratch database` | Start Docker, or pass `--dsn postgresql://postgres:<password>@127.0.0.1:<port>/postgres` for a throwaway server. |
| `ModuleNotFoundError` for the framework | `pip install -r examples/<target>/requirements.txt` in the same environment that runs the runner. Some frameworks conflict with each other: use one virtual environment per framework. |
| `[context-compiler] CC_URL or a credential is not set` | Autowire found no configuration. The runner sets it; in your project run `aq init --embedded`. It fails soft: the app runs unchanged. |
| The dashboard figures are zero straight after the run | Ingest is asynchronous; the runner waits for the rows the provider's call count says to expect. Re-read with `--keep`. |
| Slow first start (a minute or two) | The scratch dashboard creates its schema on a fresh database, and a framework's first import can be slow. |

## Adding a demo

Create `examples/<name>/demo.py` that does `import context_compiler.autowire`, reads the provider URL from the `DEMO_*`
variables (so the runner can point it at the scripted provider), and drives `_common/workload.drive(ask)`. Add a row to
[_common/registry.py](_common/registry.py), a `requirements.txt` and a README with the headings above.
