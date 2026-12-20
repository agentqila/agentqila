# Contributing

Contributions are welcome: bug reports, documentation fixes, new framework adapters and core improvements.

## Where logic lives

New logic goes in the Rust crates under `crates/`. The Python package, the Node package and the dashboard call the Rust
core; they do not reimplement it. Decisions about access, budgets, rules and privacy are made in Rust, so that the
proxy, Python, Node and the browser (WebAssembly) agree. If you are unsure where something belongs, ask in an issue
before writing code.

## Set up

You need Rust 1.88+, Python 3.9+, and for the dashboard Node.js 20+ and wasm-pack. PostgreSQL 16+ is needed only for the
tests and features that touch the database. Install steps are on [Install](getting-started/install.md) and
[Quick start](getting-started/quick-start.md).

```bash
cargo build
cd python
maturin develop
cd ..
```

## Run the tests

Run the tests that cover what you changed, and the full set before you open a pull request:

```bash
cargo test --workspace
python -m pytest python/tests/ -v
```

The dashboard tests live in `dashboard/` (`npm test`), the Node tests in `sdk/nodejs`.

!!! warning
    Do not point tests at a database that holds real data. Use a throwaway Postgres.

## Contributing an extension

You do not need to change this repository to extend AgentQila. Build a [declarative pack or an out-of-process
extension](guides/build-an-extension.md), make `agentqila ext validate` and `agentqila ext test` pass, and pack it.

To list it in the Community catalog that every install can browse, follow [Build on AgentQila](guides/build-on-context-compiler.md):
scaffold with `agentqila ext new`, validate, test, sign, and open a pull request to the community registry. Its checks run the
manifest validator, the conformance suite and the hash and signature check, and refuse a pull request that fails any of them. Trust
tiers (Official, Verified, Community) are computed from evidence, never chosen by the submitter, and an item found unsafe is revoked.
You can also share the packed zip directly.

Changes to the core (a new built-in connector kind, a new permission) are ordinary pull requests: Rust first, with the table tests.

## Documentation checks

The public docs are checked by a small lint that fails on broken relative links and on setup commands that name files
or commands that do not exist:

```bash
python scripts/check_docs.py
```

## Build the docs site

The site uses MkDocs Material and builds offline once its packages are installed:

```bash
pip install -r docs-site/requirements.txt
mkdocs build
```

The output goes to `docs-site/site/`. `mkdocs serve` previews it locally.

## Style

- Rust: `cargo fmt` and `cargo clippy`.
- Python: follow the surrounding code; `from __future__ import annotations`.
- Docs: write for an engineer who has never seen the codebase. Tag commands that do not exist yet as `PLANNED`, and keep
  the setup commands in one place, the Quick start.

## Pull requests

1. Fork the repository and branch from `main`.
2. Keep a change small and focused; add or update tests.
3. Describe what changed and how you checked it, using the pull request template.
4. Be kind: the [Code of Conduct](https://github.com/agentqila/agentqila/blob/main/CODE_OF_CONDUCT.md)
   applies.

Report vulnerabilities privately, following `SECURITY.md`.
