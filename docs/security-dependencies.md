# Dependency and secret hygiene

Status of the supply-chain findings from the security review (F-05c to F-05g, F-11), the decisions taken, and how CI
enforces them. Counts are from `cargo audit`, `npm audit --omit=dev` and `pip-audit` run on 2026-11-04.

## Audit counts

| Scan | Before | After |
| --- | --- | --- |
| `cargo audit`, `Cargo.lock` | 6 vulnerabilities (pyo3 x2, zip x4), 5 warnings (fxhash, number_prefix, paste, unsafe-libyaml unmaintained; yoke-derive yanked) | 0 vulnerabilities, 1 warning (paste) |
| `cargo audit`, `crates/cc-server/Cargo.lock` | 0 vulnerabilities, 1 warning (tokio 1.53.1 RUSTSEC-2026-0386, unsound) | 0 vulnerabilities, 0 warnings (tokio 1.54.1) |
| `npm audit --omit=dev`, `dashboard` | 2 moderate (react-router) | 0 |
| `npm audit --omit=dev`, `sdk/nodejs` | 0 | 0 |
| `pip-audit`, runtime set | no lock existed (the review audited the dev machine: 332 advisories in 32 packages, mostly unrelated) | `requirements-lock.txt`: 0 known vulnerabilities |

## Decisions

- **F-05c, zip 1.1.4 (candle-core, `neural` feature).** candle 0.8 -> 0.11 (core, nn, transformers). 0.11 depends on zip 9.3.0,
  past the fixed version (>= 9.0.0). `neural.rs` only has a stub for the model path, so nothing else changed. `cc-jev` builds
  and tests with and without `--features neural`.
- **F-05d, pyo3 0.22.6.** Upgraded to 0.30.1 (advisories need >= 0.24.1 and >= 0.29.0; 0.30 is current and supports
  Python 3.14 and 3.15 as well as 3.12). API moves: `allow_threads` -> `detach`, `with_gil` -> `attach`, `PyObject` ->
  `Py<PyAny>`, `*_bound` constructors -> plain ones, `downcast` -> `cast`, `PyLong` -> `PyInt`, `iter` -> `try_iter`,
  `IntoPy`/`ToPyObject` -> `IntoPyObject` (one small `ToPyAny` helper in `cc-python/src/lib.rs`), and `#[pyclass(from_py_object)]`
  on `SourceInput`, which is passed by value from Python. Python 3.12 verified; 3.14 was not built here (no interpreter), but the
  pyo3 release supports it, so the first CI run on 3.14 is the check.
- **F-05e, react-router.** The advisory (open redirect through a backslash in `<Link>` / `useNavigate`) covers every release up to
  7.17.0, so no v6 release fixes it. `react-router-dom` is now 7.18.5. The app uses only declarative routing
  (`BrowserRouter`, `Routes`, `Route`, `Link`, `Navigate`, `useNavigate`, `useLocation`); every `Navigate` / `navigate` target
  is absolute, so v7's splat-relative resolution change does not apply (grep). Dashboard unit tests (600) and `vite build`
  pass and the committed bundle matches a fresh build. Not exercised in a browser here.
- **F-05f, maintenance warnings.**
  - `unsafe-libyaml`: `serde_yaml` replaced by `serde_norway` (drop-in fork, same API) through a Cargo `package =` rename, so no
    source changed. YAML tests in cc-policy and cc-safety pass.
  - `fxhash`: gone with `scraper` 0.24 -> 0.29 (and `ego-tree` 0.10 -> 0.11); cc-frontend tests pass.
  - `number_prefix`: came from `indicatif`, pulled by `tokenizers` (progress bars) and `hf-hub`. `hf-hub` was declared but never
    used in code, so it is removed; `tokenizers` 0.23 is taken without its `progressbar` default feature.
  - `yoke-derive` 0.8.3 (yanked) -> 0.8.4. `tokio` in `crates/cc-server/Cargo.lock` -> 1.54.1; that lock had also drifted
    behind `cc-server`'s own dependencies (cc-frontend, cc-jev were missing), so it is re-synced and `cargo check --locked` passes.
  - **Remaining: `paste` (RUSTSEC-2024-0436, unmaintained, a proc-macro).** Only reachable through `gemm` -> `candle-core`, i.e. the
    optional `neural` feature's dependency tree; no drop-in without removing candle. It is a warning, not a vulnerability, and
    does not fail the audit gate. Revisit when candle moves off it.
- **F-05g, Python lock.** `requirements-lock.in` (the `dashboard` extra plus `pyyaml`) is compiled by
  `scripts/lock-requirements.sh` (`uv pip compile --universal --generate-hashes`, Python >= 3.12) into `requirements-lock.txt`.
  `Dockerfile.dashboard` installs it with `--require-hashes`, then installs the wheel with `--no-deps`. `pyproject.toml` keeps
  its lower bounds for library users. `anyio` is 4.16.0 in the lock. `urllib3` and `anthropic` are not in the image's runtime
  set (they belong to optional extras), so they are not locked; if an extra joins the image, add it to `requirements-lock.in`.
  Regenerate with the script and re-run `python scripts/audit_deps.py pip requirements-lock.txt`.
  The Docker image itself was not built here; CI's `docker` job is the proof.

## CI (F-11)

Jobs in `.github/workflows/ci.yml`:

- `audit`: `scripts/audit_deps.py` runs `cargo audit` on both lockfiles (any vulnerability fails), `npm audit --omit=dev` on
  `dashboard` and `sdk/nodejs` (high and critical fail; moderate is reported), and `pip-audit` on `requirements-lock.txt`
  (any vulnerability fails). It runs on every event including the nightly schedule, so a newly published advisory turns the
  main branch red without a commit.
- `secrets`: gitleaks 8.30.1 over the full history, binary pinned by SHA-256. `.gitleaks.toml` keeps the default rules and
  allowlists test-fixture paths only (conformance vectors, `*/tests/`, the secret guard's own unit tests, docs, lockfiles, the
  built dashboard bundle). A secret-shaped string anywhere else fails the job.

Tolerating an advisory: add an entry to `security/audit-ignore.toml` with `tool`, `id`, `reason` and `expires` (at most 180 days
out). `python scripts/audit_deps.py validate` (run by `audit`) fails on a missing reason, a bad date, or an expired entry. The
list is empty today.

## Database passwords in committed files

All are development or CI throwaways, none looks real:

- `.github/workflows/ci.yml`: `cc_throwaway` (python-shard Postgres service) and `cc` / `cc` (docker job); admin passwords are
  generated per run.
- `docker-compose.yml`: Postgres user `cc` with `${POSTGRES_PASSWORD:-cc}` (a labelled development default) and the
  matching `CC_METRICS_DSN`. Note the compose file publishes
  `5432:5432` on all interfaces; with a password this weak it should be bound to `127.0.0.1` (`"127.0.0.1:5432:5432"`) for
  any machine that is not strictly local.
- `scripts/cloud-setup.sh`: `cc_throwaway` for a local Postgres on :55441 inside the cloud sandbox.
- `Dockerfile.dashboard`: no DSN in the image; `CC_METRICS_DSN` (or `CC_METRICS_DSN_FILE`, read by
  `deploy/docker/entrypoint.sh`) is passed at run time.
- `cc.config.example.json`: placeholders (`user:...`, `change-me`). `cc.config.json` is gitignored and was not read.
