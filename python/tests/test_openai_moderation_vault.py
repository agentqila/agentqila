"""OpenAI chat request moderation and the PII vault with restore (C3 R3 wider context types, Task 5; plan
docs/superpowers/plans/2026-10-23-c3-r3-context-types.md, CT15 / CT16), in both placements: the proxy
(proxy/cc_proxy.py) and embedded Python (the cc-embed runtime).

The vault: an OpenAI request with an email in a user text part, an assistant tool call's arguments, a tool message and
a user string reaches the provider with tokens in every one of them; the client gets the originals back in a whole
reply (content, refusal, text parts, tool call arguments) and in a stream (restored by the Task 4 observer). Both
placements forward the same body and send the client the same reply. Fail closed: when the vault cannot tokenize, or
the transform fails part-way, PII is redacted one way and never sent in clear.

Moderation (the golden lexicon's benign markers): a warn forwards and records `warned`; a blocking match in tool output
is redacted and the notice appended to the last user message as a text part; a floor match the user typed is refused
400 in the OpenAI error shape; a reply tool call moderation blocks is replaced by the withheld-input object. Nothing of
the content reaches a trace row."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import _leak_corpus as lc
import _stream_leak as sl
import test_proxy_guard as tpg
from context_compiler import _core
from context_compiler import embedded_core as ec
from test_proxy_guard import _post, _settled, _steps, live, proxy  # noqa: F401

RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
EMAIL = lc.EMAIL
WARN, FLOOR = "cc-golden-warn-marker", "cc-golden-floor-marker"
KEY = "7" * 64
UA = {"User-Agent": "openai-python/1.50.0"}  # not Claude Code: its policy differs on a vault failure
FLOOR_LABEL = "sexual content involving minors"
_GOLDEN_LOADED = []  # set once this process loaded the golden lexicon


def _args(to):
    return json.dumps({"to": to, "n": 2, "cc": [to]}, separators=(",", ":"))


def request(stream=False):
    return {"model": "gpt-4o", "stream": stream, "messages": [
        {"role": "user", "content": [{"type": "text", "text": f"mail {EMAIL} please"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "send", "arguments": _args(EMAIL)}}]},
        {"role": "tool", "tool_call_id": "c1", "content": f"sent to {EMAIL}"},
        {"role": "user", "content": f"did {EMAIL} get it?"}]}


def token_of(sent):
    return sent["messages"][2]["content"][len("sent to "):]


def whole_reply(t):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": f"sent to {t}", "refusal": f"not {t}",
                                 "tool_calls": [{"id": "c2", "type": "function",
                                                 "function": {"name": "send", "arguments": _args(t)}}]},
         "finish_reason": "tool_calls"},
        {"index": 1, "message": {"role": "assistant", "content": [{"type": "text", "text": f"{t}!"}]},
         "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}


def assert_restored(out, t):
    msg = out["choices"][0]["message"]
    assert msg["content"] == f"sent to {EMAIL}" and msg["refusal"] == f"not {EMAIL}"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"to": EMAIL, "n": 2, "cc": [EMAIL]}
    assert out["choices"][1]["message"]["content"][0]["text"] == f"{EMAIL}!"
    assert t not in json.dumps(out)


def stream_payloads(t):
    def chunk(delta, finish=None):
        return json.dumps({"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 7, "model": "gpt-4o",
                           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
    text = "lorem ipsum " * 30 + f"sent to {t} ok"
    cut = text.index(t) + 4
    a = _args(t)
    return text, [chunk({"role": "assistant", "content": ""}), chunk({"content": text[:cut]}),
                  chunk({"content": text[cut:]}),
                  chunk({"tool_calls": [{"index": 0, "id": "c2", "type": "function",
                                         "function": {"name": "send", "arguments": a[:9]}}]}),
                  chunk({"tool_calls": [{"index": 0, "function": {"arguments": a[9:]}}]}),
                  chunk({}, "tool_calls"), "[DONE]"]


def reassemble(payloads):
    content, arguments = "", ""
    for p in payloads:
        if p == "[DONE]":
            continue
        delta = json.loads(p)["choices"][0]["delta"]
        content += delta.get("content") or ""
        for tc in delta.get("tool_calls") or []:
            arguments += tc["function"].get("arguments") or ""
    return content, arguments


# ---- the proxy ----

@pytest.fixture(scope="module")
def lexicon():
    """The golden lexicon's benign markers, in the proxy's (process-wide) moderator."""
    if _GOLDEN_LOADED:  # loaded by another module that shares this fixture (test_responses_moderation_vault)
        return
    try:
        _core.moderation_load_lexicon((RUNTIME_DIR / "lexicon.tsv").read_text(encoding="utf-8"))
        _GOLDEN_LOADED.append(True)
    except ValueError:
        pytest.skip("another moderation lexicon is already loaded in this process")


@pytest.fixture
def oai(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "VAULT_ENABLED", True)
    monkeypatch.setattr(proxy, "_vault_key", KEY)
    # moderation and the vault are under test, not compression: at O0 the proxy forwards what embedded (compression
    # off) forwards (OpenAI chat compresses since C3 R3 Task 7; the compiler adds a newline to a user string at O1+)
    monkeypatch.setattr(proxy.cc, "level", "O0")
    orig = tpg._sse
    monkeypatch.setattr(tpg, "_sse", lambda r: r if isinstance(r, bytes) else orig(r))

    def run(body, reply=None, path=lc.OAI_PATH, redact_pii=False):
        # the golden world's policy (redact_pii false: the vault masks PII); None leaves the default fallbacks
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (redact_pii, None))
        if reply is not None:
            tpg._Up.replies.append(reply)
        before, sent_before = len(proxy._test_handled), len(tpg._Up.bodies)
        status, raw = _post(addr, body, UA, path=path)
        assert _settled(proxy, before + 1)
        sent = json.loads(tpg._Up.bodies[-1]) if len(tpg._Up.bodies) > sent_before else None
        return status, raw, sent
    return proxy, sink, run


def no_content_in(sink, *texts):
    rows = json.dumps(sink.rows)
    for t in texts:
        assert t not in rows, "content reached a trace row"


# ---- embedded Python ----

@pytest.fixture(scope="module")
def runtime():
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    cfg = {"vault_key": world["config"]["vault_key"],
           "lexicon": (RUNTIME_DIR / world["config"]["lexicon"]).read_text(encoding="utf-8")}
    rt, answer = ec.runtime_from_payload(json.dumps(world["bundle"]), cfg)
    assert rt is not None, answer
    return rt, world["config"]["now"]


def steps_of(call):
    return {(s["component"] if isinstance(s, dict) else s[0]): (s["action"] if isinstance(s, dict) else s[1])
            for s in call.close()["steps"]}


def embedded(runtime, body, reply=None, stream=None):
    """(pre answer, forwarded body or None, client reply bytes / payloads, steps)."""
    rt, now = runtime
    call = rt.call("req-t5", now)
    raw = json.dumps(body).encode()
    pre = call.pre(lc.OAI_PATH, {}, raw)
    if pre["action"] != "forward":
        return pre, None, None, steps_of(call)
    sent = pre["body"] or raw
    assert call.admit(sent)["action"] == "forward"
    out = None
    if reply is not None:
        r = call.reply(200, json.dumps(reply(json.loads(sent))).encode())
        assert r["ok"] and r["refuse"] is None, r
        out = r["body"] or json.dumps(reply(json.loads(sent))).encode()
    elif stream is not None:
        out = []
        for p in stream(json.loads(sent)):
            out += [f["data"] for f in call.event(p)["frames"]]
        out += [f["data"] for f in call.finish()["frames"]]
    return pre, json.loads(sent), out, steps_of(call)


# ---- the vault ----

def assert_tokenized(sent):
    assert EMAIL not in json.dumps(sent), "PII reached the provider"
    t = token_of(sent)
    assert t and t != EMAIL
    m = sent["messages"]
    assert m[0]["content"][0]["text"] == f"mail {t} please" and m[3]["content"] == f"did {t} get it?"
    assert m[1]["tool_calls"][0]["function"]["arguments"] == _args(t), "key order and numbers kept"
    return t


def test_the_provider_sees_tokens_in_every_slot_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    status, _, sent = run(request())
    assert status == 200
    t = assert_tokenized(sent)
    step = _steps(sink, "pii_vault")[-1]
    assert step["action"] == "applied" and json.loads(step["detail"])["minted"] == 1
    _, mine, _, steps = embedded(runtime, request())
    assert assert_tokenized(mine) == t and mine == sent, "both placements forward the same body"
    assert steps["pii_vault"] == "applied"
    no_content_in(sink, EMAIL, t)


def test_the_client_gets_the_originals_in_a_whole_reply_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    _, _, first = run(request())
    t = token_of(first)
    status, raw, _ = run(request(), whole_reply(t))
    assert status == 200
    assert_restored(json.loads(raw), t)
    step = _steps(sink, "vault_restore")[-1]
    assert step["action"] == "applied" and json.loads(step["detail"])["restored"] == 5
    _, _, out, steps = embedded(runtime, request(), reply=lambda sent: whole_reply(token_of(sent)))
    assert_restored(json.loads(out), t)
    assert json.loads(out) == json.loads(raw) and steps["vault_restore"] == "applied"
    no_content_in(sink, EMAIL, t)


def test_the_client_gets_the_originals_in_a_stream_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    _, _, first = run(request())
    t = token_of(first)
    text, payloads = stream_payloads(t)
    status, raw, _ = run(request(stream=True), sl.sse(payloads))
    assert status == 200
    got = sl.payloads_of(raw)
    content, arguments = reassemble(got)
    assert content == text.replace(t, EMAIL) and t not in raw.decode()
    assert json.loads(arguments) == {"to": EMAIL, "n": 2, "cc": [EMAIL]}
    assert _steps(sink, "vault_restore")[-1]["action"] == "applied"
    _, _, mine, steps = embedded(runtime, request(stream=True), stream=lambda sent: stream_payloads(token_of(sent))[1])
    assert reassemble(mine) == (content, arguments) and steps["vault_restore"] == "applied"


def test_a_vault_that_cannot_be_built_redacts_pii_instead(oai, monkeypatch):
    proxy, sink, run = oai

    def boom(*a, **k):
        raise RuntimeError("vault")
    monkeypatch.setattr(proxy._core, "RequestVault", boom)
    status, _, sent = run(request(), redact_pii=None)
    assert status == 200 and EMAIL not in json.dumps(sent), "the vault-unavailable fallback sent PII in clear"
    assert _steps(sink, "pii_vault")[-1]["action"] != "skipped"


def test_a_failing_tokenize_redacts_the_slot_instead(oai, monkeypatch):
    proxy, sink, run = oai
    real = proxy._request_vault

    class Failing:
        client = "generic"

        def __init__(self, v):
            self._v = v

        def tokenize(self, text):
            raise RuntimeError("tokenize")

        def __getattr__(self, name):
            return getattr(self._v, name)
    monkeypatch.setattr(proxy, "_request_vault", lambda policy: Failing(real(policy)))
    status, _, sent = run(request())
    assert status == 200 and EMAIL not in json.dumps(sent)


def test_a_vault_walker_failure_redacts_pii_instead(oai, monkeypatch):
    proxy, sink, run = oai

    def boom(*a, **k):
        raise RuntimeError("walker")
    monkeypatch.setattr(proxy, "_vault_tokenize_slots", boom)
    status, _, sent = run(request())
    assert status == 200 and EMAIL not in json.dumps(sent)
    assert _steps(sink, "pii_vault")[-1]["action"] == "error"


def test_a_failing_compression_loop_with_the_vault_on_redacts_pii(oai, monkeypatch):
    """Anthropic: the loop raised, so tokenization was skipped; the fallback guard redacts PII one way."""
    proxy, sink, run = oai

    def boom(*a, **k):
        raise RuntimeError("loop")
    monkeypatch.setattr(proxy, "_vault_tokenize_rest", boom)
    body = lc._ant(messages=[{"role": "user", "content": f"mail {EMAIL} please"}])
    status, _, sent = run(body, path=lc.ANT_PATH)
    assert status == 200 and EMAIL not in json.dumps(sent), "the fallback sent PII in clear"


# ---- moderation ----

def test_a_warn_forwards_and_records_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": f"about {WARN} today"}]}
    status, _, sent = run(body)
    assert status == 200 and sent == body
    assert _steps(sink, "content_moderation")[-1]["action"] == "warned"
    _, mine, _, steps = embedded(runtime, body)
    assert mine == body and steps["content_moderation"] == "warned"
    no_content_in(sink, WARN)


def tool_output_body():
    return {"model": "gpt-4o", "messages": [
        {"role": "user", "content": "look it up"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "find", "arguments": json.dumps({"q": FLOOR, "n": 1}, separators=(",", ":"))}}]},
        {"role": "tool", "tool_call_id": "c1", "content": f"found {FLOOR} here"},
        {"role": "user", "content": "and?"}]}


def test_a_blocking_match_in_tool_output_is_redacted_with_the_notice_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    status, _, sent = run(tool_output_body())
    assert status == 200 and FLOOR not in json.dumps(sent)
    m = sent["messages"]
    assert m[2]["content"] == "found [moderated: sexual_minors] here"
    assert m[1]["tool_calls"][0]["function"]["arguments"] == '{"q":"[moderated: sexual_minors]","n":1}'
    parts = m[3]["content"]
    assert parts[0] == {"type": "text", "text": "and?"} and len(parts) == 2 and parts[1]["type"] == "text"
    assert parts[1]["text"].startswith("[AgentQila]")
    assert _steps(sink, "content_moderation")[-1]["action"] == "applied"
    _, mine, _, steps = embedded(runtime, tool_output_body())
    assert mine == sent and steps["content_moderation"] == "applied"
    no_content_in(sink, FLOOR)


def _no_request_id(body):
    """The proxy adds a request_id to its refusal; the embedded placement has none. Everything else must match."""
    return {**body, "error": {k: v for k, v in body["error"].items() if k != "request_id"}}

def test_a_floor_match_the_user_typed_is_refused_in_the_openai_shape_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": [{"type": "text", "text": f"x {FLOOR}"}]}]}
    status, raw, sent = run(body)
    assert status == 400 and sent is None, "a blocked request is never forwarded"
    err = json.loads(raw)
    assert set(err) == {"error"} and err["error"]["type"] == "invalid_request_error"
    assert err["error"]["code"] == "content_moderation" and FLOOR not in raw.decode()
    assert _steps(sink, "content_moderation")[-1]["action"] == "blocked"
    pre, _, _, steps = embedded(runtime, body)
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400
    assert _no_request_id(pre["refuse"]["body"]) == _no_request_id(err), "both placements answer the same body"
    assert steps["content_moderation"] == "blocked"
    no_content_in(sink, FLOOR)


def moderated_reply(_sent=None):
    return {"id": "chatcmpl-1", "object": "chat.completion", "choices": [
        {"index": 0, "message": {"role": "assistant", "content": f"ok {FLOOR} then", "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "find", "arguments": json.dumps({"q": FLOOR})}},
            {"id": "c3", "type": "function", "function": {"name": "find", "arguments": '{"q": "fine"}'}}]},
         "finish_reason": "tool_calls"}]}


def test_a_reply_tool_call_moderation_blocks_is_withheld_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    status, raw, _ = run(body, moderated_reply())
    assert status == 200 and FLOOR not in raw.decode()
    msg = json.loads(raw)["choices"][0]["message"]
    assert msg["content"] == ("ok [AgentQila: the rest of this reply was withheld by content moderation "
                              f"({FLOOR_LABEL})]")
    assert msg["tool_calls"][0]["function"]["arguments"] == json.dumps(
        {"withheld_by_content_moderation": FLOOR_LABEL}, separators=(",", ":"))
    assert msg["tool_calls"][1]["function"]["arguments"] == '{"q": "fine"}', "an untouched call keeps its bytes"
    assert _steps(sink, "reply_moderation")[-1]["action"] == "blocked"
    _, _, out, steps = embedded(runtime, body, reply=moderated_reply)
    assert json.loads(out) == json.loads(raw) and steps["reply_moderation"] == "blocked"
