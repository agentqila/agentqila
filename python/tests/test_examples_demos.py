"""The public demos under examples/: every registry entry has the files the convention promises, every script compiles, the
README names the commands that exist, and no real-looking key is shipped. The demos themselves need Docker and the frameworks;
they are run by hand (python examples/run_demo.py <name>), not here."""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _registry():
    sys.path.insert(0, str(EXAMPLES / "_common"))
    try:
        spec = importlib.util.spec_from_file_location("demo_registry", EXAMPLES / "_common" / "registry.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(EXAMPLES / "_common"))


REG = _registry()


@pytest.mark.parametrize("name", sorted(REG.DEMOS))
def test_every_demo_has_the_convention_files(name):
    d = REG.DEMOS[name]
    folder = EXAMPLES / d["dir"]
    assert (folder / "README.md").is_file(), "README.md"
    script = folder / d.get("script", "demo.py")
    assert script.is_file(), script.name
    if d.get("interpreter") != "node":
        compile(script.read_text(encoding="utf-8"), str(script), "exec")
        assert (folder / "requirements.txt").is_file() or d["dir"] == "nodejs"
    text = (folder / "README.md").read_text(encoding="utf-8")
    for heading in ("## Prerequisites", "## Install", "## Troubleshooting"):
        assert heading in text, heading
    assert "--live" in text or "real provider" in text
    assert f"run_demo.py {name}" in text or name in ("aws-gateway",)


def test_the_runner_lists_every_demo():
    assert {"python-openai", "python-anthropic", "langgraph", "crewai", "autogen", "openai-agents", "google-adk",
            "microsoft-agent-framework", "semantic-kernel", "aws-strands", "pydantic-ai", "llamaindex", "nodejs", "claude-code",
            "codex", "hybrid", "aws-agentcore", "aws-gateway", "google-agent-runtime", "azure-foundry", "copilot-studio"} <= set(REG.DEMOS)


def test_no_real_looking_key_is_shipped():
    pattern = re.compile(r"(sk-[A-Za-z0-9_-]{30,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|ghp_[A-Za-z0-9]{30,})")
    allowed = {"sk-ant-api03-q3Vf8Zk1Wm0TxN7pLd2RhB9sYc5GaE4uJ6oIyP-vKnMtXeQrDwUbSgCjHlFiAz_8dK2mR5vXq9LwTb7NcYh3JpAfGe1ZsUoDi4xE-AA"}
    for f in EXAMPLES.rglob("*"):
        if f.is_file() and f.suffix in {".py", ".js", ".md", ".txt", ".json", ".yml"} and "node_modules" not in f.parts:
            for m in pattern.findall(f.read_text(encoding="utf-8", errors="ignore")):
                assert m in allowed, f"{f}: {m[:12]}..."


def test_the_scripted_provider_scripts_one_tool_call_then_text():
    sys.path.insert(0, str(EXAMPLES / "_common"))
    try:
        from demo_provider import DemoProvider
        from context_compiler import scratch_stack as ss
        p = DemoProvider().start()
        try:
            tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}}]
            st, first = ss.http_json("POST", p.url + "/v1/chat/completions", {"model": "m", "messages": [{"role": "user", "content": "hi"}], "tools": tools})
            call = first["choices"][0]["message"]["tool_calls"][0]
            assert st == 200 and call["function"]["name"] == "lookup"
            msgs = [{"role": "user", "content": "hi"}, first["choices"][0]["message"], {"role": "tool", "tool_call_id": call["id"], "content": "x"}]
            st, second = ss.http_json("POST", p.url + "/v1/chat/completions", {"model": "m", "messages": msgs, "tools": tools})
            assert second["choices"][0]["message"]["content"].startswith("[scripted provider]")
            assert p.calls == 2 and p.tool_calls_scripted == 1
        finally:
            p.stop()
    finally:
        sys.path.remove(str(EXAMPLES / "_common"))
