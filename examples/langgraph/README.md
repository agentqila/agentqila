# LangChain / LangGraph

A LangChain agent (`create_agent`, which runs on LangGraph) with one tool, governed through autowire plus `govern(chat_model)`.

**Status:** verified run: executed offline against the labelled scripted provider on a real scratch dashboard, 2026-11-22.

## What it shows

- The first import governs the OpenAI client LangChain creates; `govern(model)` adds the framework hooks.
- The dashboard shows the LangGraph nodes as agents (`model`, `tools`), each with its own run structure.

## Prerequisites

- Python 3.10 or newer (verified on 3.12), and Docker (the runner starts a throwaway Postgres container and removes it) or an admin
  DSN of a throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet). See the [quick start](../../docs-site/docs/getting-started/quick-start.md).

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/langgraph/requirements.txt
```

## Run it with no key

```bash
python examples/run_demo.py langgraph
```

The runner starts a scratch dashboard (a real one, on a free port, with a temp data directory and a scratch Postgres
database whose name starts `cc_test`), runs `demo.py` twice (first with `CC_AUTOWIRE=off`, then wired), reads the
dashboard rows back and prints them. The model provider is the **scripted provider**: a stand-in on a loopback port that
answers with `[scripted provider] ...`, makes no real model call and costs nothing. Its token counts are its own estimate of
the bytes it was sent (`len / 4`), applied the same way to both runs, so the difference is real bytes that did not reach it.
Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760).

What a run printed (langchain 1.5.2, langgraph 1.2.24, langchain-openai 1.8.5):

```text
starting the scratch stack (real dashboard) ...

[1/2] langgraph WITHOUT AgentQila (CC_AUTOWIRE=off), against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 5074 input tokens.
    secret turn -> answered: [scripted provider] received about 5099 input tokens.

[2/2] langgraph WITH AgentQila, against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 3333 input tokens.
    secret turn -> answered: [scripted provider] received about 3319 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10443
  with AgentQila:    6883   saved 3560 (34%)
  provider calls: 4 without, 4 with
dashboard rows (read back from the dashboard API):
  path=embedded  runs=2 requests=4 input_tokens=6883 cost_usd=0.00109 compression_tokens_saved=2222 warned=0 blocked=2
guard rule firings: embedded:blocked, embedded:blocked
agent registry (source = how the agent reaches the control plane):
  model                    source=embedded  runs=2 requests=4 cost_usd=0.00109
  tools                    source=embedded  runs=2 requests=0 cost_usd=0.0
pipeline graph: model: 42 nodes, tools: 42 nodes

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep` to leave the stack up, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): one row per run, `path=embedded`, with `requests`, `input_tokens`, `cost_usd`,
  `compression_tokens_saved` and `blocked`. Open the run to see the steps.
- **Runs > Topology** (`/w/<workspace>/runs/topology`) and the agent's pipeline graph: the stages that ran on each request.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn, with the action taken.
- **Cost > Agents** (`/w/<workspace>/cost/agents`) and **Cost > Savings** (`/w/<workspace>/cost/savings`): spend per agent and
  the tokens the compiler saved.
- **Connect > Applications** (`/w/<workspace>/connect/applications`): the application the credential belongs to.

## Put it in your own project

```python
import context_compiler.autowire as cc_wire
from langchain_openai import ChatOpenAI

cc = cc_wire.status()
model = cc.govern(ChatOpenAI(model="gpt-4o-mini", use_responses_api=False))

from context_compiler.embedded_langchain import GovernedMiddleware   # run id per invocation + tool check; keep it last
agent = create_agent(model, tools, middleware=[GovernedMiddleware(cc.rt)])
```
The embedded adapter governs Chat Completions, so `use_responses_api=False` is required.

Wire the project once with `aq init --embedded` (it writes `.env`: `CC_URL`, `CC_WORKSPACE`, `CC_CLIENT_ID`,
`CC_CLIENT_SECRET`, `CC_APPLICATION`; `aq init --undo` restores everything) and check it with `aq doctor`. See
[Autowire](../../docs/autowire.md).

## Run it against a real provider

Use your own key. It is read from the environment and never printed or stored.

```bash
export OPENAI_API_KEY=<your key>       # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py langgraph --live
```

`--live` sends the same calls to the real provider (this spends money) and skips the "without AgentQila" run
(it would pay twice); compare in the dashboard instead. In your own project, with the `.env` that `aq init --embedded`
wrote, run `python examples/langgraph/demo.py` directly: the `DEMO_*` variables are only set by the runner, so the client
talks to the real provider. Override the model with `OPENAI_MODEL (default gpt-4o-mini)`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no Postgres for the scratch database` | Docker is not running. Start it, or pass `--dsn postgresql://postgres:<password>@127.0.0.1:<port>/postgres` for a throwaway server. |
| `[context-compiler] CC_URL or a credential is not set ... the application runs unchanged` | Autowire found no configuration (the runner sets it; in your project run `aq init --embedded`). It fails soft by design. |
| The "with" figure equals the "without" figure | Autowire did not wire (see the warning line on stderr), or the framework object was not governed: `aq doctor` says which. |
| `secret turn` shows `answered` although a guard fired | The guard blocked the secret-shaped string and the model answered the rest; the dashboard row says `blocked=1`. |
| `unsupported_client ... Responses API` | `ChatOpenAI(use_responses_api=True)` is refused by the adapter; pass `use_responses_api=False`. |
