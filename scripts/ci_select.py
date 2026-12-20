"""Tiered CI: pick the Python test files a change needs (docs/ci.md).

    python scripts/ci_select.py select --base SHA [--head REF] [--full]   # writes key=value lines (GITHUB_OUTPUT format)
    python scripts/ci_select.py select --files a b c                       # same, from an explicit list of changed paths
    python scripts/ci_select.py shard N M                                  # this shard's files, honouring $CC_SELECTED_FILES

The map is python/tests/ci_map.json. A pull request runs the smoke set plus the tests its changed paths select. A changed
path no rule matches (and no convention finds a test for) selects EVERYTHING, so new code never silently skips tests.
Outputs: full (true/false), files ("ALL" or newline-separated test paths), shards (JSON list of shard numbers that have
selected tests), scaling (the ~22 min scaling demo runs), demos (the shard-1 demo scripts run), native (Rust, Node,
Dashboard and Docker jobs run: false only for a docs-only change).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "python" / "tests"
MAP = TESTS / "ci_map.json"
SHARDS = 6
sys.path.insert(0, str(ROOT / "scripts"))


def load_map() -> dict:
    return json.loads(MAP.read_text(encoding="utf-8"))


def _regex(glob: str) -> re.Pattern:
    out, i = "", 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif glob.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + r"\Z")


def matches(path: str, globs) -> bool:
    return any(_regex(g).match(path) for g in globs)


def all_tests() -> list[str]:
    """Every test file, relative to python/tests, posix."""
    return sorted(p.relative_to(TESTS).as_posix() for p in TESTS.rglob("test_*.py"))


def expand(globs, tests: list[str]) -> set[str]:
    out: set[str] = set()
    for g in globs:
        rx = _regex(g)
        out |= {t for t in tests if rx.match(t)}
    return out


def convention_tests(path: str, tests: list[str]) -> set[str]:
    """python/context_compiler/<stem>.py -> test_<stem>*.py, shortening the stem one '_word' at a time."""
    stem = path.rsplit("/", 1)[-1][: -len(".py")].lstrip("_")
    while stem:
        found = {t for t in tests if "/" not in t and t.startswith(f"test_{stem}") and
                 (len(t) == len(f"test_{stem}.py") or not t[len(f"test_{stem}"):][0].isalnum())}
        if found:
            return found
        if "_" not in stem:
            break
        stem = stem.rsplit("_", 1)[0]
    return set()


def select(changed: list[str], force_full: bool = False) -> dict:
    cfg = load_map()
    tests = all_tests()
    chosen: set[str] = expand(cfg["smoke"], tests)
    reasons: list[str] = []
    scaling = demos = False
    full = force_full
    if force_full:
        reasons.append("forced full")
    for path in changed:
        path = path.replace("\\", "/").strip()
        if not path:
            continue
        if matches(path, cfg["full"]):
            full = True
            reasons.append(f"{path}: full-suite path")
            continue
        hit = False
        # A changed test file runs itself.
        if path.startswith("python/tests/") and path.rsplit("/", 1)[-1].startswith("test_") and path.endswith(".py"):
            rel = path[len("python/tests/"):]
            if rel in tests:
                chosen.add(rel)
                hit = True
                if rel == "test_c3_demos.py":
                    scaling = True
        for rule in cfg["rules"]:
            if matches(path, rule["paths"]):
                chosen |= expand(rule["tests"], tests)
                scaling = scaling or bool(rule.get("scaling"))
                hit = True
        if not hit and matches(path, cfg["convention"]["paths"]):
            found = convention_tests(path, tests)
            if found:
                chosen |= found
                hit = True
        if not hit and path.startswith("python/tests/") and path.rsplit("/", 1)[-1].startswith("test_"):
            hit = True  # a deleted test file: nothing to run for it
        if not hit:
            full = True
            reasons.append(f"{path}: no rule matches")
    docs_only = bool(changed) and all(matches(p.replace("\\", "/"), cfg["docs_only"]) for p in changed if p.strip())
    # The offline compression-quality gate runs when a compressor / classifier / harness path changed, and on every full run.
    gate_paths = cfg.get("quality_gate", {}).get("paths", [])
    quality_gate = full or any(matches(p.replace("\\", "/").strip(), gate_paths) for p in changed if p.strip())
    if full:
        return {"full": True, "files": "ALL", "tests": tests, "shards": list(range(1, SHARDS + 1)), "scaling": True,
                "demos": True, "native": True, "docs_only": False, "quality_gate": True, "reasons": reasons}
    import ci_shard
    assign = ci_shard.assignment(SHARDS)
    prefix = "python/tests/"
    files = sorted(prefix + t for t in chosen)
    demos = "test_c3_demos.py" in chosen
    return {"full": False, "files": files, "tests": sorted(chosen),
            "shards": sorted({assign[f] for f in files if f in assign}), "scaling": scaling, "demos": demos,
            "native": not docs_only, "docs_only": docs_only, "quality_gate": quality_gate, "reasons": reasons}


def changed_files(base: str, head: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", f"{base}...{head}"], cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0:  # no merge base (shallow clone, unrelated history): fall back to a two-dot diff
        out = subprocess.run(["git", "diff", "--name-only", base, head], cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"git diff failed: {out.stderr.strip()}")
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


def _emit(res: dict) -> str:
    files = "ALL" if res["full"] else "\n".join(res["files"])
    lines = [f"full={str(res['full']).lower()}", f"shards={json.dumps(res['shards'])}",
             f"scaling={str(res['scaling']).lower()}", f"demos={str(res['demos']).lower()}",
             f"native={str(res['native']).lower()}", f"quality_gate={str(res.get('quality_gate', False)).lower()}",
             f"count={'all' if res['full'] else len(res['files'])}",
             f"files<<CC_EOF\n{files}\nCC_EOF"]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--base")
    s.add_argument("--head", default="HEAD")
    s.add_argument("--files", nargs="*")
    s.add_argument("--full", action="store_true")
    s.add_argument("--human", action="store_true")
    h = sub.add_parser("shard")
    h.add_argument("n", type=int)
    h.add_argument("m", type=int)
    a = ap.parse_args(argv)
    if a.cmd == "select":
        if a.files is not None:
            changed = a.files
        elif a.base:
            changed = changed_files(a.base, a.head)
        else:
            changed = []
        res = select(changed, a.full)
        if a.human:
            n = "all" if res["full"] else len(res["files"])
            print(f"changed={len(changed)} full={res['full']} test_files={n}/{len(all_tests())} shards={res['shards']} "
                  f"scaling={res['scaling']} native={res['native']}")
            for r in res["reasons"][:5]:
                print("  reason:", r)
        else:
            print(_emit(res))
        return 0
    import ci_shard
    sel = os.environ.get("CC_SELECTED_FILES", "ALL").strip()
    mine = ci_shard.shard_files(a.n, a.m)
    if sel and sel != "ALL":
        keep = set(sel.split())
        mine = [f for f in mine if f in keep]
    for f in mine:
        print(f)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
