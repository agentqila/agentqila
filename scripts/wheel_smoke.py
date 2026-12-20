"""Clean-venv smoke test of a built wheel: `python scripts/wheel_smoke.py --wheel-dir DIR` (ten-minute setup, Task 6.3).

The question it answers: can someone install the wheel with no Rust toolchain and have `aq` work? It

1. refuses to run (exit 2) when `cargo` or `rustc` is on PATH, because then a source build could hide a missing wheel;
2. creates a fresh virtualenv and installs `agentqila` with `--only-binary :all:` from DIR (plus the package index for the
   pure-Python dependencies), so an sdist can never be built on the way;
3. runs `aq --version` (exit 0), `aq doctor --json` (exit 0 or 1, valid JSON; 2 means the command itself is broken) and
   imports `context_compiler._core`.

`--sdist FILE` is the documented fallback for a platform with no wheel: it installs the source distribution, which BUILDS the
Rust core and so needs a Rust toolchain on PATH (the inverse of the wheel guard). Exit codes: 0 pass, 1 smoke failure, 2 usage
or guard. Nothing is published; nothing outside the temporary virtualenv is changed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

SDIST_NOTE = ("Installing the source distribution compiles the Rust core: it needs Rust (cargo, rustc; https://rustup.rs) and a C "
              "toolchain on PATH, and takes minutes. Use a wheel when one exists for your platform.")
RUST_TOOLS = ("cargo", "rustc")
IMPORT_CHECK = "import context_compiler._core as c, context_compiler; print('core ok', context_compiler.__name__)"


class Result(NamedTuple):
    code: int
    out: str
    err: str


def rust_on_path(path: str | None = None) -> list:
    """The cargo / rustc executables found on `path` (default: PATH); empty when there is no Rust toolchain."""
    return [p for p in (shutil.which(t, path=path) for t in RUST_TOOLS) if p]


def run(argv: list, timeout: float = 900, env: dict | None = None, cwd: str | None = None) -> Result:
    p = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
                       encoding="utf-8", errors="replace")
    return Result(p.returncode, p.stdout, p.stderr)


def install_command(python: str, source: Path, spec: str, sdist: bool = False) -> list:
    base = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
    if sdist:
        return base + ["--no-binary", spec, str(source)]
    return base + ["--only-binary", ":all:", "--find-links", str(source), spec]


def doctor_ok(code: int, out: str) -> bool:
    """`aq doctor --json` may report problems (1) but must run (not 2) and print JSON."""
    if code not in (0, 1):
        return False
    try:
        json.loads(out)
    except ValueError:
        return False
    return True


def parse_args(argv: list | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--wheel-dir", help="directory holding the built wheel(s) to install")
    src.add_argument("--sdist", help="a source distribution (.tar.gz): the Rust-required fallback")
    ap.add_argument("--python", default=sys.executable, help="interpreter that creates the virtualenv (default: this one)")
    ap.add_argument("--spec", default="agentqila", help="what to install from the directory (default: agentqila; e.g. 'agentqila[local]')")
    ap.add_argument("--keep", action="store_true", help="keep the temporary virtualenv (for debugging)")
    return ap.parse_args(argv)


def _fail(msg: str) -> int:
    print(f"wheel_smoke: FAIL: {msg}", file=sys.stderr)
    return 1


def main(argv: list | None = None) -> int:
    a = parse_args(argv)
    sdist = a.sdist is not None
    found = rust_on_path()
    if sdist and not found:
        print(f"wheel_smoke: --sdist needs Rust on PATH and there is none. {SDIST_NOTE}", file=sys.stderr)
        return 2
    if not sdist:
        if found:
            print("wheel_smoke: refusing to run: a Rust toolchain is on PATH (" + ", ".join(found) + "), so a source build "
                  "could hide a missing wheel. Run from a shell without cargo/rustc.", file=sys.stderr)
            return 2
        source = Path(a.wheel_dir)
        if not any(source.glob("*.whl")):
            print(f"wheel_smoke: no wheel (*.whl) in {source}", file=sys.stderr)
            return 2
    else:
        source = Path(a.sdist)
        print("wheel_smoke: " + SDIST_NOTE)
    tmp = Path(tempfile.mkdtemp(prefix="aq-wheel-smoke-"))
    try:
        venv = tmp / "venv"
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "CC_PROXY_SCRIPT", "CC_METRICS_DSN")}
        r = run([a.python, "-m", "venv", venv], timeout=300)
        if r.code:
            return _fail("could not create the virtualenv: " + r.err[-300:])
        bindir = venv / ("Scripts" if os.name == "nt" else "bin")
        vpy = str(bindir / ("python.exe" if os.name == "nt" else "python"))
        aq = str(bindir / ("aq.exe" if os.name == "nt" else "aq"))
        r = run(install_command(vpy, source, a.spec, sdist=sdist), timeout=1800, env=env, cwd=str(tmp))
        if r.code:
            return _fail(f"pip install {'(sdist)' if sdist else '--only-binary :all:'} exited {r.code}: {(r.err or r.out)[-500:]}")
        r = run([aq, "--version"], timeout=120, env=env, cwd=str(tmp))
        if r.code or not r.out.strip():
            return _fail(f"`aq --version` exited {r.code}: {(r.err or r.out)[-300:]}")
        print("wheel_smoke: aq --version:", r.out.strip())
        r = run([aq, "doctor", "--json"], timeout=300, env=env, cwd=str(tmp))
        if not doctor_ok(r.code, r.out):
            return _fail(f"`aq doctor --json` exited {r.code} or printed no JSON: {(r.err or r.out)[-300:]}")
        print(f"wheel_smoke: aq doctor --json exited {r.code} with valid JSON")
        r = run([vpy, "-c", IMPORT_CHECK], timeout=120, env=env, cwd=str(tmp))
        if r.code:
            return _fail("could not import context_compiler._core: " + (r.err or r.out)[-300:])
        print("wheel_smoke: " + r.out.strip())
        print("wheel_smoke: OK")
        return 0
    finally:
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"wheel_smoke: kept {tmp}")


if __name__ == "__main__":
    sys.exit(main())
