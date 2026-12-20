#!/usr/bin/env python3
"""Framework compat matrix (C3 R5, FM28/FM29, plan Task 13).

Per integration this creates an isolated environment (a fresh venv, or a temp mirror of sdk/nodejs with its own
node_modules), installs the framework at `min` (the pins recorded in `SUPPORTED`) or `latest` (unpinned: whatever the
registry serves today), and runs that integration's test file.

    python scripts/fw_compat.py --integration all --versions min,latest
    python scripts/fw_compat.py --integration strands --versions latest
    python scripts/fw_compat.py --integration langchain --bisect          # find the oldest passing release
    python scripts/fw_compat.py --clean-install                          # nothing pulls a framework in

`--bisect` walks the releases of the integration's primary package published in the last `--window-days` (183 = six
months). For a candidate release every other package of the integration is pinned to its newest release published within a day
of that candidate's date (a coherent historical snapshot). The oldest candidate is tried first; if it fails the
search is a binary search for the first passing one (it assumes "passes" is monotonic in time). It prints the pins
of the oldest passing snapshot; recording them in `SUPPORTED`, the extras and the peers is a manual step.

The core must be built for the interpreter running this script (`python python/dev_build_core.py`, and
`npm run build:native` for the Node integrations): the tests import the source tree."""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WIN = os.name == "nt"

#: Test-side packages every Python integration run needs besides the framework (the suite's own imports).
PY_BASE = ["pytest>=8", "pytest-timeout", "pyyaml>=6", "httpx", "anthropic", "openai", "psycopg[binary]>=3.2",
           "psycopg_pool>=3.1", "cryptography", "fastapi", "uvicorn", "python-multipart", "mcp"]

#: name -> kind, test file, the SUPPORTED key (None: no entry), install extras per package.
INTEGRATIONS = {
    "langchain": dict(kind="py", test="python/tests/test_fw_langchain.py", key="langchain"),
    "openai-agents": dict(kind="py", test="python/tests/test_fw_openai_agents.py", key="openai-agents"),
    "claude-agent": dict(kind="py", test="python/tests/test_fw_claude_agent.py", key="claude-agent"),
    "strands": dict(kind="py", test="python/tests/test_fw_strands.py", key="strands",
                    extras={"strands-agents": "[anthropic,openai]"}),
    "langchain-js": dict(kind="js", test="test/frameworks/langchain.test.mjs", key="langchain-js"),
    "openai-agents-js": dict(kind="js", test="test/frameworks/openai-agents.test.mjs", key="openai-agents-js"),
    "claude-agent-ts": dict(kind="js", test="test/frameworks/claude-agent.test.mjs", key="claude-agent-ts"),
    "ai-sdk": dict(kind="js", test="test/frameworks/ai-sdk.test.mjs", key="ai-sdk"),
    # Recipes (model only): no SUPPORTED entry; `min` is the release the recipe tests were written against. They run
    # apart because pydantic-ai wants openai 3 and llama-index-llms-openai wants openai below 3.
    "recipe-pydantic-ai": dict(kind="py", test="python/tests/test_fw_recipes.py", key=None, select="pydantic or drift or extras or base_install or npm",
                               pins={"pydantic-ai-slim": "2.61.0"}, extras={"pydantic-ai-slim": "[anthropic,openai]"}),
    "recipe-llamaindex": dict(kind="py", test="python/tests/test_fw_recipes.py", key=None, select="llamaindex",
                              pins={"llama-index-core": "0.14.25", "llama-index-llms-openai": "0.8.3",
                                    "llama-index-llms-anthropic": "0.12.3"}),
}
#: Companion package names of the JS integrations' shared test dependency (pinned in test/frameworks/package.json).
JS_SHARED = ("zod",)


# ---- reading SUPPORTED ----

def supported() -> dict:
    out: dict = {}
    src = (ROOT / "python/context_compiler/embedded_frameworks.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (
            node.targets[0] if isinstance(node, ast.Assign) else None)
        if target is not None and getattr(target, "id", "") == "SUPPORTED":
            out.update(ast.literal_eval(node.value))
    js = (ROOT / "sdk/nodejs/embedded-frameworks.js").read_text(encoding="utf-8")
    m = re.search(r"const SUPPORTED = (\{.*?\n\})\n", js, re.S)
    expr = m.group(1)
    res = subprocess.run(["node", "-p", f"JSON.stringify({expr})"], capture_output=True, text=True, check=True)
    out.update(json.loads(res.stdout))
    return out


def packages(name: str, which: str, sup: dict) -> dict:
    """{package: pinned version or None} for `which` in (min, latest). `latest` is always unpinned."""
    spec = INTEGRATIONS[name]
    if spec["key"] is None:
        pins = spec.get("pins", {})
        return {p: (v if which == "min" else None) for p, v in pins.items()}
    wins = sup[spec["key"]]
    if which == "latest":
        return {p: None for p in wins}
    missing = [p for p, w in wins.items() if not w.get("min")]
    if missing:
        raise SystemExit(f"{name}: SUPPORTED has no min for {', '.join(missing)} (run --bisect and record it)")
    return {p: w["min"] for p, w in wins.items()}


# ---- registries ----

def _get(url: str) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "cc-fw-compat"}), timeout=60) as r:
        return json.load(r)


def _stable(v: str) -> bool:
    return re.fullmatch(r"\d+(\.\d+)*", v) is not None


def _vkey(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def releases(kind: str, pkg: str) -> list:
    """[(version, datetime)] of the stable releases of `pkg`, oldest first."""
    out = []
    if kind == "py":
        doc = _get(f"https://pypi.org/pypi/{pkg}/json")
        for v, files in doc["releases"].items():
            files = [f for f in files if not f.get("yanked")]
            if _stable(v) and files:
                out.append((v, dt.datetime.fromisoformat(min(f["upload_time_iso_8601"] for f in files).replace("Z", "+00:00"))))
    else:
        doc = _get("https://registry.npmjs.org/" + pkg.replace("/", "%2f"))
        for v, t in doc["time"].items():
            if _stable(v):
                out.append((v, dt.datetime.fromisoformat(t.replace("Z", "+00:00"))))
    return sorted(out, key=lambda x: (x[1], _vkey(x[0])))


# ---- running one integration ----

def _run(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, **kw)


def _tail(text: str, n: int = 25) -> str:
    return "\n".join((text or "").splitlines()[-n:])


def run_py(name: str, pins: dict, work: Path) -> tuple:
    spec = INTEGRATIONS[name]
    vdir = work / "venv"
    venv.EnvBuilder(with_pip=True, clear=True).create(vdir)
    py = str(vdir / ("Scripts/python.exe" if WIN else "bin/python"))
    reqs = list(PY_BASE)
    for p, v in pins.items():
        reqs.append(f"{p}{spec.get('extras', {}).get(p, '')}{'==' + v if v else ''}")
    res = _run([py, "-m", "pip", "install", "-q", "--disable-pip-version-check", *reqs], capture_output=True)
    if res.returncode != 0:
        return False, "install failed:\n" + _tail(res.stdout + res.stderr)
    env = dict(os.environ, PYTHONPATH=str(ROOT / "python"), PYTHONUTF8="1")
    cmd = [py, "-m", "pytest", spec["test"], "-q", "-p", "no:cacheprovider", "--timeout=300"]
    if spec.get("select"):
        cmd += ["-k", spec["select"]]
    res = _run(cmd, cwd=ROOT, env=env, capture_output=True)
    return res.returncode == 0, _tail(res.stdout + res.stderr, 6)


def _copy_js_tree(work: Path) -> Path:
    """A temp mirror of what the JS suites read: sdk/nodejs without node_modules, the scenario data and the goldens."""
    dst = work / "sdk" / "nodejs"
    shutil.copytree(ROOT / "sdk/nodejs", dst, ignore=shutil.ignore_patterns("node_modules", "scripts"))
    (work / "python/tests/data").mkdir(parents=True)
    shutil.copy(ROOT / "python/tests/data/fw_scenarios.json", work / "python/tests/data/fw_scenarios.json")
    shutil.copytree(ROOT / "crates/cc-embed/tests/runtime", work / "crates/cc-embed/tests/runtime")
    return dst


def run_js(name: str, pins: dict, work: Path) -> tuple:
    spec = INTEGRATIONS[name]
    sdk = _copy_js_tree(work)
    root_pkg = json.loads((ROOT / "sdk/nodejs/package.json").read_text(encoding="utf-8"))
    fw_pkg = json.loads((ROOT / "sdk/nodejs/test/frameworks/package.json").read_text(encoding="utf-8"))
    npm = "npm.cmd" if WIN else "npm"
    dev = [f"{p}@{r}" for p, r in root_pkg["devDependencies"].items() if p != "typescript"]
    r1 = _run([npm, "install", "--no-save", "--no-audit", "--no-fund", "--no-package-lock", *dev], cwd=sdk,
              capture_output=True)
    if r1.returncode != 0:
        return False, "install (harness deps) failed:\n" + _tail(r1.stdout + r1.stderr)
    fdir = sdk / "test" / "frameworks"
    deps = {p: (v if v else "latest") for p, v in pins.items()}
    for s in JS_SHARED:
        deps[s] = fw_pkg["dependencies"][s]
    (fdir / "package.json").write_text(json.dumps({"name": "cc-fw-run", "private": True, "type": "module",
                                                   "dependencies": deps}), encoding="utf-8")
    r2 = _run([npm, "install", "--no-audit", "--no-fund", "--no-package-lock"], cwd=fdir, capture_output=True)
    if r2.returncode != 0:
        return False, "install failed:\n" + _tail(r2.stdout + r2.stderr)
    res = _run([sys.executable if False else "node", "--expose-gc", "--test", spec["test"]], cwd=sdk,
               capture_output=True, env=dict(os.environ, NODE_PATH=""))
    return res.returncode == 0, _tail(res.stdout + res.stderr, 8)


def run_one(name: str, pins: dict, keep: bool = False) -> tuple:
    work = Path(tempfile.mkdtemp(prefix="ccfw-"))
    try:
        fn = run_py if INTEGRATIONS[name]["kind"] == "py" else run_js
        return fn(name, pins, work)
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


# ---- bisect ----

def snapshots(name: str, window_days: int, sup: dict) -> list:
    """[(date, pins)] one per primary-package release inside the window, oldest first."""
    spec = INTEGRATIONS[name]
    kind = spec["kind"]
    names = list(sup[spec["key"]])
    rel = {p: releases(kind, p) for p in names}
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)
    out = []
    for ver, when in rel[names[0]]:
        if when < cutoff:
            continue
        pins = {names[0]: ver}
        for p in names[1:]:
            before = [v for v, t in rel[p] if t <= when + dt.timedelta(days=1)]  # monorepo releases land hours apart
            pins[p] = before[-1] if before else rel[p][0][0]
        out.append((when.date().isoformat(), pins))
    return out


def bisect(name: str, window_days: int, keep: bool) -> dict:
    sup = supported()
    snaps = snapshots(name, window_days, sup)
    if not snaps:
        raise SystemExit(f"{name}: no releases in the last {window_days} days")
    cache: dict = {}

    def probe(i: int) -> bool:
        if i not in cache:
            ok, tail = run_one(name, snaps[i][1], keep)
            cache[i] = ok
            print(f"  [{name}] {snaps[i][0]} {snaps[i][1]} -> {'PASS' if ok else 'FAIL'}", flush=True)
            if not ok:
                print("    " + tail.replace("\n", "\n    "), flush=True)
        return cache[i]

    if probe(0):
        found = 0
    else:
        top = len(snaps) - 1
        if top == 0 or not probe(top):
            raise SystemExit(f"{name}: the newest snapshot in the window fails; nothing to record")
        lo, hi = 0, top  # lo fails, hi passes
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if probe(mid):
                hi = mid
            else:
                lo = mid
        found = hi
    print(f"MIN {name}: {json.dumps(snaps[found][1])}  ({snaps[found][0]}; {len(snaps)} releases in window, "
          f"{len(cache)} probes)", flush=True)
    return snaps[found][1]


# ---- clean install ----

FRAMEWORK_NAMES = ("langchain", "langgraph", "openai-agents", "claude-agent-sdk", "strands", "pydantic-ai",
                   "llama-index", "crewai", "autogen", "@langchain", "@openai/agents", "@anthropic-ai/claude-agent-sdk",
                   "@ai-sdk", "ai", "@mastra")


def clean_install() -> bool:
    """`pip install agentqila` pulls only its declared dependencies and `npm install context-compiler` no
    framework (the packages are optional peers). Python: the dependency list of pyproject.toml (the wheel's metadata is
    generated from it); Node: a real `npm pack` + `npm install` of the tarball in an empty project."""
    import tomllib
    proj = tomllib.loads((ROOT / "python/pyproject.toml").read_text(encoding="utf-8"))["project"]
    py_bad = [d for d in proj["dependencies"] if any(re.match(re.escape(n) + r"\b", d, re.I) for n in FRAMEWORK_NAMES)]
    print(f"python dependencies: {proj['dependencies']} (framework: {py_bad or 'none'})")
    work = Path(tempfile.mkdtemp(prefix="ccfw-clean-"))
    npm = "npm.cmd" if WIN else "npm"
    try:
        pk = _run([npm, "pack", "--silent", "--pack-destination", str(work)], cwd=ROOT / "sdk/nodejs", capture_output=True)
        if pk.returncode != 0:
            print("npm pack failed:\n" + _tail(pk.stdout + pk.stderr))
            return False
        tgz = work / pk.stdout.strip().splitlines()[-1]
        proj_dir = work / "app"
        proj_dir.mkdir()
        (proj_dir / "package.json").write_text('{"name":"clean","private":true}', encoding="utf-8")
        ins = _run([npm, "install", "--no-audit", "--no-fund", str(tgz)], cwd=proj_dir, capture_output=True)
        if ins.returncode != 0:
            print("npm install failed:\n" + _tail(ins.stdout + ins.stderr))
            return False
        nm = proj_dir / "node_modules"
        have = sorted(p.name for p in nm.iterdir() if not p.name.startswith("."))
        js_bad = [n for n in have if n in ("langchain", "ai", "@langchain", "@openai", "@ai-sdk", "@mastra")
                  or (nm / n / "package.json").exists() and n.startswith(("langchain", "openai-agents"))]
        js_bad += [f"@anthropic-ai/{p.name}" for p in (nm / "@anthropic-ai").glob("*")
                   if (nm / "@anthropic-ai").exists() and p.name == "claude-agent-sdk"]
        print(f"npm node_modules: {have} (framework: {js_bad or 'none'})")
        return not py_bad and not js_bad
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--integration", default="all", help="name, comma list, or all (default)")
    ap.add_argument("--versions", default="min,latest")
    ap.add_argument("--bisect", action="store_true")
    ap.add_argument("--try", dest="try_pins", help="run one integration at explicit pins, pkg=ver,pkg=ver (a ruling's probe)")
    ap.add_argument("--window-days", type=int, default=183)
    ap.add_argument("--keep", action="store_true", help="keep the temp environments")
    ap.add_argument("--clean-install", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        print("\n".join(INTEGRATIONS))
        return 0
    if a.clean_install:
        return 0 if clean_install() else 1
    names = list(INTEGRATIONS) if a.integration == "all" else a.integration.split(",")
    bad = [n for n in names if n not in INTEGRATIONS]
    if bad:
        raise SystemExit(f"unknown integration(s): {', '.join(bad)}")
    if a.try_pins:
        pins = dict(kv.split("=", 1) for kv in a.try_pins.split(","))
        ok, tail = run_one(names[0], pins, a.keep)
        print(f"{'PASS' if ok else 'FAIL'}  {names[0]} {json.dumps(pins)}")
        if not ok:
            print("    " + tail.replace(chr(10), chr(10) + "    "))
        return 0 if ok else 1
    if a.bisect:
        for n in names:
            if INTEGRATIONS[n]["key"] is not None:
                bisect(n, a.window_days, a.keep)
        return 0
    sup = supported()
    failed = []
    for n in names:
        for which in a.versions.split(","):
            pins = packages(n, which, sup)
            ok, tail = run_one(n, pins, a.keep)
            print(f"{'PASS' if ok else 'FAIL'}  {n:18s} {which:7s} {json.dumps(pins)}", flush=True)
            if not ok:
                failed.append((n, which))
                print("    " + tail.replace("\n", "\n    "), flush=True)
    print("\nfailed: " + (", ".join(f"{n}/{w}" for n, w in failed) if failed else "none"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
