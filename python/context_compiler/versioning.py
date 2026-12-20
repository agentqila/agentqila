"""Which version is running: the application version this Python package expects (`_version.VERSION`), the version
of the loaded native core (`_core.__version__`) and the commit the core was built from (`_core.BUILD_COMMIT`).

A mismatch means the core was built from other sources (the tree moved on, or an old wheel is installed). At import
it is logged as an error and printed once to stderr; with CC_CORE_STRICT=1 (the test suite sets it) the import
fails, because tests that pass against an old core prove nothing. Without the flag the process keeps running: the
proxy sits on the agent's API path and must not go down for a version string."""
from __future__ import annotations

import logging
import os
import re
import sys
from typing import Optional

from context_compiler import _core
from context_compiler._version import VERSION

logger = logging.getLogger("context_compiler.versioning")

STRICT_ENV = "CC_CORE_STRICT"
#: HTTP API version the dashboard reports (bumped on a breaking change to a documented route).
API_VERSION = 1
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.(\d+))?$")
_TAGS = {"alpha": "a", "beta": "b", "rc": "rc"}
_warned = False


def pep440(version: str) -> str:
    """`0.2.0-alpha.1` -> `0.2.0a1` (the form pip shows). Unknown shapes are returned unchanged. Same mapping as
    scripts/check_versions.py (test_versioning.py checks they agree)."""
    m = _SEMVER.match(version or "")
    if not m:
        return version
    base = ".".join(m.group(i) for i in (1, 2, 3))
    return base + (f"{_TAGS[m.group(4)]}{m.group(5)}" if m.group(4) else "")


def info() -> dict:
    """`{"version", "python_version", "core", "commit", "match"}` for status pages and --version."""
    core = str(getattr(_core, "__version__", "unknown"))
    commit = str(getattr(_core, "BUILD_COMMIT", "unknown"))
    return {"version": VERSION, "python_version": pep440(VERSION), "core": core, "commit": commit,
            "match": core == VERSION}


def describe(i: Optional[dict] = None) -> str:
    """One line: `0.2.0-alpha.1 (core 0.2.0-alpha.1, commit 0123456789ab)`, with the mismatch spelled out."""
    i = i or info()
    line = f"{i['version']} (core {i['core']}, commit {i['commit']})"
    return line if i["match"] else line + f" - MISMATCH: this package expects core {i['version']}"


def check(strict: Optional[bool] = None) -> dict:
    """Compare the package with the loaded core. Mismatch: an error log and one stderr banner per process; raise
    ImportError when strict (default: CC_CORE_STRICT=1)."""
    global _warned
    i = info()
    if i["match"]:
        return i
    strict = os.environ.get(STRICT_ENV, "").strip() == "1" if strict is None else strict
    msg = (f"context_compiler {i['version']} loaded a native core built as {i['core']} (commit {i['commit']}). "
           "Rebuild it: cd python && python dev_build_core.py")
    logger.error(msg)
    if not _warned:
        _warned = True
        print(f"\n*** {msg} ***\n", file=sys.stderr, flush=True)
    if strict:
        raise ImportError(msg)
    return i
