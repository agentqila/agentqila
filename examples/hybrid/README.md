# Hybrid: embedded agents and Claude Code through the proxy, one application

Two agents embedded in your app (autowired) and Claude Code (or any client) through the proxy, all attributed to **one
application**, so the dashboard shows one registry with a `source` per agent.

**Status:** verified run: executed offline against the labelled scripted provider, the real proxy and a real scratch dashboard,
2026-11-22 (the proxied half is a scripted client, not the real CLI).

## What it shows

- `aq init --hybrid` sets up both halves for one application: an `.env` for the embedded SDK, and the proxy settings for Claude
  Code and Codex.
- In hybrid mode the SDK client keeps the provider's own URL. A client pointed at the proxy from inside an embedded
  application is refused (`embedded_behind_proxy`), because the call would be governed twice.
- The two paths make the same decisions. One difference is intended (D1 in [autowire-parity.md](../../docs/autowire-parity.md)):
  a secret-shaped string is **blocked** by the embedded runtime and **warned on, then forwarded** by the proxy.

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
pip install -r examples/hybrid/requirements.txt
```

## Run it with no key

```bash
python examples/run_demo.py hybrid
```

The runner runs the embedded app (`demo.py`: agents `planner` and `summarizer`) and the proxied session (`../claude-code/demo.py`)
once straight to the scripted provider, then again with AgentQila. Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`.

What a run printed:

```text
starting the scratch stack (real dashboard, real proxy) ...

[1/2] without AgentQila (straight to the [scripted provider]):
  embedded app:
    planner    -> answered: [scripted provider] received about 5054 input tokens.
    summarizer -> answered: [scripted provider] received about 5080 input tokens.
  client session:
    tool turn   -> answered: [scripted provider] received about 5054 input tokens.
    secret turn -> answered: [scripted provider] received about 5080 input tokens.

[2/2] with AgentQila (against the [scripted provider]):
  embedded app (autowire; the SDK keeps the provider's own URL):
    planner    -> answered: [scripted provider] received about 3313 input tokens.
    summarizer -> answered: [scripted provider] received about 3300 input tokens.
  client session through the proxy:
    tool turn   -> answered: [scripted provider] received about 3314 input tokens.
    secret turn -> answered: [scripted provider] received about 3339 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 20708
  with AgentQila:    13667   saved 7041 (34%)
dashboard rows (read back from the dashboard API):
  path=embedded  runs=2 requests=4 input_tokens=6794 cost_usd=0.007274 compression_tokens_saved=2222 warned=0 blocked=2
  path=proxy     runs=2 requests=4 input_tokens=6873 cost_usd=0.007353 compression_tokens_saved=2222 warned=2 blocked=0
guard rule firings: proxy:warned, proxy:warned, embedded:blocked, embedded:blocked
agent registry (source = how the agent reaches the control plane):
  claude_code              source=proxied   runs=2 requests=4 cost_usd=0.007353
  planner                  source=embedded  runs=1 requests=2 cost_usd=0.00365
  summarizer               source=embedded  runs=1 requests=2 cost_usd=0.003624
pipeline graph: claude_code: 42 nodes, planner: 42 nodes, summarizer: 42 nodes

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): rows with `path=embedded` and `path=proxy` side by side.
- The **agent registry** (`/w/<workspace>/agents`): `planner` and `summarizer` with `source=embedded`, `claude_code` with
  `source=proxied`.
- **Guard > Security** (`/w/<workspace>/guard/security`): `embedded:blocked` and `proxy:warned` for the same secret-shaped string.
- **Connect > Applications** (`/w/<workspace>/connect/applications`): the one application with both integration paths.

## Put it in your own project

```bash
aq init --hybrid        # shows the diff, asks, backs up; writes .env and the Claude Code / Codex proxy settings
aq doctor               # checks both halves
```

```python
import context_compiler.autowire   # first import of your app; agents named with rt.exec_scope("agent", "planner")
```

Claude Code then goes through the proxy with no code change. See [Autowire](../../docs/autowire.md).

## Run it against a real provider

Use your own key; it is read from the environment and never printed or stored.

```bash
export ANTHROPIC_API_KEY=<your key>     # PowerShell: $env:ANTHROPIC_API_KEY = "<your key>"
python examples/run_demo.py hybrid --live
```

`--live` spends money; the embedded half calls the provider directly and the proxied half goes through the proxy to the real
Anthropic API (the real `claude` CLI is used for that half: it must be installed).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `embedded_behind_proxy` | The SDK client's base URL points at the proxy. In hybrid mode only Claude Code and Codex use the proxy. |
| `the proxy is part of a source checkout` | Run from a clone, or set `CC_PROXY_SCRIPT`. |
| `no Postgres for the scratch database` | Start Docker or pass `--dsn`. |
