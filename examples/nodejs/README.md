# Node.js (OpenAI client, embedded runtime)

The OpenAI Node client with the AgentQila embedded runtime from `sdk/nodejs`. Node has no one-line autowire: you open the
runtime from the environment and wrap each client.

**Status:** verified run: executed offline against the labelled scripted provider on a real scratch dashboard, 2026-11-22
(Node 20, openai 4.x).

## What it shows

- `Runtime.fromEnv()` reads `CC_URL` and a credential (`CC_CLIENT_ID` + `CC_CLIENT_SECRET` + `CC_WORKSPACE`, or `CC_TOKEN`);
  `rt.wrap(client)` governs the client. In local mode `fromEnv()` answers `null` and the client is left alone.
- The Node runtime compresses OpenAI chat requests and Anthropic messages, scans for secrets and checks budgets exactly as the
  Python runtime does (the Rust core is shared). The run rows show `compression_tokens_saved=0` for Node: that fact is not
  uploaded by the embedded runtime yet (gap G1 in [autowire-parity.md](../../docs/autowire-parity.md)); the provider's own count
  below is the honest measure.

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md).
- Node 18 or newer and the Rust-built native module for `sdk/nodejs` (`npm run build:native` in `sdk/nodejs`; it is
  git-ignored and needs the Rust toolchain).
- The runner is Python (it starts the dashboard); the demo itself is Node.

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
(cd sdk/nodejs && npm run build:native)
(cd examples/nodejs && npm install)
```

`npm install` links the local SDK (`"context-compiler": "file:../../sdk/nodejs"`) and installs `openai`.

## Run it with no key

```bash
python examples/run_demo.py nodejs
```

Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`.

What a run printed:

```text
starting the scratch stack (real dashboard) ...

[1/2] nodejs WITHOUT AgentQila (CC_AUTOWIRE=off), against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 5049 input tokens.
    secret turn -> answered: [scripted provider] received about 5075 input tokens.

[2/2] nodejs WITH AgentQila, against the [scripted provider]:
    tool turn   -> answered: [scripted provider] received about 3308 input tokens.
    secret turn -> answered: [scripted provider] received about 3295 input tokens.

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10347
  with AgentQila:    6788   saved 3559 (34%)
  provider calls: 4 without, 4 with
dashboard rows (read back from the dashboard API):
  path=embedded  runs=4 requests=4 input_tokens=6788 cost_usd=0.001076 compression_tokens_saved=0 warned=0 blocked=2
guard rule firings: embedded:blocked, embedded:blocked

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): one row per run, `path=embedded`, with `requests`, `input_tokens`, `cost_usd`, `blocked`.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn and the action taken.
- **Runs > Topology** (`/w/<workspace>/runs/topology`) and the agent registry: the stages that ran per request.
- **Cost > Savings** (`/w/<workspace>/cost/savings`).

## Put it in your own project

```js
const OpenAI = require('openai')
const { Runtime } = require('context-compiler/embedded')

const rt = await Runtime.fromEnv()              // CC_URL + a credential; null in local mode
const client = rt ? rt.wrap(new OpenAI()) : new OpenAI()
// ... use `client` as usual; await rt.close() before exit to flush the last records
```

`aq init --embedded` writes the `CC_*` values to `.env` (Node reads the real environment, so export them or load the file
with your usual dotenv tool). Anthropic works the same way: `rt.wrap(new Anthropic())`.

## Run it against a real provider

Use your own key; it is read from the environment and never printed or stored.

```bash
export OPENAI_API_KEY=<your key>       # PowerShell: $env:OPENAI_API_KEY = "<your key>"
python examples/run_demo.py nodejs --live
```

`--live` spends money and skips the "without AgentQila" run. With your own `.env` exported, `node examples/nodejs/demo.js`
runs the same script directly (the `DEMO_OPENAI_BASE_URL` variable is only set by the runner). `OPENAI_MODEL` overrides the model.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Cannot find module 'context-compiler/embedded'` | Run `npm install` in `examples/nodejs`. |
| An error about the native module | Build it: `(cd sdk/nodejs && npm run build:native)` (needs Rust). |
| `runtime_shared_only` | The dashboard is in local mode; the embedded runtime needs shared mode. The runner's scratch dashboard is in shared mode. |
| `no Postgres for the scratch database` | Start Docker or pass `--dsn`. |
