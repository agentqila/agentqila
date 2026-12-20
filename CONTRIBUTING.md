# Contributing to AgentQila

## Development Setup

### Prerequisites
- Rust 1.97.0 (for the core engine). This is the toolchain CI pins (`RUST_TOOLCHAIN` in `.github/workflows/ci.yml`)
  and the one the container images build with (`rust:1.97-slim`); clippy runs with warnings as errors on it, so a
  different toolchain can show different lints. `rustup toolchain install 1.97.0` gets it.
- Python 3.9+ (for the SDK and demo). CI runs the suite on Python 3.13 only.
- PostgreSQL 16+ (for metrics storage and for the tests that need a database)
- Docker (optional, for full stack)
- Node.js 20+ (CI uses 22) and [wasm-pack](https://rustwasm.github.io/wasm-pack/) (for the dashboard and the Node SDK: the
  dashboard's rule builder runs the rule engine as WebAssembly, so `npm run build` / `npm test` in `dashboard/`
  build `crates/cc-wasm` first; `npm run build:native` in `sdk/nodejs` builds the Node addon with Rust)

### Building from Source

```bash
# Clone
git clone https://github.com/agentqila/agentqila
cd agentqila

# Build Rust core
cargo build

# Create and activate a virtualenv first: `maturin develop` refuses to run without one
python -m venv .venv
source .venv/bin/activate               # Windows PowerShell: .venv\Scripts\Activate.ps1

# Build the Python extension into the virtualenv
pip install "maturin>=1.0,<2.0"
(cd python && maturin develop)
# Without a virtualenv, `python python/dev_build_core.py` builds the extension and copies it next to the
# package in the source tree instead (this is what CI does).

# Test dependencies. There is no `dev` extra yet; this is the list CI installs
# (job "Python" in .github/workflows/ci.yml):
pip install pytest "pyyaml>=6.0" "psycopg[binary]>=3.2" "psycopg_pool>=3.1"     fastapi uvicorn httpx python-multipart cryptography mcp opentelemetry-api openai playwright
python -m playwright install chromium   # only for the browser tests; they skip without it

# Build the dashboard (needs Rust + wasm-pack: builds the rule engine's WASM first)
(cd dashboard && npm install && npm run build)

# Run tests
cargo test --workspace                  # Rust tests
python -m pytest python/tests/ -v       # Python tests (read "Running the Python tests safely" first)
(cd dashboard && npm test)              # dashboard (builds the WASM too)
(cd sdk/nodejs && npm run build:native && npm test)   # Node rule host
```

To build an installable wheel (the extension, the proxy and the dashboard bundle in one file), run
`python python/build_wheel.py`.

### Running the Python tests safely

**Run the tests with `CC_METRICS_DSN` unset.** `CC_METRICS_DSN` is the variable a running AgentQila install
uses for its real database. Some tests create schema and delete rows, and a test that finds that variable can do it
to your real data.

```bash
unset CC_METRICS_DSN CC_PROXY_DSN                 # Windows PowerShell: Remove-Item Env:CC_METRICS_DSN, Env:CC_PROXY_DSN
export CC_TEST_POSTGRES_DSN=postgresql://USER:PASSWORD@127.0.0.1:5432/a_throwaway_database
python -m pytest python/tests/ -v
```

Tests that need Postgres read `CC_TEST_POSTGRES_DSN`; point it at a database you can lose. Without it those tests
skip silently, and tests whose optional dependency is missing (FastAPI, the built extension, Playwright) skip too,
so a green local run may have exercised little: check the skip count. CI gives every Python shard its own
PostgreSQL 16 container.

### Project Structure

```
context-compiler/
├── crates/              # Rust crates (44 workspace members, plus cc-server as its own workspace)
│   ├── cc-safety/       # PII detection, guardrails
│   ├── cc-compiler/     # Pipeline orchestrator
│   └── ...
├── python/              # Python package: SDK, CLI, dashboard server
│   ├── context_compiler/
│   └── tests/
├── dashboard/           # React dashboard source (its build output is committed under python/)
├── sdk/                 # Node and Go SDKs
├── demo/                # The proxy (cc_proxy.py), demo apps and benchmarks
├── grafana/             # Dashboard definitions
└── docker-compose.yml   # Full stack deployment
```

### Running the Demo

```bash
cd demo
pip install -r requirements.txt
export OPENAI_API_KEY=sk-...
chainlit run app.py
```

### Build something on top of AgentQila

You do not have to change this repository to extend it. Widgets, dashboard packs, connector presets and out-of-process
extensions are separate, installable items, and the Community catalog (Admin > Extensions > Community) lists them.

```bash
agentqila ext new widget my-widget --id acme.my-widget   # also: connector-preset, pack, extension
agentqila ext validate my-widget                         # permission review and computed risk
agentqila ext test my-sink                               # conformance suite, for extensions
agentqila ext pack my-widget --sign-key publisher.seed   # sealed, signed zip
```

Then open a pull request to the community registry with your catalog entry. Read the guide "Build on AgentQila"
(`docs-site/docs/guides/build-on-context-compiler.md`) and look at the working examples in `examples/community/`. Trust tiers are
computed from evidence, never chosen by the submitter; nothing installs without an administrator reviewing its permissions.
Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

### Code Style
- Rust: `cargo fmt`, `cargo clippy`
- Python: follow existing patterns, `from __future__ import annotations`

### Sign off your commits (Developer Certificate of Origin)

This project uses the [Developer Certificate of Origin](DCO) (DCO), not a contributor licence agreement. In plain words:
by signing off a commit you state that you wrote the change (or have the right to submit it) and that you are happy for
it to be published under the project's licence, `MIT OR Apache-2.0`. Unless you explicitly state otherwise, any
contribution you submit is licensed that way, with no additional terms. You keep your copyright.

Sign off by adding the `-s` flag: `git commit -s -m "your message"`. Git appends a line
`Signed-off-by: Your Name <you@example.com>` using your `user.name` and `user.email`; use your real name. To fix commits
you already made, `git commit -s --amend` signs the last one and `git rebase --signoff main` signs all of them (then
force-push your branch). The `DCO` workflow fails a pull request that has a commit without the line.

### Pull Requests
1. Fork the repo
2. Create a feature branch
3. Write tests
4. Sign off every commit (`git commit -s`, see above)
5. Submit a PR against `main`
