#!/usr/bin/env sh
# Regenerates requirements-lock.txt (hashed, universal: Linux/macOS/Windows, CPython >= 3.12) from requirements-lock.in.
# Needs uv (https://docs.astral.sh/uv/). Run from the repo root, then run pip-audit on the result (see docs/security-dependencies.md).
set -eu
uv pip compile requirements-lock.in --universal --python-version 3.12 --generate-hashes --no-header \
  --output-file requirements-lock.txt "$@"
