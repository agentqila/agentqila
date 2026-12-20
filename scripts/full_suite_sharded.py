#!/usr/bin/env python3
"""The whole suite, sharded, for the END of a programme (per task, use scripts/affected_tests.py instead).

    python scripts/full_suite_sharded.py [--workers N] [--only pytest,cargo,node,ia] [--dry-run] [--files f ...]

  pytest   split into N shards by file (pytest-xdist `-n N --dist loadfile` when installed, else manual shards balanced by
           file size); every shard has its own Postgres DATABASE (cc_test_shardN) inside ONE throwaway container that this
           script starts on 127.0.0.1:55450 and removes at exit. The live Postgres is never touched: any DSN that is not
           on 127.0.0.1:55450 is refused, and the container name must start with cc-test-.
  cargo    `cargo test --workspace --no-fail-fast` once, shared CARGO_TARGET_DIR, CARGO_BUILD_JOBS=2 unless set.
  node     every dashboard *.test.js in one `node --test` run (needs the WASM node build: --node-wasm builds it).
  ia       node dashboard/scripts/ia-ledger.mjs.
Stages run one after the other (pytest shards are the parallel part) because RAM and disk are limited; --parallel-cargo
overlaps cargo with the pytest shards. A final table lists every failure and compares it with scripts/known_failures.json:
only failures that are NOT in that file fail the run (exit 1). Known failures that now pass are reported so the file can
shrink.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import affected_tests as at  # noqa: E402  (sibling script: test discovery and node graph)

PG_PORT = 55450
PG_HOST = "127.0.0.1"
CONTAINER = "cc-test-suite-pg"
IMAGE = "postgres:16-alpine"
KNOWN = HERE / "known_failures.json"


# ------------------------------------------------------------------------------------------------ safety / postgres
assert_throwaway_dsn = at.assert_throwaway_dsn
child_env = at.child_env
parse_pytest = at.parse_pytest
parse_cargo = at.parse_cargo
parse_node_tap = at.parse_node_tap


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=check)


class ThrowawayPostgres:
    """One postgres container on 127.0.0.1:55450, removed by stop(). Never reuses or touches another container."""

    def __init__(self, root=None, name: str = CONTAINER, image: str = IMAGE):
        assert name.startswith("cc-test-"), "throwaway container names start with cc-test-"
        self.name, self.image, self.started = name, image, False

    def dsn(self, db: str = "postgres") -> str:
        d = f"postgresql://postgres:test@{PG_HOST}:{PG_PORT}/{db}"
        assert_throwaway_dsn(d)
        return d

    def start(self, timeout: float = 90.0) -> None:
        if docker("ps", "-a", "--filter", f"name=^{self.name}$", "--format", "{{.Names}}").stdout.strip():
            raise SystemExit(f"container {self.name} already exists: not touching it (remove it yourself if it is stale)")
        r = docker("run", "-d", "--name", self.name, "-p", f"{PG_HOST}:{PG_PORT}:5432", "-e", "POSTGRES_PASSWORD=test",
                   "--tmpfs", "/var/lib/postgresql/data", self.image, "-c", "max_connections=400", "-c", "fsync=off",
                   "-c", "shared_buffers=128MB", check=False)
        self.started = True      # from here the exact container name is ours to remove, even if `docker run` failed
        if r.returncode != 0:
            self.stop()
            raise SystemExit(f"could not start the throwaway postgres: {r.stderr.strip()}")
        end = time.time() + timeout
        while time.time() < end:
            if docker("exec", self.name, "pg_isready", "-U", "postgres", check=False).returncode == 0 and \
                    docker("exec", self.name, "psql", "-U", "postgres", "-tAc", "select 1", check=False).returncode == 0:
                return
            time.sleep(1)
        self.stop()
        raise SystemExit("throwaway postgres did not become ready")

    def create_db(self, db: str) -> None:
        assert re.fullmatch(r"cc_test_shard\d+", db)
        docker("exec", self.name, "psql", "-U", "postgres", "-c", f"CREATE DATABASE {db}")

    def stop(self) -> None:
        if self.started:
            docker("rm", "-f", "-v", self.name, check=False)
            self.started = False


# ---------------------------------------------------------------------------------------------------------- parsing
def judge_pytest_shard(name: str, rc: int, out: str):
    """(failure ids, counts, synthetic ids). A failure is never silently dropped: fewer FAILED/ERROR lines parsed than
    pytest's own failed+error totals, or a crash / collection error with no listed failure, adds a synthetic id."""
    fails, counts = parse_pytest(out)
    extra = []
    reported = counts.get("failed", 0) + counts.get("error", 0)
    if counts.get("_parsed_lines", 0) < reported:
        extra.append(f"pytest::{name}-unparsed-failures")
    if rc not in (0, 1) or (rc == 1 and not fails and not extra):
        extra.append(f"pytest::{name}-exit-{rc}")
    return fails | set(extra), counts, extra


IA_PROBLEM_RE = re.compile(r"^(?:no-ledger-entry|unknown-row|dropped-destination|no-current-location|route-missing|"
                           r"element-missing|pagewhy-missing|ledger-entry-without-baseline-page|row-element-missing):")


def parse_ia(out: str, rc: int) -> tuple[set[str], dict[str, int]]:
    fails = {"ia-ledger::" + l.strip() for l in out.splitlines() if IA_PROBLEM_RE.match(l)}
    if rc != 0 and not fails:
        fails.add("ia-ledger::exit-nonzero")
    return fails, {"failed": len(fails)}


def load_known(path: Path = KNOWN) -> dict[str, str]:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("known", {})
    except (OSError, ValueError):
        return {}


def compare(failures: set[str], known: dict[str, str], ran: set[str] | None = None):
    """(new failures, known failures still failing, known failures that now pass among the stages that ran)."""
    new = sorted(f for f in failures if f not in known)
    still = sorted(f for f in failures if f in known)
    def stage(i: str) -> str:
        return "ia" if i.startswith("ia-ledger::") else "cargo" if i.startswith("cargo::") else \
            "node" if i.startswith("node::") else "pytest"
    fixed = sorted(k for k in known if k not in failures and (ran is None or stage(k) in ran))
    return new, still, fixed


# ---------------------------------------------------------------------------------------------------------- sharding
def shard_files(files: list[str], root: Path, n: int) -> list[list[str]]:
    """Greedy balance by file size (a stand-in for run time); deterministic."""
    shards: list[list[str]] = [[] for _ in range(n)]
    load = [0] * n
    for f in sorted(files, key=lambda f: (-(root / f).stat().st_size if (root / f).exists() else 0, f)):
        i = load.index(min(load))
        shards[i].append(f)
        load[i] += max(1, (root / f).stat().st_size if (root / f).exists() else 1)
    return [sorted(s) for s in shards if s]


def default_workers() -> int:
    return max(1, min(4, (os.cpu_count() or 4) // 4))


def has_xdist(py: str) -> bool:
    return subprocess.run([py, "-c", "import xdist"], capture_output=True).returncode == 0


# --------------------------------------------------------------------------------------------------------- stages
class Stage:
    def __init__(self, name: str):
        self.name, self.rc, self.secs, self.failures, self.counts, self.note = name, 0, 0.0, set(), {}, ""
        self.log = ""


def run_logged(argv, cwd, env, log: Path) -> tuple[int, str]:
    with open(log, "w", encoding="utf-8", errors="replace") as f:
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT)
        at.RUNNING.append(p)
        try:
            rc = p.wait()
        finally:
            if p in at.RUNNING:
                at.RUNNING.remove(p)
    return rc, log.read_text(encoding="utf-8", errors="replace")


terminate_children = at.terminate_children


def pytest_stage(a, root: Path, logdir: Path, pg: ThrowawayPostgres | None) -> Stage:
    st = Stage("pytest")
    t0 = time.time()
    py = a.python
    files = a.files or sorted(at.PyIndex(root).tests)
    pypath = {"PYTHONPATH": str(root / "python")}
    base = [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE"]
    jobs: list[tuple[str, list[str], dict]] = []
    xdist = (not a.no_xdist) and a.workers > 1 and has_xdist(py)
    n = a.workers
    dbs = [f"cc_test_shard{i}" for i in range(1 if xdist else min(n, max(1, len(files))))]
    if pg:
        for d in dbs:
            pg.create_db(d)
    if xdist:
        env = child_env(pypath, pg.dsn(dbs[0]) if pg else None)
        jobs.append(("xdist", base + ["-n", str(n), "--dist", "loadfile"] + files, env))
        st.note = f"xdist -n {n}"
    else:
        for i, shard in enumerate(shard_files(files, root, len(dbs))):
            env = child_env(pypath, pg.dsn(dbs[i]) if pg else None)
            jobs.append((f"shard{i}", base + shard, env))
        st.note = f"{len(jobs)} manual shards"
    if a.dry_run:
        for name, argv, env in jobs:
            print(f"[dry-run] pytest {name}: {len(argv) - len(base)} files, db={env.get('CC_TEST_POSTGRES_DSN', '-').rsplit('/', 1)[-1]}")
        st.note += " (dry run)"
        return st
    results: dict[str, tuple[int, str]] = {}

    def work(name, argv, env):
        results[name] = run_logged(argv, root, env, logdir / f"pytest-{name}.log")

    threads = [threading.Thread(target=work, args=j) for j in jobs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    for name, (rc, out) in sorted(results.items()):
        fails, counts, _ = judge_pytest_shard(name, rc, out)
        st.failures |= fails
        for k, v in counts.items():
            if not k.startswith("_"):
                st.counts[k] = st.counts.get(k, 0) + v
        st.rc = st.rc or rc
    st.secs = time.time() - t0
    return st


def cargo_stage(a, root: Path, logdir: Path) -> Stage:
    st = Stage("cargo")
    env = child_env()
    env.setdefault("CARGO_BUILD_JOBS", "2")
    env.setdefault("CARGO_TARGET_DIR", str(root / "target"))
    argv = ["cargo", "test", "--workspace", "--no-fail-fast"]
    st.note = f"CARGO_TARGET_DIR={env['CARGO_TARGET_DIR']} JOBS={env['CARGO_BUILD_JOBS']}"
    if a.dry_run:
        print("[dry-run] " + " ".join(argv) + "  # " + st.note)
        st.note += " (dry run)"
        return st
    t0 = time.time()
    rc, out = run_logged([shutil.which("cargo") or "cargo", *argv[1:]], root, env, logdir / "cargo.log")
    st.failures, st.counts = parse_cargo(out)
    if rc != 0 and not st.failures:
        st.failures.add("cargo::exit-%d" % rc)
    st.rc, st.secs = rc, time.time() - t0
    return st


def node_stage(a, root: Path, logdir: Path) -> Stage:
    st = Stage("node")
    files, _ = at.node_graph(root)
    tests = sorted(f[len("dashboard/"):] for f in files if re.search(r"\.test\.(?:js|jsx|mjs)$", f))
    argv = [shutil.which("node") or "node", "--test", "--test-reporter=tap", *tests]
    if a.dry_run:
        print(f"[dry-run] (cd dashboard && node --test {len(tests)} files)" + (" after npm run wasm:node" if a.node_wasm else ""))
        st.note = f"{len(tests)} files (dry run)"
        return st
    t0 = time.time()
    if a.node_wasm:
        subprocess.run([shutil.which("npm") or "npm", "run", "wasm:node"], cwd=root / "dashboard", check=False,
                       env=child_env())
    elif not (root / "dashboard" / ".wasm-node").exists():
        st.note = "no dashboard/.wasm-node: tests that load WASM fail (use --node-wasm); "
    rc, out = run_logged(argv, root / "dashboard", child_env(), logdir / "node.log")
    st.failures, st.counts = parse_node_tap(out)
    if rc != 0 and not st.failures:
        st.failures.add("node::exit-%d" % rc)
    st.note += f"{len(tests)} files"
    st.rc, st.secs = rc, time.time() - t0
    return st


def ia_stage(a, root: Path, logdir: Path) -> Stage:
    st = Stage("ia")
    argv = [shutil.which("node") or "node", "dashboard/scripts/ia-ledger.mjs"]
    if a.dry_run:
        print("[dry-run] node dashboard/scripts/ia-ledger.mjs")
        st.note = "(dry run)"
        return st
    t0 = time.time()
    rc, out = run_logged(argv, root, child_env(), logdir / "ia.log")
    st.failures, st.counts = parse_ia(out, rc)
    st.rc, st.secs = rc, time.time() - t0
    return st


def stage_state(s: Stage) -> str:
    """ok / N fail / SKIPPED / NOTHING RAN: a stage in which nothing passed is never ok."""
    if s.failures:
        return f"{len(s.failures)} fail"
    if s.name in ("pytest", "cargo", "node") and not s.counts.get("passed", 0) and "dry run" not in s.note:
        return "SKIPPED" if s.counts.get("skipped", 0) else "NOTHING RAN"
    return "ok"


def summary(stages: list[Stage], known: dict[str, str], ran: set[str], allow_skip: bool = False,
            strict_known: bool = False) -> int:
    allf = set().union(*[s.failures for s in stages]) if stages else set()
    dry = any("dry run" in s.note for s in stages)
    new, still, fixed = compare(allf, known, set() if dry else ran)
    print("\n== summary ==")
    print(f"{'stage':8} {'result':11} {'secs':>7}  detail")
    empty = []
    for s in stages:
        res = stage_state(s)
        if res in ("SKIPPED", "NOTHING RAN"):
            empty.append(s.name)
        det = ", ".join(f"{v} {k}" for k, v in sorted(s.counts.items()) if not k.startswith("_")) + \
            (f"  [{s.note}]" if s.note else "")
        print(f"{s.name:8} {res:11} {s.secs:7.0f}  {det}")
    if still:
        print(f"\nknown failures still failing ({len(still)}):")
        for f in still:
            print(f"  = {f}")
    if fixed:
        print(f"\nknown failures that now PASS ({len(fixed)}): remove them from scripts/known_failures.json"
              + (" (--strict-known: this fails the run)" if strict_known else ""))
        for f in fixed:
            print(f"  + {f}")
    if new:
        print(f"\nNEW failures ({len(new)}):")
        for f in new:
            print(f"  ! {f}")
    else:
        print("\nno new failures")
    if empty and not allow_skip:
        print(f"\nnot a pass: nothing passed in stage(s) {', '.join(empty)} (--allow-skip to accept)")
    if new or (strict_known and fixed):
        return 1
    return 4 if (empty and not allow_skip) else 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(at.DEFAULT_ROOT))
    ap.add_argument("--workers", type=int, default=default_workers(), help="pytest shards (default min(4, cores/4))")
    ap.add_argument("--only", default="pytest,cargo,node,ia", help="comma list of stages")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--files", nargs="*", help="restrict pytest to these files (smoke runs)")
    ap.add_argument("--no-xdist", action="store_true", help="manual file shards even when pytest-xdist is installed")
    ap.add_argument("--no-pg", action="store_true", help="do not start Postgres: Postgres tests skip")
    ap.add_argument("--node-wasm", action="store_true", help="run `npm run wasm:node` before the node tests")
    ap.add_argument("--parallel-cargo", action="store_true", help="overlap cargo with the pytest shards")
    ap.add_argument("--known", default=str(KNOWN))
    ap.add_argument("--allow-skip", action="store_true", help="accept a stage in which nothing passed")
    ap.add_argument("--allow-config", action="store_true", help="run although a cc.config.json is in reach")
    ap.add_argument("--strict-known", action="store_true", help="a known failure that now passes fails the run")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.repo).resolve()
    at.enforce_config(root, a.allow_config, strict=True)
    stages_wanted = [s.strip() for s in a.only.split(",") if s.strip()]
    logdir = Path(tempfile.mkdtemp(prefix="cc-suite-logs-"))
    print(f"# logs: {logdir}  workers={a.workers}  stages={','.join(stages_wanted)}")
    if os.environ.get("CC_TEST_POSTGRES_DSN"):
        assert_throwaway_dsn(os.environ["CC_TEST_POSTGRES_DSN"])
    pg = None
    stages: list[Stage] = []
    try:
        if "pytest" in stages_wanted and not a.no_pg and not a.dry_run:
            pg = ThrowawayPostgres()
            pg.start()
            print(f"# throwaway postgres up on {PG_HOST}:{PG_PORT} ({CONTAINER})")
        side: dict[str, Stage] = {}
        cargo_thread = None
        if a.parallel_cargo and "cargo" in stages_wanted:
            cargo_thread = threading.Thread(target=lambda: side.setdefault("cargo", cargo_stage(a, root, logdir)))
            cargo_thread.start()
        for name in stages_wanted:
            if name == "pytest":
                stages.append(pytest_stage(a, root, logdir, pg))
            elif name == "cargo" and not cargo_thread:
                stages.append(cargo_stage(a, root, logdir))
            elif name == "node":
                stages.append(node_stage(a, root, logdir))
            elif name == "ia":
                stages.append(ia_stage(a, root, logdir))
        if cargo_thread:
            cargo_thread.join()
            stages.append(side["cargo"])
    except KeyboardInterrupt:
        print("# interrupted: stopping test children")
        terminate_children()
        raise
    finally:
        terminate_children()      # children first, then the container they talk to
        if pg:
            pg.stop()
            print("# throwaway postgres removed")
    return summary(stages, load_known(Path(a.known)), set(stages_wanted), a.allow_skip, a.strict_known)


if __name__ == "__main__":
    sys.exit(main())
