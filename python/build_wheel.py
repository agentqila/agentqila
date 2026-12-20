"""Build the release wheel: `python python/build_wheel.py [--out DIR] [--python EXE] [--debug]`.

Two more modes, for a build that runs maturin itself (.github/workflows/release.yml builds every interpreter and the
sdist with maturin-action): `--stage-only` does steps 1 and 2 below and stops, to be run BEFORE maturin; `--check DIR
[--require-python X.Y ...]` is run AFTER it: every wheel and sdist in DIR must carry the proxy, and every wheel is
installed into a clean virtualenv of its own Python, where `cc proxy` must find the packaged script.

What a wheel must carry that a plain `maturin build` does not:

1. the proxy: `proxy/cc_proxy.py` and its sibling `proxy/cc_runs.py` are copied to `python/context_compiler/_proxy/` (git-ignored,
   regenerated here every build, force-included in the wheel and the sdist by `[tool.maturin] include` in pyproject.toml),
   so `cc proxy` / `cc up` run the proxy from an installed package with no repository;
2. the dashboard bundle: `python/context_compiler/dashboard/static/` is committed build output of `dashboard/` (npm run build;
   see dashboard/README); maturin ships it because git tracks it. This script refuses to build when it is missing, and warns
   when the sources under `dashboard/src` are newer than the bundle (rebuild it first);
3. the compiled core for the Python this script runs under (one wheel per interpreter: run it once per Python version, and
   per OS, in CI; `-i` picks the interpreter).

It then opens the wheel and checks that all of that is inside, and that the console scripts exist. Nothing is published.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PROXY_FILES = ("cc_proxy.py", "cc_runs.py")
STATIC = HERE / "context_compiler" / "dashboard" / "static"
BUNDLED = HERE / "context_compiler" / "_proxy"
MUST_CONTAIN = ("context_compiler/_proxy/cc_proxy.py", "context_compiler/_proxy/cc_runs.py",
                "context_compiler/dashboard/static/index.html", "context_compiler/proxy_main.py", "context_compiler/local_stack.py",
                "agentqila_pytest.py")  # the pytest11 entry point targets this top-level module
SCRIPTS = ("agentqila", "aq", "cc", "cc-dashboard", "context-compiler")
SDIST_MUST_CONTAIN = ("context_compiler/_proxy/__init__.py", "context_compiler/_proxy/cc_proxy.py",
                      "context_compiler/_proxy/cc_runs.py", "agentqila_pytest.py")
# Run by the wheel's own interpreter, in a clean virtualenv, from a directory outside any checkout: the launcher must
# resolve to the copy inside the installed package (not "missing", which is `cc proxy` exiting 2), and that copy must
# compile on this Python.
INSTALLED_CHECK = """
import os, sys
os.environ.pop("CC_PROXY_SCRIPT", None)
import context_compiler, context_compiler._core
from context_compiler import proxy_main
script = proxy_main.find_script()
if script is None:
    sys.exit("the installed wheel has no proxy script: `cc proxy` would exit 2")
if script != proxy_main.PACKAGED:
    sys.exit(f"the proxy resolved to {script}, not to the copy in the installed package ({proxy_main.PACKAGED})")
if not (script.parent / "cc_runs.py").is_file():
    sys.exit("the installed wheel has cc_proxy.py but not its sibling cc_runs.py")
compile(script.read_text(encoding="utf-8"), str(script), "exec")
print("installed check: python %d.%d, proxy at %s" % (sys.version_info[0], sys.version_info[1], script))
"""


def bundle_proxy() -> None:
    BUNDLED.mkdir(exist_ok=True)
    for name in PROXY_FILES:
        src = ROOT / "proxy" / name
        if not src.is_file():
            sys.exit(f"build_wheel: {src} is missing: build from a full source checkout")
        shutil.copyfile(src, BUNDLED / name)
    (BUNDLED / "__init__.py").write_text('"""Copy of proxy/cc_proxy.py and proxy/cc_runs.py made by python/build_wheel.py; do not edit."""\n',
                                         encoding="utf-8")


def check_static() -> None:
    index = STATIC / "index.html"
    if not index.is_file():
        sys.exit("build_wheel: the dashboard bundle is missing (python/context_compiler/dashboard/static/index.html). "
                 "Build it first: cd dashboard && npm ci && npm run build")
    src = ROOT / "dashboard" / "src"
    if src.is_dir():
        newest = max((p.stat().st_mtime for p in src.rglob("*") if p.is_file()), default=0)
        if newest > index.stat().st_mtime + 1:
            print("build_wheel: WARNING dashboard/src is newer than the committed bundle; run `cd dashboard && npm run build` "
                  "if you changed the UI", file=sys.stderr)


def verify(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as z:
        names = set(z.namelist())
        missing = [n for n in MUST_CONTAIN if n not in names]
        if not any(n.startswith("context_compiler/_core") and n.endswith((".pyd", ".so")) for n in names):
            missing.append("context_compiler/_core.*")
        entry = next((n for n in names if n.endswith("entry_points.txt")), None)
        text = z.read(entry).decode() if entry else ""
        missing += [f"console script {s}" for s in SCRIPTS if f"{s}=" not in text.replace(" ", "")]
    if missing:
        sys.exit("build_wheel: the wheel is missing: " + ", ".join(missing))
    print(f"build_wheel: {wheel.name} carries the proxy, the dashboard bundle, the core and the console scripts")


def verify_sdist(sdist: Path) -> None:
    with tarfile.open(sdist) as t:
        names = t.getnames()
    missing = [n for n in SDIST_MUST_CONTAIN if not any(m == n or m.endswith("/" + n) for m in names)]
    if missing:
        sys.exit(f"build_wheel: the sdist {sdist.name} is missing: " + ", ".join(missing)
                 + " (run `python python/build_wheel.py --stage-only` before `maturin sdist`)")
    print(f"build_wheel: {sdist.name} carries the proxy")


def wheel_python(wheel: Path) -> str | None:
    """"3.9" for `...-cp39-cp39-<platform>.whl`; None for a wheel that is not for one plain CPython version."""
    parts = wheel.name[:-len(".whl")].split("-")
    tag, abi = (parts[-3], parts[-2]) if len(parts) >= 5 else ("", "")
    if not (tag.startswith("cp3") and tag[3:].isdigit() and abi == tag):
        return None
    return f"3.{tag[3:]}"


def find_python(version: str) -> str | None:
    """An interpreter of that version: this one, one on PATH, or one in the runner's tool cache (actions/setup-python)."""
    cands: list = []
    if "%d.%d" % sys.version_info[:2] == version:
        cands.append(sys.executable)
    cands.append(shutil.which(f"python{version}"))
    cache = os.environ.get("RUNNER_TOOL_CACHE") or os.environ.get("AGENT_TOOLSDIRECTORY")
    if cache:
        for d in sorted(Path(cache).glob(f"Python/{version}.*/*"), reverse=True):
            if d.is_dir() and "x86" not in d.name and "freethreaded" not in d.name:
                cands += [str(d / "python.exe"), str(d / "bin" / f"python{version}")]
    probe = "import sys; print('%d.%d' % sys.version_info[:2])"
    for c in cands:
        if not c or not Path(c).is_file():
            continue
        try:
            got = subprocess.run([c, "-c", probe], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if got.returncode == 0 and got.stdout.strip() == version:
            return c
    return None


def check_installed(wheel: Path, python: str) -> None:
    """Install the wheel into a clean virtualenv of `python` and check, from outside the checkout, that the proxy is there."""
    tmp = Path(tempfile.mkdtemp(prefix="cc-wheel-check-"))
    try:
        venv = tmp / "venv"
        subprocess.run([python, "-m", "venv", str(venv)], check=True)
        bindir = venv / ("Scripts" if os.name == "nt" else "bin")
        vpy = str(bindir / ("python.exe" if os.name == "nt" else "python"))
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "CC_PROXY_SCRIPT")}
        subprocess.run([vpy, "-m", "pip", "install", "--disable-pip-version-check", "--quiet", str(wheel.resolve())],
                       check=True, cwd=tmp, env=env)
        subprocess.run([vpy, "-c", INSTALLED_CHECK], check=True, cwd=tmp, env=env)
        cc = bindir / ("cc.exe" if os.name == "nt" else "cc")
        subprocess.run([str(cc), "proxy", "--help"], check=True, cwd=tmp, env=env, stdout=subprocess.DEVNULL)
    except subprocess.CalledProcessError as e:
        sys.exit(f"build_wheel: {wheel.name} failed the installed check ({e.cmd[0]} exited {e.returncode})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"build_wheel: {wheel.name} installs into a clean virtualenv and `cc proxy` finds the packaged proxy")


def check_dir(dist: Path, require: list) -> int:
    """Every wheel and sdist in `dist` carries the proxy; every CPython wheel passes the installed check. A wheel for a
    version in `require` whose interpreter is not on this machine fails; other wheels without one are only reported."""
    wheels, sdists = sorted(dist.glob("*.whl")), sorted(dist.glob("*.tar.gz"))
    if not wheels and not sdists:
        sys.exit(f"build_wheel: no wheel or sdist in {dist}")
    for s in sdists:
        verify_sdist(s)
    seen = set()
    for w in wheels:
        verify(w)
        version = wheel_python(w)
        python = find_python(version) if version else None
        if python is None:
            if version in require:
                sys.exit(f"build_wheel: no Python {version} on this machine to install {w.name} into")
            print(f"build_wheel: WARNING {w.name}: contents checked, not installed (no matching interpreter here)",
                  file=sys.stderr)
            continue
        check_installed(w, python)
        seen.add(version)
    absent = [v for v in require if v not in seen]
    if absent and wheels:
        sys.exit("build_wheel: no wheel was built for Python " + ", ".join(absent))
    return 0


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "dist"), help="where the wheel goes (default dist/)")
    ap.add_argument("--python", default=sys.executable, help="the interpreter to build for (default: this one)")
    ap.add_argument("--debug", action="store_true", help="a debug build (fast, large; never release it)")
    ap.add_argument("--stage-only", action="store_true",
                    help="copy the proxy into the package and check the dashboard bundle, then stop (run before maturin)")
    ap.add_argument("--check", metavar="DIR",
                    help="build nothing: check every wheel and sdist in DIR (contents, and each wheel installed into a clean venv)")
    ap.add_argument("--require-python", nargs="*", default=[], metavar="X.Y",
                    help="with --check: Python versions that must each have a wheel that passes the installed check")
    a = ap.parse_args(argv)
    if a.check:
        return check_dir(Path(a.check), list(a.require_python))
    check_static()
    bundle_proxy()
    if a.stage_only:
        print(f"build_wheel: staged {', '.join(PROXY_FILES)} in {BUNDLED}")
        return 0
    sys.path.insert(0, str(HERE))
    from dev_build_core import build_commit
    env = {**os.environ, "CC_BUILD_COMMIT": os.environ.get("CC_BUILD_COMMIT") or build_commit()}
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    before = set(out.glob("*.whl"))
    cmd = [a.python, "-m", "maturin", "build", *([] if a.debug else ["--release"]), "-i", a.python, "-o", str(out)]
    subprocess.run(cmd, cwd=HERE, check=True, env=env)
    new = [w for w in out.glob("*.whl") if w not in before] or sorted(out.glob("*.whl"), key=lambda p: p.stat().st_mtime)[-1:]
    verify(new[-1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
