"""`aq quickstart --mode embedded` (ten-minute setup, Slice 2): the mode choice comes from the core, the stack starts without a
proxy process, the application gets `.env` keys and one import line, and the proof is a child process that governs itself and
a run read back on the `embedded` path. No Postgres, no network, no real provider; the dashboard client and HTTP are fakes."""
from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import _core
from context_compiler import local_stack as ls
from context_compiler import pg_local
from context_compiler import quickstart as qs
from context_compiler import quickstart_probe as probe_mod

from test_quickstart import FakeClient, SECRET, _parse, _run, stack, tmp_home  # noqa: F401 - fixtures


# ---------------------------------------------------------------------------------------------------------- 2.1 the mode
def test_quickstart_mode_choices_from_core():
    want = list(_core.onboarding_modes())
    assert want == ["proxy", "embedded", "hybrid"] and qs.mode_choices() == want
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command")
    ls.add_arguments(sub)
    for cmd in ("up", "quickstart"):
        action = next(a for a in sub.choices[cmd]._actions if "--mode" in a.option_strings)
        assert list(action.choices) == want, cmd
    assert ap.parse_args(["quickstart", "--mode", "hybrid"]).mode == "hybrid"
    with pytest.raises(SystemExit):
        ap.parse_args(["up", "--mode", "mesh"])
    assert ap.parse_args(["quickstart"]).mode is None  # the default is the preset's, decided by the core


def test_the_mode_is_a_registry_setting_with_the_same_options():
    from context_compiler import instance_settings as isx
    row = next(r for r in isx.describe_all() if r["name"] == "CC_DEPLOYMENT_MODE") if hasattr(isx, "describe_all") else None
    if row is not None:
        assert row["kind"] == "choice" and list(row["options"]) == qs.mode_choices() and row["default"] == "proxy"


@pytest.fixture()
def fake_stack_parts(monkeypatch, tmp_path):
    """Everything `up` does that needs a machine, replaced; what is observed is which processes it would launch."""
    launched = []

    class Proc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(ls, "_preflight", lambda o: None)
    monkeypatch.setattr(ls.ss, "_listening", lambda port: False)
    monkeypatch.setattr(pg_local, "provide", lambda *a, **k: SimpleNamespace(kind="dsn", where="test", state={}, admin_dsn="postgresql://u:p@127.0.0.1:1/postgres"))
    monkeypatch.setattr(pg_local, "ensure_database", lambda *a, **k: None)
    monkeypatch.setattr(ls, "_prepare_database", lambda dsn: "ws_default")
    monkeypatch.setattr(ls, "_ensure_admin", lambda home, users: False)
    monkeypatch.setattr(ls, "_health", lambda url: True)
    monkeypatch.setattr(ls, "_wait", lambda *a, **k: None)

    def spawn(argv, env, log, cwd):
        launched.append({"argv": argv, "env": env})
        return Proc()

    monkeypatch.setattr(ls, "_spawn", spawn)
    return launched


def _up_args(home, **kw):
    base = dict(home=str(home), dashboard_port=18741, proxy_port=18760, no_proxy=False, dsn="postgresql://u:p@127.0.0.1:1/postgres",
                db="auto", db_name="cc", db_port=None, upstream="https://api.anthropic.com", container="cc-postgres",
                show_password=False, open=False, json=True, mode=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_up_embedded_starts_no_proxy(fake_stack_parts, tmp_path):
    lines = []
    assert ls.run_up(_up_args(tmp_path, mode="embedded"), lines.append) == 0
    mods = [a["argv"][-1] if "-m" not in a["argv"] else a["argv"][a["argv"].index("-m") + 1] for a in fake_stack_parts]
    assert any("dashboard" in m for m in mods) and not any("proxy_main" in m for m in mods) and len(fake_stack_parts) == 1
    state = json.loads((tmp_path / "stack.json").read_text(encoding="utf-8"))
    assert "proxy" not in state and state["mode"] == "embedded"
    assert fake_stack_parts[0]["env"]["CC_DEPLOYMENT_MODE"] == "embedded"


@pytest.mark.parametrize("mode", [None, "proxy", "hybrid"])
def test_up_proxy_and_hybrid_still_start_the_proxy(fake_stack_parts, tmp_path, mode):
    assert ls.run_up(_up_args(tmp_path, mode=mode), lambda *_: None) == 0
    mods = [a["argv"][a["argv"].index("-m") + 1] for a in fake_stack_parts]
    assert any("proxy_main" in m for m in mods) and len(mods) == 2
    assert json.loads((tmp_path / "stack.json").read_text(encoding="utf-8"))["mode"] == (mode or "proxy")


def test_a_stack_started_embedded_is_restarted_with_a_proxy_when_a_proxy_mode_is_asked_for(fake_stack_parts, tmp_path, monkeypatch):
    ls.run_up(_up_args(tmp_path, mode="embedded"), lambda *_: None)
    monkeypatch.setattr(ls, "_all_up", lambda st: True)
    monkeypatch.setattr(ls, "_stop_services", lambda st: None)
    fake_stack_parts.clear()
    ls.run_up(_up_args(tmp_path, mode="hybrid"), lambda *_: None)
    assert any("proxy_main" in " ".join(a["argv"]) for a in fake_stack_parts)


# ---------------------------------------------------------------------------------------------------------- 2.2 the path
@pytest.fixture()
def py_project(tmp_home, tmp_path, monkeypatch):
    """A Python project and NO Claude Code / Codex on the machine (not even on PATH)."""
    import shutil
    monkeypatch.setattr(shutil, "which", lambda c, *a, **k: None)
    project = tmp_path / "myapp"
    project.mkdir()
    (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (project / ".env").write_text("OPENAI_API_KEY=sk-keep-me\n", encoding="utf-8")
    return project


def _embedded_proof(app="app_1"):
    return qs.Proof(True, "", "run-e1", "http://127.0.0.1:8741/runs/run-e1", 0, "embedded", app)


def _go(args, lines, **hooks):
    return ls.run_quickstart(args, lines.append, client=hooks.pop("client", FakeClient()), ask=hooks.pop("ask", lambda p: "y"),
                             env={"CC_ADMIN_TOKEN": "t"}, **hooks)


def test_a_python_project_without_a_cli_agent_proposes_embedded(py_project, stack):
    lines = []
    rc = _go(_parse("--yes", "--no-browser", "--project-dir", str(py_project)), lines, verify_embedded=lambda *a, **k: _embedded_proof())
    text = "\n".join(lines)
    assert rc == 0 and "mode: embedded" in text
    assert stack["up"][0].mode == "embedded"


def test_embedded_dry_run_shows_env_keys_masked_and_the_one_import_line_and_starts_nothing(py_project, stack):
    before = (py_project / ".env").read_bytes()
    lines = []
    rc = _go(_parse("--mode", "embedded", "--dry-run", "--project-dir", str(py_project)), lines)
    text = "\n".join(lines)
    assert rc == 0 and stack["up"] == [] and (py_project / ".env").read_bytes() == before
    for key in ("CC_URL", "CC_WORKSPACE", "CC_CLIENT_ID", "CC_CLIENT_SECRET", "CC_APPLICATION"):
        assert key in text, key
    assert "import context_compiler.autowire" in text and SECRET not in text
    assert "ANTHROPIC_BASE_URL" not in text  # nothing points an SDK at a proxy in embedded mode


def test_embedded_yes_writes_env_keeps_other_keys_starts_no_proxy_and_prints_the_embedded_proof(py_project, stack):
    client, lines = FakeClient(), []
    rc = _go(_parse("--mode", "embedded", "--yes", "--no-browser", "--project-dir", str(py_project)), lines, client=client,
             verify_embedded=lambda *a, **k: _embedded_proof())
    text, env = "\n".join(lines), (py_project / ".env").read_text(encoding="utf-8")
    assert rc == 0 and "OPENAI_API_KEY=sk-keep-me" in env and "CC_CLIENT_ID=cid" in env and "CC_URL=http://127.0.0.1:8741" in env
    assert "ANTHROPIC_BASE_URL" not in env and SECRET not in text
    assert "governed: yes  mode: observe  runtime: embedded  run: http://127.0.0.1:8741/runs/run-e1" in text
    assert ("mint",) not in client.calls  # no proxy token: the proxy is not part of this mode
    assert stack["up"][0].mode == "embedded" and ("ensure", "myapp", "embedded") in client.calls
    assert "import context_compiler.autowire" in text


def test_an_embedded_proof_that_fails_exits_1_with_the_doctor_check(py_project, stack):
    lines = []
    bad = lambda *a, **k: qs.Proof(False, "embedded_not_active", runtime="embedded")  # noqa: E731
    rc = _go(_parse("--mode", "embedded", "--yes", "--no-browser", "--project-dir", str(py_project)), lines, verify_embedded=bad)
    text = "\n".join(lines)
    assert rc == 1 and "governed: no  check: credential_valid  fix: " in text and "governed: yes" not in text and "ONETIME" not in text


def test_embedded_undo_restores_env_byte_for_byte(py_project, stack):
    original = (py_project / ".env").read_bytes()
    _go(_parse("--mode", "embedded", "--yes", "--no-browser", "--project-dir", str(py_project)), [], verify_embedded=lambda *a, **k: _embedded_proof())
    assert (py_project / ".env").read_bytes() != original
    assert _go(_parse("--undo", "--project-dir", str(py_project)), []) == 0
    assert (py_project / ".env").read_bytes() == original and stack["down"] == 1


# ---------------------------------------------------------------------------------------------------------- the proof itself
class FakeDash:
    """Application runs and the embedded-path run list, answered locally."""

    def __init__(self, before=("old",), after=("old", "e1"), path_runs=("e1",), ok=True):
        self.before, self.after, self.path_runs, self.ok, self.probed = list(before), list(after), list(path_runs), ok, 0

    def __call__(self, method, url, body, headers, timeout):
        if not self.ok:
            return 0, None
        if "/applications/" in url and url.split("?")[0].endswith("/runs"):
            return 200, {"runs": [{"run_id": r} for r in (self.after if self.probed else self.before)]}
        if "/api/runs?path=embedded" in url:
            return 200, {"runs": [{"run_id": r, "path": "embedded"} for r in self.path_runs]}
        raise AssertionError(url)


def _doctor_check_ids():
    """`aq doctor` install checks plus the `--wiring` checks (both are doctor checks)."""
    from context_compiler import embedded_core
    wiring_rows = embedded_core.handle("application_config", action="autowire_doctor", input={"mode": "hybrid", "facts": {}})["rows"]
    return set(_core.doctor_checks()) | {r["id"] for r in wiring_rows}


def _verify_embedded(dash, active=True):
    def probe():
        dash.probed += 1
        return {"active": active, "reason": "wired" if active else "not_configured"}

    t = {"now": 0.0}

    def clock():
        t["now"] += 10.0
        return t["now"]

    return qs.verify_embedded(dashboard="http://127.0.0.1:8741", workspace="ws_default", application_id="app_1", bearer="b",
                              probe=probe, http=dash, wait_s=25.0, sleep=lambda s: None, clock=clock)


def test_embedded_proof_needs_a_new_run_on_the_application_listed_on_the_embedded_path():
    p = _verify_embedded(FakeDash())
    assert p.ok and p.runtime == "embedded" and p.run_id == "e1" and p.application_id == "app_1"
    assert p.line() == "governed: yes  mode: observe  runtime: embedded  run: http://127.0.0.1:8741/runs/e1"


@pytest.mark.parametrize("dash,active,stage", [
    (FakeDash(ok=False), True, "dashboard_down"),
    (FakeDash(), False, "embedded_not_active"),
    (FakeDash(after=("old",)), True, "embedded_run_missing"),
    (FakeDash(path_runs=()), True, "embedded_run_missing"),  # a run exists but not on the embedded path: not this mode's proof
])
def test_embedded_proof_failures_name_a_stage_with_a_real_doctor_check(dash, active, stage):
    p = _verify_embedded(dash, active)
    assert not p.ok and p.stage == stage
    f = qs.failure(stage)
    assert f["check"] in _doctor_check_ids() and p.line().startswith(f"governed: no  check: {f['check']}")


def test_embedded_proof_without_a_provider_sdk_says_install_one_and_does_not_wait():
    """`agentqila[local]` ships no provider SDK; an app with none makes no call, so the proof must say so at once (not
    "the app made its call but no run was recorded" after the 25 s wait)."""
    dash = FakeDash()
    clocks = []
    p = qs.verify_embedded(dashboard="http://127.0.0.1:8741", workspace="ws_default", application_id="app_1", bearer="b",
                           probe=lambda: {"active": True, "reason": "no_sdk", "sdk": "", "status": "no_sdk"}, http=dash,
                           wait_s=25.0, sleep=lambda s: clocks.append(s), clock=lambda: 0.0)
    assert not p.ok and p.stage == "embedded_no_sdk" and not clocks
    assert "pip install openai" in p.line() and qs.failure("embedded_no_sdk")["check"] in _doctor_check_ids()


# ---------------------------------------------------------------------------------------------------------- the child process
def test_the_probe_child_passes_through_when_nothing_configures_it_and_leaks_no_shell_cc_values(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_URL", "http://127.0.0.1:1")  # a CC_ value of THIS shell must not reach the child
    monkeypatch.setenv("CC_TOKEN", "should-not-leak")
    out = qs.run_probe(tmp_path, "http://127.0.0.1:1", environ=dict(__import__("os").environ))
    assert out["active"] is False and out["reason"] == "not_configured"


def test_the_probe_imports_autowire_and_makes_one_call_through_the_sdk(monkeypatch, capsys):
    calls = {}

    class Rt:
        closed = False

        def close(self):
            Rt.closed = True

    aw = types.ModuleType("context_compiler.autowire")
    aw.status = lambda: SimpleNamespace(active=True, reason="wired", rt=Rt(), application={"application_id": "app_9"})
    monkeypatch.setitem(sys.modules, "context_compiler.autowire", aw)
    monkeypatch.setattr("context_compiler.autowire", aw, raising=False)

    class Completions:
        def create(self, **kw):
            calls["create"] = kw

    class Client:
        def __init__(self, **kw):
            calls["client"] = kw
            self.chat = SimpleNamespace(completions=Completions())

    fake = types.ModuleType("openai")
    fake.OpenAI = Client
    monkeypatch.setitem(sys.modules, "openai", fake)
    monkeypatch.setattr(probe_mod, "pick_sdk", lambda *a, **k: "openai")
    assert probe_mod.main(["--upstream", "http://127.0.0.1:5555"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"active": True, "reason": "wired", "sdk": "openai", "status": "ok", "application": "app_9"}
    assert calls["client"]["base_url"] == "http://127.0.0.1:5555/v1" and calls["create"]["max_tokens"] == 8 and Rt.closed


def test_the_probe_prefers_openai_then_anthropic():
    assert probe_mod.pick_sdk(lambda n: n in ("openai", "anthropic")) == "openai"
    assert probe_mod.pick_sdk(lambda n: n == "anthropic") == "anthropic"
    assert probe_mod.pick_sdk(lambda n: False) == ""
