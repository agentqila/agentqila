# Codex through the proxy

Codex (or any OpenAI Responses API client) through the AgentQila proxy. Nothing is imported.

**Status:** verified run: executed offline against the labelled scripted provider on a real scratch dashboard, 2026-11-22 (the scripted client, not the real CLI).

## What it shows

- Codex is routed with a model-provider block whose `base_url` is the proxy's `/v1` and `wire_api = "responses"` (`scripts/codex_monitored.py` does this for one run without changing your Codex configuration).
- The keyless run uses a scripted CLIENT (the OpenAI SDK, Responses API, Codex's user agent); `--live` runs the real `codex` through the launcher with your own `OPENAI_API_KEY`.

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md). The proxy is `proxy/cc_proxy.py`
  in the checkout; the runner starts it for you on a free port.

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/codex/requirements.txt
```

## Run it with no key

```bash
python examples/run_demo.py codex
```

The runner starts a scratch dashboard and **the real proxy** on free loopback ports (temp data directory, scratch Postgres
database starting `cc_test`), registers an application, mints a workspace token, then runs `demo.py` twice: straight to the
**scripted provider** (a labelled stand-in on loopback; no real model call, no cost) and through the proxy. Its token counts
are its own estimate of the bytes it was sent (`len / 4`), applied the same way to both runs. Nothing touches
`~/.context-compiler`, the live dashboard (8741) or the live proxy (8760).

What a run printed:

```text
starting the scratch stack (real dashboard, real proxy) ...

[1/2] without AgentQila (straight to the [scripted provider]):
  client session:
    tool turn   -> answered: [scripted provider] received about 5034 input tokens.
    secret turn -> answered: [scripted provider] received about 5060 input tokens.

[2/2] with AgentQila (against the [scripted provider]):
  client session through the proxy:
    tool turn   -> answered: [scripted provider] received about 3293 input tokens.
    secret turn -> answered: [scripted provider] received about 3280 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10309
  with AgentQila:    6750   saved 3559 (35%)
dashboard rows (read back from the dashboard API):
  path=proxy     runs=2 requests=4 input_tokens=6750 cost_usd=0.00107 compression_tokens_saved=2222 warned=0 blocked=2
guard rule firings: proxy:blocked, proxy:blocked
agent registry (source = how the agent reaches the control plane):
  codex                    source=proxied   runs=2 requests=4 cost_usd=0.00107
pipeline graph: codex: 42 nodes

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep` to leave the stack up, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): rows with `path=proxy`, the client, `requests`, `input_tokens`, `cost_usd`,
  `compression_tokens_saved`, `warned`.
- **Runs > Topology** (`/w/<workspace>/runs/topology`): the pipeline stages per request.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn. The proxy **warns and
  forwards** it (it relaxes the secret block because coding agents read files that hold secrets); the embedded runtime blocks
  it. See [autowire-parity.md](../../docs/autowire-parity.md), difference D1.
- **Connect > Applications** (`/w/<workspace>/connect/applications`) and the **agent registry** (`source=proxied`).
- **Cost > Savings** (`/w/<workspace>/cost/savings`).

## Put it in your own project

```bash
aq init --proxy        # also detects Codex and edits ~/.codex/config.toml after showing the diff
python scripts/codex_monitored.py --api-key
```
See the [Codex guide](../../docs-site/docs/guides/codex.md). Codex runs at level O0 (no compression of its own history); the demo's request is a plain Responses call, so compression shows.

## Run it against a real provider

Use your own key; it is read from the environment and never printed or stored.

```bash
export OPENAI_API_KEY=<your key>       # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py codex --live
```

`--live` starts the same stack with the proxy forwarding to the real provider and runs the real client (this spends money). It
skips the "without AgentQila" run (it would pay twice); compare in the dashboard instead.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no Postgres for the scratch database` | Docker is not running. Start it, or pass `--dsn postgresql://postgres:<password>@127.0.0.1:<port>/postgres`. |
| `the proxy is part of a source checkout (proxy/cc_proxy.py)` | Run from a clone, or set `CC_PROXY_SCRIPT`. |
| HTTP 401 from the proxy | The workspace token header is missing or wrong: `ANTHROPIC_CUSTOM_HEADERS` (Anthropic style) or the `X-CC-Token` default header (OpenAI style). |
| `--live` says `codex is not on PATH` | Install Codex first; the keyless run does not need it. |
