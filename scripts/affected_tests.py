#!/usr/bin/env python3
"""Test-impact selector: the minimal tests a change can affect (docs/testing-strategy.md).

    python scripts/affected_tests.py --base <rev> [--head <rev>] [--depth 1] [--py-depth 0]
                                     [--explain] [--json] [--run] [--repo DIR] [--files a b ...]

Without --head the working tree (tracked changes plus untracked files) is compared with --base. Changed files come from
`git diff --name-only`; the repo's files are read from the working tree (check out --head first when it is not HEAD).

Selection (every rule is additive; --explain says which rule picked which test):
  Rust    changed file -> crate (path prefix of the crate dir, from `cargo metadata --no-deps`), plus the crates that
          depend on it (reverse workspace graph, --depth levels, default 1). Crates without tests are skipped. A change to
          Cargo.lock or the workspace Cargo.toml selects the whole workspace.
  Python  changed python/context_compiler/**.py, demo/*.py, scripts/*.py -> tests that import the module (ast, also
          through shared test helpers), tests named test_<module>*.py, tests that mention the module's dotted name; DDL
          changes (schema.sql, *_SQL constants) -> tests that mention the changed tables; changed tests select themselves;
          conftest selects every test under its directory; tests that need Postgres are labelled.
  Node    changed dashboard/**.js(x) -> *.test.js files whose relative-import closure reaches it, plus name affinity;
          dashboard/package.json selects all node tests.
  Guards  access/scope registries, the schema / RLS inventory, the IA ledger and the parity tests are added when their
          area changes (GUARD_RULES below).
  Docs    markdown / docs only: "no tests affected: docs only" (unless a test reads that doc).
"""
from __future__ import annotations

import argparse
import ast
import atexit
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
from urllib.parse import parse_qs, urlsplit
from collections import defaultdict, deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent
PG_PORT = 55450
PG_DSN = f"postgresql://postgres:test@127.0.0.1:{PG_PORT}/postgres"

#: Test roots (pytest), relative to the repo.
PY_TEST_ROOTS = ("python/tests", "tests")
PG_MARKERS = ("requires_postgres", "CC_TEST_POSTGRES_DSN", "_scratch_pg", "_embedded_pg")
TEXT_EXT_DOCS = {".md", ".txt", ".rst"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"}
GENERIC_BASENAMES = {"README.md", "CHANGELOG.md", "CONTRIBUTING.md", "__init__.py", "package.json", "Cargo.toml"}
JS_EXT = (".js", ".jsx", ".mjs")

#: Contract / guard tests that must run when their area changes.
#: (name, path globs, test file stems (resolved in the test roots), reason). A glob starting with `diff:` is matched
#: against the CONTENT of the diff instead (see _diff_triggers).
ACCESS_TESTS = ["test_dashboard_access", "test_access_matrix", "test_dashboard_scope", "test_access_registry"]
SCHEMA_TESTS = ["test_rls_inventory_pg", "test_rls_pg"]
GUARD_RULES = [
    ("access/scope registries",
     ["python/context_compiler/dashboard/access.py", "python/context_compiler/dashboard/scope.py",
      "python/context_compiler/dashboard/permissions.py", "diff:routes"],
     ACCESS_TESTS, "access / scope / route registry contract"),
    ("schema / RLS inventory",
     ["python/context_compiler/metrics/schema.sql", "python/context_compiler/rls.py", "**/*.sql", "diff:ddl"],
     SCHEMA_TESTS + ["test_run_columns_compat"], "schema or RLS change: every cc_ table must stay classified"),
    ("runs parity",
     ["python/context_compiler/runs.py", "crates/cc-runs/**"], ["test_runs_rust_parity"], "runs Python/Rust parity"),
    ("guard engine parity",
     ["crates/cc-rules/**", "crates/cc-safety/**", "python/context_compiler/guard*.py"],
     ["test_guard_engine_parity", "test_guard_rules_docs"], "guard rule engine parity"),
]
IA_LEDGER_CMD = ["node", "dashboard/scripts/ia-ledger.mjs"]
ROUTE_RE = re.compile(r"@\w+\.(?:get|post|put|patch|delete|websocket|api_route|route)\(|add_api_route|include_router|"
                      r"add_route\(|\bRoute\(")
DDL_RE = re.compile(r"\b(?:CREATE|ALTER|DROP)\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|POLICY|VIEW|TYPE|ROLE|EXTENSION|FUNCTION|TRIGGER)\b"
                    r"|ROW\s+LEVEL\s+SECURITY|\bGRANT\s", re.I)
TABLE_DEF_RE = re.compile(r"\b(?:CREATE|ALTER)\s+TABLE\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:ONLY\s+)?([A-Za-z_]\w*)", re.I)
ON_TABLE_RE = re.compile(r"\bON\s+(?:ONLY\s+)?([A-Za-z_]\w*)", re.I)


# --------------------------------------------------------------------------------------------------------- helpers
def posix(p) -> str:
    return str(p).replace("\\", "/")


def git(root: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-c", "core.quotepath=off", "-C", str(root), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ------------------------------------------------------------------------------- safety: child env, DSN, children
RUNNING: list = []   # child processes this tool started (terminated on Ctrl-C by full_suite_sharded)
DSN_VARS = ("CC_TEST_POSTGRES_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN", "CC_ISOLATION_DSN")
ENV_EXACT = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
             "APPDATA", "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "SYSTEMDRIVE", "PROGRAMDATA",
             "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "HOMEDRIVE", "HOMEPATH", "USERNAME", "LANG", "LC_ALL",
             "RUSTFLAGS"}
ENV_PREFIX = ("CARGO_", "RUSTUP_", "NODE_", "NPM_", "PYTHON")
ENV_DENY_EXACT = {"PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"}
ENV_DENY_RE = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|CREDENTIAL|AUTH", re.I)


SENTINEL_DSN = "postgresql://127.0.0.1:9/none"   # refuses connections; an empty value would fall through to cc.config.json
_HOMES: list[str] = []


def _temp_home() -> str:
    d = tempfile.mkdtemp(prefix="cc-child-home-")
    _HOMES.append(d)
    return d


atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in _HOMES])


def child_env(extra: dict | None = None, dsn: str | None = None) -> dict:
    """The environment for a test child: an allow-list of the parent's, never endpoints, keys or database URLs.
    The database variables are `dsn` (a throwaway DSN, checked) or the refusing SENTINEL_DSN (never unset or empty: the
    code falls back to cc.config.json, which holds the live DSN, when they are missing). HOME / USERPROFILE / APPDATA /
    LOCALAPPDATA point at a fresh temp dir so no user-level cc.config.json is found; cargo and rustup keep their real
    homes through CARGO_HOME / RUSTUP_HOME. `extra` is applied last."""
    env = {}
    for k, v in os.environ.items():
        u = k.upper()
        if u in ENV_DENY_EXACT or ENV_DENY_RE.search(u):
            continue
        if u in ENV_EXACT or u.startswith(ENV_PREFIX):
            env[k] = v
    real_home = os.path.expanduser("~")
    env.setdefault("CARGO_HOME", os.path.join(real_home, ".cargo"))
    env.setdefault("RUSTUP_HOME", os.path.join(real_home, ".rustup"))
    for k in list(env):
        if k.upper() in DSN_VARS or k.upper() in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH"):
            del env[k]
    if dsn:
        assert_throwaway_dsn(dsn)
    for k in DSN_VARS:
        env[k] = dsn or SENTINEL_DSN
    home = _temp_home()
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        env[k] = home
    env.update(extra or {})
    return env


def find_config(root: Path) -> list[Path]:
    """cc.config.json files the code under test would pick up (cwd = repo root, and the repo's parent)."""
    return [p for p in (Path(root) / "cc.config.json", Path(root).parent / "cc.config.json") if p.is_file()]


def enforce_config(root: Path, allow: bool, strict: bool) -> None:
    """Warn loudly when a cc.config.json (which may hold the live database DSN) is in reach; refuse to run tests unless
    --allow-config."""
    found = find_config(root)
    if not found:
        return
    names = ", ".join(str(p) for p in found)
    print(f"WARNING: {names} exists: it can hold the LIVE database DSN and code under test falls back to it.",
          file=sys.stderr)
    if strict and not allow:
        print("refusing to run tests (pass --allow-config to override: children still get the refusing sentinel DSN "
              "and a temp HOME)", file=sys.stderr)
        raise SystemExit(2)


def kill_tree(p) -> None:
    if p.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            p.terminate()
        except OSError:
            pass


def terminate_children() -> None:
    """Interrupt: stop every test child (and its process tree) this process started."""
    for p in list(RUNNING):
        kill_tree(p)
    for p in list(RUNNING):
        try:
            p.wait(timeout=10)
        except Exception:
            try:
                p.kill()
            except OSError:
                pass
    RUNNING.clear()


def assert_throwaway_dsn(dsn: str) -> None:
    """Refuse any DSN that is not exactly the throwaway container's (host 127.0.0.1, port 55450): no multi-host lists,
    no host/port/service/options overrides in the query string."""
    def refuse(why: str):
        raise SystemExit(f"refusing DSN ({why}): tests only run against the throwaway Postgres on 127.0.0.1:{PG_PORT}")
    try:
        u = urlsplit(dsn or "")
        if u.scheme not in ("postgresql", "postgres"):
            refuse("not a postgresql:// URL")
        if "," in u.netloc:
            refuse("multi-host")
        host, port = u.hostname, u.port
        q = {k.lower() for k in parse_qs(u.query, keep_blank_values=True)}
    except ValueError:
        refuse("unparseable")
    if q & {"host", "port", "hostaddr", "service", "servicefile", "options", "passfile"}:
        refuse("host/port/service override in the query string")
    if host != "127.0.0.1" or port != PG_PORT:
        refuse(f"host {host!r} port {port!r}")


PYTEST_COUNT_RE = re.compile(r"(\d+) (passed|failed|skipped|errors?|xfailed|xpassed|deselected)")


def _split_nodeid(rest: str) -> str:
    depth = 0
    for i, ch in enumerate(rest):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        elif depth == 0 and rest.startswith(" - ", i):
            return rest[:i]
    return rest.rstrip()


def parse_pytest(out: str) -> tuple[set[str], dict[str, int]]:
    """(failing node ids, counts). counts['_parsed_lines'] is how many FAILED/ERROR lines were read, to cross-check
    against the failed+error totals pytest reports."""
    fails, lines = set(), 0
    for line in out.splitlines():
        m = re.match(r"^(?:FAILED|ERROR) (.+)$", line)
        if m:
            fails.add(_split_nodeid(m.group(1)).replace("\\", "/"))
            lines += 1
    counts: dict[str, int] = {}
    for line in reversed(out.splitlines()):
        if re.search(r"\b\d+ (?:passed|failed|skipped|error)", line) and " in " in line:
            for n, k in PYTEST_COUNT_RE.findall(line):
                counts[k.rstrip("s") if k.startswith("error") else k] = int(n)
            break
    counts["_parsed_lines"] = lines
    return fails, counts


def parse_cargo(out: str) -> tuple[set[str], dict[str, int]]:
    fails, crate, passed, failed = set(), "?", 0, 0
    for line in out.splitlines():
        m = re.search(r"Running .*\((?:.*[\\/])?([\w-]+?)-[0-9a-f]{8,}(?:\.exe)?\)", line) or \
            re.search(r"Doc-tests ([\w-]+)", line)
        if m:
            crate = m.group(1).replace("_", "-") if "Doc-tests" not in line else m.group(1)
        t = re.match(r"^test (\S+) \.\.\. FAILED$", line)
        if t:
            fails.add(f"cargo::{crate}::{t.group(1)}")
        r = re.match(r"^test result: \w+\. (\d+) passed; (\d+) failed", line)
        if r:
            passed += int(r.group(1))
            failed += int(r.group(2))
    if "error: could not compile" in out or re.search(r"^error(\[E\d+\])?: ", out, re.M) and not fails and not passed:
        fails.add("cargo::build-failed")
    return fails, {"passed": passed, "failed": failed}


def parse_node_tap(out: str) -> tuple[set[str], dict[str, int]]:
    """Failing leaf tests from `node --test --test-reporter=tap`; a failing file with no failing leaf counts as itself."""
    fails, pending, passed = set(), [], 0
    for line in out.splitlines():
        m = re.match(r"^(\s*)(not ok|ok) \d+ - (.+?)(?: # .*)?$", line)
        if not m:
            continue
        indent, st, name = len(m.group(1)), m.group(2), m.group(3).strip()
        if st == "ok":
            passed += 1
        if indent == 0:
            file = name.replace("\\", "/")
            if "dashboard/" in file:
                file = "dashboard/" + file.split("dashboard/", 1)[1]
            if st == "not ok":
                if pending:
                    fails.update(f"node::{file}::{p}" for p in pending)
                else:
                    fails.add(f"node::{file}")
            pending = []
        elif st == "not ok":
            pending.append(name)
    return fails, {"passed": passed, "failed": len(fails)}



def glob_match(path: str, pattern: str) -> bool:
    """fnmatch with `**` crossing directories and `*` not."""
    rx, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            rx += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            rx += ".*"
            i += 2
        elif pattern[i] == "*":
            rx += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            rx += "[^/]"
            i += 1
        else:
            rx += re.escape(pattern[i])
            i += 1
    return re.fullmatch(rx, path) is not None


def is_doc(p: str) -> bool:
    ext = os.path.splitext(p)[1].lower()
    name = os.path.basename(p)
    if p.startswith(".superpowers/") or name.startswith("LICENSE"):
        return True
    if ext in TEXT_EXT_DOCS:
        return True
    return p.startswith("docs/") and ext in IMG_EXT


# ------------------------------------------------------------------------------------------------------------- diff
class FileDiff:
    def __init__(self):
        self.added: list[tuple[int, str]] = []   # (new line number, text)
        self.removed: list[str] = []
        self.touched: set[int] = set()           # new-side line numbers an edit touched (deletions: the point)

    @property
    def lines(self) -> list[str]:
        return [t for _, t in self.added] + self.removed


def parse_diff(text: str) -> dict[str, FileDiff]:
    out: dict[str, FileDiff] = {}
    cur: FileDiff | None = None
    new_ln = 0
    for line in text.splitlines():
        m = re.match(r"^diff --git a/(.*) b/(.*)$", line)
        if m:
            cur = out.setdefault(m.group(2), FileDiff())
            continue
        h = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
        if h and cur is not None:
            new_ln = int(h.group(1))
            if h.group(2) == "0":
                cur.touched.add(new_ln)
            continue
        if cur is None or line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            cur.added.append((new_ln, line[1:]))
            cur.touched.add(new_ln)
            new_ln += 1
        elif line.startswith("-"):
            cur.removed.append(line[1:])
    return out


def whole_file_diff(path: Path) -> FileDiff:
    d = FileDiff()
    for i, t in enumerate(read_text(path).splitlines(), 1):
        d.added.append((i, t))
        d.touched.add(i)
    return d


def changed_files(root: Path, base: str, head: str | None, files: list[str] | None):
    """(sorted changed paths, {path: FileDiff})."""
    if files:
        names = sorted({posix(f) for f in files})
        return names, {n: whole_file_diff(root / n) for n in names}
    rng = [base] + ([head] if head else [])
    names = [n for n in git(root, "diff", "--name-only", "--no-renames", *rng).splitlines() if n]
    diffs = parse_diff(git(root, "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", *rng))
    if not head:
        for n in git(root, "ls-files", "-o", "--exclude-standard").splitlines():
            if n and n not in names:
                names.append(n)
                diffs[n] = whole_file_diff(root / n)
    return sorted(set(names)), diffs


# ------------------------------------------------------------------------------------------------- plan container
class Plan:
    def __init__(self):
        self.rust: dict[str, list[str]] = {}
        self.rust_skipped: dict[str, str] = {}
        self.rust_all: list[str] = []
        self.py: dict[str, list[str]] = {}
        self.node: dict[str, list[str]] = {}
        self.ia: list[str] = []
        self.notes: list[str] = []
        self.unmapped: list[str] = []
        self.docs: list[str] = []
        self.all_py_reason: list[str] = []
        self.core_hit: str | None = None     # reason cc-python is in the reverse-dependency closure
        self.wasm_hit: str | None = None
        self.syntax: list[str] = []

    @staticmethod
    def add(d: dict, key: str, reason: str) -> None:
        r = d.setdefault(key, [])
        if reason not in r:
            r.append(reason)


# ------------------------------------------------------------------------------------------------------------ Rust
def workspace_graph(root: Path):
    """(crates: {name: dir (posix, repo relative)}, deps: {name: set(workspace crates it depends on)})."""
    crates: dict[str, str] = {}
    deps: dict[str, set[str]] = {}
    try:
        r = subprocess.run(["cargo", "metadata", "--format-version", "1", "--no-deps", "--offline"], cwd=root,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        if r.returncode != 0:
            raise RuntimeError(r.stderr)
        meta = json.loads(r.stdout)
        rr = os.path.normcase(os.path.realpath(root))
        for p in meta["packages"]:
            d = os.path.normcase(os.path.realpath(Path(p["manifest_path"]).parent))
            crates[p["name"]] = posix(os.path.relpath(d, rr))
        for p in meta["packages"]:
            deps[p["name"]] = {d["name"] for d in p["dependencies"] if d["name"] in crates and d["name"] != p["name"]}
        return crates, deps
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass
    import tomllib  # fallback: parse the manifests
    top = root / "Cargo.toml"
    members = tomllib.loads(read_text(top)).get("workspace", {}).get("members", []) if top.exists() else []
    tomls = {}
    for m in members:
        for d in (root.glob(m) if "*" in m else [root / m]):
            f = d / "Cargo.toml"
            if f.exists():
                t = tomllib.loads(read_text(f))
                tomls[t["package"]["name"]] = (posix(d.relative_to(root)), t)
    for n, (d, t) in tomls.items():
        crates[n] = d
    for n, (d, t) in tomls.items():
        s = set()
        ws = tomllib.loads(read_text(top)).get("workspace", {}).get("dependencies", {}) if top.exists() else {}
        for tab in [t, *t.get("target", {}).values()]:
            for sec in ("dependencies", "dev-dependencies", "build-dependencies"):
                for k, v in tab.get(sec, {}).items():
                    real = v.get("package") if isinstance(v, dict) else None
                    if not real and isinstance(v, dict) and v.get("workspace") and isinstance(ws.get(k), dict):
                        real = ws[k].get("package")
                    real = real or k
                    if real in crates and real != n:
                        s.add(real)
        deps[n] = s
    return crates, deps


def crate_has_tests(root: Path, cdir: str) -> bool:
    base = root / cdir
    if any(base.joinpath("tests").glob("*.rs")):
        return True
    for f in base.joinpath("src").rglob("*.rs") if base.joinpath("src").is_dir() else []:
        if re.search(r"#\[(?:tokio::|async_std::)?test\b|#\[cfg\(test\)\]", read_text(f)):
            return True
    return False


CORE_NOTE = ("cc-python (or a crate it depends on) changed: rebuild the core (python scripts/dev_build_core.py, or "
             "maturin develop) before running Python tests; every Python test that loads context_compiler._core is selected")
WASM_NOTE = ("cc-wasm (or a crate it depends on) changed: rebuild the node WASM build (wasm-pack: `npm run wasm:node` in "
             "dashboard/) before node tests; node tests that load rulesWasm.js are selected")


def rust_select(root: Path, names: list[str], depth: int, plan: Plan) -> None:
    if not (root / "Cargo.toml").exists():
        return
    touches_rust = any(n in ("Cargo.toml", "Cargo.lock") or n.endswith("/Cargo.toml")
                       or (n.startswith("crates/") and not is_doc(n)) for n in names)
    if not touches_rust:
        return
    crates, deps = workspace_graph(root)
    dirs = sorted(crates.items(), key=lambda kv: -len(kv[1]))
    rdeps: dict[str, set[str]] = defaultdict(set)
    for c, ds in deps.items():
        for d in ds:
            rdeps[d].add(c)
    seeds: dict[str, list[str]] = {}
    for n in names:
        if n in ("Cargo.lock", "Cargo.toml"):
            plan.rust_all.append(f"{n} -> workspace-wide dependency/manifest change")
            continue
        if is_doc(n):
            continue
        for c, d in dirs:
            if d != "." and n.startswith(d + "/"):
                seeds.setdefault(c, []).append(n)
                break
    # soundness: the UNBOUNDED reverse-dependency closure decides whether the Python core / WASM build is affected,
    # whatever --depth says about the `cargo test -p` list
    closure = set(crates) if plan.rust_all else set(seeds)
    q = deque(closure)
    while q:
        c = q.popleft()
        for dep in rdeps.get(c, ()):
            if dep not in closure:
                closure.add(dep)
                q.append(dep)
    first = (plan.rust_all[0] if plan.rust_all else
             f"{sorted(seeds)[0]} changed -> reaches cc-python through the workspace graph" if seeds else "")
    if "cc-python" in closure:
        plan.core_hit = first.replace("reaches cc-python", "reaches cc-python") or "cc-python changed"
        plan.notes.append(CORE_NOTE)
    if "cc-wasm" in closure:
        plan.wasm_hit = first.replace("cc-python", "cc-wasm") or "cc-wasm changed"
        plan.notes.append(WASM_NOTE)
    if plan.rust_all:
        for c, d in crates.items():
            if crate_has_tests(root, d):
                plan.add(plan.rust, c, plan.rust_all[0])
            else:
                plan.rust_skipped[c] = "no tests"
        return
    seen = {c: 0 for c in seeds}
    q = deque(seeds)
    chain: dict[str, str] = {}
    while q:
        c = q.popleft()
        if seen[c] >= depth:
            continue
        for dep in sorted(rdeps.get(c, ())):
            if dep not in seen:
                seen[dep] = seen[c] + 1
                chain[dep] = c
                q.append(dep)
    for c, lvl in seen.items():
        if lvl == 0:
            why = f"{', '.join(seeds[c][:3])}{' ...' if len(seeds[c]) > 3 else ''} -> crate {c} changed"
        else:
            why = f"{chain[c]} changed (or is a dependent of the changed set) -> {c} depends on it (depth {lvl})"
        if crate_has_tests(root, crates[c]):
            plan.add(plan.rust, c, why)
        else:
            plan.rust_skipped[c] = f"no tests ({why})"


def core_select(idx: "PyIndex", plan: Plan) -> None:
    """cc-python is affected: every python test that loads context_compiler (hence _core), directly, through a helper,
    or because the conftest above it imports it."""
    for t in idx.tests:
        imps, _ = idx.test_imports(t)
        direct = next((i for i in sorted(imps) if i == "context_compiler" or i.startswith("context_compiler.")), None)
        conf = next((d for d, tx in idx.conftests.items() if t.startswith(d + "/") and "context_compiler" in tx), None)
        if direct or conf:
            how = f"imports {direct}" if direct else f"{conf}/conftest.py imports it"
            plan.add(plan.py, t, f"{plan.core_hit} -> test loads context_compiler._core ({how})")


# ---------------------------------------------------------------------------------------------------------- Python
def safe_parse(text: str):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError):
            return None


FROM_RE = re.compile(r"^[ \t]*(?:(?:try|else|finally):[ \t]*)?from[ \t]+([\w.]+)[ \t]+import[ \t]+(\([^)]*\)|[^\n]*)", re.M)
IMPORT_RE_PY = re.compile(r"^[ \t]*(?:(?:try|else|finally):[ \t]*)?import[ \t]+([^\n#;]+)", re.M)


def parse_imports(text: str) -> set[str]:
    """Dotted names a python file imports (regex, not ast: ~100x faster over 500 test files; a mention in a docstring
    only over-selects)."""
    out: set[str] = set()
    for m in FROM_RE.finditer(text):
        mod = m.group(1)
        base = "" if mod.startswith(".") else mod
        if base:
            out.add(base)
        body = re.sub(r"#[^\n]*", "", m.group(2)).strip("() \t\r\n")
        for part in body.split(","):
            nm = part.strip().split(" as ")[0].strip()
            if nm and nm != "*" and re.fullmatch(r"\w+", nm):
                out.add(f"{base}.{nm}" if base else nm)
    for m in IMPORT_RE_PY.finditer(text):
        for part in m.group(1).split(","):
            nm = part.strip().split(" as ")[0].strip()
            if re.fullmatch(r"[\w.]+", nm):
                out.add(nm)
    return out


class PyIndex:
    def __init__(self, root: Path):
        self.root = root
        self.tests: dict[str, str] = {}       # rel -> text
        self.helpers: dict[str, set[str]] = {}  # helper module name -> its imports
        self.helper_path: dict[str, str] = {}
        self.helper_text: dict[str, str] = {}
        self.conftests: dict[str, str] = {}
        self._used: dict[str, list[str]] = {}
        for tr in PY_TEST_ROOTS:
            base = root / tr
            if not base.is_dir():
                continue
            for f in sorted(base.rglob("*.py")):
                if "__pycache__" in f.parts:
                    continue
                rel = posix(f.relative_to(root))
                text = read_text(f)
                nm = f.name
                if nm == "conftest.py":
                    self.conftests[posix(f.parent.relative_to(root))] = text
                if nm.startswith("test_") or nm.endswith("_test.py"):
                    self.tests[rel] = text
                else:
                    rp = f.relative_to(base).with_suffix("")
                    names = {rp.parts[-1], ".".join(rp.parts)}
                    for n in names:
                        self.helpers[n] = parse_imports(text)
                        self.helper_text[n] = text
                        self.helper_path[n] = rel
        self._imports: dict[str, tuple[set[str], dict[str, str]]] = {}
        self._pkg: dict[str, set[str]] | None = None

    def test_imports(self, rel: str):
        """(all dotted imports reachable through helpers, {import: helper it came through})."""
        if rel in self._imports:
            return self._imports[rel]
        direct = parse_imports(self.tests[rel])
        allp, via = set(direct), {}
        q = deque(direct)
        seen_h: set[str] = set()
        while q:
            i = q.popleft()
            for cand in (i, i.rsplit(".", 1)[-1], i.split(".")[0]):
                if cand in self.helpers and cand not in seen_h:
                    seen_h.add(cand)
                    for j in self.helpers[cand]:
                        if j not in allp:
                            allp.add(j)
                            via[j] = cand
                            q.append(j)
        self._imports[rel] = (allp, via)
        self._used[rel] = sorted(seen_h)
        return self._imports[rel]

    def all_text(self, rel: str) -> str:
        self.test_imports(rel)
        return self.tests[rel] + "\n" + "\n".join(self.helper_text.get(h, "") for h in self._used[rel])

    def pkg_imports(self) -> dict[str, set[str]]:
        """module -> context_compiler modules it imports (for --py-depth)."""
        if self._pkg is None:
            self._pkg = {}
            base = self.root / "python" / "context_compiler"
            if base.is_dir():
                for f in base.rglob("*.py"):
                    mod = path_to_module(posix(f.relative_to(self.root)))[0]
                    self._pkg[mod] = {i for i in parse_imports(read_text(f)) if i.startswith("context_compiler")}
        return self._pkg

    def needs_pg(self, rel: str) -> bool:
        t = self.all_text(rel) if rel in self.tests else ""
        return any(m in t for m in PG_MARKERS) or rel.endswith("_pg.py")

    def find_test(self, stem: str) -> list[str]:
        return [r for r in self.tests if os.path.basename(r) == stem + ".py"]


def path_to_module(rel: str) -> tuple[str, bool]:
    """dotted module of a source file, and whether it is a package __init__."""
    p = rel[:-3] if rel.endswith(".py") else rel
    if p.startswith("python/"):
        p = p[len("python/"):]
    parts = p.split("/")
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    return ".".join(parts), is_pkg


def ddl_spans(text: str) -> list[tuple[int, int]]:
    """Line spans of module-level assignments whose value holds a CREATE TABLE (the *_SQL / *_DDL constants)."""
    tree = safe_parse(text)
    if tree is None:
        return []
    out = []
    for n in tree.body:
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
            if any(isinstance(c, ast.Constant) and isinstance(c.value, str) and re.search(r"CREATE\s+TABLE", c.value, re.I)
                   for c in ast.walk(n.value)):
                out.append((n.lineno, n.end_lineno or n.lineno))
    return out


def changed_tables(rel: str, text: str, diff: FileDiff) -> set[str]:
    """Tables a DDL edit touches: named in the edited DDL lines, or the CREATE TABLE enclosing an edited line."""
    tabs: set[str] = set()
    for t in diff.lines:
        for m in TABLE_DEF_RE.finditer(t):
            tabs.add(m.group(1))
        for m in ON_TABLE_RE.finditer(t):
            if m.group(1).lower().startswith("cc_"):
                tabs.add(m.group(1))
        if rel.endswith(".sql"):
            tabs.update(re.findall(r"\bcc_\w+", t))
    lines = text.splitlines()
    spans = [(1, len(lines))] if rel.endswith(".sql") else ddl_spans(text)
    for ln in diff.touched:
        if not any(a <= ln <= b for a, b in spans):
            continue
        for i in range(min(ln, len(lines)) - 1, -1, -1):
            m = TABLE_DEF_RE.search(lines[i])
            if m:
                tabs.add(m.group(1))
                break
    return {t.lower() for t in tabs}


def additive_defs(text: str, diff: FileDiff) -> set[str] | None:
    """Names of the new TOP-LEVEL def/class blocks when the diff ONLY adds whole new plain top-level definitions (plus
    blank/comment lines). None for anything else: removed or modified lines, any decorator (registries and atexit hooks
    act at import), dunder names, methods added to an existing class, nested defs, imports, constants, module-level
    statements, routes, a file that no longer parses."""
    if diff.removed or not diff.added:
        return None
    tree = safe_parse(text)
    if tree is None or any(ROUTE_RE.search(t) for _, t in diff.added):
        return None
    added = {ln for ln, _ in diff.added}
    covered: set[int] = set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([d.lineno for d in node.decorator_list] + [node.lineno])
            rng = range(start, (node.end_lineno or node.lineno) + 1)
            if all(ln in added for ln in rng):
                if node.decorator_list or (node.name.startswith("__") and node.name.endswith("__")):
                    return None
                covered.update(rng)
                names.add(node.name)
    for ln, t in diff.added:
        if ln not in covered and t.strip() and not t.strip().startswith("#"):
            return None
    return names or None


def changed_symbols(text: str, diff: FileDiff) -> set[str]:
    """Names an edit touches: enclosing defs/classes/top-level assignments of edited lines, defs and constants named in
    edited lines, and route paths ("/api/...") quoted in them."""
    syms: set[str] = set()
    for t in diff.removed + [l for _, l in diff.added]:
        m = re.match(r"^\s*(?:async\s+def|def|class)\s+(\w+)", t)
        if m:
            syms.add(m.group(1))
        m = re.match(r"^([A-Za-z_]\w*)\s*(?::[^=]+)?=[^=]", t)
        if m:
            syms.add(m.group(1))
        for r in re.findall(r"[\"'](/[A-Za-z0-9_./-]{3,})", t):
            syms.add(r.rstrip("/"))
    tree = safe_parse(text)
    if tree is not None and diff.touched:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if any(node.lineno <= ln <= (node.end_lineno or node.lineno) for ln in diff.touched):
                    syms.add(node.name)
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                if any(node.lineno <= ln <= (node.end_lineno or node.lineno) for ln in diff.touched):
                    for tg in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                        if isinstance(tg, ast.Name):
                            syms.add(tg.id)
    return {x for x in syms if not (x.startswith("__") and x.endswith("__"))}


def sym_regex(syms: set[str]):
    parts = [re.escape(x) if x.startswith("/") else r"\b" + re.escape(x) + r"\b" for x in sorted(syms)]
    return re.compile("|".join(parts)) if parts else None


def py_select(root: Path, names: list[str], diffs: dict[str, FileDiff], py_depth: int, plan: Plan,
              idx: PyIndex, handled: set[str], hub: int = 60) -> None:
    for n in names:
        if is_doc(n) or n in handled:
            continue
        if os.path.basename(n) in ("pytest.ini", "setup.cfg", "tox.ini") and not n.startswith("crates/"):
            scope = posix(os.path.dirname(n))
            for t in idx.tests:
                if not scope or t.startswith(scope + "/"):
                    plan.add(plan.py, t, f"{n} -> pytest configuration: everything under {scope or '.'}")
            handled.add(n)
            continue
        diff = diffs.get(n) or FileDiff()
        exists = (root / n).exists()
        text = read_text(root / n) if exists else ""
        # --- test roots
        in_tests = any(n.startswith(tr + "/") for tr in PY_TEST_ROOTS)
        if in_tests and n.endswith(".py"):
            base = os.path.basename(n)
            tr = next(tr for tr in PY_TEST_ROOTS if n.startswith(tr + "/"))
            if n in idx.tests:
                if exists:
                    plan.add(plan.py, n, f"{n} -> test file changed")
                handled.add(n)
                continue
            if base == "conftest.py":
                scope = posix(os.path.dirname(n))
                for t in idx.tests:
                    if t.startswith(scope + "/"):
                        plan.add(plan.py, t, f"{n} -> conftest/shared fixture: everything under {scope}")
                handled.add(n)
                continue
            # a helper module: tests that import it (already folded into test_imports) or mention it
            hn = Path(n).relative_to(tr).with_suffix("")
            names_h = {hn.parts[-1], ".".join(hn.parts)}
            for t in idx.tests:
                imps, via = idx.test_imports(t)
                hit = next((h for h in names_h if h in imps), None)
                if hit:
                    plan.add(plan.py, t, f"{n} -> shared test helper imported "
                             f"{'via ' + via[hit] if hit in via else 'directly'}")
            for d, ctext in idx.conftests.items():     # a helper the conftest imports reaches every test below it
                if any(h in parse_imports(ctext) for h in names_h):
                    for t in idx.tests:
                        if t.startswith(d + "/"):
                            plan.add(plan.py, t, f"{n} -> imported by {d}/conftest.py: everything under {d}")
            handled.add(n)
            continue
        if in_tests:  # data / fixtures under the tests dir: tests naming it, else every test of the tree
            if not mention_select(n, idx, plan):
                tr = next(tr for tr in PY_TEST_ROOTS if n.startswith(tr + "/"))
                for t in idx.tests:
                    if t.startswith(tr + "/"):
                        plan.add(plan.py, t, f"{n} -> unreferenced fixture/data under {tr}: every test in that tree")
            handled.add(n)
            continue
        # --- python sources: package, demo, scripts
        if n.endswith(".py") and (n.startswith(("python/context_compiler/", "demo/", "scripts/")) or "/" not in n):
            mod, is_pkg = path_to_module(n)
            if n == "python/context_compiler/__init__.py":
                for t in idx.tests:
                    plan.add(plan.py, t, f"{n} -> top-level package init: everything imports it")
                handled.add(n)
                continue
            stem = os.path.basename(n)[:-3]
            parent = os.path.basename(os.path.dirname(n))
            short = stem if stem != "__init__" else parent
            # reverse import closure inside the package (--py-depth)
            mods = {mod: (mod, 0)}
            if py_depth and mod.startswith("context_compiler"):
                rev: dict[str, set[str]] = defaultdict(set)
                for m, imps in idx.pkg_imports().items():
                    for i in imps:
                        rev[i].add(m)
                q = deque([mod])
                while q:
                    m = q.popleft()
                    if mods[m][1] >= py_depth:
                        continue
                    for r in rev.get(m, ()):
                        if r not in mods:
                            mods[r] = (m, mods[m][1] + 1)
                            q.append(r)
            hits: list[tuple[str, str]] = []          # (test, reason): import / mention based
            for t, ttext in idx.tests.items():
                imps, via = idx.test_imports(t)
                for m, (src, lvl) in mods.items():
                    prefix = m + "."
                    imported = m in imps or any(i == m or (is_pkg and i.startswith(prefix)) for i in imps)
                    if not imported and (m.startswith(("demo.", "scripts.")) or "." not in m):
                        imported = stem in imps
                    tail = "" if lvl == 0 else f" (a dependent of {src}, depth {lvl})"
                    if imported:
                        h = next((i for i in imps if i == m or i == stem), m)
                        hits.append((t, f"{n} -> imports {m}{tail}" + (f" via helper {via[h]}" if h in via else "")))
                    elif re.search(r"(?<![\w.])" + re.escape(m) + r"(?!\w)", ttext) and "." in m:
                        hits.append((t, f"{n} -> mentions {m}{tail}"))
                    elif lvl == 0 and not n.startswith("python/") and \
                            re.search(r"(?:demo|scripts)[/\\.](?:\w+[/\\.])*" + re.escape(stem) + r"\b", ttext):
                        hits.append((t, f"{n} -> mentions the {stem} script/demo"))
                # name affinity (never narrowed)
                base = os.path.basename(t)[:-3]
                for cand in {short, f"{parent}_{short}"}:
                    if base == f"test_{cand}" or base.startswith(f"test_{cand}_"):
                        plan.add(plan.py, t, f"{n} -> name affinity (test_{cand}*)")
            importers = {t for t, _ in hits}
            if len(importers) > hub:
                new_defs = additive_defs(text, diff) if exists else None
                if new_defs:
                    rx = sym_regex(new_defs)
                    kept = [(t, r) for t, r in hits if rx.search(idx.all_text(t))]
                    kept_t = {t for t, _ in kept}
                    shown = ", ".join(sorted(new_defs)[:5]) + (" ..." if len(new_defs) > 5 else "")
                    plan.notes.append(f"NARROWED: {len(importers) - len(kept_t)} tests dropped because {n} is a hub "
                                      f"({len(importers)} tests import it) and the diff only ADDS new definition(s) "
                                      f"({shown}) that those tests do not reference; {len(kept_t)} kept")
                    hits = [(t, f"{r}; references the new definition(s) {shown}") for t, r in kept]
                else:
                    plan.notes.append(f"{n} is a hub ({len(importers)} tests import it); the diff is not purely additive "
                                      f"new definitions, so ALL {len(importers)} importers are selected")
            for t, r in hits:
                plan.add(plan.py, t, r)
            # DDL / table references
            is_ddl = n.endswith(".sql") or bool(diff.lines) and (any(DDL_RE.search(l) for l in diff.lines)
                                                                 or any(a <= ln <= b for a, b in ddl_spans(text)
                                                                        for ln in diff.touched))
            if is_ddl and exists:
                tabs = changed_tables(n, text, diff)
                sel_tabs(n, tabs, idx, plan)
            handled.add(n)
            continue
        # --- sql files
        if n.endswith(".sql"):
            tabs = changed_tables(n, text, diff) if exists else set()
            sel_tabs(n, tabs, idx, plan)
            mention_select(n, idx, plan)
            handled.add(n)
            continue
    # whole-python triggers
    for n in names:
        if n in ("python/pyproject.toml",) or re.fullmatch(r"requirements-lock[\w.-]*\.(?:txt|in)", n):
            for t in idx.tests:
                plan.add(plan.py, t, f"{n} -> dependency/packaging change: all python tests")
            handled.add(n)


def sel_tabs(n: str, tabs: set[str], idx: PyIndex, plan: Plan) -> None:
    if not tabs:
        return
    shown = ", ".join(sorted(tabs)[:4]) + (" ..." if len(tabs) > 4 else "")
    rx = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in sorted(tabs)) + r")\b", re.I)
    for t, ttext in idx.tests.items():
        if rx.search(ttext):
            plan.add(plan.py, t, f"{n} -> schema change touches table(s) {shown}; test references them")


def mention_select(n: str, idx: PyIndex, plan: Plan, nodes: dict[str, str] | None = None) -> bool:
    """Tests that name the file (repo-relative path, or a distinctive basename), directly or in a helper they use."""
    base = os.path.basename(n)
    pats = [n]
    if base not in GENERIC_BASENAMES and len(base) >= 6:
        pats.append(base)
    hit = False
    for t, ttext in idx.tests.items():
        if any(p in ttext for p in pats):
            plan.add(plan.py, t, f"{n} -> test mentions this file")
            hit = True
    for hname, htext in idx.helper_text.items():
        if any(p in htext for p in pats):
            for t in idx.tests:
                idx.test_imports(t)
                if hname in idx._used.get(t, ()) or hname in {i.rsplit(".", 1)[-1] for i in idx.test_imports(t)[0]}:
                    plan.add(plan.py, t, f"{n} -> helper {hname} (used by the test) mentions this file")
                    hit = True
    return hit


# ----------------------------------------------------------------------------------------------------------- Node
IMPORT_RE = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\(\s*)['"](\.{1,2}/[^'"?]+)(?:\?[^'"]*)?['"]""")


def _git_blobs(root: Path, rev: str, paths: list[str]) -> dict[str, str]:
    r = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"], input="".join(f"{rev}:{p}\n" for p in paths).encode(),
                       capture_output=True)
    data, pos, out = r.stdout, 0, {}
    for p in paths:
        nl = data.index(b"\n", pos)
        head = data[pos:nl].split()
        pos = nl + 1
        if len(head) == 3 and head[1] == b"blob":
            size = int(head[2])
            out[p] = data[pos:pos + size].decode("utf-8", "replace")
            pos += size + 1
    return out


def node_graph(root: Path, rev: str | None = None):
    """(files: set of repo-relative js paths, edges: {file: set(imported repo-relative file)}); from the working tree, or
    from revision `rev` (the base: a deleted or renamed file's importers are found in the OLD graph)."""
    files, edges = set(), {}
    if rev is None:
        base = root / "dashboard"
        if not base.is_dir():
            return files, edges
        srcs = {posix(f.relative_to(root)): read_text(f) for f in base.rglob("*")
                if f.is_file() and "node_modules" not in f.parts and ".wasm-node" not in f.parts and f.suffix in JS_EXT}
    else:
        paths = [p for p in git(root, "ls-tree", "-r", "--name-only", rev, "--", "dashboard", check=False).splitlines()
                 if p.endswith(JS_EXT) and "node_modules" not in p and ".wasm-node" not in p]
        srcs = _git_blobs(root, rev, paths) if paths else {}
    files = set(srcs)
    for rel, text in srcs.items():
        out = set()
        for m in IMPORT_RE.finditer(text):
            tgt = posix(os.path.normpath(os.path.join(os.path.dirname(rel), m.group(1))))
            for cand in (tgt, tgt + ".js", tgt + ".jsx", tgt + ".mjs", tgt + "/index.js", tgt + "/index.jsx"):
                if cand in files or (rev is None and (root / cand).is_file()):
                    out.add(cand)
                    break
        edges[rel] = out
    return files, edges


def node_closures(tests: list[str], edges: dict[str, set]) -> dict[str, dict[str, str]]:
    closure: dict[str, dict[str, str]] = {}
    for t in tests:   # test -> {reachable file: first hop}
        seen: dict[str, str] = {}
        q = deque([(t, "")])
        while q:
            f, hop = q.popleft()
            for g in edges.get(f, ()):
                if g not in seen:
                    seen[g] = hop or g
                    q.append((g, hop or g))
        closure[t] = seen
    return closure


def wasm_select(root: Path, plan: Plan) -> None:
    files, edges = node_graph(root)
    tests = sorted(f for f in files if re.search(r"\.test\.(?:js|jsx|mjs)$", f))
    wrappers = {f for f in files if os.path.basename(f) == "rulesWasm.js"}
    for t, cl in node_closures(tests, edges).items():
        if t in wrappers or wrappers & set(cl):
            plan.add(plan.node, t, f"{plan.wasm_hit} -> test loads the WASM wrapper rulesWasm.js")


def node_runner(root: Path) -> str | None:
    pj = root / "dashboard" / "package.json"
    try:
        scripts = json.loads(read_text(pj)).get("scripts", {})
    except ValueError:
        return None
    t = scripts.get("test", "")
    if re.search(r"node\s+--test", t):
        return "node --test"
    if "vitest" in t:
        return "npx vitest run"
    if "jest" in t:
        return "npx jest"
    return None


def node_select(root: Path, names: list[str], diffs: dict[str, FileDiff], plan: Plan, handled: set[str],
                base_rev: str | None = None) -> None:
    rel = [n for n in names if n.startswith("dashboard/") and not is_doc(n)]
    if not rel:
        return
    files, edges = node_graph(root)
    tests = sorted(f for f in files if re.search(r"\.test\.(?:js|jsx|mjs)$", f))
    cosmetic = re.compile(r'^\s*"(?:test|version|description|name)"\s*:')
    if any(n in ("dashboard/package.json", "dashboard/package-lock.json") for n in rel):
        for n in rel:
            lines = (diffs.get(n) or FileDiff()).lines
            if n == "dashboard/package.json" and lines and all(cosmetic.match(l) for l in lines):
                handled.add(n)       # only the test list / version moved: the changed test files select themselves
                continue
            if n in ("dashboard/package.json", "dashboard/package-lock.json"):
                for t in tests:
                    plan.add(plan.node, t, f"{n} -> dependency/runner change: all node tests")
                handled.add(n)
    closure = node_closures(tests, edges)
    old_closure: dict[str, dict[str, str]] = {}
    if base_rev:     # importers of a deleted/renamed file only exist in the old graph
        _, old_edges = node_graph(root, base_rev)
        old_closure = node_closures([t for t in tests if t in old_edges], old_edges)
    for n in rel:
        if n in handled:
            continue
        stem = re.sub(r"\.(?:jsx?|mjs)$", "", os.path.basename(n))
        for t in tests:
            if t == n:
                plan.add(plan.node, t, f"{n} -> test file changed")
            elif n in closure[t]:
                hop = closure[t][n]
                plan.add(plan.node, t, f"{n} -> imported by the test" + ("" if hop == n else f" through {hop}"))
            elif n in old_closure.get(t, {}):
                plan.add(plan.node, t, f"{n} -> imported by the test in the base revision (deleted/renamed/changed)")
            elif os.path.basename(t).lower().startswith(stem.lower() + ".test."):
                plan.add(plan.node, t, f"{n} -> name affinity ({stem}.test.js)")
        is_src = n.endswith(JS_EXT) and not re.search(r"\.test\.\w+$", n)
        if is_src and n.startswith("dashboard/src/"):
            if n not in [r.split(" -> ")[0] for r in plan.ia]:
                plan.ia.append(f"{n} -> dashboard source changed: the IA ledger must still find every element")
        if n.startswith("dashboard/scripts/ia-"):
            plan.ia.append(f"{n} -> IA ledger tooling changed")
        if n in files or n.startswith("dashboard/src/") or n.startswith("dashboard/scripts/"):
            handled.add(n)
        elif n.endswith((".css", ".json", ".html", ".svg")) and n.startswith("dashboard/src/"):
            for t in tests:
                if os.path.basename(n) in read_text(root / t):
                    plan.add(plan.node, t, f"{n} -> test mentions this file")
            handled.add(n)
    covered = " ".join(" ".join(v) for v in plan.node.values())
    for n in rel:      # a changed source nothing tests: at least make sure it still parses
        if n.startswith("dashboard/src/") and n.endswith(JS_EXT) and not re.search(r"\.test\.\w+$", n) \
                and (root / n).exists() and f"{n} ->" not in covered:
            plan.syntax.append(n)
        elif n.startswith("dashboard/src/") and n.endswith(JS_EXT) and not re.search(r"\.test\.\w+$", n) \
                and not (root / n).exists() and base_rev is None and f"{n} ->" not in covered:
            plan.unmapped.append(n)      # deleted/renamed and no base graph to find its importers


# ---------------------------------------------------------------------------------------------------------- guards
def guard_select(root: Path, names: list[str], diffs: dict[str, FileDiff], idx: PyIndex, plan: Plan) -> None:
    for gname, globs, stems, reason in GUARD_RULES:
        trig = []
        for n in names:
            if is_doc(n):
                continue
            for g in globs:
                if g == "diff:routes":
                    if n.endswith(".py") and n.startswith("python/context_compiler/") and \
                            any(ROUTE_RE.search(l) for l in (diffs.get(n) or FileDiff()).lines):
                        trig.append((n, "route registration edited"))
                elif g == "diff:ddl":
                    d = diffs.get(n) or FileDiff()
                    if n.endswith(".py") and n.startswith("python/context_compiler/"):
                        text = read_text(root / n) if (root / n).exists() else ""
                        if any(DDL_RE.search(l) for l in d.lines) or \
                                any(a <= ln <= b for a, b in ddl_spans(text) for ln in d.touched):
                            trig.append((n, "DDL edited"))
                elif glob_match(n, g):
                    trig.append((n, "in the guarded area"))
                    break
        for n, why in dict(trig).items():
            for s in stems:
                found = idx.find_test(s)
                if not found:
                    plan.notes.append(f"guard test {s} not found in this repo (rule '{gname}')")
                for t in found:
                    plan.add(plan.py, t, f"{n} -> guard '{gname}': {why}; {reason}")
        if trig and gname.startswith("schema"):
            for t in idx.tests:
                if idx.needs_pg(t):
                    plan.add(plan.py, t, f"{trig[0][0]} -> schema/DDL change: every Postgres-backed test is selected")


# ------------------------------------------------------------------------------------------------------ assemble
def analyse(root: Path, base: str, head: str | None, depth: int = 1, py_depth: int = 0,
            files: list[str] | None = None, hub: int = 60) -> dict:
    names, diffs = changed_files(root, base, head, files)
    plan = Plan()
    handled: set[str] = set()
    idx = PyIndex(root)
    rust_select(root, names, depth, plan)
    for n in names:   # files inside a workspace crate are Rust's business only (their docs excepted)
        if n in ("Cargo.toml", "Cargo.lock") or n.startswith("crates/"):
            if not n.startswith("crates/") or not is_doc(n):
                handled.add(n)
    py_select(root, names, diffs, py_depth, plan, idx, handled, hub)
    if plan.core_hit:
        core_select(idx, plan)
    node_select(root, names, diffs, plan, handled, None if files else base)
    if plan.wasm_hit:
        wasm_select(root, plan)
    guard_select(root, names, diffs, idx, plan)
    # docs and everything nobody mapped: tests that mention the file
    for n in names:
        if n.endswith(".pyi"):
            handled.add(n)       # typing stubs: no behaviour
            continue
        if is_doc(n):
            plan.docs.append(n)
            mention_select(n, idx, plan)
            continue
        if n in handled and not (n.startswith(("python/context_compiler/", "demo/", "scripts/", "dashboard/"))
                                 and not any(n in "".join(v) for v in plan.py.values())):
            continue
        if n not in handled:
            if not mention_select(n, idx, plan):
                plan.unmapped.append(n)
    selected_sources = " ".join(" ".join(v) for v in list(plan.py.values()) + list(plan.node.values())
                                + list(plan.rust.values()))
    for n in names:
        if is_doc(n) or n in plan.unmapped or n.startswith("crates/") or n in ("Cargo.toml", "Cargo.lock"):
            continue
        if n.startswith(("python/context_compiler/", "demo/", "scripts/")) and n.endswith(".py") \
                and f"{n} ->" not in selected_sources and not any(n in r for r in plan.ia):
            plan.unmapped.append(n)
    ext = list((root / "python" / "context_compiler").glob("_core*.pyd")) + \
        list((root / "python" / "context_compiler").glob("_core*.so"))
    if plan.py and not ext:
        plan.notes.append("this checkout has no built python/context_compiler/_core extension: build it or copy one in "
                          "before running python tests")
    runner = node_runner(root) if plan.node else None
    if plan.node and runner is None:
        plan.notes.append("dashboard/package.json has no recognised node test runner: node tests listed but no command")
    if plan.node and any("wasm" in read_text(root / t) for t in plan.node):
        plan.notes.append("some selected node tests load the WASM build: run `npm run wasm:node` in dashboard/ first")
    return build_result(root, base, head, names, plan, idx, runner)


def build_result(root, base, head, names, plan: Plan, idx: PyIndex, runner) -> dict:
    cmds: list[dict] = []
    rust_all = bool(plan.rust_all)
    res: dict = {"base": base, "head": head or "working tree", "changed": names}
    if rust_all:
        cmds.append({"name": "rust", "cwd": ".", "argv": ["cargo", "test", "--workspace"], "env": {},
                     "needs_postgres": False})
    elif plan.rust:
        argv = ["cargo", "test"]
        for c in sorted(plan.rust):
            argv += ["-p", c]
        cmds.append({"name": "rust", "cwd": ".", "argv": argv, "env": {}, "needs_postgres": False})
    res["rust"] = {"all": rust_all, "crates": [{"name": c, "why": w} for c, w in sorted(plan.rust.items())],
                   "skipped": plan.rust_skipped,
                   "tip": "share one target dir across worktrees (CARGO_TARGET_DIR=<dir>) and cap CARGO_BUILD_JOBS=2 "
                          "(disk and RAM are limited)"}
    pyfiles = sorted(plan.py)
    res["python"] = {"all_under": [], "files": [{"path": f, "needs_postgres": idx.needs_pg(f), "why": plan.py[f]}
                                                for f in pyfiles]}
    if pyfiles:
        cmds.append({"name": "python", "cwd": ".", "argv": ["-m", "pytest", *pyfiles, "-q"],
                     "env": {"PYTHONPATH": "python"}, "needs_postgres": any(idx.needs_pg(f) for f in pyfiles)})
    nodefiles = sorted(plan.node)
    res["node"] = {"runner": runner, "files": [{"path": f, "why": plan.node[f]} for f in nodefiles]}
    if nodefiles and runner:
        cmds.append({"name": "node", "cwd": "dashboard", "argv": runner.split() + [f[len("dashboard/"):] for f in nodefiles],
                     "env": {}, "needs_postgres": False})
    js = [f for f in plan.syntax if f.endswith((".js", ".mjs"))]
    jsx = [f for f in plan.syntax if f.endswith(".jsx")]
    for f in js:
        cmds.append({"name": "syntax-check", "cwd": ".", "argv": ["node", "--check", f], "env": {}, "needs_postgres": False})
    if jsx:
        es = next((p for p in ("dashboard/node_modules/.bin/esbuild", "dashboard/node_modules/.bin/esbuild.cmd")
                   if (root / p).exists()), None)
        if es:
            cmds.append({"name": "syntax-check", "cwd": ".", "env": {}, "needs_postgres": False,
                         "argv": [es, *jsx, "--log-level=error", "--outdir=" + os.path.join(tempfile.gettempdir(), "cc-esbuild-check")]})
        else:
            plan.notes.append("JSX files changed with no covering test were not parse-checked (no esbuild in "
                              "dashboard/node_modules/.bin; `node --check` cannot read JSX): " + ", ".join(jsx))
            plan.unmapped.extend(jsx)      # nothing checks them: a human must
    res["ia_ledger"] = plan.ia
    if plan.ia:
        cmds.append({"name": "ia-ledger", "cwd": ".", "argv": list(IA_LEDGER_CMD), "env": {}, "needs_postgres": False})
    res["docs"] = plan.docs
    res["unmapped"] = sorted(set(plan.unmapped))
    res["notes"] = plan.notes
    res["commands"] = [{**c, "line": render(c)} for c in cmds]
    res["needs_postgres"] = any(c["needs_postgres"] for c in cmds)
    res["nothing"] = not cmds
    if not cmds:
        only_docs = names and all(is_doc(n) for n in names)
        res["summary"] = ("no tests affected: docs only" if only_docs
                          else "no changes" if not names else "no tests affected (see unmapped)")
    return res


def render(c: dict) -> str:
    argv = ["python" if a == sys.executable else a for a in c["argv"]]
    if c["name"] == "python":
        argv = ["python"] + argv
    s = " ".join(shell_quote(a) for a in argv)
    env = " ".join(f"{k}={v}" for k, v in c["env"].items())
    if env:
        s = f"{env} {s}"
    return f"(cd {c['cwd']} && {s})" if c["cwd"] != "." else s


def shell_quote(a: str) -> str:
    return a if re.fullmatch(r"[\w./:=@%+,-]+", a) else "'" + a.replace("'", "'\\''") + "'"


# --------------------------------------------------------------------------------------------------------- output
def print_text(res: dict, explain: bool) -> None:
    out = print
    out(f"# affected tests: {res['base']}..{res['head']} ({len(res['changed'])} changed files)")
    if res.get("summary"):
        out(f"# {res['summary']}")
    if res["rust"]["crates"]:
        out(f"# rust tip: {res['rust']['tip']}")
    for n in res["notes"]:
        out(f"# {n}" if n.startswith("NARROWED:") else f"# note: {n}")
    if res["needs_postgres"]:
        pg = [f["path"] for f in res["python"]["files"] if f["needs_postgres"]]
        out(f"# {len(pg)} selected python file(s) need Postgres; without CC_TEST_POSTGRES_DSN they SKIP silently. "
            f"Use --run (starts the throwaway container on 127.0.0.1:{PG_PORT}) or export CC_TEST_POSTGRES_DSN={PG_DSN}")
    for c in res["commands"]:
        out(c["line"])
    if res["unmapped"]:
        out("# UNMAPPED (no rule, import or mention covers these; the tool exits 3 unless --allow-unmapped): "
            + ", ".join(res["unmapped"]))
    if explain:
        out("")
        out("== why ==")
        if res["rust"]["all"]:
            out("rust: whole workspace -- " + res["rust"]["crates"][0]["why"][0] if res["rust"]["crates"] else "rust: all")
        for c in res["rust"]["crates"]:
            out(f"rust  {c['name']}")
            for w in c["why"]:
                out(f"        {w}")
        for k, v in res["rust"]["skipped"].items():
            out(f"rust  {k}: skipped, {v}")
        for f in res["python"]["files"]:
            out(f"py    {f['path']}{'  [needs postgres]' if f['needs_postgres'] else ''}")
            for w in f["why"][:6]:
                out(f"        {w}")
            if len(f["why"]) > 6:
                out(f"        (+{len(f['why']) - 6} more reasons)")
        for f in res["node"]["files"]:
            out(f"node  {f['path']}")
            for w in f["why"][:6]:
                out(f"        {w}")
        for r in res["ia_ledger"][:6]:
            out(f"ia    {r}")
        for d in res["docs"]:
            out(f"docs  {d}: documentation, selects no tests by itself")


# ------------------------------------------------------------------------------------------------------------ run
def stream(argv, cwd, env) -> tuple[int, str]:
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace")
    RUNNING.append(p)
    buf = []
    try:
        for line in p.stdout:
            print(line, end="", flush=True)
            buf.append(line)
        rc = p.wait()
    finally:
        if p in RUNNING:
            RUNNING.remove(p)
    return rc, "".join(buf)


def verdict(name: str, rc: int, out: str) -> tuple[str, dict]:
    """(PASS | FAIL | SKIPPED | NOTHING RAN, counts). A run that passed no test is never PASS."""
    parser = {"python": parse_pytest, "rust": parse_cargo, "node": parse_node_tap}.get(name)
    counts = parser(out)[1] if parser else {}
    if rc != 0:
        return "FAIL", counts
    if parser and counts.get("passed", 0) == 0:
        return ("SKIPPED" if counts.get("skipped", 0) else "NOTHING RAN"), counts
    return "PASS", counts


def run_commands(root: Path, res: dict, allow_skip: bool = False) -> int:
    sys.path.insert(0, str(HERE))
    pg = None
    dsn = None
    results = []
    try:
        if res["needs_postgres"]:
            import full_suite_sharded as fss
            dsn = os.environ.get("CC_TEST_POSTGRES_DSN")
            if dsn:
                assert_throwaway_dsn(dsn)
            else:
                pg = fss.ThrowawayPostgres(root)
                pg.start()
                dsn = pg.dsn()
        for c in res["commands"]:
            extra = {k: (str((root / v).resolve()) if k == "PYTHONPATH" else v) for k, v in c["env"].items()}
            env = child_env(extra, dsn if c["needs_postgres"] else None)
            argv = list(c["argv"])
            if c["name"] == "python":
                argv = [sys.executable] + argv
            if c["name"] == "node" and len(argv) > 1 and argv[1] == "--test":
                argv.insert(2, "--test-reporter=tap")
            if argv[0] in ("cargo", "node", "npx") and shutil.which(argv[0]):
                argv[0] = shutil.which(argv[0])
            print(f"\n>>> {c['line']}", flush=True)
            rc, out = stream(argv, root / c["cwd"], env)
            results.append((c["name"], rc, *verdict(c["name"], rc, out)))
    finally:
        terminate_children()      # children (whole trees) first, then the container they talk to
        if pg:
            pg.stop()
    print("\n== summary ==")
    for name, rc, status, counts in results:
        det = ", ".join(f"{counts.get(k, 0)} {k}" for k in ("passed", "failed", "skipped", "error")
                        if k in counts or status != "PASS") if counts or status in ("SKIPPED", "NOTHING RAN") else ""
        print(f"  {status:11} {name} (exit {rc}) {det}")
        if status == "SKIPPED":
            print("              every selected test skipped (Postgres or sandbox tests skip without their service)")
    if any(r[2] == "FAIL" for r in results):
        return 1
    if any(r[2] in ("SKIPPED", "NOTHING RAN") for r in results) and not allow_skip:
        print("  nothing passed in at least one stage: not a pass (use --allow-skip to accept)")
        return 4
    return 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="revision to compare against")
    ap.add_argument("--head", help="revision to compare (default: the working tree)")
    ap.add_argument("--repo", default=str(DEFAULT_ROOT), help="repository root (default: this script's repo)")
    ap.add_argument("--depth", type=int, default=1, help="rust reverse-dependency levels (default 1)")
    ap.add_argument("--py-depth", type=int, default=0, help="python reverse-import levels inside the package (default 0)")
    ap.add_argument("--hub", type=int, default=60,
                    help="a module imported by more than this many tests is narrowed to the tests that reference the "
                         "new definitions, but ONLY when its diff purely adds whole new defs/classes (default 60)")
    ap.add_argument("--allow-config", action="store_true",
                    help="--run: run although a cc.config.json (possibly holding the live DSN) is in reach")
    ap.add_argument("--allow-unmapped", action="store_true", help="do not exit 3 when changed files are unmapped")
    ap.add_argument("--allow-skip", action="store_true", help="--run: accept a stage in which nothing passed")
    ap.add_argument("--explain", action="store_true", help="say why each test was selected")
    ap.add_argument("--json", action="store_true", help="print the result as JSON only")
    ap.add_argument("--run", action="store_true", help="execute the selected commands, exit non-zero on failure")
    ap.add_argument("--files", nargs="*", help="treat these paths as the change instead of running git diff")
    a = ap.parse_args(argv)
    root = Path(a.repo).resolve()
    enforce_config(root, a.allow_config, strict=a.run)
    if a.head and not a.files:
        h = git(root, "rev-parse", a.head).strip()
        if h != git(root, "rev-parse", "HEAD").strip():
            print(f"# warning: --head {a.head} is not checked out in {root}; files are read from the working tree",
                  file=sys.stderr)
    res = analyse(root, a.base, a.head, a.depth, a.py_depth, a.files, a.hub)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print_text(res, a.explain)
    bad_unmapped = bool(res["unmapped"]) and not a.allow_unmapped
    if bad_unmapped:
        print("UNMAPPED: no rule, import or mention covers: " + ", ".join(res["unmapped"]) +
              " (review by hand, or pass --allow-unmapped)", file=sys.stderr)
    rc = 0
    if a.run and res["commands"]:
        rc = run_commands(root, res, a.allow_skip)
    return rc or (3 if bad_unmapped else 0)


if __name__ == "__main__":
    sys.exit(main())
