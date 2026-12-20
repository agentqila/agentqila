"""Client profiles through the Python module: the shared fixture runs the same cases as the Rust conformance test."""
import json
import re
from pathlib import Path

import pytest

from context_compiler import _core, client_profiles as cp
from context_compiler.cli import main

FIX = json.loads((Path(__file__).parent / "fixtures" / "client_profiles.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    cp.reset()
    yield
    cp.reset()


def _text(c):
    t = c["text"]
    return t if isinstance(t, str) else json.dumps(t)


@pytest.mark.parametrize("c", FIX["load"], ids=lambda c: c["name"])
def test_load_cases(c):
    base = cp.builtin_digest()
    a = cp.check_text(_text(c))
    assert a["ok"] == c["ok"], c["name"]
    if c["ok"]:
        assert a["issues"] == []
        assert a["added"] == c["added"] and a["overridden"] == c["overridden"]
        assert a["default_overridden"] == c["default_overridden"]
        if c.get("then_check") or c.get("then_level"):
            cp.load_text(_text(c))
            w = c.get("then_check") or c["then_level"]
            p = cp.effective()["clients"][w["client"]]
            if "tools_mode" in w:
                assert p["tools"]["mode"] == _snake(w["tools_mode"])
            if "additional_tools" in w:
                assert p["tools"]["additional_tools"] == _snake(w["additional_tools"])
            if "user_agent" in w:
                assert p["match"]["user_agent"] == w["user_agent"]
            if "level" in w:
                assert p["level"] == w["level"] and p["match"]["routes"]
            cp.reset()
    else:
        codes = [i["code"] for i in a["issues"]]
        for want in c["codes"]:
            assert want in codes, (c["name"], codes)
        assert a["digest"] == base
    assert cp.effective()["digest"] == base, "check_text must not change the active table"


def _table_of(c):
    cp.reset()
    if "table" in c:
        a = cp.load_text(json.dumps(c["table"]))
        assert a["ok"], (c["name"], a)


@pytest.mark.parametrize("c", FIX["resolve"], ids=lambda c: c["name"])
def test_resolve_cases(c):
    _table_of(c)
    r = cp.resolve(c["route"], c["ua"], c.get("explicit"))
    assert r["client"] == c["client"]
    assert r["matched_by"] == _snake(c["matched_by"])
    if "profile_level" in c:
        assert r["profile"]["level"] == c["profile_level"]


@pytest.mark.parametrize("c", FIX["narrow"], ids=lambda c: c["name"])
def test_narrow_cases(c):
    _table_of(c)
    pid = c["profile"]
    eff = cp.effective()
    p = eff["default_client"] if pid == "default" else eff["clients"][pid]
    if pid == "default":
        r = cp.resolve("/nothing", "", None, c["ceiling"])
    else:
        r = cp.resolve("/x", "", pid, c["ceiling"])
    n = r["profile"]
    e = c["expect"]
    assert p is not None
    if "content_storage" in e:
        assert n["content_storage"] == e["content_storage"]
    if "prompt_scoring" in e:
        assert n["prompt_scoring"] == e["prompt_scoring"].lower()
    if "mcp_mode" in e:
        assert n["mcp"]["mode"] == _snake(e["mcp_mode"])
    if "mcp_servers" in e:
        assert n["mcp"]["servers"] == e["mcp_servers"]
    if "agents_reach" in e:
        assert n["agents"]["reach"] == e["agents_reach"].lower()
    if "peers_reach" in e:
        assert n["agents"]["peers"]["reach"] == e["peers_reach"].lower()
    if "max_depth" in e:
        assert n["agents"]["max_depth"] == e["max_depth"]


def _snake(s):
    return re.sub(r"(?<!^)([A-Z])", r"_\1", s).lower()


def test_load_changes_active_and_refused_keeps_it():
    a = cp.load_text('{"clients":{"zed":{"level":"O1"}}}')
    assert a["ok"]
    d = cp.effective()["digest"]
    assert "zed" in cp.effective()["clients"]
    bad = cp.load_text('{"clients":{"zed":{"level":"O9"}}}')
    assert not bad["ok"] and cp.effective()["digest"] == d
    cp.reset()
    assert "zed" not in cp.effective()["clients"]


def test_env_file_loaded_at_first_use(tmp_path, monkeypatch):
    f = tmp_path / "clients.json"
    f.write_text('{"clients":{"envcli":{"match":{"routes":["/v1/env"]},"level":"O1"}}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    cp.reset()
    r = cp.resolve("/v1/env", "")
    assert r["client"] == "envcli" and r["matched_by"] == "route"


def test_load_file_missing_is_refused_not_raised(tmp_path):
    a = cp.load_file(str(tmp_path / "nope.json"))
    assert not a["ok"] and a["issues"][0]["code"] == "file_unreadable"


def test_cli_check_refuses_control_disable(tmp_path, capsys):
    f = tmp_path / "bad.json"
    f.write_text('{"clients":{"codex":{"tools":{"mode":"off"},"guard":"off"}}}', encoding="utf-8")
    rc = main(["config", "check", str(f)])
    out = capsys.readouterr().out
    assert rc == 2 and "control_disable_attempt" in out
    assert "off" not in out.replace("control_disable_attempt", "")


def test_cli_check_ok(tmp_path, capsys):
    f = tmp_path / "ok.json"
    f.write_text('{"clients":{"zed":{"level":"O1"}}}', encoding="utf-8")
    assert main(["config", "check", str(f)]) == 0


def test_cli_show_codex_is_o0(capsys):
    assert main(["config", "show", "--client", "codex"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["level"] == "O1"  # built-in codex: O1 since revision 9 (what O0 did for tool output before)


def test_cli_show_unknown_client(capsys):
    assert main(["config", "show", "--client", "nope"]) == 1
    assert capsys.readouterr().out.strip().count("\n") == 0


def test_python_has_no_rules():
    src = (Path(__file__).parents[1] / "context_compiler" / "client_profiles.py").read_text(encoding="utf-8")
    for s in ("O0", "deny_all", "claude-cli"):
        assert s not in src


def test_concurrent_first_use_sees_env_override(tmp_path, monkeypatch):
    import threading
    f = tmp_path / "c.json"
    f.write_text('{"clients":{"codex":{"level":"O1"}}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    for _ in range(20):
        cp.reset()
        got, gate = [], threading.Barrier(8)

        def work():
            gate.wait()
            got.append(cp.resolve("/v1/responses", "codex")["profile"]["level"])
        ts = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert got == ["O1"] * 8


def test_rejected_env_file_keeps_builtins_and_logs_code(tmp_path, monkeypatch, caplog):
    f = tmp_path / "bad.json"
    f.write_text('{"clients":{"codex":{"guard":"off"}}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    cp.reset()
    with caplog.at_level("WARNING", logger="context_compiler.client_profiles"):
        assert cp.resolve("/v1/responses", "codex")["profile"]["level"] == "O1"
        cp.resolve("/v1/responses", "codex")
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 1 and "control_disable_attempt" in msgs[0] and "off" not in msgs[0].replace("control_disable_attempt", "")
    assert cp.last_audit()["ok"] is False


def test_missing_env_file_logs_file_unreadable(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CC_CLIENTS_FILE", str(tmp_path / "nope.json"))
    cp.reset()
    with caplog.at_level("WARNING", logger="context_compiler.client_profiles"):
        cp.resolve("/v1/responses", "codex")
    assert any("file_unreadable" in r.getMessage() for r in caplog.records)
