"""Restoring vault tokens on the response path of proxy/cc_proxy.py (Gap A): streamed text, streamed tool_use input
JSON, non-streamed replies, the request-side coverage the restore depends on, and the vault_restore trace step.

cc_proxy is loaded from its file path (demo/ is not a package). The vault is the real Rust one (_core.RequestVault).
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

from context_compiler import _core
from context_compiler.trace import TraceRecorder

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
KEY = "7" * 64


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_restore_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


@pytest.fixture(autouse=True)
def _no_cbe(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_cbe_evaluation", lambda **kw: None)


def _vault(text):
    v = _core.RequestVault(KEY)
    return v, v.tokenize(text)


def _ev(event, obj):
    return f"event: {event}\ndata: {json.dumps(obj)}\n\n".encode()


def _stream(blocks):
    """blocks: [("text", [chunks]) | ("tool_use", name, [partial_json chunks])]."""
    out = [_ev("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 5}}})]
    for i, b in enumerate(blocks):
        if b[0] == "text":
            out.append(_ev("content_block_start", {"type": "content_block_start", "index": i,
                                                   "content_block": {"type": "text", "text": ""}}))
            for c in b[1]:
                out.append(_ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "text_delta", "text": c}}))
        else:
            out.append(_ev("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                "type": "tool_use", "id": f"toolu_{i}", "name": b[1], "input": {}}}))
            for c in b[2]:
                out.append(_ev("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "input_json_delta", "partial_json": c}}))
        out.append(_ev("content_block_stop", {"type": "content_block_stop", "index": i}))
    out.append(_ev("message_delta", {"type": "message_delta", "usage": {"output_tokens": 9}}))
    out.append(_ev("message_stop", {"type": "message_stop"}))
    return out


def _run(proxy, vault, blocks, trace=None):
    obs = proxy.StreamObserver(t0=time.monotonic(), vault=vault, trace=trace)
    sent = b""
    for raw in _stream(blocks):
        sent += obs.feed(raw)
    sent += obs.finish()
    text, inputs = {}, {}
    for line in sent.splitlines():
        if not line.startswith(b"data:"):
            continue
        ev = json.loads(line[5:])
        d = ev.get("delta") or {}
        if d.get("type") == "text_delta":
            text[ev["index"]] = text.get(ev["index"], "") + d["text"]
        elif d.get("type") == "input_json_delta":
            inputs[ev["index"]] = inputs.get(ev["index"], "") + d["partial_json"]
    return obs, text, inputs


def test_streamed_text_is_restored_even_when_a_token_crosses_a_release_boundary(proxy):
    vault, sent = _vault("write to alice@example.com")
    token = sent.split()[-1]
    # Place the token so the TEXT_HOLDBACK release cut falls inside it.
    pad = "x" * (proxy.TEXT_HOLDBACK + 3)
    reply = f"ok {token} {pad} done"
    chunks = [reply[i:i + 7] for i in range(0, len(reply), 7)]
    obs, text, _ = _run(proxy, vault, [("text", chunks)])
    assert text[0] == reply.replace(token, "alice@example.com")
    assert token not in text[0]
    assert obs.restore_stats["restored"] == 1


def test_streamed_tool_use_input_is_restored_with_valid_json(proxy):
    vault, sent = _vault("the user is alice@example.com")
    token = sent.split()[-1]
    body = json.dumps({"file_path": "/tmp/a.txt", "content": f"owner: {token}\n"})
    parts = [body[i:i + 5] for i in range(0, len(body), 5)]
    _, _, inputs = _run(proxy, vault, [("tool_use", "Write", parts)])
    assert json.loads(inputs[0]) == {"file_path": "/tmp/a.txt", "content": "owner: alice@example.com\n"}


def test_thinking_and_unknown_tokens_are_left_alone(proxy):
    vault, _ = _vault("alice@example.com")
    obs, text, _ = _run(proxy, vault, [("text", ["see EMAIL_0123456789ab and [REDACTED_SECRET_1]"])])
    assert text[0] == "see EMAIL_0123456789ab and [REDACTED_SECRET_1]"
    assert obs.restore_stats == {"restored": 0, "unresolved": 1, "blocks": 0}


def test_no_tokens_minted_means_no_restore_work(proxy):
    vault, _ = _vault("nothing personal here")
    obs = proxy.StreamObserver(t0=time.monotonic(), vault=vault)
    assert obs.vault is None


def test_non_streamed_reply_restores_text_and_tool_input(proxy):
    vault, sent = _vault("mail alice@example.com")
    token = sent.split()[-1]
    content = [{"type": "text", "text": f"Sending to {token}."},
               {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"mail {token} < a.txt"}},
               {"type": "thinking", "thinking": f"user is {token}", "signature": "sig"}]
    stats = {"restored": 0, "unresolved": 0, "blocks": 0}
    assert proxy._restore_blocks(vault, content, stats)
    assert content[0]["text"] == "Sending to alice@example.com."
    assert content[1]["input"] == {"command": "mail alice@example.com < a.txt"}
    assert content[2]["thinking"] == f"user is {token}", "thinking blocks are signed: never changed"
    assert stats["restored"] == 2 and stats["blocks"] == 2


def test_vault_restore_trace_step_carries_counts_only(proxy):
    vault, sent = _vault("mail alice@example.com")
    trace = TraceRecorder()
    _run(proxy, vault, [("text", [sent])], trace=trace)
    step = [s for s in trace._steps if s[0] == "vault_restore"][0]
    assert step[1] == "applied"
    assert "alice" not in json.dumps(step, default=str)
    trace2 = TraceRecorder()
    proxy._restore_step(trace2, None, {})
    assert [s[1] for s in trace2._steps if s[0] == "vault_restore"] == ["skipped"]


class _FlakyStream:
    """A restorer that keeps text raw and raises on its `fail_on`-th push (after taking the chunk, like the Rust one)."""

    def __init__(self, fail_on, exc=RuntimeError):
        self.n, self.fail_on, self.exc, self.buf = 0, fail_on, exc, ""

    def push(self, chunk):
        self.n += 1
        self.buf += chunk
        if self.n == self.fail_on:
            raise self.exc("boom")
        out, self.buf = self.buf, ""
        return out

    def held(self):
        return self.buf

    def finish(self):
        out, self.buf = self.buf, ""
        return out

    def stats(self):
        return 0, 0


class _FlakyVault:
    def __init__(self, fail_on, exc=RuntimeError):
        self.fail_on, self.exc = fail_on, exc

    def minted(self):
        return 1

    def stream(self, json_mode):
        return _FlakyStream(self.fail_on, self.exc)

    def restore_json(self, text):
        return text, 0, 0


def test_tool_use_stream_stays_complete_and_valid_when_the_restorer_fails(proxy):
    body = json.dumps({"file_path": "/tmp/a.txt", "content": "owner: nobody@example.com\n"})
    parts = [body[i:i + 6] for i in range(0, len(body), 6)]
    for exc in (RuntimeError, _panic_exception()):
        obs, _, inputs = _run(proxy, _FlakyVault(3, exc), [("tool_use", "Write", parts)])
        assert json.loads(inputs[0]) == json.loads(body), "the reply must never be cut off"
        assert obs.restore_stats["error"] == exc.__name__


def test_text_stream_stays_complete_when_the_restorer_fails(proxy):
    reply = "hello there " * 40
    chunks = [reply[i:i + 9] for i in range(0, len(reply), 9)]
    obs, text, _ = _run(proxy, _FlakyVault(2, _panic_exception()), [("text", chunks)])
    assert text[0] == reply and "error" in obs.restore_stats


def test_truncated_stream_flushes_the_open_json_restorer(proxy):
    vault, sent = _vault("the user is alice@example.com")
    token = sent.split()[-1]
    obs = proxy.StreamObserver(t0=time.monotonic(), vault=vault)
    events = _stream([("tool_use", "Write", ['{"c": "', token + '"}'])])
    cut = [e for e in events if b"content_block_stop" not in e and b"message_stop" not in e and b"message_delta" not in e]
    out = b"".join(obs.feed(e) for e in cut) + obs.finish()
    got = "".join(json.loads(l[5:])["delta"]["partial_json"] for l in out.splitlines()
                  if l.startswith(b"data:") and b"input_json_delta" in l)
    assert got == '{"c": "alice@example.com"}'


def test_task_prompt_with_pii_links_the_subagent_to_its_parent(proxy):
    from context_compiler.runs import RunIdentity, child_run_id
    sess = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
    vault, sent = _vault("ask alice@example.com")
    token = sent.split()[-1]
    prompt = "Email alice@example.com the report"
    body = json.dumps({"prompt": f"Email {token} the report", "description": "d", "subagent_type": "general-purpose"})
    ri = RunIdentity()
    meta = {"user_id": f"user_{'ab' * 32}_account_0e6f3a2b-1c4d-4e5f-8a9b-0c1d2e3f4a5b_session_{sess}"}
    tools = [{"name": "Bash", "input_schema": {"type": "object"}}]
    parent = ri.resolve([], {"model": "m", "messages": [{"role": "user", "content": "plan"}], "tools": tools,
                             "metadata": meta}, "parent")
    seen = []
    obs = proxy.StreamObserver(t0=time.monotonic(), vault=vault,
                               on_tool_use=lambda b: (seen.append(b), ri.note_spawns(parent.run_id, [b])))
    for raw in _stream([("tool_use", "Task", [body[:20], body[20:]])]):
        obs.feed(raw)
    obs.finish()
    assert seen and seen[0]["input"]["prompt"] == f"Email {prompt.split()[1]} the report"
    first = {"role": "user", "content": prompt}
    sub = ri.resolve([], {"model": "m", "messages": [first], "tools": tools, "metadata": meta}, "sub")
    assert sub.run_id == child_run_id(sess, "toolu_0") and sub.parent_run_id == sess


class PanicException(BaseException):
    """Stand-in for pyo3's PanicException, which derives from BaseException (not Exception)."""


def _panic_exception():
    return PanicException


def test_vault_off_end_to_end_redacts_with_the_rust_path(monkeypatch):
    """CC_VAULT=0: a fresh import has no vault, and the interceptor's one-way PII redaction takes over."""
    monkeypatch.setenv("CC_VAULT", "0")
    monkeypatch.setenv("CC_PROXY_PROMPT_SCORING", "0")
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    spec = importlib.util.spec_from_file_location("cc_proxy_vault_off", _DEMO / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.VAULT_ENABLED is False and mod.cc.redact_pii is True
    assert mod._request_vault({"client": "generic"}) is None
    out = str(mod.cc.intercept_value("mail alice@example.com now", source="system", name="s", record=False))
    assert "alice@example.com" not in out


def test_tokenize_failure_falls_back_by_client(proxy):
    class Boom:
        def tokenize(self, text):
            raise RuntimeError("x")
    cc_vault = proxy._VaultHandle(Boom(), "claude_code")
    assert proxy._vault_tokenize(cc_vault, "mail alice@example.com") == "mail alice@example.com"
    other = proxy._VaultHandle(Boom(), "generic")
    assert "alice@example.com" not in proxy._vault_tokenize(other, "mail alice@example.com")
