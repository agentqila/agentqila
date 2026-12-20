"""scripts/affected_tests.py on tiny fixture repos (git init, a mini Cargo workspace, a mini python package, a mini
dashboard): the selection of Rust crates and their dependents, python tests by import / name / table / helper, the guard
tests, node tests by import closure, docs-only changes, and --run's exit code."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "affected_tests.py"
spec = importlib.util.spec_from_file_location("affected_tests", SCRIPT)
at = importlib.util.module_from_spec(spec)
sys.modules["affected_tests"] = at
spec.loader.exec_module(at)

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")


def w(root: Path, rel: str, text: str = "") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text), encoding="utf-8")


def sh(root: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, check=True).stdout


def crate(root: Path, name: str, deps: tuple = (), tests: bool = True) -> None:
    d = "".join(f'{x} = {{ path = "../{x}" }}\n' for x in deps)
    w(root, f"crates/{name}/Cargo.toml", f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n{d}')
    body = "pub fn f() {}\n" + ("#[cfg(test)]\nmod t { #[test] fn ok() {} }\n" if tests else "")
    w(root, f"crates/{name}/src/lib.rs", body)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "init", "-q")
    sh(r, "config", "user.email", "t@t")
    sh(r, "config", "user.name", "t")
    w(r, "Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/a", "crates/b", "crates/c", "crates/d"]\n')
    crate(r, "a")
    crate(r, "b", ("a",))
    crate(r, "c", ("b",))
    crate(r, "d", ("a",), tests=False)
    w(r, "python/pyproject.toml", "[project]\nname='x'\n")
    w(r, "python/context_compiler/__init__.py")
    w(r, "python/context_compiler/alpha.py", "VALUE = 1\n")
    w(r, "python/context_compiler/beta.py", "VALUE = 1\n")
    w(r, "python/context_compiler/gamma.py", "VALUE = 1\n")
    w(r, "python/context_compiler/rls.py", "X = 1\n")
    w(r, "python/context_compiler/dashboard/__init__.py")
    w(r, "python/context_compiler/dashboard/access.py", "X = 1\n")
    w(r, "python/context_compiler/dashboard/server.py", "X = 1\n")
    w(r, "python/context_compiler/metrics/schema.sql",
      "CREATE TABLE IF NOT EXISTS cc_widgets (\n  id text,\n  name text\n);\nCREATE TABLE IF NOT EXISTS cc_other (\n  id text\n);\n")
    w(r, "python/tests/conftest.py")
    w(r, "python/tests/_pg_helper.py", "from context_compiler import beta\nrequires_postgres = None\n")
    w(r, "python/tests/test_alpha.py", "from context_compiler import alpha\n\ndef test_v():\n    assert alpha.VALUE == 1\n")
    w(r, "python/tests/test_beta_pg.py", "import context_compiler.beta as b\nfrom _pg_helper import requires_postgres\n")
    w(r, "python/tests/test_gamma.py", "def test_nothing():\n    pass\n")
    w(r, "python/tests/test_widgets.py", 'SQL = "SELECT * FROM cc_widgets"\n')
    w(r, "python/tests/test_viahelper.py", "import _pg_helper\n")
    for n in ("test_rls_inventory_pg", "test_rls_pg", "test_dashboard_access", "test_access_matrix",
              "test_dashboard_scope", "test_access_registry", "test_run_columns_compat"):
        w(r, f"python/tests/{n}.py", "def test_x():\n    pass\n")
    w(r, "dashboard/package.json", json.dumps({"scripts": {"test": "npm run wasm && node --test src/b.test.js"}}))
    w(r, "dashboard/src/a.js", "export const a = 1\n")
    w(r, "dashboard/src/b.js", "import { a } from './a'\nexport const b = a\n")
    w(r, "dashboard/src/b.test.js", "import { b } from './b.js'\n")
    w(r, "dashboard/src/c.js", "export const c = 1\n")
    w(r, "dashboard/src/c.test.js", "import './other.js'\n")
    w(r, "dashboard/src/other.js", "")
    w(r, "docs/x.md", "hello\n")
    sh(r, "add", "-A")
    sh(r, "commit", "-qm", "base")
    return r


def commit(r: Path, edit) -> dict:
    edit()
    sh(r, "add", "-A")
    sh(r, "commit", "-qm", "change")
    return at.analyse(r, "HEAD~1", "HEAD")


def pyfiles(res) -> set[str]:
    return {Path(f["path"]).name for f in res["python"]["files"]}


@needs_cargo
def test_rust_change_selects_crate_and_direct_dependents_not_testless(repo):
    res = commit(repo, lambda: w(repo, "crates/a/src/lib.rs", "pub fn f() {}\n#[test] fn t() {}\n"))
    names = [c["name"] for c in res["rust"]["crates"]]
    assert names == ["a", "b"]                    # c is depth 2; d has no tests
    assert "d" in res["rust"]["skipped"]
    cmd = next(c for c in res["commands"] if c["name"] == "rust")
    assert cmd["argv"] == ["cargo", "test", "-p", "a", "-p", "b"]
    assert any("depends on" in w_ for c in res["rust"]["crates"] for w_ in c["why"])
    assert "CARGO_TARGET_DIR" in res["rust"]["tip"] and "CARGO_BUILD_JOBS" in res["rust"]["tip"]


@needs_cargo
def test_rust_depth_two_reaches_transitive_dependents(repo):
    commit(repo, lambda: w(repo, "crates/a/src/lib.rs", "pub fn f() {}\n#[test] fn t() {}\n"))
    res = at.analyse(repo, "HEAD~1", "HEAD", depth=2)
    assert [c["name"] for c in res["rust"]["crates"]] == ["a", "b", "c"]


@needs_cargo
def test_cargo_lock_selects_whole_workspace(repo):
    res = commit(repo, lambda: w(repo, "Cargo.lock", "# lock\n"))
    assert res["rust"]["all"] is True
    assert next(c for c in res["commands"] if c["name"] == "rust")["argv"] == ["cargo", "test", "--workspace"]
    assert {c["name"] for c in res["rust"]["crates"]} == {"a", "b", "c"}   # d has no tests


def test_docs_only_selects_nothing(repo):
    res = commit(repo, lambda: w(repo, "docs/x.md", "changed\n"))
    assert res["commands"] == [] and res["summary"] == "no tests affected: docs only"
    out = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD"],
                         capture_output=True, text=True).stdout
    assert "no tests affected: docs only" in out


def test_python_module_selects_importers_not_unrelated(repo):
    res = commit(repo, lambda: w(repo, "python/context_compiler/alpha.py", "VALUE = 2\n"))
    assert pyfiles(res) == {"test_alpha.py"}
    why = res["python"]["files"][0]["why"]
    assert any("alpha.py" in x and "imports context_compiler.alpha" in x for x in why)
    assert res["needs_postgres"] is False


def test_postgres_tests_are_labelled_and_found_through_helpers(repo):
    res = commit(repo, lambda: w(repo, "python/context_compiler/beta.py", "VALUE = 2\n"))
    assert pyfiles(res) == {"test_beta_pg.py", "test_viahelper.py"}      # direct import + via _pg_helper
    flags = {Path(f["path"]).name: f["needs_postgres"] for f in res["python"]["files"]}
    assert flags["test_beta_pg.py"] is True and flags["test_viahelper.py"] is True   # the helper needs postgres
    assert res["needs_postgres"] is True
    assert any("via helper _pg_helper" in x for f in res["python"]["files"] for x in f["why"])


def test_name_affinity(repo):
    res = commit(repo, lambda: w(repo, "python/context_compiler/gamma.py", "VALUE = 2\n"))
    assert pyfiles(res) == {"test_gamma.py"}
    assert "name affinity" in res["python"]["files"][0]["why"][0]


def test_schema_change_selects_rls_inventory_and_table_tests(repo):
    sch = "python/context_compiler/metrics/schema.sql"
    res = commit(repo, lambda: w(repo, sch, "CREATE TABLE IF NOT EXISTS cc_widgets (\n  id text,\n  name text,\n"
                                            "  extra int\n);\nCREATE TABLE IF NOT EXISTS cc_other (\n  id text\n);\n"))
    got = pyfiles(res)
    assert {"test_rls_inventory_pg.py", "test_rls_pg.py", "test_run_columns_compat.py", "test_widgets.py"} <= got
    assert "test_alpha.py" not in got
    assert any("cc_widgets" in x for f in res["python"]["files"] if f["path"].endswith("test_widgets.py") for x in f["why"])
    assert not any("cc_other" in x for f in res["python"]["files"] if f["path"].endswith("test_widgets.py") for x in f["why"])


def test_ddl_constant_in_python_selects_rls_inventory(repo):
    def edit():
        w(repo, "python/context_compiler/beta.py", 'RUN_TABLES_SQL = """\nCREATE TABLE cc_runs (\n  id text\n);\n"""\n')
    commit(repo, edit)
    res = commit(repo, lambda: w(repo, "python/context_compiler/beta.py",
                                 'RUN_TABLES_SQL = """\nCREATE TABLE cc_runs (\n  id text,\n  more int\n);\n"""\n'))
    assert "test_rls_inventory_pg.py" in pyfiles(res)


def test_access_registry_guards_on_access_file_and_on_routes(repo):
    res = commit(repo, lambda: w(repo, "python/context_compiler/dashboard/access.py", "X = 2\n"))
    assert {"test_dashboard_access.py", "test_access_matrix.py", "test_dashboard_scope.py"} <= pyfiles(res)
    res = commit(repo, lambda: w(repo, "python/context_compiler/dashboard/server.py", "X = 2\n"))
    assert "test_dashboard_access.py" not in pyfiles(res)     # not a route edit
    res = commit(repo, lambda: w(repo, "python/context_compiler/dashboard/server.py",
                                 '@app.get("/api/new")\ndef f(): ...\n'))
    assert {"test_dashboard_access.py", "test_access_matrix.py"} <= pyfiles(res)


def test_conftest_selects_everything_under_tests(repo):
    res = commit(repo, lambda: w(repo, "python/tests/conftest.py", "# x\n"))
    assert len(res["python"]["files"]) == 12


def test_changed_test_selects_itself_and_helper_selects_importers(repo):
    res = commit(repo, lambda: w(repo, "python/tests/test_gamma.py", "def test_nothing():\n    assert True\n"))
    assert pyfiles(res) == {"test_gamma.py"}
    res = commit(repo, lambda: w(repo, "python/tests/_pg_helper.py", "# changed\nfrom context_compiler import beta\n"))
    assert {"test_beta_pg.py", "test_viahelper.py"} <= pyfiles(res)


def test_node_import_closure_and_ledger(repo):
    res = commit(repo, lambda: w(repo, "dashboard/src/a.js", "export const a = 2\n"))
    assert [f["path"] for f in res["node"]["files"]] == ["dashboard/src/b.test.js"]    # b imports a; c.test does not
    cmd = next(c for c in res["commands"] if c["name"] == "node")
    assert cmd["argv"] == ["node", "--test", "src/b.test.js"] and cmd["cwd"] == "dashboard"
    assert any(c["name"] == "ia-ledger" for c in res["commands"])
    assert "src/b.js" in res["node"]["files"][0]["why"][0] or "through" in res["node"]["files"][0]["why"][0]


def test_node_name_affinity_and_package_json(repo):
    res = commit(repo, lambda: w(repo, "dashboard/src/c.js", "export const c = 2\n"))
    assert [f["path"] for f in res["node"]["files"]] == ["dashboard/src/c.test.js"]
    res = commit(repo, lambda: w(repo, "dashboard/package.json", json.dumps({"scripts": {"test": "node --test x"}, "v": 2})))
    assert len(res["node"]["files"]) == 2


def test_unmapped_file_is_reported_not_swallowed(repo):
    res = commit(repo, lambda: w(repo, "deploy/thing.yaml", "a: 1\n"))
    assert res["commands"] == [] and res["unmapped"] == ["deploy/thing.yaml"]


def test_working_tree_mode_includes_untracked(repo):
    w(repo, "python/context_compiler/alpha.py", "VALUE = 3\n")
    w(repo, "python/tests/test_new.py", "def test_n():\n    pass\n")
    res = at.analyse(repo, "HEAD", None)
    assert {"test_alpha.py", "test_new.py"} <= pyfiles(res)


def run_cli(repo, *extra):
    return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", *extra],
                          capture_output=True, text=True)


def test_run_mode_exit_code_follows_the_selected_tests(repo):
    commit(repo, lambda: w(repo, "python/context_compiler/alpha.py", "VALUE = 1\n# touched\n"))
    ok = run_cli(repo, "--run")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    import re
    assert re.search(r"PASS +python", ok.stdout)
    commit(repo, lambda: w(repo, "python/context_compiler/alpha.py", "VALUE = 2\n"))
    bad = run_cli(repo, "--run")
    assert bad.returncode == 1 and re.search(r"FAIL +python", bad.stdout)


def test_explain_output_names_changed_file_and_reason(repo):
    commit(repo, lambda: w(repo, "python/context_compiler/alpha.py", "VALUE = 2\n"))
    out = run_cli(repo, "--explain").stdout
    assert "== why ==" in out and "python/context_compiler/alpha.py -> imports context_compiler.alpha" in out
