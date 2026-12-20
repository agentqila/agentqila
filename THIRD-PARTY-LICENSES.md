<!--
Status of this file (2026-12-05): the summary below was checked against a local run of
`python scripts/gen_third_party_licenses.py` (offline, crates from the local cargo registry, dashboard packages from
an installed dashboard/node_modules). The full per-package list is NOT committed; it is generated at release time.
Known gaps in that local run:
  - crates/cc-server: `cargo metadata --locked` refused its Cargo.lock as out of date, so that section was empty.
  - Python packages were read from whatever versions were installed locally, not from a clean install of
    requirements-lock.txt.
  - The release workflow does not run the generator yet; wiring it in (and shipping its output in the wheel, the npm
    package and the images) is still to do.
-->

# Third-party licences

AgentQila itself is licensed under `MIT OR Apache-2.0` (see [LICENSE-MIT](LICENSE-MIT),
[LICENSE-APACHE](LICENSE-APACHE) and [NOTICE](NOTICE)). The artefacts we distribute also contain other people's code
under its own licences. This file says what is redistributed, names the licences that carry obligations beyond
attribution, and explains how the full list is produced.

## What is redistributed

| Artefact | Third-party code inside it |
|---|---|
| Python wheel (`context-compiler`) | A native extension (`context_compiler._core`) that **statically links** the Rust crates of this workspace and their dependencies (about 300 third-party crates). A **minified dashboard bundle** under `context_compiler/dashboard/static/`, built from the npm packages in `dashboard/package-lock.json` (React, react-router, recharts and its d3 dependencies, and others), which includes a WebAssembly build of the rule engine that statically links Rust crates as well. |
| Node package (`sdk/nodejs`) | A native addon (`crates/cc-node`) that statically links Rust crates. |
| Container images (`Dockerfile.dashboard`, `Dockerfile.proxy`) | The wheel above, plus Python packages installed unmodified from PyPI: the pinned set in `requirements-lock.txt` (dashboard image) and the wheel's `postgres` extra (proxy image). |
| Source distribution | The same committed dashboard bundle. No Rust dependency source: crates are fetched at build time. |

## The full list is generated at release time

A hand-written list of several hundred packages would be wrong within a week, so it is not kept here. For each
release, run:

```bash
cargo fetch --locked                         # crates must be in the local registry
(cd dashboard && npm ci)                     # npm licences are read from node_modules
python scripts/gen_third_party_licenses.py --texts --strict --out dist/THIRD-PARTY-LICENSES-FULL.md
```

The script uses only the Python standard library and `cargo metadata`; it makes no network call and never rewrites a
lock file. It lists every package with its version, licence expression and source location, and with `--texts`
appends each package's own licence and notice files, which is what the MIT, BSD, ISC and Apache-2.0 licences
require to travel with binaries. `--strict` fails the run if any package has no licence information. The generated
file belongs next to the release artefacts and inside the images.

## Licence summary (local run, 2026-12-05)

Rust crates linked by the shipped binaries (`cc-python`, `cc-wasm`, `cc-node`; all platforms and features): 302
third-party crates. Almost all are `MIT`, `Apache-2.0` or a dual `MIT OR Apache-2.0` expression. The rest are
`BSD-3-Clause`, `BSD-2-Clause` (as an option), `ISC`, `Zlib`, `Unlicense` (as an option), `CC0-1.0` (as an option),
`BSL-1.0` (as an option), `Apache-2.0 WITH LLVM-exception`, and the two groups below. No GPL, AGPL or SSPL crate was
found. `r-efi` offers `LGPL-2.1-or-later` only as one of three choices; we use it under `MIT OR Apache-2.0`.

npm packages in the dashboard bundle (non-dev entries of `dashboard/package-lock.json`): 54 packages under `MIT`,
`ISC` and `BSD-3-Clause`.

### Mozilla Public License 2.0 (MPL-2.0)

These crates are linked, unmodified, into the native extension, the Node addon and the WebAssembly module. MPL-2.0
is a file-level copyleft licence: the files of these crates stay under MPL-2.0, and recipients of a binary must be
told where the source is. We do not modify them; the exact source of the versions we link is available from
crates.io and from the upstream repositories:

| Crate | Version in `Cargo.lock` | Source |
|---|---|---|
| `cssparser` | 0.38.0 | <https://crates.io/crates/cssparser/0.38.0>, <https://github.com/servo/rust-cssparser> |
| `cssparser-macros` | 0.7.1 | <https://crates.io/crates/cssparser-macros/0.7.1>, <https://github.com/servo/rust-cssparser> |
| `selectors` | 0.41.0 | <https://crates.io/crates/selectors/0.41.0>, <https://github.com/servo/stylo> |
| `dtoa-short` | 0.3.5 | <https://crates.io/crates/dtoa-short/0.3.5>, <https://github.com/upsuper/dtoa-short> |

The versions above are the ones in `Cargo.lock` on the date of this file; the generated list is authoritative for a
given release. The licence text is at <https://www.mozilla.org/MPL/2.0/> and in each crate's source.

### Unicode License v3 (Unicode-3.0)

The ICU4X crates and their support crates, from <https://github.com/unicode-org/icu4x>, are under the Unicode
License v3, a permissive licence that requires its copyright and permission notice to accompany copies:
`icu_collections`, `icu_locale_core`, `icu_normalizer`, `icu_normalizer_data`, `icu_properties`,
`icu_properties_data`, `icu_provider`, `litemap`, `potential_utf`, `tinystr`, `writeable`, `yoke`, `yoke-derive`,
`zerofrom`, `zerofrom-derive`, `zerotrie`, `zerovec`, `zerovec-derive` (18 crates). `unicode-ident` is
`(MIT OR Apache-2.0) AND Unicode-3.0` because it embeds Unicode data tables. The licence text is at
<https://www.unicode.org/license.txt> and in each crate's source.

### Python packages in the container images

The images install their Python dependencies unmodified. Those in `requirements-lock.txt` are MIT, BSD, Apache-2.0 or PSF-2.0, except: `psycopg`,
`psycopg-binary` and `psycopg-pool` are `LGPL-3.0-only` (as declared in their package metadata); they are used as
ordinary, replaceable Python dependencies and are not modified. Their source is at
<https://github.com/psycopg/psycopg>. `psycopg-binary` bundles `libpq` (PostgreSQL licence). These packages are not
bundled in the wheel; `pip` installs them only when an extra that names them is requested.
