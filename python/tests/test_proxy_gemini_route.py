"""The proxy does not govern the Gemini wire API (P1: the embedded runtime does, `rt.wrap(genai.Client)`), so a Gemini
route (Gemini API or Vertex AI paths) is refused 400 `unsupported_path` in Gemini's own error shape, on every forwarded
method, and the fake upstream is never contacted (0 of N reach it); the Anthropic and OpenAI routes are unchanged."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from context_compiler.trace import TraceWriter

GEMINI = {"contents": [{"role": "user", "parts": [{"text": "hello there"}]}]}
PATHS = [
    "/v1beta/models/gemini-2.5-flash:generateContent",
    "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
    "/v1beta/models/gemini-2.5-flash:countTokens",
    "/v1beta/models/text-embedding-004:embedContent",
    "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent",
    "/v1beta1/projects/p/locations/global/publishers/google/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
    "/upload/v1beta/files",
]


def _proxy(name, monkeypatch, upstream):
    monkeypatch.setenv("CC_UPSTREAM", upstream)
    monkeypatch.delenv("CC_PROVIDERS_FILE", raising=False)
    from context_compiler import _core
    _core.providers_reset()
    return ps.load_proxy(name)


@pytest.mark.parametrize("upstream", ["https://generativelanguage.googleapis.com", "https://api.anthropic.com"])
def test_gemini_routes_are_refused_in_geminis_shape_and_never_contacted(monkeypatch, upstream):
    proxy = _proxy("cc_proxy_gemini_a", monkeypatch, upstream)
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        for path in PATHS:
            status, body = s.post(GEMINI, path=path)
            err = json.loads(body)["error"]
            assert status == 400 and err["code"] == 400 and err["status"] == "INVALID_ARGUMENT", (path, status, body)
            assert err["details"][0]["reason"] == "unsupported_path"
        assert s.get("/v1beta/models")[0] == 400
        assert ps.Upstream.requests == [], "nothing reached the upstream"
    finally:
        s.close()


def test_the_other_routes_are_unchanged(monkeypatch):
    proxy = _proxy("cc_proxy_gemini_b", monkeypatch, "https://api.anthropic.com")
    assert [proxy._is_gemini_route(p) for p in ("/v1/messages", "/v1/messages/count_tokens", "/v1/chat/completions",
                                                "/v1/responses", "/v1/models")] == [False] * 5
    assert all(proxy._is_gemini_route(p) for p in PATHS)
    assert proxy._path_family("/v1beta/models/m:generateContent") == "gemini"
    assert proxy._path_family("/v1/chat/completions") == "openai"
