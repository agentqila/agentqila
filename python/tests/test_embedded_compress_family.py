import pytest

from context_compiler import _core


@pytest.mark.parametrize("path,want", [
    ("/v1/messages", "anthropic"),
    ("/model/m/converse", "bedrock_converse"),
    ("/v1beta/models/gemini-2.5-pro:generateContent", "gemini"),
    ("/v2/chat", "cohere_chat"),
    ("/v1/messages/count_tokens", None),
])
def test_binding_matches_table(path, want):
    assert _core.embedded_compress_family(path) == want


# ---- the thin wrapper (Task 8) and the fail-open note (Task 9) ----

import json
from types import SimpleNamespace

from context_compiler import embedded
from context_compiler.embedded import Runtime, _BodyCompressor, _compress_family

TABLE = [
    "/v1/messages", "/v1/messages/count_tokens", "/v1/chat/completions", "/openai/v1/chat/completions",
    "/v1/responses", "/v1/responses/resp_1", "/v1/responses/input_tokens", "/v2/chat",
    "/model/anthropic.claude-x/converse", "/model/m/converse-stream", "/model/m/invoke",
    "/v1beta/models/gemini-2.5-pro:generateContent", "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
    "/v1beta/models/gemini-2.5-pro:countTokens",
    "/v1/projects/p/locations/l/publishers/google/models/g:generateContent", "/",
]


def _bare_runtime(compressor):
    rt = Runtime.__new__(Runtime)
    rt._compressors = {}
    rt._compressor = compressor
    return rt


def _held():
    return SimpleNamespace(facts={"compression_level": 2}, workspace="ws")


def test_compress_family_delegates_to_core(monkeypatch):
    monkeypatch.setattr(_core, "embedded_compress_family", lambda path: "SENTINEL")
    assert _compress_family("/anything") == "SENTINEL"


def test_body_compressor_families_cover_core_families():
    for path in TABLE:
        fam = _compress_family(path)
        if fam is not None:
            assert fam in _BodyCompressor.families, path


def test_anthropic_only_host_compressor_still_skips_bedrock():
    calls = []

    def host(body):  # no `families`: Anthropic bodies only
        calls.append(body)
        return b"changed"

    rt = _bare_runtime(lambda level: host)
    body = b'{"messages": []}'
    assert rt._compress(_held(), "/model/m/converse", body) == body
    assert calls == []


def test_compress_error_forwards_original_and_notes():
    class Fake:
        families = ("anthropic",)

        def __init__(self):
            self.stats = None

        def __call__(self, body, family="anthropic", workspace=""):
            self.stats = {"error": "bad_body"}
            return body

        def take_stats(self):
            s, self.stats = self.stats, None
            return s

    class Native:
        def __init__(self):
            self.notes = []

        def note_compression(self, s):
            self.notes.append(json.loads(s))

    fake, native = Fake(), Native()
    rt = _bare_runtime(lambda level: fake)
    body = b'{"model": "m"}'
    assert rt._compress(_held(), "/v1/messages", body, native) == body
    assert native.notes == [{"error": "bad_body"}]
