"""Responses compression (C3 R4 Task 11, RA39; measure M5 style): the compression slots of a Responses create
request (`instructions`, `input` strings, message text, tool outputs) go through the same compressor as OpenAI chat in
the proxy (proxy/cc_proxy.py) and embedded hosts (`_core.compress_body`, family `openai_responses`), with the same
bytes. A JSON `function_call_output` becomes TOON; scan-only slots (call arguments, reasoning, metadata, built-in
tool output) are never rewritten; resent stateless history keeps the bytes it was first sent with; a body compression
does not change is forwarded with its original bytes; a compression failure forwards the uncompressed body through the
full slot guard, never unscanned. A `previous_response_id` chain resends no history, so there is nothing to keep."""
from __future__ import annotations

import http.client
import json

import pytest

import proxy_session as ps
from context_compiler import _core
from context_compiler.embedded import _BodyCompressor, _compress_family
from context_compiler.trace import TraceWriter
from test_openai_compression import _cc, log_text, rows_json  # noqa: F401

if not hasattr(_core, "compress_body"):
    pytest.skip("core built without compress_body", allow_module_level=True)

RESP = "/v1/responses"
OAI = "/v1/chat/completions"
UA = {"User-Agent": "openai-python/1.50.0"}


def reply():
    return {"id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-4o", "status": "completed",
            "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}]}],
            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}


def chat_reply():
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


@pytest.fixture(autouse=True)
def _fresh_cache():
    _core.process_cache_clear()
    yield
    _core.process_cache_clear()


@pytest.fixture
def live(monkeypatch):
    mod = ps.load_proxy("cc_proxy_responses_compression")
    sink = ps.Sink()
    s = ps.start(mod, monkeypatch, TraceWriter(sink), cc=_cc())
    monkeypatch.setattr(mod, "_safety_overrides", lambda policy: (False, None))
    state = {"n": 0}

    def send(payload, path=RESP, raw=None):
        ps.Upstream.next_json.append(reply() if path == RESP else chat_reply())
        before = len(ps.Upstream.bodies)
        data = raw if raw is not None else json.dumps(payload).encode()
        c = http.client.HTTPConnection(*s.addr, timeout=60)
        try:
            c.request("POST", path, body=data, headers={"Content-Type": "application/json", **UA})
            r = c.getresponse()
            status = r.status
            r.read()
        finally:
            c.close()
        assert status == 200, status
        state["n"] += 1
        assert s.settle(state["n"])
        assert len(ps.Upstream.bodies) == before + 1
        return ps.Upstream.bodies[-1]

    yield mod, sink, send
    s.close()


def conversation(tag, turns=1, tool=None, task="Which tables did the migration move?"):
    items = [{"role": "user", "content": [{"type": "input_text", "text": f"[{tag}] Look at the data files."}]}]
    for i in range(turns):
        items.append({"type": "function_call", "call_id": f"call_{tag}_{i}", "name": "Bash",
                      "arguments": json.dumps({"command": f"cat data{i}.json"})})
        items.append({"type": "function_call_output", "call_id": f"call_{tag}_{i}",
                      "output": tool(i) if tool else rows_json(f"{tag}{i}")})
    items.append({"role": "user", "content": task})
    return {"model": "gpt-4o", "instructions": "You are a careful assistant. Answer from the tool output only.",
            "input": items}


def test_a_json_function_call_output_becomes_toon_and_scan_only_slots_are_untouched(live):
    _, sink, send = live
    body = conversation("t1")
    body["input"].insert(1, {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "think"}]})
    body["metadata"] = {"trace": "keep me"}
    fwd = json.loads(send(body))
    sent = fwd["input"][3]["output"]
    assert sent != body["input"][3]["output"]
    assert "[40]{" in sent and '"' not in sent, sent[:120]
    assert len(sent) < len(body["input"][3]["output"]) / 2
    assert fwd["input"][2]["arguments"] == body["input"][2]["arguments"], "arguments are scanned, never compressed"
    assert fwd["input"][1] == body["input"][1] and fwd["metadata"] == body["metadata"]
    assert fwd["input"][4]["content"] == "Which tables did the migration move?"
    comps = {r["component"]: r["action"] for r in sink.rows}
    assert comps.get("json_toon") == "applied" and comps.get("secret_guard") == "passed"


def test_resent_stateless_history_is_byte_identical_on_the_next_turn(live):
    _, _, send = live
    turn1 = conversation("t2", tool=lambda i: log_text(f"r{i}"), task="Which tables did the migration move?")
    fwd1 = json.loads(send(turn1))
    tool1 = fwd1["input"][2]["output"]
    assert len(tool1) < len(turn1["input"][2]["output"]), "the selection must fire on turn 1"
    turn2 = json.loads(json.dumps(turn1))
    turn2["input"] += [{"role": "assistant", "content": [{"type": "output_text", "text": "The archive tables."}]},
                       {"role": "user", "content": "Now: which network hosts timed out?"}]
    fwd2 = json.loads(send(turn2))
    other = json.loads(_core.compress_body("openai_responses", json.dumps(turn2),
                                           json.dumps({"level": "O2", "reuse_scope": "elsewhere"})))
    assert json.loads(other["body"])["input"][2]["output"] != tool1, "the tasks must select differently"
    assert fwd2["input"][:len(fwd1["input"])] == fwd1["input"], "resent history keeps its first bytes"
    assert fwd2["instructions"] == fwd1["instructions"]


def test_an_unchanged_body_is_forwarded_with_its_original_bytes(live):
    _, _, send = live
    body = {"model": "gpt-4o", "input": [
        {"type": "function_call", "call_id": "c1", "name": "Bash", "arguments": "{\"command\": \"ls\"}"},
        {"type": "function_call_output", "call_id": "c1", "output": "README.md  src  tests"}]}
    raw = json.dumps(body, indent=2).encode()  # spacing the proxy would never write
    assert send(None, raw=raw) == raw


def test_a_previous_response_id_chain_resends_no_history_so_nothing_is_kept(live):
    _, _, send = live
    send(conversation("t3"))
    nxt = {"model": "gpt-4o", "previous_response_id": "resp_1", "input": "And what about the logs?"}
    items = json.loads(_core.compress_items("openai_responses", json.dumps(nxt)))["items"]
    assert [i["position"] for i in items] == ["input"], "the new input is the only slot: no history to keep"
    raw = json.dumps(nxt, indent=2).encode()
    assert send(None, raw=raw) == raw, "nothing changed: the original bytes"


def test_a_failing_compression_forwards_the_guarded_body_uncompressed(live, monkeypatch):
    mod, sink, send = live
    secret = "AKIAIOSFODNN7EXAMPLE"
    body = conversation("t4")
    body["input"][0]["content"][0]["text"] = f"my key is {secret}"
    real = mod.cc.intercept_value
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("compiler down")
        return real(*a, **kw)

    monkeypatch.setattr(mod.cc, "intercept_value", flaky)
    fwd = send(body)
    assert secret.encode() not in fwd, "a compression failure never forwards unscanned"
    out = json.loads(fwd)
    assert out["input"][2]["output"] == body["input"][2]["output"], "forwarded uncompressed"
    assert [r for r in sink.rows if r["component"] == "compiler" and r["action"] == "error"]


def test_the_proxy_and_the_embedded_walker_forward_the_same_bytes(live):
    _, _, send = live
    bodies = [conversation(f"p{k}", turns=k % 3 + 1) for k in range(6)]
    for body in bodies:
        fwd = send(body)
        _core.process_cache_clear()
        emb = json.loads(_core.compress_body("openai_responses", json.dumps(body), json.dumps({"level": "O2"})))
        assert emb["error"] is None
        assert fwd == emb["body"].encode("utf-8"), body["input"][0]
        _core.process_cache_clear()


def test_embedded_python_compresses_the_create_route_only():
    assert _compress_family("/v1/responses") == "openai_responses"
    assert _compress_family("/v1/responses/input_tokens") is None
    assert _compress_family("/v1/responses/resp_1") is None
    out = _BodyCompressor(2)(json.dumps(conversation("e1")).encode(), family="openai_responses", workspace="ws")
    assert "[40]{" in json.loads(out)["input"][2]["output"]


def _chat_of(resp):
    """The same conversation in chat shape, slot for slot."""
    msgs = [{"role": "system", "content": resp["instructions"]}]
    for it in resp["input"]:
        if it.get("type") == "function_call":
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": it["call_id"], "type": "function",
                 "function": {"name": it["name"], "arguments": it["arguments"]}}]})
        elif it.get("type") == "function_call_output":
            msgs.append({"role": "tool", "tool_call_id": it["call_id"], "content": it["output"]})
        else:
            c = it["content"]
            msgs.append({"role": it["role"], "content": c if isinstance(c, str) else c[0]["text"]})
    return {"model": resp["model"], "messages": msgs}


def _resp_texts(body):
    out = [body["instructions"]]
    for it in body["input"]:
        if "output" in it:
            out.append(it["output"])
        elif "content" in it:
            out.append(it["content"] if isinstance(it["content"], str) else it["content"][0]["text"])
    return out


def _tokens(xs):
    return sum(len(x.encode("utf-8")) for x in xs) / 4


def test_m5_paired_conversations_compress_alike_on_responses_and_chat(live):
    _, _, send = live
    kinds = [lambda k, i: rows_json(f"k{k}t{i}", 30 + i),
             lambda k, i: "\n".join(f"[{t:04d}] INFO step {t} ok" if t % 7 else f"[{t:04d}] ERROR step {t} failed"
                                    for t in range(200 + 10 * i)),
             lambda k, i: "<html><body>" + "".join(f"<div class='row'><p>Note {k}-{i}-{n}: fixed bug {n}.</p></div>"
                                                   for n in range(60)) + "</body></html>"]
    same = total = 0
    saved_r = saved_c = 0.0
    for k in range(20):
        body = conversation(f"m{k}", turns=3, tool=lambda i, k=k: kinds[(k + i) % 3](k, i))
        chat = _chat_of(body)
        rf = json.loads(send(body))
        _core.process_cache_clear()
        cf = json.loads(send(chat, path=OAI))
        r_slots = _resp_texts(rf)
        c_slots = [m["content"] for m in cf["messages"] if m.get("content")]
        assert len(r_slots) == len(c_slots)
        total += len(r_slots)
        same += sum(a == b for a, b in zip(r_slots, c_slots))
        saved_r += _tokens(_resp_texts(body)) - _tokens(r_slots)
        saved_c += _tokens([m["content"] for m in chat["messages"] if m.get("content")]) - _tokens(c_slots)
    ratio = saved_r / saved_c
    print(f"M5 responses: {same}/{total} slots identical to chat; tokens saved chat={saved_c:.0f} "
          f"responses={saved_r:.0f} ratio={ratio:.4f}")
    assert same == total and saved_c > 0 and ratio >= 0.99
