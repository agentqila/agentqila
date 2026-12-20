"""Model-only recipes, seeded drift and packaging (C3 R5, plan 2026-10-24 Task 13).

  - Pydantic AI with an injected `rt.wrap` client (`AnthropicProvider(anthropic_client=...)`, `OpenAIProvider(
    openai_client=...)`): the model-only scenarios of tests/data/fw_scenarios.json through `agent.run`, both families;
  - LlamaIndex through `context_compiler.auto` with `CC_RUNTIME=embedded` (a subprocess: `auto` patches the SDK
    constructors for the life of the process): the clients LlamaIndex builds itself are governed;
  - seeded drift: a framework missing a `REQUIRES` item makes every `govern_*` raise `unsupported_framework_version`
    and never return an object;
  - packaging: the extras' lower bounds are `SUPPORTED[...]['min']`, the base install pulls no framework.

Each recipe is skipped when its framework is not installed (Pydantic AI and LlamaIndex cannot share an environment:
pydantic-ai wants openai 3, llama-index-llms-openai wants openai below 3; `scripts/fw_compat.py` runs them apart)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
#: The scenarios with no tools: what a model-only recipe can be held to (a refused model call, a plain reply).
MODEL_ONLY = ["plain", "refused_model_call", "control_plane_down_expired", "placement_off"]


def refusal_in(exc: BaseException):
    """The `Refused` anywhere on the cause / context chain (Pydantic AI re-wraps provider errors)."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, Refused):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


# ---- Pydantic AI: an injected rt.wrap client ----

def _pydantic_model(w: World, family: str):
    if family == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider
        return AnthropicModel(h.ANTH_MODEL, provider=AnthropicProvider(anthropic_client=w.anthropic(True)))
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider
    return OpenAIChatModel(h.OPENAI_MODEL, provider=OpenAIProvider(openai_client=w.openai(True)))


@pytest.mark.parametrize("family", ["anthropic", "openai"])
@pytest.mark.parametrize("name", MODEL_ONLY)
def test_pydantic_ai_model_only_scenarios(name, family):
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent
    sc = SCENARIOS[name]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = Agent(_pydantic_model(w, family))
        err = None

        async def go():
            with w.rt.acting_as(w.person if sc.get("person") else None, conversation=None):
                return await agent.run(sc["prompt"])

        try:
            out = asyncio.run(go())
        except BaseException as e:  # noqa: BLE001 - the scenario decides what an error must be
            err = refusal_in(e) or e
            out = None
        assert w.check(sc, executed=[], error=err, family=family) == []
        if name == "plain":
            assert out is not None and out.output == "Hello."
        else:
            assert out is None and isinstance(err, Refused)


def test_pydantic_ai_ungoverned_client_is_not_hidden():
    """The recipe's rule: the injected client must be `rt.wrap`'d. A plain client reaches the provider (the recipe cannot
    refuse it: nothing is installed in Pydantic AI), so the harness sees it as an ungoverned request: a check."""
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = Agent(AnthropicModel(h.ANTH_MODEL, provider=AnthropicProvider(anthropic_client=w.anthropic(True, wrap=False))))
        asyncio.run(agent.run(sc["prompt"]))
        assert len(w.ungoverned()) == 1


# ---- LlamaIndex through auto with CC_RUNTIME=embedded ----

LLAMA_SCRIPT = textwrap.dedent("""
    import json, sys
    sys.path.insert(0, {tests!r})
    from fw_harness import World, SCENARIOS, OPENAI_URL, OPENAI_MODEL
    from context_compiler import embedded, embedded_clients
    from context_compiler.embedded import Refused
    sc = SCENARIOS[{name!r}]
    out = {{}}
    with World(sc) as w:
        w.apply_setup(sc)
        embedded.Runtime.from_env = classmethod(lambda cls, *a, **k: w.rt)
        import context_compiler.auto as auto
        out["rt"] = auto.runtime is w.rt
        from llama_index.llms.openai import OpenAI
        from llama_index.core.llms import ChatMessage
        llm = OpenAI(model=OPENAI_MODEL, api_key="sk-fw", api_base=OPENAI_URL, max_retries=0, http_client=w.http_client())
        try:
            with w.rt.acting_as(w.person if {person!r} else None):
                out["reply"] = llm.chat([ChatMessage(role="user", content=sc["prompt"])]).message.content
        except BaseException as e:
            seen, cur = set(), e
            while cur is not None and id(cur) not in seen:
                seen.add(id(cur))
                if isinstance(cur, Refused):
                    out["refused"] = [cur.code, cur.status]
                    break
                cur = cur.__cause__ or cur.__context__
            else:
                out["error"] = type(e).__name__ + ": " + str(e)[:300]
        out["ungoverned"] = len(w.ungoverned())
        out["requests"] = len(w.provider.requests)
    print(json.dumps(out))
""")


def _llama(name: str) -> dict:
    sc = SCENARIOS[name]
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(CC_RUNTIME="embedded", PYTHONUTF8="1", PYTHONPATH=str(ROOT / "python"))
    script = LLAMA_SCRIPT.format(tests=str(Path(__file__).resolve().parent), name=name, person=bool(sc.get("person")))
    res = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=240)
    assert res.returncode == 0, res.stderr[-2500:]
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_llamaindex_through_auto_plain():
    pytest.importorskip("llama_index.llms.openai")
    got = _llama("plain")
    assert got["rt"] is True and got["reply"] == "Hello." and got["ungoverned"] == 0 and got["requests"] == 1


@pytest.mark.parametrize("name,code", [("refused_model_call", "budget_exhausted"),
                                       ("placement_off", "embedded_not_permitted")])
def test_llamaindex_through_auto_refusals(name, code):
    pytest.importorskip("llama_index.llms.openai")
    got = _llama(name)
    assert got["rt"] is True and got["refused"][0] == code and got["requests"] == 0 and got["ungoverned"] == 0


# ---- seeded drift: every govern_* refuses, never returns an object ----

def _drift_langchain(monkeypatch):
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic import ChatAnthropic
    from context_compiler.embedded_langchain import govern_chat_model
    monkeypatch.delattr(ChatAnthropic, "_async_client")
    return lambda rt: govern_chat_model(rt, ChatAnthropic(model=h.ANTH_MODEL, api_key="k")), "_async_client"


def _drift_openai_agents(monkeypatch):
    agents = pytest.importorskip("agents")
    if not hasattr(agents, "ToolGuardrailFunctionOutput"):  # demo/agents.py can shadow the real package
        pytest.skip("the openai-agents package is not installed")
    from context_compiler.embedded_openai_agents import govern_agent
    monkeypatch.delattr(agents.ToolGuardrailFunctionOutput, "reject_content")
    return lambda rt: govern_agent(rt, agents.Agent(name="a", model=h.OPENAI_MODEL)), "reject_content"


def _drift_claude_agent(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    from context_compiler import embedded_claude_agent as eca
    monkeypatch.setattr(eca, "REQUIRES", eca.REQUIRES + ["claude_agent_sdk:NoSuchThing"])
    return lambda rt: eca.govern_options(rt, None), "NoSuchThing"


def _drift_strands(monkeypatch):
    strands = pytest.importorskip("strands")
    from context_compiler.embedded_strands import govern_agent
    monkeypatch.delattr(strands.hooks.BeforeToolCallEvent, "__dataclass_fields__")
    return lambda rt: govern_agent(rt, strands.Agent(model=None)), "cancel_tool"


@pytest.mark.parametrize("seed", [_drift_langchain, _drift_openai_agents, _drift_claude_agent, _drift_strands],
                         ids=["langchain", "openai-agents", "claude-agent", "strands"])
def test_seeded_drift_refuses_never_returns_an_object(seed, monkeypatch):
    with World() as w:
        call, missing = seed(monkeypatch)
        result = []
        with pytest.raises(Refused) as e:
            result.append(call(w.rt))
        assert result == []  # nothing came back
        assert e.value.code == "unsupported_framework_version" and e.value.status == 400
        assert missing in e.value.missing


# ---- packaging ----

def _pyproject() -> dict:
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads((ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8"))["project"]


EXTRAS = {
    "embedded-langchain": "langchain",
    "embedded-openai-agents": "openai-agents",
    "embedded-claude-agent": "claude-agent",
    "embedded-strands": "strands",
}


@pytest.mark.parametrize("extra", sorted(EXTRAS))
def test_extras_lower_bounds_are_the_supported_minimums(extra):
    proj = _pyproject()
    reqs = {}
    for r in proj["optional-dependencies"][extra]:
        m = re.fullmatch(r"([A-Za-z0-9_.\-]+)(\[[^\]]*\])?>=([0-9][0-9A-Za-z.]*)", r)
        assert m, r
        reqs[m.group(1)] = m.group(3)
    for pkg, win in fw.SUPPORTED[EXTRAS[extra]].items():
        assert win["min"], f"{pkg}: no recorded minimum"
        assert reqs[pkg] == win["min"], (extra, pkg, reqs.get(pkg), win["min"])


def test_the_base_install_pulls_no_framework():
    proj = _pyproject()
    assert proj["dependencies"] == ["pyyaml>=6.0"]
    for extra in EXTRAS:  # `all` is unchanged: the new extras are not in it
        assert extra not in " ".join(proj["optional-dependencies"]["all"])


def test_npm_framework_peers_are_optional_with_the_supported_minimums():
    pkg = json.loads((ROOT / "sdk" / "nodejs" / "package.json").read_text(encoding="utf-8"))
    assert "dependencies" not in pkg
    for peer in pkg["peerDependencies"]:
        assert pkg["peerDependenciesMeta"][peer]["optional"] is True, peer
    js = (ROOT / "sdk" / "nodejs" / "embedded-frameworks.js").read_text(encoding="utf-8")
    block = js[js.index("const SUPPORTED"):js.index("const said")]
    for peer, rng in pkg["peerDependencies"].items():
        m = re.search(r"(?<![\w/@-])'?" + re.escape(peer) + r"'?: \{ min: '([0-9.]+)'", block)
        if m:  # the SDKs (@anthropic-ai/sdk, openai) are not in SUPPORTED
            assert rng == ">=" + m.group(1), (peer, rng, m.group(1))
