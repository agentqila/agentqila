"""cc init: detection, mode choice, diff, backup/undo. No network; a fake dashboard client; temp dirs only."""
import json
from pathlib import Path

import pytest

from context_compiler import embedded_core, wiring

SECRET = "s3cr3t-VALUE-never-printed"
TOKEN = "ccwt_abcdef0123456789tokenvalue"


def _core_ready():
    try:
        r = embedded_core.handle("application_config", action="autowire_plan", input={})
    except Exception:  # noqa: BLE001
        return False
    return r.get("error") != "unknown_action"


pytestmark = pytest.mark.skipif(not _core_ready(), reason="the native core lacks autowire_plan (rebuild it)")


class FakeClient:
    def __init__(self):
        self.calls = []

    def use_token(self, bearer):
        pass

    def login(self, user, password):
        pass

    def ensure_application(self, workspace, name, integration_mode, client_profile=None):
        self.calls.append(("app", workspace, name, integration_mode))
        return {"application_id": "app_1", "name": name}

    def issue_credentials(self, workspace, app_id):
        self.calls.append(("cred", app_id))
        return {"client_id": "cid_1", "client_secret": SECRET}

    def mint_proxy_token(self, workspace, app_id):
        self.calls.append(("token", app_id))
        return {"token": TOKEN, "token_id": "t1", "prefix": "ccwt_abcd", "expires_at": None}


@pytest.fixture
def world(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    return proj, home / "settings.json", home / "config.toml"


def opts(world, **kw):
    proj, cs, cx = world
    return wiring.InitOptions(project_dir=proj, claude_settings=cs, codex_config=cx, workspace="ws1", application="myapp",
                              dashboard="http://127.0.0.1:8741", **kw)


DET_BOTH = {"claude_code": True, "codex": True, "python_sdks": ["openai", "anthropic"], "python_project": True}


def test_detect_files_path_and_modules(world):
    proj, cs, cx = world
    none = wiring.detect(proj, cs, cx, which=lambda n: None, has_module=lambda n: False)
    assert not none["claude_code"] and not none["codex"] and not none["python_project"]
    cs.write_text("{}")
    (proj / "pyproject.toml").write_text("")
    d = wiring.detect(proj, cs, cx, which=lambda n: "/bin/codex" if n == "codex" else None,
                      has_module=lambda n: n == "openai")
    assert d["claude_code"] and d["codex"] and d["python_project"] and "openai" in d["python_sdks"]


def test_mode_choice_and_flag_wins():
    c = wiring.choose_mode
    assert c({"claude_code": True, "python_project": True}) == "hybrid"
    assert c({"codex": True}) == "proxy"
    assert c({"python_project": True}) == "embedded"
    assert c({}) == "embedded"
    assert c({"claude_code": True, "python_project": True}, "embedded") == "embedded"
    with pytest.raises(wiring.WiringError):
        c({}, "bogus")


def test_plan_comes_from_the_rust_core_and_marks_secret(world):
    p = wiring.plan(opts(world, mode="embedded"), DET_BOTH)
    sec = {e["key"]: e for e in p.core["dotenv"]}
    assert sec["CC_CLIENT_SECRET"]["secret"] is True and sec["CC_URL"]["value"] == "http://127.0.0.1:8741"
    assert p.core["client_edits"] == []


def test_diff_masks_secrets_and_lists_files(world):
    proj, cs, cx = world
    cs.write_text(json.dumps({"theme": "dark", "env": {"KEEP": "1"}}))
    cx.write_text('model = "x"\n\n[tools]\na = 1\n')
    (proj / ".env").write_text("FOO=bar\nCC_URL=old\n")
    p = wiring.plan(opts(world, mode="hybrid"), DET_BOTH)
    d = wiring.render_diff(p)
    assert wiring.MASK in d and SECRET not in d and TOKEN not in d
    assert "[model_providers.agentqila]" in d and "ANTHROPIC_BASE_URL" in d and "-CC_URL=old" in d
    assert "FOO=bar" in d  # unchanged lines stay


def test_declined_writes_nothing(world):
    proj, cs, cx = world
    out = []
    args = type("A", (), {"project_dir": str(proj), "claude_settings": str(cs), "codex_config": str(cx), "mode": "hybrid",
                          "workspace": "ws1", "application": "a", "dashboard": None, "yes": False, "dry_run": False})()
    fc = FakeClient()
    code = wiring.run_init(args, client=fc, ask=lambda _: "n", out=out.append, env={"CC_ADMIN_TOKEN": "x"})
    assert code == 1 and fc.calls == [] and not (proj / ".env").exists() and not (proj / ".cc").exists()


def test_dry_run_writes_nothing(world):
    proj, cs, cx = world
    out = []
    args = type("A", (), {"project_dir": str(proj), "claude_settings": str(cs), "codex_config": str(cx), "mode": "embedded",
                          "workspace": "ws1", "application": "a", "dashboard": None, "yes": True, "dry_run": True})()
    assert wiring.run_init(args, client=FakeClient(), out=out.append, env={}) == 0
    assert not (proj / ".env").exists() and not (proj / ".cc").exists()


def test_hybrid_mints_both_for_one_application_and_undo_restores_bytes(world, capsys):
    proj, cs, cx = world
    cs_bytes = b'{\r\n  "theme": "dark",\r\n  "env": {"KEEP": "1"}\r\n}'
    cx_bytes = b'model = "x"\r\n\r\n[tools]\r\na = 1\r\n'
    env_bytes = b"FOO=bar\nCC_URL=old\n"
    cs.write_bytes(cs_bytes)
    cx.write_bytes(cx_bytes)
    (proj / ".env").write_bytes(env_bytes)
    out = []
    fc = FakeClient()
    p = wiring.plan(opts(world, mode="hybrid"), DET_BOTH)
    mp = wiring.apply(p, fc, out.append)
    kinds = [c[0] for c in fc.calls]
    assert kinds == ["app", "cred", "token"] and {c[1] for c in fc.calls[1:]} == {"app_1"} and fc.calls[0][3] == "both"
    s = json.loads(cs.read_text())
    assert s["theme"] == "dark" and s["env"]["KEEP"] == "1" and s["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8760"
    assert s["env"]["ANTHROPIC_CUSTOM_HEADERS"] == "X-CC-Token: " + TOKEN
    toml = cx.read_text()
    # Codex: a custom provider carrying the token (the top-level openai_base_url used the Responses WebSocket: refused)
    assert "openai_base_url" not in toml and 'model = "x"' in toml
    assert toml.index('model_provider = "agentqila"') < toml.index("[tools]") < toml.index("[model_providers.agentqila]")
    assert wiring.codex_proxy(cx) == ("http://127.0.0.1:8760/v1", TOKEN)
    env = (proj / ".env").read_text()
    assert "FOO=bar" in env and "CC_URL=old" not in env and f"CC_CLIENT_SECRET={SECRET}" in env
    # the embedded application keeps the provider's own URL; only the clients go through the proxy
    assert "CC_PROXY_TOKEN" not in env and "BASE_URL" not in env
    init = json.loads((proj / ".cc" / "init.json").read_text())
    assert init["mode"] == "hybrid" and SECRET not in json.dumps(init) and TOKEN not in json.dumps(init)
    assert SECRET not in "".join(out) and TOKEN not in "".join(out)
    m = json.loads(mp.read_text())
    assert str(proj / ".cc" / "init.json") in m["created"] and len(m["modified"]) == 3
    wiring.undo(proj, out.append)
    assert cs.read_bytes() == cs_bytes and cx.read_bytes() == cx_bytes and (proj / ".env").read_bytes() == env_bytes
    assert not (proj / ".cc" / "init.json").exists()
    assert json.loads(mp.read_text())["undone"] is True
    with pytest.raises(wiring.WiringError):
        wiring.undo(proj, out.append)


def test_undo_removes_created_files(world):
    proj, cs, cx = world
    fc = FakeClient()
    wiring.apply(wiring.plan(opts(world, mode="embedded"), DET_BOTH), fc, lambda *_: None)
    assert [c[0] for c in fc.calls] == ["app", "cred"] and (proj / ".env").exists()
    wiring.undo(proj, lambda *_: None)
    assert not (proj / ".env").exists() and not cs.exists() and not cx.exists()


def test_proxy_mints_only_a_token(world):
    fc = FakeClient()
    wiring.apply(wiring.plan(opts(world, mode="proxy"), {**DET_BOTH, "python_sdks": []}), fc, lambda *_: None)
    assert [c[0] for c in fc.calls] == ["app", "token"] and fc.calls[0][3] == "proxy"


def test_secrets_absent_from_run_output(world, capfd):
    proj, cs, cx = world
    out = []
    args = type("A", (), {"project_dir": str(proj), "claude_settings": str(cs), "codex_config": str(cx), "mode": "hybrid",
                          "workspace": "ws1", "application": "a", "dashboard": None, "yes": True, "dry_run": False})()
    assert wiring.run_init(args, client=FakeClient(), out=out.append, env={"CC_ADMIN_TOKEN": "bearer"}) == 0
    cap = capfd.readouterr()
    for blob in ("\n".join(out), cap.out, cap.err):
        assert SECRET not in blob and TOKEN not in blob and "bearer" not in blob


def test_dashboard_failure_is_soft_and_writes_nothing(world):
    proj, cs, cx = world

    class Down(FakeClient):
        def ensure_application(self, *a, **k):
            raise wiring.DashboardUnreachable("the dashboard did not answer")

    out = []
    args = type("A", (), {"project_dir": str(proj), "claude_settings": str(cs), "codex_config": str(cx), "mode": "embedded",
                          "workspace": "ws1", "application": "a", "dashboard": None, "yes": True, "dry_run": False})()
    assert wiring.run_init(args, client=Down(), out=out.append, env={"CC_ADMIN_TOKEN": "b"}) == 1
    assert not (proj / ".env").exists() and not (proj / ".cc").exists() and "Nothing was written" in out[-1]


def test_dashboard_client_shapes():
    seen = []

    def tr(method, url, headers, body):
        seen.append((method, url, headers.get("Authorization"), headers.get("X-CC-Workspace"), body))
        if url.endswith("/api/auth/login"):
            return 200, {"token": "tok"}
        if method == "GET":
            return 200, {"applications": [{"application_id": "app_9", "name": "x"}]}
        return 201, {"application_id": "app_new", "client_id": "c", "client_secret": "s", "token": "t"}

    c = wiring.DashboardClient("http://h:1/", tr)
    c.login("admin", "pw")
    assert c.ensure_application("w", "x", "both")["application_id"] == "app_9"
    assert c.ensure_application("w", "y", "both", "claude_code")["application_id"] == "app_new"
    assert json.loads(seen[-1][4]) == {"name": "y", "environment": "local", "integration_mode": "both",
                                       "client_profile": "claude_code"}
    assert c.issue_credentials("w", "a")["client_id"] == "c" and c.mint_proxy_token("w", "a")["token"] == "t"
    assert seen[-1][2] == "Bearer tok" and seen[-1][3] == "w" and seen[-1][1].endswith("/applications/a/proxy-token")


def _args(world, **kw):
    proj, cs, cx = world
    base = {"project_dir": str(proj), "claude_settings": str(cs), "codex_config": str(cx), "mode": None, "workspace": None,
            "application": "a", "dashboard": None, "yes": True, "dry_run": True}
    base.update(kw)
    return type("A", (), base)()


def test_init_with_no_stack_and_no_workspace_says_to_run_cc_up_first(world):
    out = []
    assert wiring.run_init(_args(world, mode="embedded"), client=FakeClient(), out=out.append, env={}) == 1
    text = "\n".join(out)
    assert "cc up" in text and "first" in text and "Nothing was written" in text


def test_init_proxy_after_embedded_in_one_project_suggests_hybrid(world):
    proj, _, _ = world
    (proj / ".env").write_text("CC_URL=http://127.0.0.1:8741\nCC_CLIENT_ID=cid_1\nCC_CLIENT_SECRET=x\nCC_WORKSPACE=ws1\n")
    before = (proj / ".env").read_text()
    out = []
    assert wiring.run_init(_args(world, mode="proxy", workspace="ws1"), client=FakeClient(), out=out.append, env={}) == 1
    assert "--hybrid" in "\n".join(out) and "embedded_behind_proxy" in "\n".join(out)
    assert (proj / ".env").read_text() == before
    out2 = []  # --hybrid itself is fine
    assert wiring.run_init(_args(world, mode="hybrid", workspace="ws1"), client=FakeClient(), out=out2.append, env={}) == 0


# ---- the Codex config: a custom provider block, written as a minimal text edit ----

CODEX_EDITS = [(["model_provider"], "agentqila"), (["model_providers", "agentqila", "name"], "AgentQila proxy"),
               (["model_providers", "agentqila", "base_url"], "http://127.0.0.1:8760/v1"),
               (["model_providers", "agentqila", "wire_api"], "responses"),
               (["model_providers", "agentqila", "http_headers", "X-CC-Token"], "tok_1")]


def _codex(text):
    for kp, v in CODEX_EDITS:
        text = wiring.edit_toml_path(text, kp, v)
    return text


def test_codex_provider_block_keeps_every_other_line_and_comment():
    import tomllib
    old = ('# my codex config\nmodel = "gpt-5"  # pinned\n\n[projects."C:/x"]\ntrust_level = "trusted"\n\n'
           '[model_providers.other]\nbase_url = "https://example.com/v1"   # keep\n')
    new = _codex(old)
    for ln in old.splitlines():
        assert ln in new.splitlines(), ln
    data = tomllib.loads(new)
    assert data["model_provider"] == "agentqila" and data["model"] == "gpt-5"
    assert data["model_providers"]["agentqila"] == {"name": "AgentQila proxy", "base_url": "http://127.0.0.1:8760/v1",
                                                    "wire_api": "responses", "http_headers": {"X-CC-Token": "tok_1"}}
    assert data["model_providers"]["other"]["base_url"] == "https://example.com/v1"
    # applying it again changes nothing; an existing block is updated in place, not duplicated
    assert _codex(new) == new
    moved = new.replace("http://127.0.0.1:8760/v1", "http://old:1/v1").replace("tok_1", "tok_0")
    assert _codex(moved) == new
    assert new.count("[model_providers.agentqila]") == 1
    # CRLF is kept
    assert "\r\n" in _codex(old.replace("\n", "\r\n")) and "\n" not in _codex(old.replace("\n", "\r\n")).replace("\r\n", "")


def test_codex_proxy_reads_the_selected_provider_and_never_the_old_key_alone(tmp_path):
    cx = tmp_path / "config.toml"
    cx.write_text(_codex('model = "x"\n'))
    assert wiring.codex_proxy(cx) == ("http://127.0.0.1:8760/v1", "tok_1")
    cx.write_text('openai_base_url = "http://127.0.0.1:8760/v1"\n')
    assert wiring.codex_proxy(cx) == ("http://127.0.0.1:8760/v1", "")  # no token: the proxy answers 401
    cx.write_text("not = [toml")
    assert wiring.codex_proxy(cx) == ("", "")
    assert wiring.codex_proxy(tmp_path / "missing.toml") == ("", "")


def test_codex_diff_masks_the_token(world):
    proj, cs, cx = world
    cx.write_text('model = "x"\n')
    p = wiring.plan(opts(world, mode="proxy"), {"claude_code": False, "codex": True, "python_sdks": [], "python_project": False})
    diff = wiring.render_diff(p)
    assert "[model_providers.agentqila]" in diff and "written on approval" in diff
    wiring.apply(p, FakeClient(), lambda *_: None)
    assert TOKEN in cx.read_text()
    again = wiring.render_diff(wiring.plan(opts(world, mode="proxy"),
                                           {"claude_code": False, "codex": True, "python_sdks": [], "python_project": False}))
    assert TOKEN not in again
