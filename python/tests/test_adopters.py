"""Adopters: detect, plan, apply, verify, undo for every fixture under tests/fixtures/adopters/<id>/ (no framework needs to
be installed: the scenario says which modules, binaries and files exist). Temp dirs only; a fake dashboard client."""
import json
import shutil
from pathlib import Path

import pytest

from context_compiler import adopters, embedded_core

FIXTURES = Path(__file__).parent / "fixtures" / "adopters"


def _core_ready():
    try:
        return embedded_core.handle("application_config", action="adopter_list", input={}).get("ok") is True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _core_ready(), reason="the native core lacks the adopter registry (rebuild it)")


class FakeClient:
    def __init__(self, values):
        self.values, self.calls = values, []

    def ensure_application(self, workspace, name, integration_mode, client_profile=None):
        self.calls.append(("app", workspace, name, integration_mode, client_profile))
        return {"application_id": "app_fixture", "name": name}

    def issue_credentials(self, workspace, app_id):
        self.calls.append(("cred", app_id))
        return {"client_id": self.values["client_id"], "client_secret": self.values["client_secret"]}

    def mint_proxy_token(self, workspace, app_id):
        self.calls.append(("token", app_id))
        return {"token": self.values["proxy_token"]}


def _scenarios():
    return sorted(p.name for p in FIXTURES.iterdir() if (p / "scenario.json").is_file()) if FIXTURES.is_dir() else []


def _files(root: Path) -> dict:
    return {str(p.relative_to(root)).replace("\\", "/"): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class World:
    """A temp home + project seeded from the fixture's before/ tree, and the adopters' options over them."""

    def __init__(self, tmp: Path, fx: Path):
        self.fx, self.sc = fx, json.loads((fx / "scenario.json").read_text(encoding="utf-8"))
        self.root = tmp
        (tmp / "home").mkdir()
        (tmp / "project").mkdir()
        if (fx / "before").is_dir():
            shutil.copytree(fx / "before", tmp, dirs_exist_ok=True)
        self.o = adopters.Options.default(project_dir=tmp / "project", home=tmp / "home", dashboard=self.sc["dashboard_url"],
                                          proxy_url=self.sc["proxy_url"], workspace=self.sc["workspace"],
                                          application=self.sc["application"], os_name=self.sc.get("os"))
        self.before = _files(tmp)

    def facts(self, installed: bool = True) -> dict:
        mods = set(self.sc["modules"]) if installed else set()
        bins = set(self.sc["binaries"]) if installed else set()
        facts = adopters.gather_facts(self.o, which=lambda b: "/x/" + b if b in bins else None,
                                      has_module=lambda m: m in mods, wsl=False)
        if not installed:
            facts["files"] = {k: False for k in facts["files"]}
        return facts

    def changed(self) -> dict:
        now = {k: v for k, v in _files(self.root).items() if not k.startswith("project/.cc/")}
        return {k: v for k, v in now.items() if self.before.get(k) != v}


@pytest.fixture(params=_scenarios() or ["__none__"])
def world(request, tmp_path):
    if request.param == "__none__":
        pytest.skip("no adopter fixtures")
    return World(tmp_path, FIXTURES / request.param)


def _expected(w: World, name: str) -> dict:
    return json.loads((w.fx / name).read_text(encoding="utf-8"))


def _strip(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "ok"}


def test_detect_reads_the_recorded_machine(world):
    aid, mode = world.fx.name, world.sc["mode"]
    got = adopters.detect(aid, world.o, facts=world.facts(), mode=mode)
    want = _expected(world, "expected_detect.json")
    assert {k: got[k] for k in want} == want
    gone = adopters.detect(aid, world.o, facts=world.facts(installed=False), mode=mode)
    assert gone["installed"] is False


def test_plan_matches_the_recorded_plan_and_refuses_when_not_installed(world):
    aid, mode = world.fx.name, world.sc["mode"]
    assert _strip(adopters.plan(aid, world.o, mode, facts=world.facts())) == _expected(world, "expected_plan.json")
    with pytest.raises(adopters.Refused) as exc:
        adopters.plan(aid, world.o, mode, facts=world.facts(installed=False))
    assert exc.value.code == "not_installed"


def test_plan_and_diff_write_nothing_and_show_no_secret(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    diff = adopters.render_diff(world.o, p)
    assert world.changed() == {}
    for secret in world.sc["values"].values():
        assert secret not in diff


def test_apply_writes_exactly_the_recorded_files_and_verify_routes(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    client = FakeClient(world.sc["values"])
    mp = adopters.apply(aid, world.o, p, client=client, out=lambda *_: None)
    assert mp is not None and mp.is_file()
    after = world.fx / "after"
    want = {k: v for k, v in _files(after).items()}
    got = world.changed()
    assert got == want
    v = adopters.verify(aid, world.o, facts=world.facts())
    assert v["status"] == "routed"
    assert _strip(v) == _expected(world, "expected_verify.json")
    # a second apply changes nothing and mints nothing
    client.calls.clear()
    assert adopters.apply(aid, world.o, p, client=client, out=lambda *_: None) is None
    assert world.changed() == want


def test_undo_restores_every_file_byte_identically(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    adopters.apply(aid, world.o, p, client=FakeClient(world.sc["values"]), out=lambda *_: None)
    adopters.undo(aid, world.o, out=lambda *_: None)
    assert {k: v for k, v in _files(world.root).items() if not k.startswith("project/.cc/")} == \
        {k: v for k, v in world.before.items()}
    assert adopters.read_state(world.o.project_dir) == {}
    with pytest.raises(adopters.AdopterError):
        adopters.undo(aid, world.o, out=lambda *_: None)


def test_an_applied_then_removed_adopter_is_not_routed_with_the_fix_line(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    adopters.apply(aid, world.o, p, client=FakeClient(world.sc["values"]), out=lambda *_: None)
    for rel, data in world.before.items():  # the user removes the wiring by hand: files back as they were
        (world.root / rel).write_bytes(data)
    for rel in set(_files(world.root)) - set(world.before):
        if not rel.startswith("project/.cc/"):
            (world.root / rel).unlink()
    v = adopters.verify(aid, world.o, facts=world.facts())
    assert v["status"] == "not_routed"
    assert f"aq adopt apply {aid}" in v["fix"]


def test_undo_refuses_a_file_you_changed_since_unless_forced(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    adopters.apply(aid, world.o, p, client=FakeClient(world.sc["values"]), out=lambda *_: None)
    target = next(world.root / k for k in world.changed())
    target.write_bytes(target.read_bytes() + b"\n# mine\n")
    with pytest.raises(adopters.AdopterError, match="changed since"):
        adopters.undo(aid, world.o, out=lambda *_: None)
    adopters.undo(aid, world.o, out=lambda *_: None, force=True)
    assert {k: v for k, v in _files(world.root).items() if not k.startswith("project/.cc/")} == world.before


def test_apply_without_a_credential_source_refuses_and_writes_nothing(world):
    aid, mode = world.fx.name, world.sc["mode"]
    p = adopters.plan(aid, world.o, mode, facts=world.facts())
    if not any(e.get("source") in ("client_id", "client_secret", "proxy_token") for e in p["edits"]):
        pytest.skip("this plan needs no credential")
    with pytest.raises(adopters.AdopterError, match="credential"):
        adopters.apply(aid, world.o, p, client=None, out=lambda *_: None)
    assert world.changed() == {}


# ---------------------------------------------------------------- the registry, independent of any fixture

def test_the_choices_are_the_rust_list():
    assert adopters.ids() == tuple(embedded_core.handle("application_config", action="adopter_list", input={})["ids"])
    assert "claude-code" in adopters.ids() and "langchain" in adopters.ids()


WAVE_1 = ("claude-code", "codex", "anthropic-sdk", "openai-sdk", "claude-agent", "openai-agents", "langchain", "crewai",
          "llamaindex", "strands", "pydantic-ai", "autogen", "semantic-kernel")


def test_every_wave_1_adopter_is_in_the_rust_list_and_has_a_recorded_fixture():
    for aid in WAVE_1:
        assert aid in adopters.ids(), aid
        assert (FIXTURES / aid / "scenario.json").is_file(), f"no fixture for {aid}"
        # codex: preview 2026-12-18 (openai_base_url -> refused WebSocket), ga again 2026-12-19 (provider block, real CLI)
        assert adopters.get(aid)["status"] == "ga"


def test_an_unknown_adopter_is_refused_with_the_choice_list(tmp_path):
    o = adopters.Options.default(project_dir=tmp_path, home=tmp_path)
    with pytest.raises(adopters.Refused) as exc:
        adopters.plan("nope", o)
    assert exc.value.code == "unknown_adopter" and "langchain" in exc.value.choices


def test_a_client_adopter_is_refused_in_embedded_mode(tmp_path):
    o = adopters.Options.default(project_dir=tmp_path, home=tmp_path)
    facts = adopters.gather_facts(o, which=lambda b: "/x/" + b, has_module=lambda m: False, wsl=False)
    with pytest.raises(adopters.Refused) as exc:
        adopters.plan("claude-code", o, "embedded", facts=facts)
    assert exc.value.code == "mode_not_supported"


def test_embedded_auto_frameworks_are_the_rust_registry_and_keep_their_adapters():
    from context_compiler import embedded_auto
    assert embedded_auto.FRAMEWORKS == adopters.framework_table()
    for name, (modules, pip, adapter) in embedded_auto.FRAMEWORKS.items():
        assert name in adopters.ids() and modules and pip.startswith("pip install ") and adapter.startswith("context_compiler.embedded_")
    assert {"langchain", "crewai", "autogen", "adk", "semantic-kernel", "openai-agents", "strands", "msaf", "pydantic-ai",
            "llamaindex", "claude-agent"} == set(embedded_auto.FRAMEWORKS)


# ---------------------------------------------------------------- wave 2 / editors: honest statuses

WAVE_2_STATUS = {"vscode": "preview", "adk": "preview", "msaf": "preview", "otel-ingest": "preview",
                 "cursor": "queued", "mcp-clients": "queued", "ag2": "queued"}


def test_wave_2_statuses_are_honest_and_every_non_ga_adopter_says_why():
    for aid, status in WAVE_2_STATUS.items():
        a = adopters.get(aid)
        assert a["status"] == status, aid
        assert a["reason"], f"{aid} has no recorded reason"
        # a preview adopter has a recorded fixture; a queued one has none (it writes nothing yet)
        assert (FIXTURES / aid / "scenario.json").is_file() == (status == "preview"), aid
    assert all(adopters.get(a)["status"] == "ga" for a in ("claude-code", "codex", "langchain"))


def test_protocol_adopters_are_never_wired_by_a_bare_apply(tmp_path):
    from types import SimpleNamespace
    (tmp_path / "project").mkdir()
    args = SimpleNamespace(adopt_command="plan", ids=[], project_dir=str(tmp_path / "project"), mode="embedded", json=False,
                           claude_settings=str(tmp_path / "s.json"), codex_config=str(tmp_path / "c.toml"),
                           vscode_models=str(tmp_path / "m.json"), dashboard="http://127.0.0.1:8741",
                           proxy_url="http://127.0.0.1:8760", workspace="w", application="a")
    lines: list = []
    adopters.run(args, out=lines.append, env={})
    assert "otel-ingest" not in "\n".join(lines)
