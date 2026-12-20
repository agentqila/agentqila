"""Cohere v2 chat compression through the embedded runtime (docs/superpowers/specs/2026-12-03-converse-compression-design.md),
at the `Runtime.begin` level against the fake control plane (no network, no SDK): the body the runtime hands the provider
has a shorter tool message, and the `tool_call_id` it answers is unchanged."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler.embedded import Runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
GOLDENS = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD = json.loads((GOLDENS / "world.json").read_text(encoding="utf-8"))
TARGET = "https://api.cohere.com/v2/chat"
BIG = json.dumps([{"id": i, "name": f"item{i}", "status": "ok", "region": "us-east-1"} for i in range(200)], indent=2)


@pytest.fixture(autouse=True)
def lexicon(monkeypatch):
    monkeypatch.setenv("CC_VAULT_KEY", WORLD["config"]["vault_key"])
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(GOLDENS / WORLD["config"]["lexicon"]))


def test_cohere_v2_chat_is_compressed():
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": ["https://cc-proxy.example.test"]}
    cp.compression_level = 2
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    try:
        body = {"model": "command-r-plus", "messages": [
            {"role": "user", "content": "list them"},
            {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function",
                                                  "function": {"name": "list_items", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": BIG},
        ]}
        call = rt.begin("/v2/chat", [], json.dumps(body), target=TARGET)
        sent = json.loads(call.body)
        tool = sent["messages"][2]
        assert tool["tool_call_id"] == "call_1"
        assert len(json.dumps(tool["content"])) < len(json.dumps(BIG))
        assert sent["messages"][1]["tool_calls"][0]["id"] == "call_1"
        call.close()
        steps = [r for _, r in rt._telemetry if r.get("kind") == "step" and r.get("tokens_before") is not None
                 and r.get("component") != "usage_record"]
        assert steps and any(s["tokens_after"] < s["tokens_before"] for s in steps), steps
    finally:
        rt.close()
