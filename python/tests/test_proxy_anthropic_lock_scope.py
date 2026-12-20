"""The Anthropic path's work under the global compression lock (benchmark 2026-12-14, finding 2).

Serialising the rewritten body and recording the compression scope touch only this request's own data, so they run
after `_cc_lock` is released; the bytes forwarded upstream must not change because of it. The golden digests below
were recorded before the change.
"""
from __future__ import annotations

import hashlib
import json
import random

import pytest

from proxy_session import Sink, Upstream, load_proxy, start
from context_compiler.trace import TraceWriter


def _log(n_bytes=150_000, seed=7):
    r = random.Random(seed)
    lines, size, i = [], 0, 0
    while size < n_bytes:
        i += 1
        ln = json.dumps({"ts": f"2026-12-14T10:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                         "level": r.choice(["INFO", "INFO", "DEBUG", "WARN", "ERROR"]),
                         "msg": r.choice(["handled request", "query took %dms" % r.randint(1, 900),
                                          "upstream returned 503, backing off"])})
        lines.append(ln)
        size += len(ln) + 1
    return "\n".join(lines)


def _bodies():
    tool = [{"role": "user", "content": "Read the output and tell me what failed."},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "read_output",
                                               "input": {"name": "out"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": _log()}]}]
    return {
        "large_logs": {"model": "claude-sonnet-4-5", "max_tokens": 256, "messages": tool},
        "small": {"model": "claude-sonnet-4-5", "max_tokens": 256,
                  "messages": [{"role": "user", "content": "Summarise the benefits of unit tests in two sentences."}]},
        "system_list_unicode": {"model": "claude-sonnet-4-5", "max_tokens": 64,
                                "system": [{"type": "text", "text": "You are terse. Réponds en français.",
                                            "cache_control": {"type": "ephemeral"}}],
                                "messages": [{"role": "user", "content": "Ça va ? Explain the the the cache " * 40}]},
    }


GOLDEN = {
    # revision 10 (fix round 1) intentionally changes the cut log; the C change itself moved no byte (b64e7f86... before)
    "large_logs": "14a8cc2b94a4bbbda5329729",  # + marker, 75% share, round 3 (same revision 10)
    "small": "8a0f363a5424a7d7245a4acc",
    "system_list_unicode": "1f59bc83dc90b109755514e7",
}


def _digest(b: bytes) -> str:
    return hashlib.blake2b(b, digest_size=12).hexdigest()


@pytest.fixture
def session(monkeypatch):
    proxy = load_proxy("cc_proxy_lock_scope_test")
    s = start(proxy, monkeypatch, TraceWriter(Sink()))
    yield proxy, s
    s.close()


def test_forwarded_bodies_are_byte_identical_to_the_recorded_golden(session):
    proxy, s = session
    got = {}
    for name, body in _bodies().items():
        before = len(Upstream.bodies)
        status, _ = s.post(body)
        assert status == 200, name
        got[name] = _digest(Upstream.bodies[before])
    assert got == GOLDEN


def test_serialisation_and_the_compression_scope_run_outside_the_global_lock(session, monkeypatch):
    proxy, s = session
    held = {}
    real_body, real_scope = proxy._body_or_original, proxy.record_compression_scope

    def body_or_original(orig, data):
        held["serialise"] = proxy._cc_lock.locked()
        return real_body(orig, data)

    def scope(trace, orig, sent):
        held["scope"] = proxy._cc_lock.locked()
        return real_scope(trace, orig, sent)

    monkeypatch.setattr(proxy, "_body_or_original", body_or_original)
    monkeypatch.setattr(proxy, "record_compression_scope", scope)
    status, _ = s.post(_bodies()["large_logs"])
    assert status == 200
    assert held == {"serialise": False, "scope": False}


def test_token_estimates_use_the_cheap_core_op(monkeypatch):
    from context_compiler import _core, interceptor
    ops = []
    real = _core.memory_ops

    def spy(op, text, meta=None):
        ops.append(op)
        return real(op, text, meta)

    monkeypatch.setattr(_core, "memory_ops", spy)
    text = "é" * 1001 + "abc"
    assert interceptor._estimate_tokens(text) == -(-len(text.encode()) // 4)
    assert ops == ["tokens"]
