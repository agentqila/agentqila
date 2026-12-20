# Integrate AgentQila with any agent framework

AgentQila governs model calls: every call is recorded as a run under your application, guard rules can refuse a call
before it reaches the provider, budgets and compression apply. Wiring a framework to it takes one command and at most a
couple of lines. Everything below was checked by a real run of `demo/integrate/run_demo.py` (output:
[demo/integrate/last_run.txt](../demo/integrate/last_run.txt)).

## See it yourself (no key, no spend)

```bash
python demo/integrate/run_demo.py            # optional: --venvs DIR (one virtualenv per framework), --dsn ADMIN_DSN
```

It starts a throwaway stack on ports 18741 / 18760 (never the default 8741 / 8760), a scripted provider in place of
OpenAI / Anthropic, and a stub HOME (your real `~/.claude` and `~/.codex` are not touched). For each framework it prints
what you add, runs a tiny real program, and checks from the dashboard API that the run is recorded under the right
application, that a guard rule refuses a call before the provider (the provider's own log is checked), that
`aq adopt verify` and `aq doctor --wiring` agree, and that `aq adopt undo` restores every file byte for byte.

## The three routes

| Route | What you do | Use it for |
|---|---|---|
| **1. Base URL** (proxy) | Point the client's base URL at the proxy and use the AgentQila proxy token as the API key | Any language, any HTTP client, code you cannot import into |
| **2. Adopter + one line** (embedded) | `aq adopt apply <framework>` writes `.env`; add `autowire(framework=...)` at start-up | Python apps you own: governed in-process, tools checked as they run |
| **3. CLI config** (proxy) | `aq adopt apply claude-code` / `codex` edits the CLI's settings file | Claude Code, Codex: no code at all |

Every route starts from a running stack (`aq up`) and is undone with `aq adopt undo <id>`. `aq adopt plan <id>` shows
the exact diff first; `aq adopt apply` asks before writing.

## Per framework (copy-paste)

| Framework (version tested) | Route | Run | Add to your code |
|---|---|---|---|
| Anthropic SDK (anthropic 2.22.0) | 1 | `aq adopt apply anthropic-sdk --mode proxy` | `from dotenv import load_dotenv; load_dotenv()` and `anthropic.Anthropic(api_key=os.environ["CC_PROXY_TOKEN"])` |
| OpenAI SDK (openai 3.72.0) | 2 | `aq adopt apply openai-sdk` | `from context_compiler.autowire import autowire; cc = autowire()` |
| LangChain / LangGraph (langchain 1.7.0, langchain-openai 1.8.11) | 2 | `aq adopt apply langchain` | `from context_compiler.autowire import autowire; cc = autowire(framework="langchain")` |
| CrewAI (crewai 1.15.52) | 2 | `aq adopt apply crewai` | `from context_compiler.autowire import autowire; cc = autowire(framework="crewai")` |
| OpenAI Agents SDK (openai-agents 0.27.0) | 2 | `aq adopt apply openai-agents` | `from context_compiler.autowire import autowire; cc = autowire(framework="openai-agents")` |
| Pydantic AI (pydantic-ai-slim 2.82.0) | 2 | `aq adopt apply pydantic-ai` | `from context_compiler.autowire import autowire; cc = autowire(framework="pydantic-ai")` |
| Claude Agent SDK, plain `query()` (claude-agent-sdk 0.2.199) | 2 | `aq adopt apply claude-agent` | `from context_compiler.autowire import autowire; cc = autowire(framework="claude-agent")` |
| Claude Code (2.1.326) | 3 | `aq adopt apply claude-code` | nothing |
| Codex CLI (codex-cli 0.179.0) | 3 | `aq adopt apply codex` | nothing |
| Anything else that speaks HTTP | 1 | `aq adopt apply openai-sdk --mode proxy` (or set the two values yourself) | base URL = `<proxy>/v1`, API key = `CC_PROXY_TOKEN` |

The autowire line goes before your agent or client is created. In the same way the registry also wires LlamaIndex,
Strands, AutoGen and Semantic Kernel (`aq adopt list` shows all of them and their status; Google ADK and Microsoft Agent
Framework are preview).

### Any other framework: two settings

Any SDK or framework that lets you set the provider base URL works through the proxy, in any language. Point it at
the proxy and send the AgentQila token as the key; the proxy adds the real provider key. A bare POST, no SDK:

```python
import os, httpx
from dotenv import load_dotenv; load_dotenv()          # the .env that `aq adopt apply ... --mode proxy` wrote
r = httpx.post(os.environ["OPENAI_BASE_URL"] + "/chat/completions",
               headers={"Authorization": "Bearer " + os.environ["CC_PROXY_TOKEN"]},
               json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]})
```

Anthropic-shaped clients use `ANTHROPIC_BASE_URL=<proxy>` (no `/v1`) and the token as `x-api-key`.

## What is governed

- **Recorded**: each call becomes a run under the application `aq adopt apply` created (path `proxy` or `embedded`),
  with model, tokens and cost. Embedded runs from a named framework are also tagged `framework:<id>`.
- **Guard rules**: a rule that matches refuses the call before the provider is contacted; your code gets a normal
  HTTP 400 error from its SDK (for example `BadRequestError: 400 AgentQila guard: rule ... blocked this request`), and
  the run is marked blocked.
- **Embedded only**: tool calls are checked as they run, and the egress tripwire records any provider call that did not go
  through a governed client.

## Honest limits

- **Proxy mode needs two things in your code**: load `.env` (the SDKs read only the process environment, not `.env`:
  `pip install python-dotenv`) and use `CC_PROXY_TOKEN` as the API key. Without both, calls go straight to the
  provider, ungoverned. Embedded mode does not need this: `autowire()` reads `.env` itself.
- **Claude Agent SDK**: governed only through `autowire(framework="claude-agent")` called before the agent runs (it
  patches `query()` and `ClaudeSDKClient`). A `query` saved in a variable before autowire ran, or a custom transport,
  is not governed.
- **Codex** is wired with a custom provider block (`model_provider = "agentqila"`, HTTP + SSE); the top-level
  `openai_base_url` does not work (Codex then uses a WebSocket the proxy refuses).
- **Proxy runs carry no framework tag**: the proxy cannot see which framework made the call; the application is right.
- **The `framework:<id>` tag is stored but not yet served by the runs API**; the demo reads it from its scratch
  database.
- **Versions**: the table lists the versions this run used. A framework version outside an adapter's tested window
  prints a warning and is still governed by structure checks; an older version the adapter cannot govern is left
  unhooked with a warning, never silently.
- CrewAI retries a refused call (three times) before raising; LlamaIndex rejects unknown model names client-side.

## Adding a framework that is not in the registry

First try route 1: if the framework lets you set a base URL and key, it is already covered. To make it a first-class
adopter (`aq adopt apply <id>`):

1. **Registry entry (Rust)**: add one line to `REGISTRY` in `crates/cc-embed/src/adopters.rs` with
   `framework(id, label, mechanism, status, modules, pip, adapter, providers)`: the modules that must import for it to
   count as installed, the pip command, and the `context_compiler.embedded_<x>` adapter module. The core then plans the
   `.env` edits, the code line, verify and doctor for it; the Python side only gathers facts and writes files.
2. **Adapter (optional)**: if the framework builds on the OpenAI / Anthropic clients, the patched clients already
   govern it and no adapter is needed. For tool hooks, add `python/context_compiler/embedded_<x>.py` following an
   existing one (for example `embedded_pydantic_ai.py`).
3. **Fixtures and tests**: a folder under `python/tests/fixtures/adopters/<id>/` and the adopter tests
   (`cargo test -p cc-embed --lib adopters`, `pytest python/tests/test_adopters.py`).
4. **Prove it**: add a 6-line program to `demo/integrate/apps/` and a row to `FRAMEWORKS` in `run_demo.py`; ship it as
   `preview` until the real-install run passes, then `ga`.
