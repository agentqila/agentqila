# Install

AgentQila is a Rust core with a Python package, a Python dashboard and a proxy. Setup is `pip install "agentqila[local]"` and then `aq quickstart`; the
commands live on the [Quick start](quick-start.md) page; this page lists what you need before running them and what the wheel contains.

## To use it

| Need | Why |
|---|---|
| Python 3.9 or newer | everything runs under it |
| A wheel for your Python and OS | one wheel per interpreter and OS carries the compiled core |

That is all. The wheel includes the dashboard bundle, the proxy and the console scripts; the `local` extra adds an
embedded Postgres, so Docker is optional. `pip install agentqila` is not published yet: build the wheel as below.

## To build the wheel (once, from a clone)

| Need | Why |
|---|---|
| Rust 1.88 or newer | builds the core engine (`crates/`) |
| [maturin](https://www.maturin.rs) | compiles the Rust extension into the wheel |
| Node.js 20+ and wasm-pack | only to rebuild the React dashboard (`dashboard/`); a built bundle is committed and ships in the wheel |

```bash
git clone https://github.com/agentqila/agentqila
cd agentqila
python -m venv .venv
pip install maturin
python python/build_wheel.py
```

`python/build_wheel.py` copies the proxy (`proxy/cc_proxy.py`, `proxy/cc_runs.py`) into the package, checks that the dashboard
bundle is present, runs `maturin build --release` for the Python it runs under (run it once per Python version and OS to
get all the wheels) and then opens the wheel to confirm the core, the dashboard, the proxy and the console scripts are
inside. Nothing is published.

For development you can instead build in place with `cd python && maturin develop --extras dashboard`.

## Other services

| Need | Why |
|---|---|
| PostgreSQL 16 | the dashboard's store. `aq up` supplies one (embedded, or a Docker container) |
| Docker | optional: a Postgres container for `aq up`, and the team install |

## Optional extras

The package has extras for the frameworks and services it can talk to. Pass them to `pip install "agentqila[...]"`
(or `maturin develop --extras`):

| Extra | Adds |
|---|---|
| `local` | what `aq up` and `aq demo` need on a bare machine: FastAPI, uvicorn, the Postgres driver, an embedded Postgres, the Anthropic SDK |
| `dashboard` | FastAPI, uvicorn and the Postgres driver for `cc-dashboard` |
| `postgres` | the Postgres driver only |
| `openai`, `anthropic` | provider SDKs |
| `langchain`, `langgraph`, `crewai`, `autogen`, `llamaindex`, `strands`, `semantic-kernel` | framework support |
| `embedded-langchain`, `embedded-openai-agents`, `embedded-claude-agent`, `embedded-strands`, `embedded-crewai`, `embedded-autogen`, `embedded-adk`, `embedded-semantic-kernel` | the tested framework versions for the embedded adapters |
| `otel` | OpenTelemetry export |
| `mcp` | the Model Context Protocol server |

## Check it worked

```bash
agentqila --version
cc-dashboard --version
```
