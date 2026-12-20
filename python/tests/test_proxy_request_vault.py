"""The request side of the vault in proxy/cc_proxy.py (Gap A, Task 7): one vault per request, the PII types per
client, and every part of the body the model sees is tokenized (including what the compression loop skips)."""
import json

from context_compiler import _core
from test_proxy_guard import HDR, _Up, _post, _req, _settled, live, proxy  # noqa: F401

KEY = "7" * 64


def test_request_vault_follows_the_switch_and_the_client(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    assert proxy._request_vault({"client": "claude_code"}) is None
    monkeypatch.setattr(proxy, "VAULT_ENABLED", True)
    monkeypatch.setattr(proxy, "_vault_key", KEY)
    cc = proxy._request_vault({"client": "claude_code"})
    assert cc.tokenize("call 212-555-0199") == "call 212-555-0199", "phones are not a coding default"
    other = proxy._request_vault({"client": "generic"})
    assert other.tokenize("call 212-555-0199") != "call 212-555-0199"


def test_request_side_tokenizes_the_parts_the_compression_loop_skips(proxy):
    vault = _core.RequestVault(KEY)
    data = {"system": [{"type": "text", "text": "user email alice@example.com", "cache_control": {"type": "ephemeral"}}],
            "messages": [
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "echo bob@example.org"}},
                    {"type": "thinking", "thinking": "carol@example.net", "signature": "s"}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                              "content": [{"type": "text", "text": "sent to bob@example.org"}]}]}]}
    proxy._vault_tokenize_rest(vault, data)
    flat = json.dumps(data)
    assert "alice@example.com" not in flat and "bob@example.org" not in flat
    assert data["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert data["messages"][0]["content"][1]["thinking"] == "carol@example.net"
    # The same value tokenizes the same way everywhere, so the history stays consistent across turns.
    cmd = data["messages"][0]["content"][0]["input"]["command"].split()[-1]
    assert data["messages"][1]["content"][0]["content"][0]["text"].endswith(cmd)


def test_the_upstream_body_carries_tokens_not_values(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "VAULT_ENABLED", True)
    monkeypatch.setattr(proxy, "_vault_key", KEY)
    req = _req(first="mail alice@example.com the logs")
    req["system"] = [{"type": "text", "text": "The user's email address is alice@example.com."}]
    status, _ = _post(addr, req, HDR)
    assert status == 200 and b"alice@example.com" not in _Up.bodies[0]
    assert _settled(proxy, 1)
    step = [r for r in sink.rows if r["component"] == "pii_vault"][0]
    assert step["action"] == "applied" and json.loads(step["detail"])["minted"] == 1
