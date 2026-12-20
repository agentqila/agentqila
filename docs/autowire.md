# Autowire: one line, three modes

```python
import context_compiler.autowire   # that is the integration
```

With `CC_URL` and a credential in the environment (or in the `.env` that `aq init` wrote), every OpenAI, Anthropic, Cohere,
google-genai and Bedrock client created afterwards is governed (the same Rust decisions as the proxy: tool verdicts, budgets,
secret guard, compression), the installed agent frameworks get their process-wide hooks, and a call to a model provider that did
not go through a governed client is recorded as a `bypass:` node. Compression covers Anthropic, OpenAI chat and Responses, Cohere v2 chat,
Gemini `generateContent` and Bedrock Converse / ConverseStream bodies; `countTokens` and Bedrock `InvokeModel` are not compressed. Converse, Gemini and Cohere compression is verified against fixtures only, never against a live AWS, Google or Cohere call (see autowire-parity.md). A client your application created *before* the import line is
governed too: autowire finds the live, ungoverned provider clients and wraps them in place (`CC_AUTOWIRE_ADOPT=0` turns that off;
the egress tripwire then records their calls as bypasses). `context_compiler.autowire()` does the same and returns what it
did (`strict=True`, `application="name"`, `env_file=` are options).

## From nothing to a wired, visible dashboard

```
pip install "agentqila[local]"     # until it is published: python python/build_wheel.py, then pip install the wheel[local]
aq up                                     # database + dashboard + proxy, one command
aq init                                   # shows a diff, asks, wires this project and Claude Code / Codex
aq doctor                                 # every link checked
```

then `import context_compiler.autowire` in your app. `aq demo` runs the whole pipeline on a throwaway stack first, with no key and
no spend. See the [quick start](../docs-site/docs/getting-started/quick-start.md).

## Agents: `register_agents`

Autowire also enrols each agent it governs, so **Workspace > Agents** gets a per-agent row without registering IDs by hand first.
For every framework object `govern` takes (a CrewAI agent, an OpenAI Agents `Agent`, a Strands agent, ...) it reads the agent's own
`name` / `agent_name` / `role` (else the class name, reduced to `[A-Za-z0-9_.-]`, at most 64 characters; never a prompt or payload) and:

| `register_agents` (or env `CC_AUTOWIRE_REGISTER_AGENTS`) | An id the application already lists | An id it does not list |
|---|---|---|
| `propose` (default) | connects (heartbeats every 30 s) | a **pending proposal**: the row shows *Awaiting approval* and an administrator approves it in one click; it connects at the next look (every 60 s), no restart |
| `auto` | connects | asks the server to register it; the server does so only when the workspace setting `agents.auto_register` is on (default off), else it stays pending. A dismissed id is never auto-registered |
| `off` | nothing | nothing |

```python
cc = context_compiler.autowire(register_agents="propose")
cc.agents          # {"connected": ["planner"], "pending": ["writer"]}
cc.agent("writer") # enrol by name when you do not use `govern`: connected | pending | dismissed | failed | off
```

It never raises into your app: an outage or a refusal leaves the agent `failed` and it is looked at again later. Nothing is
registered without an administrator, except by the opt-in workspace setting. Administrators: `GET /api/w/{ws}/agent-proposals`,
`POST /api/w/{ws}/agent-proposals/{application}/{agent}/approve|dismiss`, `PUT /api/w/{ws}/agent-proposals/settings`
`{"auto_register": true}`.

**Proxied agents (`X-CC-Agent`).** The proxy cannot see framework objects, so a caller states the agent: send `X-CC-Agent: planner`
(`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`) together with an application token. When the application registers `planner`, the run is recorded
under `planner`, the same name autowire records. An id the application does not list is never registered by the proxy: it becomes the
same pending proposal as above and the run stays under the client label (for example `claude_code`). Without an application token, or
with an invalid value, the header is ignored. The header is stored on the run (never in content) and is not forwarded to the provider.
Workspace > Agents shows, for proxied agents, their last proxied request and 24 h run and request counts; this is activity, never an
online state.

### AWS AgentCore Runtime

Step by step, with both routes and what to check: [agentcore-runbook.md](agentcore-runbook.md).

```python
from context_compiler.cloud_agentcore import entrypoint

@entrypoint(app, agent="researcher")   # default: CC_AGENT, else the runtime name on the context, else the function name
def handler(payload, context): ...
```

The first invocation connects the agent (or reports it as a pending proposal). AgentCore scales to zero and starts one process
per session, so presence is sent **only while an invocation runs**: one heartbeat at boot, one when each invocation starts,
then the usual 30 s pace; an idle runtime sends none and so is not kept awake or billed for it. Between sessions the row
therefore reads *Not seen recently* (true: nothing is running) while its runs and evidence counts stay. A full instance roster
(1000 per application) makes room from instances unseen for an hour instead of refusing new sessions. Not verified against the
real `bedrock-agentcore` package.

**No code at all: OpenTelemetry.** AgentCore (and any agent framework that emits GenAI OpenTelemetry spans) can instead export
traces to AgentQila with environment variables only: `OTEL_EXPORTER_OTLP_ENDPOINT=<dashboard URL>`,
`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` and `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer ccwt_...`. The agent appears
as **Observed only**: its model calls are seen after the fact and are never blocked, redacted or compressed. See
[observe-only-ingest.md](observe-only-ingest.md).

## `aq up`, `aq status`, `aq down`

`aq up` starts, in order and each waited for: the database, the dashboard (<http://127.0.0.1:8741>) and the proxy (<http://127.0.0.1:8760>).
It is idempotent (a running stack is left alone and described), and a half-dead one is repaired. State lives in `~/.context-compiler/up/`
(`--home` or `CC_UP_HOME` moves it): `stack.json` (ports and pids, no secret), `secrets.json` and `admin-password.txt` (owner-only), `logs/`,
and the embedded database. The services run in a private `HOME` there, so they never read or change another AgentQila install.

* **Admin password.** Created the way the dashboard creates its own (random, stored hashed) but before the dashboard starts, so it is
  written to `admin-password.txt` and never to a log or the terminal. `aq up` prints the file's path; `aq up --show-password` prints it once.
* **Database.** The dashboard's store is Postgres only (row-level security, hundreds of tables), so SQLite is not an option. `aq up` uses, in order:
  your admin DSN (`--dsn` / `CC_UP_DSN`); an embedded Postgres when `pgserver` is installed (the `local` extra: the real server binaries in a
  data folder under the state directory, loopback only, a random superuser password in an owner-only file, no Docker); a Docker container
  (`cc-postgres`, volume `cc-postgres-data`, loopback only); otherwise it refuses and lists those three ways out.
* **Ports.** 8741 and 8760; a busy port is a refusal that names the flag (`--dashboard-port`, `--proxy-port`), never a silent move.
  `aq init`, `aq status` and `aq doctor` follow whatever `aq up` recorded.
* **Provider keys.** The proxy forwards to `--upstream` (default `https://api.anthropic.com`) and passes through `ANTHROPIC_API_KEY` /
  `OPENAI_API_KEY` from the environment `aq up` is run in; they are not stored.
* `aq status` exits 0 (all up), 1 (some up) or 2 (none), `--json` for scripts. `aq down` stops the proxy, the dashboard and the database it started.
  The installed package also provides `aq proxy` (the proxy in this terminal) and `cc-dashboard`.

## It never breaks your app

| Situation | What happens |
|---|---|
| no `CC_URL` / credential | one warning on stderr, nothing is patched, the app runs as before |
| dashboard down, credential refused, application mismatch | the same: one warning naming the reason, nothing patched |
| `strict=True` or `CC_AUTOWIRE_STRICT=1` | the same conditions raise `RuntimeError("autowire: <reason>")` instead (opt-in) |
| `CC_AUTOWIRE=off` | does nothing |
| imported twice, `importlib.reload`, `import ...` and `context_compiler.autowire()` together | one wiring; the later calls return the first result |
| an installed framework version the adapter cannot govern (for example `langchain` older than 1.4.4) | that framework alone is left unhooked, with one warning naming the framework, the installed version and the version needed; provider clients stay governed. Any other failure part-way undoes every patch, so the app runs exactly as before |
| an installed framework with no embedded adapter | listed in `not_wired` and warned about once, never skipped silently |
| the dashboard goes away AFTER start-up | see below |

### When the control plane goes away after start-up: `CC_AUTOWIRE_ON_OUTAGE`

The runtime keeps using the policy bundle it holds (at most 5 minutes). After that a **model call** follows `CC_AUTOWIRE_ON_OUTAGE`:

| Value | A model call with no live bundle |
|---|---|
| `block` | refused (`policy_unavailable`, HTTP 503): the product's fail-closed guarantee; nothing reaches the provider |
| `allow` | sent exactly as your app made it (no policy, compression or guard), counted and logged as **degraded** until the control plane answers; governed calls resume by themselves |
| unset / `auto` (default) | `allow` when `CC_URL` is a loopback address (a laptop running its own stack: stopping the dashboard must not break your app), `block` for any other control plane (a shared install: governance outranks availability) |

Always blocked, in both modes: tool checks (a tool that cannot be checked does not run), a credential or workspace the control plane
*answered* with a refusal, an invalid bundle, a closed runtime. A typo in the value falls back to the default and warns. The marker: a
`WARNING` log when an episode starts and when it ends (with the number of ungoverned calls), `autowire.status().degraded` and
`rt.status()["degraded"]` (`calls`, `episodes`, `pending`, `recovered`), and a `degraded:control_plane_outage` execution node queued when
the control plane is back (under the run in scope, or under a run of its own when none is).

## What it covers

Streaming (Anthropic messages, OpenAI chat, OpenAI Responses), the Responses API, async clients, threads sharing one client, `multiprocessing`
workers (spawn) and forked workers (a preloaded gunicorn/uvicorn app: the runtime resets itself in the child), notebooks (the `.env` is found from
the working directory; re-running the import cell is a no-op) and clients created before the import are exercised against a real stack in
`python/tests/test_autowire_robust_pg.py`. Codex speaks the Responses API through the proxy: `aq init --proxy` (and `aq adopt apply codex`) select a custom provider,
`model_provider = "agentqila"` with a `[model_providers.agentqila]` table (`base_url = "<proxy>/v1"`, `wire_api = "responses"`,
`http_headers = { "X-CC-Token" = "<proxy token>" }`). Codex then uses HTTP + SSE and needs no OpenAI key (the proxy adds the provider
key). The top-level `openai_base_url` is not used: with it Codex 0.179 talks the Responses API over a WebSocket, which the proxy refuses
(`unsupported_transport`), and sends no AgentQila token (401). Only that table and `model_provider` are edited; comments and other
tables are kept, and `--undo` restores the file byte for byte.
Configuration lookup: the real environment wins; the nearest `.env` from the working directory upward (or `CC_ENV_FILE`) is read for `CC_*`
keys only, so another program's keys in the same file are never touched.

## Setup: `aq init`

```
aq init --embedded     # a Python app: writes .env (CC_URL, CC_WORKSPACE, CC_CLIENT_ID, CC_CLIENT_SECRET, CC_APPLICATION)
aq init --proxy        # Claude Code / Codex / SDKs point at the proxy (http://127.0.0.1:8760)
aq init --hybrid       # both, ONE application: embedded agents in your app and Claude Code through the proxy
aq init --undo         # restore everything from the latest backup
```

With no flags it chooses the mode from what it detects. It finds the stack `aq up` started (URLs, workspace and the admin password file),
detects Claude Code, Codex and the installed Python SDKs/frameworks, prints the exact diff of every file it would change (secret values are
masked), asks `Apply these changes? [y/N]`, writes a timestamped backup under `.cc/backups/` and only then mints the credential through the dashboard
API. It edits only `.env`, `~/.claude/settings.json` and `~/.codex/config.toml`, never a shell profile or your source. In hybrid mode the SDK clients
keep the provider's own URL (a client pointed at the proxy is refused `embedded_behind_proxy`); only Claude Code and Codex go through the proxy.

**Proxy mode for your own Python program.** `aq init --proxy` (and `aq adopt apply <sdk or framework> --mode proxy`) write
`OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` and `CC_PROXY_TOKEN` to `.env`, but the OpenAI and Anthropic SDKs read only the process
environment, never `.env`. Your program must load it itself (`from dotenv import load_dotenv; load_dotenv()`, `pip install python-dotenv`,
or export the variables) and pass the proxy token as the API key, for example `OpenAI(api_key=os.environ["CC_PROXY_TOKEN"])`; the proxy
adds the real provider key. Without both, the calls go straight to the provider, ungoverned. The plan prints both as notes.
Embedded mode does not need this: `autowire()` reads `.env` itself.

**Claude Agent SDK.** `autowire(framework="claude-agent")` patches `claude_agent_sdk.query` and `ClaudeSDKClient`, so their options go
through a local relay (model calls) and a `PreToolUse` hook (tools), as `governed_query` does. Call it before the agent runs: a `query`
function saved in a variable before autowire ran is not governed, and a custom transport is refused (`unsupported_client`).
Sign-in for the dashboard API: the `aq up` password file, else `CC_ADMIN_TOKEN` / `CC_ADMIN_PASSWORD`, else a hidden prompt at a terminal.

| Situation | Behaviour |
|---|---|
| run it again | nothing minted, nothing written: "already wired" (`--rotate` mints new credentials) |
| a `~/.claude` or `~/.codex` that does not exist | created, only when that client is detected |
| `ANTHROPIC_BASE_URL` / Codex `model_provider` already set to something else | listed as `# CONFLICT`; with `--yes` refused unless `--force`; interactive question says it replaces them |
| other `ANTHROPIC_CUSTOM_HEADERS` lines | kept; only the `X-CC-Token` line is set |
| settings file with a BOM or CRLF | both survive; a file that is not valid JSON is left untouched |
| a plain-`http://` loopback dashboard | the core adds `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1` to `.env` (the runtime refuses plain http otherwise) |
| WSL | a note: 127.0.0.1 in WSL is not Windows'; pass `--dashboard`/`--proxy-url` if the stack runs on the other side |
| `--dry-run` | the diff only; no sign-in, nothing minted or written |
| `--yes` (CI) | no question; refuses conflicts without `--force`; no terminal and no `--yes` is a clear refusal, not a traceback |
| `--undo` after you edited a file | refused, naming the files, nothing changed; `--undo --force` restores the backups anyway |
| a git repository that does not ignore `.env` | a warning (`.env` holds a client secret) |

## Check it: `aq doctor`

In a project wired by `aq init` (or with `--wiring`), `aq doctor` checks the wiring for the recorded mode and says exactly what to fix:
dashboard reachable, credential valid, application bound, policy bundle fetched and verified, a heartbeat accepted, proxy reachable,
Claude Code and Codex pointing at the proxy, and **the proxy token valid**: one loopback `GET /__cc_whoami` to the proxy carrying the
token on record, answered by the proxy's own resolver (nothing is forwarded, no model is called, nothing is echoed). Exit 0 all good, 1
warnings, 2 failures. `aq doctor --install` runs the install checks.

## See it: `aq demo`

```
aq demo --embedded | --proxy | --hybrid [--live] [--dsn ADMIN_DSN] [--no-open] [--no-wait]
```

Runs the real pipeline on a throwaway stack (a real dashboard on a scratch Postgres database, the real runtime and/or proxy) and
prints what was measured: tokens before and after, the guard acting on a secret-shaped string, the agents in the registry with their
`source`, the pipeline graph. Without `--live` the model provider is a **scripted provider** and every output line says so; its token
counts are its own estimate of the bytes it was sent. "Before" is measured by sending the same requests straight to it. With `--live`
the same calls go to the real provider with your `ANTHROPIC_API_KEY` (this spends money; not run in CI). The database is `--dsn`, else an
embedded Postgres (`pip install "agentqila[local]"`), else a throwaway Docker container. The proxy is part of the installed package, so every
mode runs from a plain pip install.

Which agents and tools have which capability (compression, evaluation, guard, FinOps and more), and which gaps cannot be closed: see [capability-coverage.md](capability-coverage.md).

## Proxy and embedded compared

See [autowire-parity.md](autowire-parity.md): the same scripted calls through both, what is identical and every difference, intentional or listed.

## Packaging

`pip install agentqila` exposes the console scripts `cc`, `context-compiler`, `cc-dashboard`, the module `context_compiler.autowire` and
`aq proxy`. Nothing is published by this change. `python python/build_wheel.py` is the wheel build step: it copies the proxy into
`context_compiler/_proxy/`, checks that the committed dashboard bundle (`python/context_compiler/dashboard/static/`, built from `dashboard/` with
`npm run build`) is present and not older than the sources, runs `maturin build --release` for the running Python (once per Python version and OS in
CI), and verifies that the wheel contains the core, the dashboard, the proxy and the console scripts.

## A real run (hybrid, scripted provider)

Output of `aq demo --hybrid --no-open --no-wait` from this branch on 2026-11-22 (scratch Postgres, real dashboard and proxy; the provider is the
labelled scripted provider). Ports and ids differ per run. Both paths now record the same compression savings (gap G1 in autowire-parity.md is closed).

```
using the Postgres you named ...
starting the scratch stack (real dashboard, real proxy) ...

AgentQila demo (hybrid); provider: scripted provider (no real model call, no spend)
------------------------------------------------------------------------------
embedded calls:
  planner                    plain   -> ok
  planner                    rows    -> ok
  summarizer                 rows    -> ok
  summarizer                 secret  -> ok
proxied calls:
  claude-code-style session  plain   -> 200
  claude-code-style session  rows    -> 200
  claude-code-style session  secret  -> 200

tokens the provider received (scripted provider's own estimate of the bytes it was sent):
  before (same requests, straight to the provider): 15194
  after  (embedded):                            6568
  after  (proxied):                             3372
  after  (total):                               9940   saved 5254 (35%)

dashboard rows written (read back from the dashboard):
  path=embedded  runs=2 requests=4 input_tokens=6568 cost_usd=0.021144 compression_tokens_saved=2222 warned=0 blocked=1
  path=proxy     runs=3 requests=3 input_tokens=3372 cost_usd=0.011196 compression_tokens_saved=1111 warned=1 blocked=0
guard rule firings (requests the secret guard acted on: warned, redacted or blocked): proxy:warned, embedded:blocked
agent registry (source = how the agent reaches the control plane):
  claude_code            source=proxied   runs=3 requests=3 cost_usd=0.011196
  planner                source=embedded  runs=1 requests=2 cost_usd=0.0105
  summarizer             source=embedded  runs=1 requests=2 cost_usd=0.010644
pipeline graph per agent: claude_code: 42 nodes, planner: 42 nodes, summarizer: 42 nodes

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs  (sign-in user and password: <temp dir>\signin.txt)
(took 67 s from start to these numbers)
```

Reading it: the embedded agents (`planner`, `summarizer`) and the proxied Claude Code-style session belong to one application and appear in one
registry with a `source`; the embedded row's `compression_tokens_saved` is the sum of its two compressed calls (2 x 1111, the proxy's figure for the
same body); the secret-shaped string is warned on by the proxy and blocked by the embedded runtime (difference D1).
