"""Rebuild the Rust extension and install it into this source tree.

`maturin develop` needs a virtualenv; this builds a wheel instead and copies
the compiled module next to the Python package. A running process keeps the
old module loaded until it restarts.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _sweep_stale(target: Path) -> None:
    """Delete earlier timestamped `.old-*` copies that no process holds any more; a locked one is left for next time."""
    for stale in target.parent.glob(target.name + ".old-*"):
        try:
            stale.unlink()
        except OSError:  # still loaded by a running process
            pass


def _move_aside(target: Path) -> None:
    """Rename a loaded module out of the way (allowed on Windows, unlike deleting)."""
    _sweep_stale(target)
    old = target.with_name(target.name + ".old")
    if old.exists():
        try:
            old.unlink()
        except PermissionError:  # a running process still holds it
            old = target.with_name(f"{target.name}.old-{time.strftime('%H%M%S')}")
    target.rename(old)


def build_commit(cwd: Path = HERE) -> str:
    """The commit to bake into _core.BUILD_COMMIT: 12 hex of HEAD, "-dirty" when tracked files differ from it;
    "unknown" outside a git checkout."""
    try:
        head = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=cwd, capture_output=True, text=True,
                              check=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=cwd,
                               capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return head + ("-dirty" if dirty else "") if head else "unknown"


def main() -> None:
    env = {**os.environ, "CC_BUILD_COMMIT": os.environ.get("CC_BUILD_COMMIT") or build_commit()}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, "-m", "maturin", "build", "--release", "-i", sys.executable, "-o", tmp],
                       cwd=HERE, check=True, env=env)
        wheel = max(Path(tmp).glob("*.whl"), key=lambda p: p.stat().st_mtime)
        with zipfile.ZipFile(wheel) as z:
            name = next(n for n in z.namelist() if n.startswith("context_compiler/_core") and n.endswith((".pyd", ".so")))
            target = HERE / name
            if target.exists():
                _move_aside(target)
            with z.open(name) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    print(f"installed {target}")


if __name__ == "__main__":
    main()
