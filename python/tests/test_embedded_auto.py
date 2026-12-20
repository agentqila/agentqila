"""auto_instrument: detection, routing and local-mode passthrough (plumbing only; decisions stay in the Rust core)."""
import sys
import types

import pytest

from context_compiler import embedded_auto as ea


def _cls(module, name):
    return type(name, (), {"__module__": module})


def test_installed_lists_every_framework_with_a_pip_command():
    found = ea.installed()
    assert set(found) == set(ea.FRAMEWORKS)
    assert all(v["pip"].startswith("pip install ") and isinstance(v["installed"], bool) for v in found.values())


def test_unknown_framework_is_a_value_error():
    with pytest.raises(ValueError):
        ea.installed("nope")


def test_named_framework_not_installed_says_how_to_install(monkeypatch):
    monkeypatch.setattr(ea, "_has", lambda m: False)
    with pytest.raises(ModuleNotFoundError, match="pip install crewai"):
        ea.auto_instrument("crewai", rt=object())


@pytest.mark.parametrize("module,name,expected", [
    ("crewai.crew", "Crew", ("crewai", "govern_crew")),
    ("autogen_agentchat.agents._assistant_agent", "AssistantAgent", ("autogen", "govern_agent")),
    ("autogen_agentchat.teams._group_chat", "RoundRobinGroupChat", ("autogen", "govern_team")),
    ("google.adk.agents.llm_agent", "LlmAgent", ("adk", "govern_agent")),
    ("semantic_kernel.kernel", "Kernel", ("semantic-kernel", "govern_kernel")),
    ("langchain_openai.chat_models.base", "ChatOpenAI", ("langchain", "govern_chat_model")),
    ("strands.agent.agent", "Agent", ("strands", "govern_agent")),
])
def test_route_by_class(module, name, expected):
    assert ea.route(_cls(module, name)()) == expected


def test_route_follows_subclasses():
    base = _cls("crewai.crew", "Crew")
    assert ea.route(type("MyCrew", (base,), {})()) == ("crewai", "govern_crew")


def test_unknown_object_is_refused_not_guessed():
    cc = ea.AutoInstrument(rt=object(), frameworks=[])
    with pytest.raises(ValueError, match="no embedded adapter"):
        cc.govern(object())


def test_local_mode_returns_the_object_unchanged(monkeypatch):
    import context_compiler.embedded as emb
    monkeypatch.setattr(emb.Runtime, "from_env", classmethod(lambda cls, *a, **k: None))
    cc = ea.auto_instrument()
    marker = object()
    assert cc.local and cc.govern(marker) is marker and cc.middleware() == []


def test_govern_calls_the_adapter_with_the_runtime(monkeypatch):
    seen = {}
    fake = types.ModuleType("context_compiler.embedded_crewai")
    fake.govern_crew = lambda rt, obj, **kw: seen.update(rt=rt, obj=obj, kw=kw) or "governed"
    monkeypatch.setitem(sys.modules, "context_compiler.embedded_crewai", fake)
    rt, crew = object(), _cls("crewai.crew", "Crew")()
    assert ea.AutoInstrument(rt=rt).govern(crew, project="prj_1") == "governed"
    assert seen == {"rt": rt, "obj": crew, "kw": {"project": "prj_1"}}


def test_the_named_framework_is_set_on_the_runtime_so_runs_are_tagged(monkeypatch):
    """Gap G4 (2026-12-18): runs said client=embedded_sdk whatever the framework. The framework autowire names (else the
    only one installed) is set on the runtime, which puts it on each run's run_begin (tagged framework:<id>)."""
    class Rt:
        framework = None

        def set_framework(self, f):
            self.framework = f

    monkeypatch.setattr(ea, "_has", lambda m: True)
    monkeypatch.setattr(ea, "_bind_application", lambda *a, **k: (None, None))
    rt = Rt()
    try:
        ea.auto_instrument("crewai", rt=rt, wire_clients=False)
    finally:
        ea.reset()
    assert rt.framework == "crewai"


def test_the_runtime_keeps_a_valid_framework_only():
    from context_compiler.embedded import Runtime
    rt = Runtime.__new__(Runtime)
    rt.set_framework("langchain")
    assert rt.framework == "langchain"
    rt.set_framework(None)
    assert rt.framework is None
