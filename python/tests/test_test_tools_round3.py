"""Third review round: refusing DSN sentinel + config guard + redirected HOME, narrowing only for plain top-level
additions, JSX without a parse check is UNMAPPED, tree kill on interrupt, exit 4 when nothing passed, tomllib fallback."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_affected_tests import SCRIPT, at, commit, crate, pyfiles, repo, sh, w  # noqa: F401
from test_full_suite_sharded import fss
from test_affected_tests_sound import _base, _fake_res


# ---------------------------------------------------------------------------------------------------- env / config
def test_no_dsn_means_a_refusing_sentinel_never_unset_or_empty_and_home_is_redirected(monkeypatch):
    monkeypatch.setenv("HOME", "C:/real-home")
    monkeypatch.setenv("USERPROFILE", "C:/real-home")
    monkeypatch.setenv("APPDATA", "C:/real-home/AppData")
    env = at.child_env({}, dsn=None)
    out = subprocess.run([sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"], env=env,
                         capture_output=True, text=True).stdout
    up = {k.upper(): v for k, v in json.loads(out).items()}
    for k in ("CC_PROXY_DSN", "CC_METRICS_DSN", "CC_ISOLATION_DSN", "CC_TEST_POSTGRES_DSN"):
        assert up[k] == "postgresql://127.0.0.1:9/none"
    tmp = os.path.realpath(os.environ.get("TEMP", "")) if os.name == "nt" else "/tmp"
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        assert "real-home" not in up.get(k, "") and Path(up[k]).is_dir(), k
    assert env["HOME"] != "C:/real-home"


def test_cargo_keeps_its_real_home_through_cargo_home(monkeypatch):
    monkeypatch.delenv("CARGO_HOME", raising=False)
    env = at.child_env({}, None)
    assert Path(env["CARGO_HOME"]).name == ".cargo" and "cc-child-home" not in env["CARGO_HOME"]


def test_config_file_in_repo_or_parent_is_found(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    assert at.find_config(r) == []
    (r / "cc.config.json").write_text("{}")
    (tmp_path / "cc.config.json").write_text("{}")
    assert {p.name for p in at.find_config(r)} == {"cc.config.json"} and len(at.find_config(r)) == 2


def test_cc_config_json_in_the_repo_refuses_run_unless_allowed(repo):
    commit(repo, lambda: w(repo, "python/context_compiler/alpha.py", "VALUE = 1\n# t\n"))
    (repo / "cc.config.json").write_text('{"metrics_dsn": "postgresql://live/ccdb"}')
    cmd = [sys.executable, str(SCRIPT), "--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD"]
    plain = subprocess.run(cmd, capture_output=True, text=True)
    assert plain.returncode == 0 and "cc.config.json" in plain.stderr          # warns loudly
    refused = subprocess.run(cmd + ["--run"], capture_output=True, text=True)
    assert refused.returncode == 2 and "cc.config.json" in refused.stderr and "passed" not in refused.stdout
    ok = subprocess.run(cmd + ["--run", "--allow-config"], capture_output=True, text=True)
    assert ok.returncode == 0 and "PASS" in ok.stdout


def test_full_suite_refuses_when_a_config_file_is_present(tmp_path):
    (tmp_path / "cc.config.json").write_text("{}")
    with pytest.raises(SystemExit) as e:
        fss.main(["--repo", str(tmp_path), "--only", "ia", "--dry-run"])
    assert e.value.code == 2


def test_children_see_the_sentinel_in_run_commands(repo, capsys, monkeypatch):
    monkeypatch.setenv("CC_PROXY_DSN", "postgresql://u@127.0.0.1:5432/ccdb")
    code = "import os;print(os.environ['CC_PROXY_DSN']);print('== 1 passed in 0.1s ==')"
    assert at.run_commands(repo, _fake_res(code)) == 0
    assert "postgresql://127.0.0.1:9/none" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ hub narrowing
HUBC = ("class Box:\n    def keep(self):\n        return 1\n\n\ndef old():\n    return 1\n")


def _hubc(repo):
    files = {"python/context_compiler/hubc.py": HUBC}
    for i in range(4):
        files[f"python/tests/test_hubc{i}.py"] = "from context_compiler import hubc\n" + ("hubc.fresh()\n" if i == 0 else "")
    _base(repo, files, "hubc")


def _run_hub(repo, text):
    w(repo, "python/context_compiler/hubc.py", text)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "c")
    res = at.analyse(repo, "HEAD~1", "HEAD", hub=2)
    return {p for p in pyfiles(res) if p.startswith("test_hubc")}, res


@pytest.mark.parametrize("new_text", [
    HUBC.replace("        return 1\n\n\ndef old", "        return 1\n\n    def fresh(self):\n        return 2\n\n\ndef old"),  # method in class
    HUBC + "\n\ndef __getattr__(name):\n    return 1\n",                                          # module dunder
    HUBC.replace("    def keep(self):", "    def __eq__(self, o):\n        return True\n\n    def keep(self):"),   # class dunder
    HUBC + "\n\n@atexit.register\ndef fresh():\n    return 1\n",                                  # any decorator
    HUBC + "\n\n@registry\ndef fresh():\n    return 1\n",
    HUBC.replace("    def keep(self):\n        return 1\n", "    def keep(self):\n        def fresh():\n            return 1\n        return 1\n"),  # nested def
])
def test_only_plain_top_level_additions_narrow(repo, new_text):
    _hubc(repo)
    got, res = _run_hub(repo, new_text)
    assert got == {f"test_hubc{i}.py" for i in range(4)}
    assert not any(n.startswith("NARROWED:") for n in res["notes"])


def test_plain_new_top_level_function_still_narrows(repo):
    _hubc(repo)
    got, res = _run_hub(repo, HUBC + "\n\ndef fresh():\n    return 3\n")
    assert got == {"test_hubc0.py"} and any(n.startswith("NARROWED:") for n in res["notes"])


# ------------------------------------------------------------------------------------------------- other fixes
def test_jsx_without_a_covering_test_and_without_esbuild_is_unmapped(repo):
    _base(repo, {"dashboard/src/Orphan.jsx": "export default 1\n"})
    res = commit(repo, lambda: w(repo, "dashboard/src/Orphan.jsx", "export default 2\n"))
    assert "dashboard/src/Orphan.jsx" in res["unmapped"]


def test_files_mode_deleted_untested_dashboard_source_is_unmapped(repo):
    _base(repo, {"dashboard/src/gone.js": "export const g = 1\n"})
    (repo / "dashboard/src/gone.js").unlink()
    res = at.analyse(repo, "HEAD", None, files=["dashboard/src/gone.js"])
    assert "dashboard/src/gone.js" in res["unmapped"]


def test_interrupt_kills_children_before_the_container_goes(repo, monkeypatch):
    order = []

    class FakePg:
        def __init__(self, *a, **k): pass
        def start(self): order.append("start")
        def dsn(self, db="postgres"): return "postgresql://postgres:test@127.0.0.1:55450/postgres"
        def stop(self): order.append("stop")

    monkeypatch.setattr(sys.modules["full_suite_sharded"], "ThrowawayPostgres", FakePg)
    monkeypatch.delenv("CC_TEST_POSTGRES_DSN", raising=False)
    monkeypatch.setattr(at, "terminate_children", lambda: order.append("terminate"))

    def boom(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(at, "stream", boom)
    res = _fake_res("pass")
    res["needs_postgres"] = True
    res["commands"][0]["needs_postgres"] = True
    with pytest.raises(KeyboardInterrupt):
        at.run_commands(repo, res)
    assert order == ["start", "terminate", "stop"]


def test_kill_tree_stops_a_child_and_uses_taskkill_on_windows(monkeypatch):
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
    at.RUNNING.append(p)
    calls = []
    real_run = subprocess.run
    if os.name == "nt":
        monkeypatch.setattr(at.subprocess, "run", lambda a, *k, **kw: (calls.append(a), real_run(a, *k, **kw))[1])
    at.terminate_children()
    assert p.wait(timeout=15) is not None and not at.RUNNING
    if os.name == "nt":
        assert calls and calls[0][:3] == ["taskkill", "/T", "/F"]


def test_full_suite_exits_4_when_nothing_passed(capsys):
    s = fss.Stage("pytest")
    s.counts = {"skipped": 5}
    assert fss.summary([s], {}, {"pytest"}) == 4
    s2 = fss.Stage("pytest")
    s2.counts, s2.failures = {"passed": 1}, {"python/tests/x.py::new"}
    assert fss.summary([s2], {}, {"pytest"}) == 1


@pytest.mark.skipif(__import__("shutil").which("cargo") is None, reason="cargo")
def test_tomllib_fallback_handles_renames_and_target_tables(repo, monkeypatch):
    w(repo, "crates/d/Cargo.toml", '[package]\nname = "d"\nversion = "0.1.0"\nedition = "2021"\n\n'
                                    '[dependencies]\nrenamed = { path = "../a", package = "a" }\n\n'
                                    '[target.\'cfg(windows)\'.dependencies]\nbee = { path = "../b", package = "b" }\n')
    real = subprocess.run

    def fake(argv, *a, **k):
        if argv and argv[0] == "cargo":
            raise OSError("no cargo")
        return real(argv, *a, **k)
    monkeypatch.setattr(at.subprocess, "run", fake)
    crates, deps = at.workspace_graph(repo)
    assert deps["d"] == {"a", "b"}
