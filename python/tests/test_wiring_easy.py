"""cc init on a real person's machine: idempotent re-runs, conflicting settings, missing directories, a BOM, WSL, an undo after
manual edits, no terminal. No network; a fake dashboard client; temp dirs only."""
import json

import pytest

from context_compiler import wiring
from test_wiring import DET_BOTH, SECRET, TOKEN, FakeClient, _core_ready, opts, world  # noqa: F401 - the fixture is shared

pytestmark = pytest.mark.skipif(not _core_ready(), reason="the native core lacks autowire_plan (rebuild it)")


def _args(world, **kw):
    proj, cs, cx = world
    base = dict(project_dir=str(proj), claude_settings=str(cs), codex_config=str(cx), mode="hybrid", workspace="ws1", application="a",
                dashboard=None, yes=True, dry_run=False, force=False, rotate=False, undo=False)
    base.update(kw)
    return type("A", (), base)()


class WithWorkspaces(FakeClient):
    def __init__(self, rows):
        super().__init__()
        self.rows = rows

    def workspaces(self):
        return self.rows


def test_a_second_init_mints_nothing_and_writes_nothing(world):
    proj, cs, cx = world
    fc = FakeClient()
    first = wiring.apply(wiring.plan(opts(world, mode="hybrid"), DET_BOTH), fc, lambda *_: None)
    assert first is not None and [c[0] for c in fc.calls] == ["app", "cred", "token"]
    before = {p: p.read_bytes() for p in (proj / ".env", cs, cx)}
    backups = sorted((proj / ".cc" / "backups").iterdir())
    again = []
    assert wiring.apply(wiring.plan(opts(world, mode="hybrid"), DET_BOTH), fc, again.append) is None
    assert [c[0] for c in fc.calls] == ["app", "cred", "token"]  # nothing minted the second time
    assert {p: p.read_bytes() for p in before} == before and sorted((proj / ".cc" / "backups").iterdir()) == backups
    assert again == []
    out = []
    assert wiring.run_init(_args(world, application="myapp"), client=fc, out=out.append, env={"CC_ADMIN_TOKEN": "b"}) == 0
    assert any("already wired" in x for x in out)


def test_rotate_mints_new_credentials(world):
    fc = FakeClient()
    wiring.apply(wiring.plan(opts(world, mode="embedded"), DET_BOTH), fc, lambda *_: None)
    wiring.apply(wiring.plan(opts(world, mode="embedded"), DET_BOTH), fc, lambda *_: None, rotate=True)
    assert [c[0] for c in fc.calls].count("cred") == 2


def test_a_different_application_gets_its_own_credentials_not_the_old_ones(world):
    proj, cs, cx = world
    fc = FakeClient()
    wiring.apply(wiring.plan(opts(world, mode="embedded"), DET_BOTH), fc, lambda *_: None)
    o = wiring.InitOptions(project_dir=proj, claude_settings=cs, codex_config=cx, workspace="ws1", application="other-app",
                           dashboard="http://127.0.0.1:8741", mode="embedded")
    assert wiring.apply(wiring.plan(o, DET_BOTH), fc, lambda *_: None) is not None
    assert [c[0] for c in fc.calls].count("cred") == 2


def test_a_conflicting_base_url_is_listed_refused_under_yes_and_replaced_with_force(world):
    proj, cs, cx = world
    cs.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.corp.example/anthropic", "KEEP": "1"}}))
    # Codex: the plan selects its own provider, so a provider the user selected is what it replaces
    cx.write_text('model_provider = "corpgw"\n')
    p = wiring.plan(opts(world, mode="proxy"), DET_BOTH)
    found = wiring.conflicts(p)
    assert {(k, cur) for _, k, cur in found} == {("ANTHROPIC_BASE_URL", "https://gateway.corp.example/anthropic"),
                                                 ("model_provider", "corpgw")}
    out = []
    assert wiring.run_init(_args(world, mode="proxy"), client=FakeClient(), out=out.append, env={"CC_ADMIN_TOKEN": "b"}) == 1
    assert any("CONFLICT" in x for x in out) and "--force" in out[-1] and "Nothing was written" in out[-1]
    assert json.loads(cs.read_text())["env"]["ANTHROPIC_BASE_URL"].startswith("https://gateway")  # untouched
    assert not (proj / ".cc").exists()
    assert wiring.run_init(_args(world, mode="proxy", force=True), client=FakeClient(), out=lambda *_: None,
                           env={"CC_ADMIN_TOKEN": "b"}) == 0
    assert json.loads(cs.read_text())["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8760"
    assert json.loads(cs.read_text())["env"]["KEEP"] == "1"


def test_the_interactive_question_says_it_replaces_conflicting_settings(world):
    proj, cs, cx = world
    cs.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.corp.example"}}))
    asked = []
    out = []
    rc = wiring.run_init(_args(world, mode="proxy", yes=False), client=FakeClient(), ask=lambda q: asked.append(q) or "n", out=out.append,
                         env={"CC_ADMIN_TOKEN": "b"})
    assert rc == 1 and "REPLACES" in asked[0] and not (proj / ".cc").exists()


def test_other_custom_headers_are_kept_and_ours_is_replaced_not_duplicated(world):
    proj, cs, cx = world
    cs.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Team: platform\nx-cc-token: ccwt_old"}}))
    wiring.apply(wiring.plan(opts(world, mode="proxy"), DET_BOTH), FakeClient(), lambda *_: None)
    headers = json.loads(cs.read_text())["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    assert headers == ["X-Team: platform", "X-CC-Token: " + TOKEN]


def test_missing_config_directories_are_created_and_a_bom_and_crlf_are_survived(world, tmp_path):
    proj, cs, cx = world
    nested_cs = tmp_path / "no" / "such" / ".claude" / "settings.json"
    nested_cx = tmp_path / "no" / "such" / ".codex" / "config.toml"
    o = wiring.InitOptions(project_dir=proj, claude_settings=nested_cs, codex_config=nested_cx, workspace="ws1", application="a",
                           dashboard="http://127.0.0.1:8741", mode="proxy")
    wiring.apply(wiring.plan(o, DET_BOTH), FakeClient(), lambda *_: None)
    assert json.loads(nested_cs.read_text())["env"]["ANTHROPIC_BASE_URL"] and nested_cx.read_text().startswith('model_provider = "agentqila"')
    bom = tmp_path / "bom.json"
    bom.write_bytes(b'\xef\xbb\xbf{\r\n  "theme": "dark"\r\n}\r\n')
    o2 = wiring.InitOptions(project_dir=proj, claude_settings=bom, codex_config=nested_cx, workspace="ws1", application="a",
                            dashboard="http://127.0.0.1:8741", mode="proxy", proxy_url="http://127.0.0.1:9999")
    wiring.apply(wiring.plan(o2, DET_BOTH), FakeClient(), lambda *_: None)
    raw = bom.read_bytes()
    assert json.loads(raw.decode("utf-8"))["theme"] == "dark" and b"\r\n" in raw and b"9999" in raw


def test_a_settings_file_that_is_not_json_is_left_alone(world):
    proj, cs, cx = world
    cs.write_text("// my comments\n{ not json")
    out = []
    rc = wiring.run_init(_args(world, mode="proxy"), client=FakeClient(), out=out.append, env={"CC_ADMIN_TOKEN": "b"})
    assert rc == 1 and cs.read_text() == "// my comments\n{ not json" and "not valid JSON" in out[-1]


def test_undo_refuses_files_you_edited_since_and_force_restores_them(world):
    proj, cs, cx = world
    original = b'{"theme": "dark"}'
    cs.write_bytes(original)
    wiring.apply(wiring.plan(opts(world, mode="hybrid"), DET_BOTH), FakeClient(), lambda *_: None)
    edited = json.loads(cs.read_text())
    edited["theme"] = "light"  # you changed Claude Code's settings after cc init
    cs.write_text(json.dumps(edited))
    out = []
    assert wiring.run_init(_args(world, undo=True, yes=False), client=FakeClient(), out=out.append) == 1
    assert str(cs) in out[-1] and "left alone" in out[-1] and "--force" in out[-1]
    assert (proj / ".env").exists() and json.loads(cs.read_text())["theme"] == "light"  # nothing at all was undone
    assert wiring.run_init(_args(world, undo=True, force=True), client=FakeClient(), out=out.append) == 0
    assert cs.read_bytes() == original and not (proj / ".env").exists()


def test_dry_run_touches_neither_the_dashboard_nor_the_disk(world):
    proj, cs, cx = world

    class Boom(FakeClient):
        def __getattribute__(self, name):
            if name in ("login", "use_token", "ensure_application", "issue_credentials", "mint_proxy_token", "workspaces"):
                raise AssertionError("dry run called the dashboard: " + name)
            return super().__getattribute__(name)

    out = []
    assert wiring.run_init(_args(world, dry_run=True, workspace=""), client=Boom(), out=out.append, env={}) == 1  # needs a workspace, says so
    assert "workspace" in out[-1]
    out.clear()
    assert wiring.run_init(_args(world, dry_run=True), client=Boom(), out=out.append, env={}) == 0
    assert not (proj / ".env").exists() and not (proj / ".cc").exists() and out[-1] == "dry run: nothing written"


def test_the_only_workspace_is_found_by_asking_the_dashboard(world):
    proj, cs, cx = world
    fc = WithWorkspaces([{"id": "ws_only", "name": "Local"}])
    assert wiring.run_init(_args(world, workspace="", mode="embedded"), client=fc, out=lambda *_: None, env={"CC_ADMIN_TOKEN": "b"}) == 0
    assert "CC_WORKSPACE=ws_only" in (proj / ".env").read_text()
    several = WithWorkspaces([{"id": "ws_a", "name": "A"}, {"id": "ws_b", "name": "B"}])
    out = []
    assert wiring.run_init(_args(world, workspace="", mode="embedded", project_dir=str(proj / "x")), client=several, out=out.append,
                           env={"CC_ADMIN_TOKEN": "b"}) == 1
    assert "several workspaces" in out[-1] and "ws_a" in out[-1]


def test_no_terminal_and_no_yes_is_a_clear_refusal_not_a_traceback(world):
    proj, cs, cx = world

    def no_tty(_):
        raise EOFError

    out = []
    assert wiring.run_init(_args(world, yes=False), client=FakeClient(), ask=no_tty, out=out.append, env={"CC_ADMIN_TOKEN": "b"}) == 1
    assert "--yes" in out[-1] and not (proj / ".env").exists()


def test_the_loopback_dashboard_gets_the_plain_http_switch_from_the_core(world):
    p = wiring.plan(opts(world, mode="embedded"), DET_BOTH)
    assert {"key": "CC_RUNTIME_ALLOW_LOOPBACK_HTTP", "value": "1"} in p.core["dotenv"]
    remote = wiring.InitOptions(project_dir=world[0], claude_settings=world[1], codex_config=world[2], workspace="ws1",
                                dashboard="https://cc.example.com", mode="embedded")
    assert all(e["key"] != "CC_RUNTIME_ALLOW_LOOPBACK_HTTP" for e in wiring.plan(remote, DET_BOTH).core["dotenv"])


def test_wsl_is_detected_and_the_core_says_what_it_means(world):
    assert wiring.is_wsl({}, "5.15.90.1-microsoft-standard-WSL2") and wiring.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, "6.1")
    assert not wiring.is_wsl({}, "10.0.26200")
    p = wiring.plan(opts(world, mode="embedded"), {**DET_BOTH, "wsl": True})
    assert "wsl_loopback" in p.core["notes"] and "WSL" in wiring.render_diff(p)
    assert "wsl_loopback" not in wiring.plan(opts(world, mode="embedded"), DET_BOTH).core["notes"]


def test_a_git_repository_that_does_not_ignore_env_is_warned(world):
    proj, cs, cx = world
    (proj / ".git").mkdir()
    assert ".gitignore" in wiring.gitignore_note(proj)
    (proj / ".gitignore").write_text("node_modules\n.env\n")
    assert wiring.gitignore_note(proj) is None


def test_the_secret_never_reaches_the_conflict_or_note_lines(world, capfd):
    proj, cs, cx = world
    (proj / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-real-key-123\n")
    out = []
    wiring.run_init(_args(world, mode="proxy", yes=True), client=FakeClient(), out=out.append, env={"CC_ADMIN_TOKEN": "b"})
    cap = capfd.readouterr()
    assert "sk-ant-real-key-123" not in "\n".join(out) + cap.out + cap.err and SECRET not in "\n".join(out)


def test_an_application_wired_as_embedded_is_widened_not_duplicated_when_the_proxy_is_added():
    seen = []

    def tr(method, url, headers, body):
        seen.append((method, url.split("8741")[1], json.loads(body) if body else None))
        if method == "GET":
            return 200, {"applications": [{"application_id": "app_1", "name": "myapp", "integration_mode": "embedded", "version": 4}]}
        return 200, {"application_id": "app_1", "name": "myapp", "integration_mode": "both", "version": 5}

    c = wiring.DashboardClient("http://127.0.0.1:8741", tr, token="t")
    assert c.ensure_application("ws1", "myapp", "both", "claude_code")["integration_mode"] == "both"
    assert seen[-1] == ("PATCH", "/api/w/ws1/applications/app_1", {"expected_version": 4, "integration_mode": "both"})
    seen.clear()
    assert c.ensure_application("ws1", "myapp", "embedded")["application_id"] == "app_1"  # already covers it: no write
    assert [m for m, _, _ in seen] == ["GET"]
