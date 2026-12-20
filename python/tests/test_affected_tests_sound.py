"""Soundness and honesty fixes for scripts/affected_tests.py: transitive Rust -> cc-python/WASM selection, hub narrowing
only for purely additive diffs, unreferenced fixtures, deleted JS files, DDL selecting every Postgres test, unmapped files
exiting 3, syntax checks, the scrubbed child environment and the never-PASS-when-nothing-ran reporting. Hermetic: temp git
repos and fake children only."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_affected_tests import SCRIPT, at, commit, crate, needs_cargo, pyfiles, repo, sh, w  # noqa: F401  (repo is a fixture)


def _base(repo: Path, files: dict, msg: str = "more base") -> None:
    for rel, text in files.items():
        w(repo, rel, text)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", msg)


def _add_crate_to_workspace(repo: Path, name: str, dep: str, tests: bool) -> None:
    root = (repo / "Cargo.toml").read_text(encoding="utf-8").replace('"crates/d"]', f'"crates/d", "crates/{name}"]')
    (repo / "Cargo.toml").write_text(root, encoding="utf-8")
    crate(repo, name, (dep,), tests=tests)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", f"add {name}")


@needs_cargo
def test_transitive_dependent_cc_python_selects_core_loading_python_tests_and_rebuild_note(repo):
    _add_crate_to_workspace(repo, "cc-python", "c", tests=False)       # a <- b <- c <- cc-python, no rust tests
    res = commit(repo, lambda: w(repo, "crates/a/src/lib.rs", "pub fn f() {}\n#[test] fn t() {}\n"))
    assert [c["name"] for c in res["rust"]["crates"]] == ["a", "b"]    # the -p list still follows --depth
    got = pyfiles(res)
    assert {"test_alpha.py", "test_beta_pg.py", "test_viahelper.py"} <= got      # they import context_compiler
    assert "test_gamma.py" not in got                                           # loads nothing
    assert any("_core" in x for f in res["python"]["files"] for x in f["why"])
    assert any("rebuild the core" in n and "dev_build_core.py" in n for n in res["notes"])


@needs_cargo
def test_cc_wasm_dependent_selects_wasm_wrapper_importers(repo):
    _add_crate_to_workspace(repo, "cc-wasm", "a", tests=False)
    _base(repo, {"dashboard/src/rulesWasm.js": "export const r = 1\n",
                 "dashboard/src/wasm.test.js": "import './rulesWasm.js'\n"})
    res = commit(repo, lambda: w(repo, "crates/a/src/lib.rs", "pub fn f() {}\n#[test] fn t() {}\n"))
    assert "dashboard/src/wasm.test.js" in [f["path"] for f in res["node"]["files"]]
    assert any("wasm-pack" in n for n in res["notes"])


@needs_cargo
def test_non_rs_file_in_a_crate_still_selects_the_crate(repo):
    res = commit(repo, lambda: w(repo, "crates/a/data/heads.json", "{}\n"))
    assert "a" in [c["name"] for c in res["rust"]["crates"]]


HUB = "def old():\n    return 1\n\n\ndef common():\n    return 2\n\n\nCONST = 1\n"


def _hub_repo(repo: Path) -> None:
    files = {"python/context_compiler/hubmod.py": HUB}
    for i in range(4):
        body = "from context_compiler import hubmod\n"
        if i == 0:
            body += "hubmod.brand_new()\n"
        if i < 3:
            body += "hubmod.shared_new\n"
        files[f"python/tests/test_hub{i}.py"] = body + "\n"
    _base(repo, files, "hub")


def _hub(repo, text):
    res = commit(repo, lambda: w(repo, "python/context_compiler/hubmod.py", text))
    return {p for p in pyfiles(res) if p.startswith("test_hub")}, res


def _analyse_hub(repo, text):
    w(repo, "python/context_compiler/hubmod.py", text)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "c")
    res = at.analyse(repo, "HEAD~1", "HEAD", hub=2)
    return {p for p in pyfiles(res) if p.startswith("test_hub")}, res


def test_hub_narrowing_only_for_purely_additive_new_definitions(repo):
    _hub_repo(repo)
    got, res = _analyse_hub(repo, HUB + "\n\ndef brand_new():\n    return 3\n")
    assert got == {"test_hub0.py"}
    note = next(n for n in res["notes"] if n.startswith("NARROWED:"))
    assert "3 tests dropped" in note
    # a symbol that many tests mention is NOT dropped as 'too common'
    got, _ = _analyse_hub(repo, HUB + "\n\ndef brand_new():\n    return 3\n\n\ndef shared_new():\n    return 4\n")
    assert got == {"test_hub0.py", "test_hub1.py", "test_hub2.py"}


@pytest.mark.parametrize("new_text", [
    HUB.replace("return 1", "return 11"),                                   # modified line in an existing def
    "@decorated\n" + HUB,                                                   # module-level statement / decorator
    HUB.replace("CONST = 1", "CONST = 2"),                                  # constant
    HUB + "\nREGISTRY = {}\n",                                              # added module-level statement
    "import os\n" + HUB,                                                    # import change
    HUB.replace("def old():", "def old(x=5):"),                             # default in existing code
    HUB + "\n\ndef brand_new():\n    return 3\n\n\nCONST2 = 'SELECT 1'\n",  # additive def plus a constant
])
def test_hub_unsafe_diffs_select_all_importers(repo, new_text):
    _hub_repo(repo)
    got, res = _analyse_hub(repo, new_text)
    assert got == {"test_hub0.py", "test_hub1.py", "test_hub2.py", "test_hub3.py"}
    assert not any(n.startswith("NARROWED:") for n in res["notes"])


def test_unreferenced_fixture_selects_every_test_in_its_tree(repo):
    res = commit(repo, lambda: w(repo, "python/tests/fixtures/orphan_data.json", "{}\n"))
    assert len(res["python"]["files"]) == 12 and res["unmapped"] == []


def test_pytest_ini_selects_everything(repo):
    res = commit(repo, lambda: w(repo, "python/pytest.ini", "[pytest]\n"))
    assert len(res["python"]["files"]) == 12


def test_deleted_js_file_selects_importers_from_the_base_graph(repo):
    res = commit(repo, lambda: (repo / "dashboard/src/a.js").unlink())
    assert "dashboard/src/b.test.js" in [f["path"] for f in res["node"]["files"]]


def test_ddl_change_selects_every_postgres_test(repo):
    sch = "python/context_compiler/metrics/schema.sql"
    res = commit(repo, lambda: w(repo, sch, "CREATE TABLE IF NOT EXISTS cc_widgets (\n  id text,\n  name text\n);\n"
                                            "CREATE TABLE IF NOT EXISTS cc_other (\n  id text,\n  z int\n);\n"))
    flags = {Path(f["path"]).name: f["needs_postgres"] for f in res["python"]["files"]}
    assert flags.get("test_beta_pg.py") is True          # names no table, still selected
    assert "test_rls_inventory_pg.py" in flags


def test_changed_source_without_a_covering_test_gets_a_syntax_check(repo):
    _base(repo, {"dashboard/src/orphan.js": "export const o = 1\n", "dashboard/src/Orphan.jsx": "export default 1\n"})

    def edit():
        w(repo, "dashboard/src/orphan.js", "export const o = 2\n")
        w(repo, "dashboard/src/Orphan.jsx", "export default 2\n")
    res = commit(repo, edit)
    chk = [c for c in res["commands"] if c["name"] == "syntax-check"]
    assert any(c["argv"][:2] == ["node", "--check"] and c["argv"][2].endswith("orphan.js") for c in chk)
    assert any("JSX" in n and "not parse-checked" in n for n in res["notes"])


def cli(repo, *extra):
    return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", *extra],
                          capture_output=True, text=True)


def test_unmapped_file_exits_3_and_says_so_unless_allowed(repo):
    commit(repo, lambda: w(repo, "deploy/thing.yaml", "a: 1\n"))
    r = cli(repo)
    assert r.returncode == 3 and "UNMAPPED" in r.stderr
    assert cli(repo, "--allow-unmapped").returncode == 0
    assert cli(repo, "--run").returncode == 3


def test_child_env_never_carries_live_endpoints_or_keys(monkeypatch):
    live = {"CC_UPSTREAM": "https://live", "ANTHROPIC_BASE_URL": "https://a", "OPENAI_BASE_URL": "https://o",
            "DATABASE_URL": "postgres://live", "OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-2",
            "CC_DASHBOARD_URL": "http://127.0.0.1:8741", "CC_PROXY_DSN": "postgresql://u@127.0.0.1:5432/ccdb",
            "CC_METRICS_DSN": "postgresql://u@127.0.0.1:5432/ccdb", "CC_ISOLATION_DSN": "postgresql://u@127.0.0.1:5432/x",
            "CC_TEST_POSTGRES_DSN": "postgresql://u@127.0.0.1:5432/ccdb", "PYTHONPATH": "C:/evil",
            "CARGO_REGISTRY_TOKEN": "tok", "CARGO_BUILD_JOBS": "3"}
    for k, v in live.items():
        monkeypatch.setenv(k, v)
    dsn = "postgresql://postgres:test@127.0.0.1:55450/cc_test_shard0"
    env = at.child_env({"PYTHONPATH": "C:/mine"}, dsn=dsn)
    dump = subprocess.run([sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"], env=env,
                          capture_output=True, text=True).stdout
    up = {k.upper(): v for k, v in json.loads(dump).items()}
    for bad in ("CC_UPSTREAM", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "DATABASE_URL", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "CC_DASHBOARD_URL", "CARGO_REGISTRY_TOKEN"):
        assert bad not in up
    for k in ("CC_TEST_POSTGRES_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN", "CC_ISOLATION_DSN"):
        assert up[k] == dsn
    assert up["PYTHONPATH"] == "C:/mine" and up["CARGO_BUILD_JOBS"] == "3"
    none = at.child_env({}, dsn=None)
    assert "PYTHONPATH" not in {k.upper() for k in none}
    assert all(none[k] == "postgresql://127.0.0.1:9/none" for k in ("CC_TEST_POSTGRES_DSN", "CC_PROXY_DSN"))


def _fake_res(code: str) -> dict:
    return {"needs_postgres": False, "commands": [{"name": "python", "cwd": ".", "argv": ["-c", code], "env": {},
                                                    "line": "fake", "needs_postgres": False}]}


def test_run_commands_scrubs_env_and_never_prints_pass_when_nothing_passed(repo, monkeypatch, capsys):
    monkeypatch.setenv("CC_UPSTREAM", "https://live")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    code = ("import os;print('LEAK' if 'CC_UPSTREAM' in os.environ or 'OPENAI_API_KEY' in os.environ else 'clean');"
            "print('== 3 skipped in 0.1s ==')")
    rc = at.run_commands(repo, _fake_res(code))
    out = capsys.readouterr().out
    assert "clean" in out and "LEAK" not in out
    assert rc != 0 and "SKIPPED" in out and "PASS" not in out
    assert at.run_commands(repo, _fake_res("print('== 3 skipped in 0.1s ==')"), allow_skip=True) == 0
    capsys.readouterr()
    assert at.run_commands(repo, _fake_res("print('== 2 passed, 1 skipped in 0.1s ==')")) == 0
    assert "PASS" in capsys.readouterr().out
    assert at.run_commands(repo, _fake_res("print('hello')")) != 0
    assert "NOTHING RAN" in capsys.readouterr().out
