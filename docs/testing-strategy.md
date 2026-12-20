# Testing strategy

The rule: **per task, run only the tests the change can affect; run the whole suite once, after every slice is built.**
`scripts/affected_tests.py` replaces guessing which tests those are, and `scripts/full_suite_sharded.py` is the end-of-programme
run.

## Per task: `scripts/affected_tests.py`

```
python scripts/affected_tests.py --base <rev> [--head <rev>] --explain     # what would run, and why
python scripts/affected_tests.py --base <rev> --run                        # run it; exit 1 if anything fails
python scripts/affected_tests.py --base <rev> --json                       # the same selection for a script
```

Without `--head` the working tree (tracked edits plus untracked files) is compared with `--base`. Use the commit the
branch started from as `--base`. Output is ready-to-run lines (`cargo test -p ...`, `PYTHONPATH=python python -m pytest ...`,
`(cd dashboard && node --test ...)`, `node dashboard/scripts/ia-ledger.mjs`) plus `#` notes. A docs-only change prints
`no tests affected: docs only`.

What selects what:

| Change | Selects |
| --- | --- |
| `crates/<name>/**` | `cargo test -p <name>` and the crates that depend on it (`--depth`, default 1), from `cargo metadata --no-deps`; crates with no tests are skipped |
| `Cargo.lock`, root `Cargo.toml` | `cargo test --workspace` |
| `python/context_compiler/**.py`, `demo/`, `scripts/` | tests that import the module (also through shared test helpers), `test_<module>*.py`, tests that name the dotted module |
| a module imported by more than `--hub` (60) tests | narrowed ONLY when the diff purely adds whole new plain TOP-LEVEL defs/classes (no removed or modified line, no decorator of any kind, no dunder name, no method added to an existing class, no nested def, import, constant, module-level statement or route): then only tests that mention a new name stay, and a loud `NARROWED: N tests dropped because ...` line says so. Any other diff selects ALL importers |
| DDL (`schema.sql`, `*_SQL` constants, `rls.py`) | EVERY test labelled `[needs postgres]` plus the schema/RLS guards below (and tests naming the changed tables) |
| `python/tests/test_*.py` | itself; `conftest.py` selects everything beside it; a shared helper selects its importers |
| `dashboard/src/**.js(x)` | `*.test.js` whose relative-import closure reaches the file, plus `<name>.test.js`; `dashboard/package.json` selects all node tests unless only the `test`/`version` entries moved |
| a changed fixture/data file under the tests dir | tests (or test helpers) that mention it, else EVERY test of that tree; `pytest.ini`/`setup.cfg`/`tox.ini` select everything below them; a helper the conftest imports selects everything below the conftest |
| a deleted, renamed or edited JS file | importers found in the import graph of the BASE revision as well as the working tree |
| a changed dashboard source with no covering test | a parse check: `node --check` for `.js`/`.mjs`, esbuild for `.jsx` when `dashboard/node_modules` has it, otherwise the file is `UNMAPPED` (a loud note says JSX was not parse-checked); with `--files` (no base graph) a deleted untested source is `UNMAPPED` too |
| any file no rule maps | tests that mention its path or name; otherwise it is `UNMAPPED` (see below) |

Guard tests added whenever their area changes (`GUARD_RULES` in the script):

- access / scope registries (`test_dashboard_access`, `test_access_matrix`, `test_dashboard_scope`, `test_access_registry`):
  `dashboard/access.py`, `scope.py`, `permissions.py`, or any diff that adds or edits a route decorator.
- schema / RLS inventory (`test_rls_inventory_pg`, `test_rls_pg`, `test_run_columns_compat`): any `.sql` file, `rls.py`, or a
  Python diff that edits DDL (`CREATE/ALTER TABLE`, policies, grants, or inside a `*_SQL` constant).
- runs and guard-engine parity tests when `runs.py`, `cc-runs`, `cc-rules` or `cc-safety` change.
- `node dashboard/scripts/ia-ledger.mjs` when any non-test dashboard source changes.

Postgres: tests that use `requires_postgres` / `CC_TEST_POSTGRES_DSN` are labelled `[needs postgres]` in `--explain` and counted in
the output. **Without `CC_TEST_POSTGRES_DSN` they skip silently**, so a green run proves nothing about them. `--run` starts the
throwaway container (`cc-test-suite-pg`, `127.0.0.1:55450`, removed at exit) only when a selected test needs it.

### Soundness rules (a false "few tests" is worse than running too much)

- Rust: the `cargo test -p` list follows `--depth`, but separately the UNBOUNDED reverse-dependency closure is computed. If it
  contains `cc-python` (or the change is cc-python), every Python test that loads `context_compiler._core` is selected (any test
  that imports `context_compiler`, directly, through a helper, or under a conftest that does: in practice almost all of them) and
  the note "rebuild the core (python scripts/dev_build_core.py, or maturin develop)" is always printed, even when cc-python has
  no Rust tests. If it contains `cc-wasm`, node tests that load `rulesWasm.js` are selected with a `wasm-pack` note. Any
  non-markdown file in a crate selects the crate, not only `.rs`.
- Hub narrowing is the only place the selector drops candidates, and only for purely additive new definitions (see the table).
- Deleted files select their old importers; unreferenced fixtures select their whole tree.

### Outputs and exit codes

- `NARROWED: N tests dropped because ...` on stdout whenever a hub was narrowed.
- `UNMAPPED` on stderr and exit code **3** when a changed file maps to nothing (not docs, not a typing stub). `--allow-unmapped`
  accepts it. `--run` still runs the selected tests, then returns 3 if they passed.
- `--run` prints one line per stage: `PASS`, `FAIL`, `SKIPPED` (every selected test skipped, typically Postgres or sandbox tests
  without their service) or `NOTHING RAN`, with passed/failed/skipped/error counts parsed from pytest, cargo or node's TAP
  output. A stage in which nothing passed is never `PASS`: exit code 4 unless `--allow-skip`. Failures exit 1.

### Child environment

Every test child (pytest, cargo, node, ia ledger) gets an allow-list environment: `PATH`, `PATHEXT`, `SYSTEMROOT`, `WINDIR`,
`COMSPEC`, `TEMP`/`TMP`, `HOME`/`USERPROFILE`/`APPDATA`/`LOCALAPPDATA`, `NUMBER_OF_PROCESSORS`, `PROCESSOR_ARCHITECTURE`,
`CARGO_*`, `RUSTUP_*`, `RUSTFLAGS`, `NODE_*`, `NPM_*`, `PYTHON*` (never the user's `PYTHONPATH`; the tools set it explicitly),
minus anything that looks like a token, secret, password, key or auth variable. `CC_TEST_POSTGRES_DSN`, `CC_PROXY_DSN`,
`CC_METRICS_DSN` and `CC_ISOLATION_DSN` are set to the throwaway DSN, or, when no database is wanted, to the REFUSING sentinel
`postgresql://127.0.0.1:9/none` (never unset or empty: the code then falls back to `cc.config.json`, which holds the live DSN).
`HOME`, `USERPROFILE`, `APPDATA` and `LOCALAPPDATA` point at a fresh temp dir (cargo/rustup keep their real homes through
`CARGO_HOME`/`RUSTUP_HOME`). If a `cc.config.json` exists in the repo root or its parent, both tools warn on stderr and `--run` /
the full suite refuse (exit 2) unless `--allow-config`; the main checkout has one. `CC_UPSTREAM`, `CC_DASHBOARD_URL`,
`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, `DATABASE_URL` and API keys never reach a child. A DSN is accepted only as
`postgresql://...@127.0.0.1:55450/...` (no multi-host list, no `host`/`port`/`hostaddr`/`service`/`options` in the query).

Tips for limited disk and RAM: share one `CARGO_TARGET_DIR` across worktrees and set `CARGO_BUILD_JOBS=2`. A worktree has no built
`_core` extension: copy one into `python/context_compiler/` before running python tests (the selector warns).

### Reading `--explain`

Each selected item is followed by `changed file -> reason` lines:

```
py    python/tests/test_rls_inventory_pg.py  [needs postgres]
        python/context_compiler/rls.py -> imports context_compiler.rls
        python/context_compiler/metrics/schema.sql -> guard 'schema / RLS inventory': in the guarded area; ...
rust  cc-runs
        crates/cc-safety/src/lib.rs -> ... cc-safety changed -> cc-runs depends on it (depth 1)
```

Reasons to look for when auditing: `imports` / `mentions` (direct evidence), `name affinity` (convention), `schema change touches
table(s)` (DDL), `guard '...'` (contract test), `references changed symbol(s)` (a hub module was narrowed), `test mentions this
file` (fallback). `unmapped` at the end is the selector admitting it does not know: review those files by hand. `--py-depth N`
also follows the package's own reverse imports; use it when a change is deep in a utility module.

Limits: the selection is static. A test that reaches the code only through a string, a subprocess, or a runtime lookup is found
only by the dotted-name mention rule. When in doubt widen with `--hub 1000` or `--py-depth 1`, not by running everything.

## End of programme: `scripts/full_suite_sharded.py`

```
python scripts/full_suite_sharded.py [--workers N] [--only pytest,cargo,node,ia] [--dry-run]
```

Runs pytest as `N` shards (default `min(4, cores/4)`; pytest-xdist when installed, otherwise files balanced by size), each shard on
its own database `cc_test_shardN` inside one throwaway container on `127.0.0.1:55450`; any other DSN is refused and the live
Postgres is never touched. Then `cargo test --workspace --no-fail-fast` once (shared `CARGO_TARGET_DIR`), all node tests in one run
(`--node-wasm` builds the WASM first), and the IA ledger check. The summary table lists every failure against
`scripts/known_failures.json`: only failures **not** listed there fail the run (ids are matched exactly), and listed failures that now
pass are reported so the file can shrink (`--strict-known` makes a stale entry fail the run). A stage in which nothing passed prints
`SKIPPED` / `NOTHING RAN` and exits 4 unless `--allow-skip` (new failures exit 1). A pytest shard that reports more failed+error tests than it listed
fails with `pytest::shardN-unparsed-failures`. Ctrl-C (also in `affected_tests.py --run`) kills the children's whole process trees (`taskkill /T /F` on Windows) before the container
is removed. It currently holds `test_dashboard_scope::test_mutating_routes_with_only_read_are_the_reviewed_ones` and the 10
pre-existing IA-ledger problems.

## Sandbox end-to-end harness

A sandbox e2e harness (`scripts/sandbox_e2e/`) is coming from branch `sandbox-e2e`. It is not part of either runner yet and nothing
here depends on it.
