# Releasing

A release is a tag `vX.Y.Z` that matches the workspace version (`scripts/check_versions.py`). `.github/workflows/release.yml`
then runs every suite, builds the wheels, the sdist and the dashboard bundle, and uploads one artifact
`release-X.Y.Z` that holds everything below. The workflow publishes nothing except the tag-only `publish` job (PyPI, see
"PyPI trusted publisher" below); there is no GitHub release and no npm publish.

| In the artifact | Made by |
|---|---|
| wheels, sdist, `agentqila-dashboard-X.Y.Z.tar.gz` | the `wheels`, `sdist` and `dashboard` jobs |
| `sbom/*.cdx.json` (Rust, Python, npm) | `scripts/release_artifacts.py --sbom` |
| `THIRD-PARTY-LICENSES-FULL.md` | `scripts/gen_third_party_licenses.py --texts --strict --skip python` |
| `SHA256SUMS` over all of the above | `scripts/release_artifacts.py` |

## Third-party licences

`THIRD-PARTY-LICENSES-FULL.md` lists every Rust crate the shipped binaries link and every non-dev npm package of the
dashboard bundle, with the licence text of each. The script is offline apart from `cargo fetch --locked` and `npm ci`,
which the workflow runs first. It was run locally on 2026-12-05 (see the note at the top of `THIRD-PARTY-LICENSES.md`);
the release job itself has not run yet, so the first tagged run is the first proof that these steps work on a runner.

Known limits, to settle before the first public release:

- The Python section is skipped in the release job. It reads the packages installed in the running interpreter, and a
  runner does not have the pinned set of `requirements-lock.txt`. Generate it on a machine with that set installed
  (run the script without `--skip python`) and attach the output by hand.
- `crates/cc-server` is its own workspace; its section needs `cargo metadata --locked` to accept its lock file.
- The file is attached to the artifact, not yet copied into the wheel, the npm package or the images. Doing that needs the
  file at build time, which means moving the generation ahead of the build jobs.
- The licence policy is enforced separately by `deny.toml` (`.github/workflows/supply-chain.yml`), on every pull request
  that touches a lock file and weekly.

## Before the first public release

- Every action in the new workflows is pinned to a commit SHA (resolved with the GitHub API on 2026-12-06); re-check them
  with Dependabot's weekly update pull requests.
- Check `deny.toml` with `cargo deny check` once: it could not be run where it was written (cargo-deny was not installed).
- Reserve the PyPI name (`agentqila`) and register the trusted publisher below; the workflow does not publish npm.

## Wheels

`release.yml` builds one wheel per CPython 3.9 to 3.13 for each of: linux x86_64 and aarch64 (manylinux_2_28), macOS arm64 and
x86_64, windows x64, plus the sdist. They are per interpreter, not abi3: `cargo check -p cc-python --features pyo3/abi3-py39`
fails on three `PyString::to_str` calls (`crates/cc-python/src/runs.rs`, `rules.rs`), which the limited API only has from
Python 3.10. Replacing them with `to_cow()` and adding the `abi3-py39` feature would shrink the matrix to one wheel per target.

`.github/workflows/wheels.yml` builds the same targets (Python 3.9 and 3.13 only) on every pull request that touches `crates/`,
`python/`, `proxy/` or the Cargo files, then installs the wheel into a clean virtualenv with `scripts/wheel_smoke.py`
(`--only-binary :all:`, no `cargo`/`rustc` on PATH, `aq --version`, `aq doctor --json`, import of `context_compiler._core`). It
publishes nothing and has no write permission. Run the same check locally against a built wheel:
`python python/build_wheel.py && python scripts/wheel_smoke.py --wheel-dir dist` (from a shell without Rust on PATH).
An sdist install compiles the Rust core and needs a toolchain (`scripts/wheel_smoke.py --sdist FILE`).

## PyPI trusted publisher

The `publish` job in `release.yml` uploads the wheels and the sdist with PyPI trusted publishing (OIDC; there is no API token
anywhere). It runs only for a pushed `v*` tag, after every build job and the checksum assembly pass. One-time setup, by the owner:

1. On PyPI, create the project `agentqila` (or add a *pending publisher* for it) under
   Account settings, Publishing: owner = the GitHub organisation or user, repository = `agentqila`, workflow = `release.yml`,
   environment = `pypi`.
2. In the GitHub repository, Settings, Environments: create `pypi`, add a required reviewer (the release is held until they
   approve), and restrict deployment to tags matching `v*`.
3. Optional dry run: repeat both steps on TestPyPI (a second environment `testpypi` and a copy of the job with
   `repository-url: https://test.pypi.org/legacy/`), tag a pre-release such as `v0.2.0-alpha.2`, and install from TestPyPI in a
   clean virtualenv before the real tag.
4. Push the tag (`git tag vX.Y.Z && git push origin vX.Y.Z`; the version must match the workspace version). Approve the `pypi`
   environment when the run reaches `publish`.

A PyPI version is permanent: it can be yanked, never replaced. Check the artifact `release-X.Y.Z` (SBOMs, `SHA256SUMS`) first.
