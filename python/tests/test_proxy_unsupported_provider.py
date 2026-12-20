"""The proxy's upstream must be a listed provider (cc-policy provider profiles) or a host that cannot leave the machine.
An upstream that is neither is refused 400 `unsupported_provider` on every forwarded route and the fake upstream is
never contacted (0 of N reach it); a profile added by CC_PROVIDERS_FILE makes the same host work with no code change."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import proxy_session as ps
from context_compiler.trace import TraceWriter

BODY = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hello there"}]}
CHAT = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello there"}]}


def _proxy(name, monkeypatch, upstream):
    monkeypatch.setenv("CC_UPSTREAM", upstream)
    monkeypatch.delenv("CC_PROVIDERS_FILE", raising=False)
    from context_compiler import _core
    _core.providers_reset()
    return ps.load_proxy(name)


def _startup(upstream, providers_file=None):
    """The proxy module's UPSTREAM_REFUSAL and the registry's audit as a fresh process reads them at startup
    (CC_PROVIDERS_FILE is read by the core at first use, once per process)."""
    env = {**os.environ, "CC_UPSTREAM": upstream, "CC_PROXY_NO_DB": "1"}
    env.pop("CC_PROVIDERS_FILE", None)
    if providers_file is not None:
        env["CC_PROVIDERS_FILE"] = str(providers_file)
    code = ("import sys, json; sys.path.insert(0, %r); import proxy_session as ps; "
            "p = ps.load_proxy('cc_proxy_startup'); from context_compiler import provider_profiles as pp; "
            "print('RESULT' + json.dumps([p.UPSTREAM_REFUSAL, p._upstream_provider(p.UPSTREAM), pp.audit()]))"
            % str(Path(__file__).parent))
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    line = [ln for ln in out.stdout.splitlines() if ln.startswith("RESULT")]
    assert line, out.stderr[-1500:]
    return json.loads(line[-1][len("RESULT"):])


def test_an_unlisted_upstream_is_refused_on_every_route_and_never_contacted(monkeypatch):
    proxy = _proxy("cc_proxy_unsupported_a", monkeypatch, "https://llm.unlisted.example.net")
    assert proxy.UPSTREAM_REFUSAL == "unsupported_provider"
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        status, body = s.post(BODY)
        assert status == 400 and json.loads(body)["error"]["type"] == "invalid_request_error"
        assert json.loads(body)["error"]["code"] == "unsupported_provider"  # the code moved out of the message
        status, body = s.post(CHAT, path="/v1/chat/completions")
        assert status == 400 and json.loads(body)["error"]["code"] == "unsupported_provider"
        assert s.get("/v1/models")[0] == 400
        assert s.get("/v1/files/file_1", method="DELETE")[0] == 400
        assert ps.Upstream.requests == [], "nothing reached the upstream"
    finally:
        s.close()


def test_a_listed_provider_upstream_is_forwarded_as_before():
    refusal, wire, audit = _startup("https://api.deepseek.com")
    assert refusal is None and wire == "openai" and audit is None  # an OpenAI-compatible host reads as the openai wire API


def test_a_profile_file_makes_an_unlisted_host_supported_with_no_code_change(tmp_path):
    f = tmp_path / "providers.json"
    f.write_text(json.dumps({"schema": "cc.providers/1", "profiles": [{
        "id": "acme", "family": "openai_chat", "hosts": ["llm.unlisted.example.net"], "auth": {"kind": "bearer"},
        "usage": {"input": ["prompt_tokens"], "output": ["completion_tokens"]}}]}), encoding="utf-8")
    assert _startup("https://llm.unlisted.example.net")[0] == "unsupported_provider"
    refusal, wire, audit = _startup("https://llm.unlisted.example.net", f)
    assert refusal is None and wire == "openai" and audit["ok"] is True and audit["added"] == ["acme"]


def test_an_invalid_providers_file_leaves_the_builtin_table_and_the_host_refused(tmp_path):
    f = tmp_path / "providers.json"
    f.write_text(json.dumps({"profiles": [{"id": "acme", "family": "klingon", "hosts": ["llm.unlisted.example.net"]}]}),
                 encoding="utf-8")
    refusal, wire, audit = _startup("https://llm.unlisted.example.net", f)
    assert refusal == "unsupported_provider" and wire == "generic"
    assert audit["ok"] is False and audit["issues"][0]["code"] in ("invalid_profile", "unknown_family")
    assert "klingon" not in json.dumps(audit)
    assert _startup("https://api.openai.com", f)[0] is None  # the built-in table is still in force


def test_a_loopback_fake_upstream_still_works():
    assert _startup("http://127.0.0.1:9")[0] is None


def test_a_bedrock_upstream_is_refused_with_the_embedded_runtime_named_and_never_contacted(monkeypatch):
    """P2: Bedrock is a listed provider, but its calls are SigV4-signed by the caller, so the proxy neither forwards a
    redacted body (the signature would not match) nor signs for the caller: every route is refused 400, nothing sent."""
    refusal, wire, _ = _startup("https://bedrock-runtime.us-east-1.amazonaws.com")
    assert (refusal, wire) == ("unsupported_provider", "bedrock")
    proxy = _proxy("cc_proxy_bedrock_a", monkeypatch, "https://bedrock-runtime.us-east-1.amazonaws.com")
    assert proxy.UPSTREAM_REFUSAL == "unsupported_provider"
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        status, body = s.post({"messages": [{"role": "user", "content": [{"text": "hello"}]}]},
                              path="/model/anthropic.claude-3-5-sonnet-20240620-v1%3A0/converse")
        assert status == 400
        message = json.loads(body)["error"]["message"]
        assert "SigV4" in message and "embedded runtime" in message and "unsupported_provider" in message
        assert s.post(CHAT, path="/v1/chat/completions")[0] == 400
        assert ps.Upstream.requests == [], "nothing reached the upstream"
    finally:
        s.close()


def test_a_cohere_upstream_is_refused_with_the_embedded_runtime_named_and_never_contacted(monkeypatch):
    """The proxy has no Cohere request path (no scan, guard, tool gate or stream handling), so forwarding a Cohere
    upstream would send content ungoverned: every route is refused 400 and nothing is sent. The governed route is the
    embedded runtime."""
    refusal, wire, _ = _startup("https://api.cohere.com")
    assert (refusal, wire) == ("unsupported_provider", "cohere")
    proxy = _proxy("cc_proxy_cohere_a", monkeypatch, "https://api.cohere.com")
    assert proxy.UPSTREAM_REFUSAL == "unsupported_provider"
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        status, body = s.post({"model": "command-r", "messages": [{"role": "user", "content": "hello"}]},
                              path="/v2/chat")
        assert status == 400
        message = json.loads(body)["error"]["message"]
        assert "embedded runtime" in message and "unsupported_provider" in message
        assert s.post(CHAT, path="/v1/chat/completions")[0] == 400
        assert ps.Upstream.requests == [], "nothing reached the upstream"
    finally:
        s.close()
