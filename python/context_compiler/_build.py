"""Is the loaded ``_core`` the one this package was written for, built from the sources on disk?

The check is decided in Rust (``crates/cc-python/src/build_info.rs``); this module supplies the source root and acts
on the status:

- ``incompatible`` (this package needs another binding surface, or the binary predates the handshake): importing
  ``context_compiler`` fails with ImportError, because calls into ``_core`` would fail later at random.
- ``stale`` (built from other sources than the tree on disk): a loud warning (logger error, one stderr banner,
  ``status()`` for ``/__cc_status``), and ImportError when ``CC_CORE_STRICT=1`` (the test suite sets it). Not a
  refusal by default: the proxy sits in the agent's API path, and any edit under ``crates/`` (a comment, a branch
  switch) makes the tree differ from the binary.
- A build that differs from ``dev_build_core.py`` (a debug profile, another feature set) adds ``warnings`` to the
  result: logged and printed once, shown in ``status()``; the status itself is unchanged.
- ``match``, ``no_source`` (an installed wheel: no tree to compare), ``unknown_build``: nothing to do.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

#: The binding surface this package calls. Bump together with crates/cc-python/src/build_info.rs CORE_API.
CORE_API = 6
#: How long status() reuses a check (the Claude Code status line polls /__cc_status).
STATUS_TTL_S = 30.0
REBUILD_HINT = "rebuild it: cd python && python dev_build_core.py (then restart the process)"
#: The message that leads every stale-extension failure (CC_CORE_STRICT=1) and banner.
STALE_MESSAGE = "stale native extension: run `cd python && python dev_build_core.py`"

logger = logging.getLogger("context_compiler.build")
_lock = threading.Lock()
_last: tuple = (0.0, None)
_warned = False
_warned_build: set = set()


def source_root() -> Optional[str]:
    """CC_SOURCE_ROOT, else the repository root above this package when it is a Cargo workspace, else None."""
    env = os.environ.get("CC_SOURCE_ROOT", "").strip()
    if env:
        return env
    root = Path(__file__).resolve().parents[2]
    return str(root) if (root / "Cargo.toml").is_file() and (root / "crates").is_dir() else None


def _strict() -> bool:
    return os.environ.get("CC_CORE_STRICT", "").strip() == "1"


def run_check() -> dict:
    """The handshake result: {"status", "built", "source", "core_api", "required_api", "version", ...}."""
    from context_compiler import _core
    if not hasattr(_core, "build_check"):
        return {"status": "incompatible", "built": None, "source": None, "core_api": None, "required_api": CORE_API,
                "version": getattr(_core, "__version__", None), "reason": "binary predates the build handshake"}
    return dict(_core.build_check(source_root(), CORE_API))


def enforce(result: dict) -> dict:
    """Act on a result: ImportError for incompatible (and for stale under CC_CORE_STRICT=1), a loud warning for
    stale. Returns the result."""
    global _warned
    status = result.get("status")
    where = getattr(sys.modules.get("context_compiler._core"), "__file__", "?")
    if status == "incompatible":
        raise ImportError(f"context_compiler._core ({where}) does not match this package: it provides binding "
                          f"API {result.get('core_api')}, the package needs {result.get('required_api')}; "
                          f"{REBUILD_HINT}")
    if status == "stale":
        msg = (f"{STALE_MESSAGE} (context_compiler._core ({where}) was built from other sources than "
               f"{source_root()}: built {result.get('built')}, tree {result.get('source')}; Rust changes are not "
               f"active until the process restarts)")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
        if not _warned:
            _warned = True
            print("\n*** STALE NATIVE EXTENSION *** " + msg + "\n", file=sys.stderr)
    for w in result.get("warnings") or ():
        msg = f"context_compiler._core ({where}): {w}"
        logger.warning(msg)
        if w not in _warned_build:
            _warned_build.add(w)
            print("warning: " + msg, file=sys.stderr)
    return result


def check() -> dict:
    """Run and enforce the handshake (called once when context_compiler is imported)."""
    global _last
    result = enforce(run_check())
    with _lock:
        _last = (time.monotonic(), result)
    return result


def status() -> dict:
    """The latest result, re-checked at most every STATUS_TTL_S seconds (a rebuild or an edit while the process
    runs shows up here; a rebuilt binary is only loaded by a restart). Never raises."""
    global _last
    with _lock:
        at, result = _last
    if result is not None and time.monotonic() - at < STATUS_TTL_S:
        return dict(result)
    try:
        result = run_check()
    except Exception as e:
        return {"status": "error", "error": type(e).__name__}
    with _lock:
        _last = (time.monotonic(), result)
    return dict(result)
