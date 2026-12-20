# AutoGen (AgentChat)

An AutoGen `AssistantAgent` with a tool and `reflect_on_tool_use`, governed through autowire plus `govern(agent)`.

**Status:** verified run: executed offline against the labelled scripted provider on a real scratch dashboard, 2026-11-22.

## What it shows

- The first import governs the OpenAI client AutoGen builds; `govern(agent)` checks each tool and structures the run.
- This demo found and fixed a real bug: AutoGen picks the keyword arguments it passes to the OpenAI client with `inspect.getfullargspec`, and the patched constructor hid them, so `base_url` was dropped and the call went to the public API (fixed in `embedded_clients.py`, with a test).

## Prerequisites

- Python 3.10 or newer (verified on 3.12), and Docker (the runner starts a throwaway Postgres container and removes it) or an admin
  DSN of a throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet). See the [quick start](../../docs-site/docs/getting-started/quick-start.md).

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/autogen/requirements.txt
```

## Run it with no key

```bash
python examples/run_demo.py autogen
```

The runner starts a scratch dashboard (a real one, on a free port, with a temp data directory and a scratch Postgres
database whose name starts `cc_test`), runs `demo.py` twice (first with `CC_AUTOWIRE=off`, then wired), reads the
dashboard rows back and prints them. The model provider is the **scripted provider**: a stand-in on a loopback port that
answers with `[scripted provider] ...`, makes no real model call and costs nothing. Its token counts are its own estimate of
the bytes it was sent (`len / 4`), applied the same way to both runs, so the difference is real bytes that did not reach it.
Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760).

What a run printed (autogen-agentchat 0.7.5, autogen-ext 0.7.5, openai 3.57.0):

```text
starting the scratch stack (real dashboard) ...

[1/2] autogen WITHOUT AgentQila (CC_AUTOWIRE=off), against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 5015 input tokens.
    secret turn -> answered: [scripted provider] received about 5186 input tokens.

[2/2] autogen WITH AgentQila, against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 3274 input tokens.
    secret turn -> answered: [scripted provider] received about 3406 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10355
  with AgentQila:    6834   saved 3521 (34%)
  provider calls: 3 without, 3 with
dashboard rows (read back from the dashboard API):
  path=embedded  runs=2 requests=3 input_tokens=6834 cost_usd=0.001068 compression_tokens_saved=2222 warned=0 blocked=1
guard rule firings: embedded:blocked
agent registry (source = how the agent reaches the control plane):
  analyst                  source=embedded  runs=2 requests=3 cost_usd=0.001069
pipeline graph: analyst: 42 nodes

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
from autogen_agentchat.agents import AssistantAgent

agent = cc_wire.status().govern(AssistantAgent("analyst", model_client=model_client, tools=[my_tool]))
```

Wire the project once with `aq init --embedded` (it writes `.env`: `CC_URL`, `CC_WORKSPACE`, `CC_CLIENT_ID`,
`CC_CLIENT_SECRET`, `CC_APPLICATION`; `aq init --undo` restores everything) and check it with `aq doctor`. See
[Autowire](../../docs/autowire.md).

## Run it against a real provider

Use your own key. It is read from the environment and never printed or stored.

```bash
export OPENAI_API_KEY=<your key>       # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py autogen --live
```

`--live` sends the same calls to the real provider (this spends money) and skips the "without AgentQila" run
(it would pay twice); compare in the dashboard instead. In your own project, with the `.env` that `aq init --embedded`
wrote, run `python examples/autogen/demo.py` directly: the `DEMO_*` variables are only set by the runner, so the client
talks to the real provider. Override the model with `OPENAI_MODEL (default gpt-4o-mini)`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no Postgres for the scratch database` | Docker is not running. Start it, or pass `--dsn postgresql://postgres:<password>@127.0.0.1:<port>/postgres` for a throwaway server. |
| `[context-compiler] CC_URL or a credential is not set ... the application runs unchanged` | Autowire found no configuration (the runner sets it; in your project run `aq init --embedded`). It fails soft by design. |
| The "with" figure equals the "without" figure | Autowire did not wire (see the warning line on stderr), or the framework object was not governed: `aq doctor` says which. |
| `secret turn` shows `answered` although a guard fired | The guard blocked the secret-shaped string and the model answered the rest; the dashboard row says `blocked=1`. |
| `Task was destroyed but it is pending` at exit | An AutoGen background task still open when the loop stops; harmless for the demo. |
