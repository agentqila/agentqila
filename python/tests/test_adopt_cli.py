"""`aq adopt list|plan|apply|verify|undo` and `aq doctor --wiring` over applied adopters. Temp dirs, a fake dashboard
client, no machine state (env is passed in), no provider spend."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import adopters, cli, embedded_core, wiring_doctor


def _core_ready():
    try:
        return embedded_core.handle("application_config", action="adopter_list", input={}).get("ok") is True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _core_ready(), reason="the native core lacks the adopter registry (rebuild it)")

SETTINGS_BEFORE = '{\n  "theme": "dark"\n}\n'
TOKEN = "tok_fixture_never_printed"


class FakeClient:
    def ensure_application(self, workspace, name, integration_mode, client_profile=None):
        return {"application_id": "app_1"}

    def issue_credentials(self, workspace, app_id):
        return {"client_id": "cid", "client_secret": "sec"}

    def mint_proxy_token(self, workspace, app_id):
        return {"token": TOKEN}


@pytest.fixture
def box(tmp_path):
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    settings = tmp_path / "home" / ".claude" / "settings.json"
    settings.write_bytes(SETTINGS_BEFORE.encode())
    (tmp_path / "project").mkdir()
    return SimpleNamespace(root=tmp_path, settings=settings, project=tmp_path / "project",
                           codex=tmp_path / "home" / ".codex" / "config.toml")


def _args(box, command, *ids, **kw):
    base = dict(adopt_command=command, ids=list(ids), project_dir=str(box.project), claude_settings=str(box.settings),
                codex_config=str(box.codex), mode=None, json=False, dashboard="http://127.0.0.1:8741",
                proxy_url="http://127.0.0.1:8760", workspace="ws_1", application="app", yes=False, force=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _run(args, client=None):
    lines: list = []
    rc = adopters.run(args, out=lines.append, env={}, client=client)
    return rc, "\n".join(str(x) for x in lines)


def test_adopt_choices_come_from_the_rust_list(capsys):
    rust = embedded_core.handle("application_config", action="adopter_list", input={})["ids"]
    with pytest.raises(SystemExit) as exc:
        cli.main(["adopt", "plan", "not-an-adopter"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert all(i in err for i in rust)  # the refusal lists the Rust choices
    with pytest.raises(SystemExit) as exc:
        cli.main(["adopt", "plan", "--mode", "nope", "claude-code"])
    assert exc.value.code == 2


def test_list_shows_every_adopter_and_json_is_machine_readable(box):
    rc, text = _run(_args(box, "list"))
    assert rc == 0
    for i in adopters.ids():
        assert i in text
    rc, raw = _run(_args(box, "list", json=True))
    rows = json.loads(raw)
    assert [r["id"] for r in rows] == list(adopters.ids())
    claude = next(r for r in rows if r["id"] == "claude-code")
    assert claude["installed"] is True and claude["applied"] is False and claude["mechanism"] == "base_url"


def test_plan_shows_the_diff_and_writes_nothing(box):
    rc, text = _run(_args(box, "plan", "claude-code"))
    assert rc == 0 and "ANTHROPIC_BASE_URL" in text and "http://127.0.0.1:8760" in text
    assert box.settings.read_bytes() == SETTINGS_BEFORE.encode()
    assert not (box.project / ".cc").exists()


def test_apply_without_yes_writes_nothing_and_says_so(box):
    rc, text = _run(_args(box, "apply", "claude-code"), client=FakeClient())
    assert rc == 0 and "nothing written" in text and "--yes" in text
    assert box.settings.read_bytes() == SETTINGS_BEFORE.encode()
    assert not (box.project / ".cc").exists()


def test_apply_yes_then_verify_then_undo_is_byte_identical_and_prints_no_token(box):
    rc, text = _run(_args(box, "apply", "claude-code", yes=True), client=FakeClient())
    assert rc == 0 and TOKEN not in text
    assert TOKEN in box.settings.read_text(encoding="utf-8")
    rc, text = _run(_args(box, "verify", "claude-code"))
    assert rc == 0 and "claude-code: routed" in text
    rc, text = _run(_args(box, "undo", "claude-code"))
    assert rc == 0
    assert box.settings.read_bytes() == SETTINGS_BEFORE.encode()
    rc, text = _run(_args(box, "verify", "claude-code"))
    assert rc == 1 and "not_applied" in text
    rc, text = _run(_args(box, "verify"))
    assert rc == 0 and "nothing was applied" in text


def test_a_refused_adopter_names_the_reason_and_exits_1(box):
    rc, text = _run(_args(box, "plan", "claude-code", mode="embedded"))
    assert rc == 1 and "mode_not_supported" in text
    rc, text = _run(_args(box, "plan", "cursor"))
    assert rc == 1 and "queued" in text


def test_doctor_reports_an_applied_then_removed_adopter_as_not_routed_with_the_fix(box):
    assert _run(_args(box, "apply", "claude-code", yes=True), client=FakeClient())[0] == 0
    out: list = []
    common = dict(environ={}, http=lambda url: 200, runtime_factory=lambda env: None, bundle_probe=lambda rt: True, out=out.append)
    run_args = {"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                "codex_config": str(box.codex)}
    wiring_doctor.run(run_args, **common)
    rows = {r["id"]: r for r in json.loads(out[-1])["rows"]}
    assert rows["adopter:claude-code"]["status"] == "ok"
    box.settings.write_bytes(SETTINGS_BEFORE.encode())  # the user removes the wiring by hand
    out.clear()
    rc = wiring_doctor.run(run_args, **common)
    doc = json.loads(out[-1])
    row = next(r for r in doc["rows"] if r["id"] == "adopter:claude-code")
    assert row["status"] == "not_routed" and "aq adopt apply claude-code" in row["fix"]
    assert doc["verdict"] == "fail" and rc == 2
    out.clear()
    wiring_doctor.run({**run_args, "json": False}, **common)
    assert "not_routed" in out[-1].lower() and "aq adopt apply claude-code" in out[-1]


def test_doctor_uses_the_aq_up_stack_urls_when_the_project_has_no_init(box):
    """Found on a real install (2026-12-18): an adopters-only project wired to a stack on non-default ports made
    `aq adopt verify` say routed while `aq doctor --wiring` probed 8760 and said not_routed."""
    up = box.root / "up"
    up.mkdir()
    (up / "stack.json").write_text(json.dumps({"dashboard": {"url": "http://127.0.0.1:18741"},
                                               "proxy": {"url": "http://127.0.0.1:18760"}, "workspace": "ws_1"}))
    args = _args(box, "apply", "anthropic-sdk", mode="proxy", yes=True, proxy_url="http://127.0.0.1:18760",
                 dashboard="http://127.0.0.1:18741")
    rc, _ = _run(args, client=FakeClient())
    assert rc == 0
    probed: list = []
    out: list = []
    wiring_doctor.run({"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                       "codex_config": str(box.codex), "up_home": str(up)}, environ={},
                      http=lambda url: probed.append(url) or 200, runtime_factory=lambda env: None,
                      bundle_probe=lambda rt: True, out=out.append)
    rows = {r["id"]: r for r in json.loads(out[-1])["rows"]}
    assert rows["adopter:anthropic-sdk"]["status"] == "ok"
    assert any(u.startswith("http://127.0.0.1:18760") for u in probed)
    assert not any(":8760" in u for u in probed)


def test_an_adopters_only_project_is_not_failed_for_clients_it_did_not_adopt(box):
    """Found on a real install (2026-12-18): a LangChain project wired for the proxy by `aq adopt` got verdict fail
    because Claude Code (installed, settings.json present) and Codex were not pointed at the proxy."""
    box.codex.parent.mkdir(parents=True)
    box.codex.write_text('model = "gpt-5"\n')
    rc, _ = _run(_args(box, "apply", "anthropic-sdk", mode="proxy", yes=True), client=FakeClient())
    assert rc == 0
    out: list = []
    rc = wiring_doctor.run({"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                            "codex_config": str(box.codex)}, environ={}, http=lambda url: 200,
                           runtime_factory=lambda env: None, bundle_probe=lambda rt: True, out=out.append,
                           token_probe=lambda url, tok: (200, {}))
    doc = json.loads(out[-1])
    rows = {r["id"]: r for r in doc["rows"]}
    assert rows["claude_code_configured"]["status"] != "fail" and rows["codex_configured"]["status"] != "fail"
    assert rows["adopter:anthropic-sdk"]["status"] == "ok"
    # a project that adopted Claude Code is still checked for it
    rc, _ = _run(_args(box, "apply", "claude-code", yes=True), client=FakeClient())
    box.settings.write_bytes(SETTINGS_BEFORE.encode())
    out.clear()
    wiring_doctor.run({"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                       "codex_config": str(box.codex)}, environ={}, http=lambda url: 200, runtime_factory=lambda env: None,
                      bundle_probe=lambda rt: True, out=out.append, token_probe=lambda url, tok: (200, {}))
    rows = {r["id"]: r for r in json.loads(out[-1])["rows"]}
    assert rows["claude_code_configured"]["status"] == "fail"


def test_a_framework_adopter_in_hybrid_mode_does_not_get_the_claude_code_client_profile(box):
    """Found on a real install (2026-12-18): LlamaIndex wired in hybrid recorded its embedded runs as client=claude_code,
    because apply created its application with the Claude Code client profile."""
    seen = []

    class Recording(FakeClient):
        def ensure_application(self, workspace, name, integration_mode, client_profile=None):
            seen.append((name, client_profile))
            return {"application_id": "app_1"}
    facts = {"modules": ["llama_index.core", "openai"]}
    real = adopters.gather_facts
    adopters.gather_facts = lambda o, **k: {**real(o, has_module=lambda m: m in facts["modules"], which=lambda b: None, wsl=False)}
    try:
        rc, out = _run(_args(box, "apply", "llamaindex", mode="hybrid", yes=True), client=Recording())
        assert rc == 0, out
        rc, out = _run(_args(box, "apply", "claude-code", mode="hybrid", yes=True), client=Recording())
        vs = box.root / "chatLanguageModels.json"
        vs.write_text("[]\n")
        (box.root / "p2").mkdir()  # a fresh project: no token to reuse, so the application is asked for
        rc, out = _run(_args(box, "apply", "vscode", mode="proxy", yes=True, vscode_models=str(vs),
                             project_dir=str(box.root / "p2"), claude_settings=str(box.root / "p2" / "none.json")),
                       client=Recording())
        assert rc == 0, out
    finally:
        adopters.gather_facts = real
    assert seen[0][1] == "embedded_sdk"  # the dashboard's SDK profile (a framework is not a desktop client)
    assert seen[1][1] == "claude_code"
    assert seen[2][1] == "embedded_sdk"  # vscode: no VS Code profile exists and None is refused for proxy apps


def test_doctor_without_applied_adopters_is_unchanged(box):
    out: list = []
    wiring_doctor.run({"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                       "codex_config": str(box.codex)}, environ={}, http=lambda url: 200, runtime_factory=lambda env: None,
                      bundle_probe=lambda rt: True, out=out.append)
    assert all(not r["id"].startswith("adopter:") for r in json.loads(out[-1])["rows"])


def test_found_lines_names_the_frameworks_in_the_environment(box):
    o = adopters.Options.default(project_dir=box.project, home=box.root / "home")
    facts = adopters.gather_facts(o, which=lambda b: None, has_module=lambda m: m in ("crewai", "openai"), wsl=False)
    line = adopters.found_lines(o, facts)[0]
    assert "crewai" in line and "openai-sdk" in line and "aq adopt apply" in line
    none = adopters.gather_facts(o, which=lambda b: None, has_module=lambda m: False, wsl=False)
    assert adopters.found_lines(o, none) == []


# ---------------------------------------------------------------- editors (Slice 9)

def _vscode_file(box):
    return adopters.editor_dirs(box.root / "home")["vscode"] / adopters.VSCODE_MODELS_FILE


def _vscode_args(box, command, *ids, **kw):
    return _args(box, command, *ids, vscode_models=str(_vscode_file(box)), **kw)


@pytest.mark.parametrize("os_name,tail", [("win32", "AppData/Roaming/Code/User"), ("darwin", "Library/Application Support/Code/User"),
                                          ("linux", ".config/Code/User")])
def test_editor_settings_dirs_come_from_the_core_table_per_os(tmp_path, os_name, tail):
    d = adopters.editor_dirs(tmp_path, os_name)
    assert d["vscode"].as_posix() == (tmp_path.as_posix() + "/" + tail)
    assert d["cursor"].as_posix() == (tmp_path.as_posix() + "/" + tail.replace("Code", "Cursor"))


@pytest.mark.parametrize("content,word", [(b'// mine\n[]\n', "comments"), (b'{"a": 1}', "list"), (b"[not json", "valid JSON")])
def test_vscode_skips_a_file_it_cannot_edit_losslessly_and_writes_nothing(box, content, word):
    f = _vscode_file(box)
    f.parent.mkdir(parents=True)
    f.write_bytes(content)
    rc, text = _run(_vscode_args(box, "apply", "vscode", yes=True), client=FakeClient())
    assert rc == 1 and "skipped" in text and word in text
    assert f.read_bytes() == content and not (box.project / ".cc" / "adopters.json").exists()


def test_vscode_skips_a_locked_file(box):
    import os, stat
    f = _vscode_file(box)
    f.parent.mkdir(parents=True)
    f.write_bytes(b"[]\n")
    os.chmod(f, stat.S_IREAD)
    try:
        rc, text = _run(_vscode_args(box, "apply", "vscode", yes=True), client=FakeClient())
        assert rc == 1 and "skipped" in text and "read-only" in text
        assert f.read_bytes() == b"[]\n"
    finally:
        os.chmod(f, stat.S_IWRITE | stat.S_IREAD)


def test_vscode_apply_diff_backup_undo_and_doctor(box):
    f = _vscode_file(box)
    f.parent.mkdir(parents=True)
    before = b'[\r\n  {"name": "mine", "vendor": "customendpoint", "apiKey": "k", "models": []}\r\n]\r\n'
    f.write_bytes(before)
    rc, text = _run(_vscode_args(box, "apply", "vscode"))  # no --yes: diff only
    assert rc == 0 and "nothing written" in text and "AgentQila proxy" in text and TOKEN not in text
    assert f.read_bytes() == before
    rc, text = _run(_vscode_args(box, "apply", "vscode", yes=True), client=FakeClient())
    assert rc == 0 and TOKEN not in text and "backup and manifest" in text
    new = f.read_bytes()
    assert b"\r\n" in new and TOKEN.encode() in new and b'"mine"' in new
    out: list = []
    common = dict(environ={}, http=lambda url: 200, runtime_factory=lambda env: None, bundle_probe=lambda rt: True, out=out.append)
    run_args = {"project_dir": str(box.project), "mode": "proxy", "json": True, "claude_settings": str(box.settings),
                "codex_config": str(box.codex), "vscode_models": str(f)}
    wiring_doctor.run(run_args, **common)
    rows = {r["id"]: r for r in json.loads(out[-1])["rows"]}
    assert rows["adopter:vscode"]["status"] == "ok"
    f.write_bytes(before)  # the user removes it by hand
    out.clear()
    wiring_doctor.run(run_args, **common)
    row = next(r for r in json.loads(out[-1])["rows"] if r["id"] == "adopter:vscode")
    assert row["status"] == "not_routed" and "aq adopt apply vscode" in row["fix"]
    assert _run(_vscode_args(box, "apply", "vscode", yes=True), client=FakeClient())[0] == 0
    assert _run(_vscode_args(box, "undo", "vscode"))[0] == 0
    assert f.read_bytes() == before


def test_cursor_is_queued_with_the_documented_reason(box):
    rc, text = _run(_args(box, "plan", "cursor"))
    assert rc == 1 and "queued" in text and "settings UI" in text
