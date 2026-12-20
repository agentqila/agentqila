"""Admin Setup API (Task 5.1): GET/PUT /api/setup/mode, preset plan + apply, adopters with host state, config export.

Every write goes through the instance-settings registry (the same function PUT /api/settings/instance/{name} uses), so a
change from here, from that route or from the CLI is the same stored row and the same audit entry. Rust owns the choices."""
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from test_instance_settings_api import FakeDB, _changes, _client, env  # noqa: E402,F401  (env is a fixture)

from context_compiler import adopters, instance_settings as IS
from context_compiler.dashboard import setup_api  # noqa: E402


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The 'host' the dashboard reports on: an empty project and an empty home, nothing detected."""
    o = adopters.Options.default(project_dir=tmp_path / "proj", home=tmp_path / "home")
    (tmp_path / "proj").mkdir()
    monkeypatch.setattr(setup_api, "host_options", lambda: o)
    real = adopters.gather_facts  # a stranger's machine: no binary on PATH, no module importable
    monkeypatch.setattr(adopters, "gather_facts", lambda opts, **k: real(opts, which=lambda n: None, has_module=lambda m: False, wsl=False))
    return o


def test_get_mode_lists_the_rust_choices(env, host):
    c = _client(env)
    r = c.get("/api/setup/mode")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["choices"] == IS.defs()["CC_DEPLOYMENT_MODE"]["options"] == ["proxy", "embedded", "hybrid"]
    assert (d["mode"], d["source"], d["locked"]) == ("proxy", "default", False)


def test_put_mode_stores_audits_and_the_settings_route_agrees(env, host):
    c = _client(env)
    r = c.put("/api/setup/mode", json={"mode": "hybrid"})
    assert r.status_code == 200, r.text
    assert (r.json()["mode"], r.json()["source"]) == ("hybrid", "ui")
    assert r.json()["pending_restart"] is True  # the registry says a restart applies it
    item = {i["name"]: i for i in c.get("/api/settings/instance").json()["items"]}["CC_DEPLOYMENT_MODE"]
    assert (item["value"], item["source"]) == ("hybrid", "ui")
    assert len(_changes(c)) == 1 and _changes(c)[0]["resource_id"] == "CC_DEPLOYMENT_MODE"


@pytest.mark.parametrize("bad", ["", "cloud", "PROXY ", None, 3, ["proxy"]])
def test_mode_outside_the_rust_choices_is_422_and_stores_nothing(env, host, bad):
    c = _client(env)
    r = c.put("/api/setup/mode", json={"mode": bad})
    assert r.status_code == 422, r.text
    assert c.db.store == {} and _changes(c) == []


def test_put_mode_needs_the_mode_key_and_a_small_body(env, host):
    c = _client(env)
    assert c.put("/api/setup/mode", json={"value": "proxy"}).status_code == 400
    assert c.put("/api/setup/mode", json=["proxy"]).status_code == 400


def test_env_var_is_the_default_and_a_saved_value_wins(env, host):
    env.setenv("CC_DEPLOYMENT_MODE", "embedded")  # the registry role: environment = default, the dashboard value wins
    c = _client(env)
    assert (c.get("/api/setup/mode").json()["mode"], c.get("/api/setup/mode").json()["source"]) == ("embedded", "env var")
    r = c.put("/api/setup/mode", json={"mode": "proxy"})
    assert r.status_code == 200 and r.json()["mode"] == "proxy" and r.json()["source"] == "ui"


def test_every_setup_route_is_admin_only(env, host):
    for role in ("viewer", "operator"):
        c = _client(env, role=role)
        for method, path, body in (("GET", "/api/setup/mode", None), ("PUT", "/api/setup/mode", {"mode": "proxy"}),
                                   ("GET", "/api/setup/preset", None), ("POST", "/api/setup/preset", {"preset": "solo"}),
                                   ("GET", "/api/setup/adopters", None), ("GET", "/api/setup/export", None)):
            r = c.request(method, path, json=body)
            assert r.status_code == 403, (role, method, path, r.status_code)
    assert _client(env, role="viewer").db.store == {}


def test_export_shows_the_change_as_env_lines(env, host):
    c = _client(env)
    before = c.get("/api/setup/export").json()
    assert "CC_DEPLOYMENT_MODE=proxy" in before["lines"]
    c.put("/api/setup/mode", json={"mode": "embedded"})
    after = c.get("/api/setup/export").json()
    assert "CC_DEPLOYMENT_MODE=embedded" in after["lines"] and after["text"].endswith("\n")
    assert after["lines"] != before["lines"]


def test_preset_choices_come_from_rust_and_unknown_is_422(env, host):
    from context_compiler import quickstart
    c = _client(env)
    d = c.get("/api/setup/preset").json()
    assert d["choices"] == quickstart.preset_choices() and d["default"] == quickstart.default_preset()
    from context_compiler import _core
    assert [p["id"] for p in d["presets"]] == [p["id"] for p in _core.onboarding_presets()]  # the Rust table, not a copy
    assert {p["id"]: p["refusal"] is not None for p in d["presets"]} == {"solo": False, "team": True, "org": True, "regulated": True}
    r = c.post("/api/setup/preset", json={"preset": "wild-west"})
    assert r.status_code == 422 and r.json()["choices"] == quickstart.preset_choices()


def test_preset_plan_writes_nothing_and_apply_matches_the_plan(env, host):
    c = _client(env)
    c.put("/api/setup/mode", json={"mode": "embedded"})
    n0 = len(_changes(c))
    plan = c.post("/api/setup/preset", json={"preset": "solo"}).json()
    assert plan["applied"] is False and len(_changes(c)) == n0
    diff = {x["name"]: x for x in plan["changes"]}
    assert (diff["CC_DEPLOYMENT_MODE"]["from"], diff["CC_DEPLOYMENT_MODE"]["to"]) == ("embedded", "proxy")
    done = c.post("/api/setup/preset", json={"preset": "solo", "apply": True}).json()
    assert done["applied"] is True and done["changes"] == plan["changes"]
    assert c.get("/api/setup/mode").json()["mode"] == "proxy"


def test_setup_plan_equals_the_cli_plan_and_shared_presets_refuse_loopback(env, host):
    from context_compiler import _core
    c = _client(env)
    plan = c.post("/api/setup/preset", json={"preset": "regulated"}).json()
    items = c.get("/api/settings/instance").json()["items"]
    cli = _core.onboarding_preset_diff("regulated", [(i["name"], str(i["value"])) for i in items if i["value"] not in (None, "")])
    assert [(x["name"], x["from"], x["to"]) for x in plan["changes"]] == [(x["name"], x["from"], x["to"]) for x in cli]
    assert "CC_EGRESS_STRICT" in {x["name"] for x in plan["changes"]} and plan["refusal"]
    r = c.post("/api/setup/preset", json={"preset": "regulated", "apply": True})
    assert r.status_code == 422 and r.json()["reason"] == "refused" and _changes(c) == []
    assert c.post("/api/setup/preset", json={"preset": "enterprise-alias-none"}).status_code == 422


def test_shared_preset_applies_when_the_install_is_not_loopback(env, host):
    env.setenv("CC_DASHBOARD_PUBLIC_URL", "https://aq.example.com")
    c = _client(env)
    done = c.post("/api/setup/preset", json={"preset": "team", "apply": True})
    assert done.status_code == 200, done.text
    assert done.json()["refusal"] is None and c.get("/api/setup/mode").json()["mode"] == "hybrid"


def test_adopters_list_is_the_rust_registry_with_host_state(env, host):
    c = _client(env)
    d = c.get("/api/setup/adopters").json()
    assert [a["id"] for a in d["adopters"]] == list(adopters.ids())
    cc = next(a for a in d["adopters"] if a["id"] == "claude-code")
    assert cc["modes"] == ["proxy", "hybrid"] and cc["installed"] is False and cc["applied"] is False and cc["verified"] is None
    assert d["modes"] == list(adopters.modes())


def test_adopter_actions_are_commands_not_dashboard_writes(env, host):
    c = _client(env)
    d = c.get("/api/setup/adopters", params={"mode": "hybrid"}).json()
    cc = next(a for a in d["adopters"] if a["id"] == "claude-code")
    assert cc["command"] == "aq adopt apply claude-code --mode hybrid --yes"
    assert cc["diff_command"] == "aq adopt plan claude-code --mode hybrid"
    assert not (host.claude_settings).exists()  # nothing written by the dashboard
    assert c.get("/api/setup/adopters", params={"mode": "cloud"}).status_code == 422


def test_adopter_state_reflects_applied_and_verified(env, host):
    (host.project_dir / ".cc").mkdir()
    (host.project_dir / ".cc" / "adopters.json").write_text(json.dumps({"applied": {"claude-code": {"mode": "proxy"}}}), encoding="utf-8")
    c = _client(env)
    cc = next(a for a in c.get("/api/setup/adopters").json()["adopters"] if a["id"] == "claude-code")
    assert cc["applied"] is True and cc["verified"] in ("routed", "not_routed", "not_installed", "not_applied")


def test_shared_install_does_not_read_the_servers_files(env, host, monkeypatch):
    c = _client(env)
    c.app.state.install_mode = "shared"
    monkeypatch.setattr(setup_api, "host_options", lambda: (_ for _ in ()).throw(AssertionError("read the server host")))
    d = c.get("/api/setup/adopters").json()
    assert d["host_state"] == "not_reported"
    assert all(a["installed"] is None and a["applied"] is None for a in d["adopters"])
    assert all(a["command"].startswith("aq adopt apply ") for a in d["adopters"] if a["status"] != "queued" and "proxy" in a["modes"])


def test_no_secret_in_any_response(env, host):
    secret = "sk-ant-api03-ZEBRAQUOKKA9876543210xyzab12"
    env.setenv("ANTHROPIC_API_KEY", secret)
    env.setenv("CC_PROXY_TOKEN", "ccwt_PELICANpelican0123456789")
    (host.project_dir / ".env").write_text("OPENAI_API_KEY=sk-LEMUR123456789\nCC_CLIENT_SECRET=hunter2zebra\n", encoding="utf-8")
    c = _client(env)
    bodies = [c.get(p).text for p in ("/api/setup/mode", "/api/setup/preset", "/api/setup/adopters", "/api/setup/export")]
    bodies.append(c.post("/api/setup/preset", json={"preset": "solo", "apply": True}).text)
    for b in bodies:
        for s in (secret, "ccwt_PELICAN", "sk-LEMUR", "hunter2zebra", "CC_ENCRYPTION_KEY"):
            assert s not in b


def test_same_diff_from_cli_route_and_setup_route(env, host):
    """The generic settings route (what the CLI calls) and the Setup route store the same row."""
    a, b = _client(env), _client(env)
    a.put("/api/settings/instance/CC_DEPLOYMENT_MODE", json={"value": "hybrid"})
    b.put("/api/setup/mode", json={"mode": "hybrid"})
    assert a.db.store["CC_DEPLOYMENT_MODE"][0] == b.db.store["CC_DEPLOYMENT_MODE"][0] == "hybrid"
    assert a.get("/api/setup/export").json()["lines"] == b.get("/api/setup/export").json()["lines"]
