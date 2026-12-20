"""`cc proxy` / `python -m context_compiler.proxy_main`: start the AgentQila proxy from the installed package.

The proxy is `proxy/cc_proxy.py` (plus its sibling `cc_runs.py`). A source checkout runs it from there; a wheel carries a
copy under `context_compiler/_proxy/` (put there by `python/build_wheel.py`, which is the wheel build step), so
`pip install agentqila` is enough: no repository is needed. This module only finds the script and runs it with its
own directory on `sys.path` (the script imports its sibling by name). Everything the proxy decides is its own (and the
Rust core's); the settings are the proxy's own environment variables (see the docstring of `cc_proxy.py`), e.g.
`CC_PROXY_PORT`, `CC_PROXY_HOST`, `CC_UPSTREAM`, `CC_PROXY_DSN`.
"""
from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path
from typing import Optional

PACKAGED = Path(__file__).resolve().parent / "_proxy" / "cc_proxy.py"


def find_script() -> Optional[Path]:
    """The proxy entry point: `CC_PROXY_SCRIPT`, else the source checkout's `proxy/cc_proxy.py` (so development runs the
    code being edited), else the copy a wheel carries. None when none exists."""
    named = os.environ.get("CC_PROXY_SCRIPT")
    if named and Path(named).is_file():
        return Path(named)
    here = Path(__file__).resolve()
    for d in here.parents:
        cand = d / "proxy" / "cc_proxy.py"
        if cand.is_file() and (d / "python" / "context_compiler").is_dir():
            return cand
    return PACKAGED if PACKAGED.is_file() else None


def main(argv: Optional[list] = None) -> int:
    script = find_script()
    if script is None:
        print("cc proxy: the proxy script is not part of this install (it is added by the wheel build, "
              "python/build_wheel.py); reinstall a released wheel or run from a source checkout", file=sys.stderr)
        return 2
    sys.path.insert(0, str(script.parent))  # `from cc_runs import ...` in the script
    sys.argv = [str(script), *(argv if argv is not None else sys.argv[1:])]
    runpy.run_path(str(script), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
