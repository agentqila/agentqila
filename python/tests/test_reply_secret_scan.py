"""Whole-reply scanning (C3 R3 wider context types, Task 3; plan docs/superpowers/plans/2026-10-23-c3-r3-context-types.md,
CT9 / CT10 / CT14): every text of a non-streamed reply is scanned, both families (Anthropic text blocks and tool_use
input values; OpenAI content, text parts, refusal and tool call arguments, for each choice), both placements (the proxy,
proxy/cc_proxy.py, and embedded Python on the cc-embed runtime).

In block mode the client gets the guard's marker in a text slot, and moderation's withheld-input object (reason
`secret`) in place of a tool call input holding a secret: 0 secret bytes. Warn mode forwards the reply and records
`warned`. A clean reply keeps its bytes. `response_scan` says `blocked` only when bytes were withheld, and its detail
counts the slots scanned. The two placements send the client the same reply. A reply that cannot be scanned is never
forwarded in block mode."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import _leak_corpus as lc
from context_compiler import embedded_core as ec
from test_proxy_guard import _Up, _post, _settled, _steps, live, proxy  # noqa: F401

MARKER = "[BLOCKED by guardrail 'secrets/detected']"
RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
K = lc.AWS
WITHHELD = {"withheld_by_content_moderation": "secret"}
WITHHELD_ARGS = '{"withheld_by_content_moderation":"secret"}'


def _anth(*content):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
            "content": list(content), "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 4}}


def _oai(*messages):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
            "choices": [{"index": i, "message": m, "finish_reason": "stop"} for i, m in enumerate(messages)],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}


def _call(cid, args):
    return {"id": cid, "type": "function", "function": {"name": "sh", "arguments": args}}


#: (id, family, reply, where the secret was, what the client must get there); `at` is a path into the reply.
CASES = [
    ("anth_text", "anthropic", _anth({"type": "text", "text": f"key {K}"}), ["content", 0, "text"], MARKER),
    ("anth_tool_input", "anthropic",
     _anth({"type": "text", "text": "running it"},
           {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"export K={K}", "n": 2}}),
     ["content", 1, "input"], WITHHELD),
    ("anth_nested_input", "anthropic",
     _anth({"type": "tool_use", "id": "t1", "name": "Write", "input": {"files": [{"body": f"AWS={K}"}]}}),
     ["content", 0, "input"], WITHHELD),
    ("oai_content", "openai", _oai({"role": "assistant", "content": f"key {K}"}),
     ["choices", 0, "message", "content"], MARKER),
    ("oai_text_part", "openai", _oai({"role": "assistant", "content": [{"type": "text", "text": f"key {K}"}]}),
     ["choices", 0, "message", "content", 0, "text"], MARKER),
    ("oai_refusal", "openai", _oai({"role": "assistant", "content": None, "refusal": f"no: {K}"}),
     ["choices", 0, "message", "refusal"], MARKER),
    ("oai_arguments", "openai",
     _oai({"role": "assistant", "content": None, "tool_calls": [_call("c1", json.dumps({"cmd": f"echo {K}"}))]}),
     ["choices", 0, "message", "tool_calls", 0, "function", "arguments"], WITHHELD_ARGS),
    ("oai_opaque_arguments", "openai",
     _oai({"role": "assistant", "content": None, "tool_calls": [_call("c1", f"not json {K}")]}),
     ["choices", 0, "message", "tool_calls", 0, "function", "arguments"], WITHHELD_ARGS),
    ("oai_second_choice", "openai",
     _oai({"role": "assistant", "content": "fine"}, {"role": "assistant", "content": f"key {K}"}),
     ["choices", 1, "message", "content"], MARKER),
]
IDS = [c[0] for c in CASES]
CLEAN = [
    ("anth_clean", "anthropic", _anth({"type": "text", "text": "all clear"},
                                      {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"c": "ls"}})),
    ("oai_clean", "openai", _oai({"role": "assistant", "content": "all clear", "refusal": "none",
                                  "tool_calls": [_call("c1", '{"c": "ls",  "n": 1.50}')]})),
]


def _at(v, path):
    for p in path:
        v = v[p]
    return v


def _request(family):
    if family == "anthropic":
        return lc.ANT_PATH, lc._ant(messages=[{"role": "user", "content": "hi"}])
    if family == "openai_responses":
        return lc.RESP_PATH, {"model": "gpt-4o", "input": "hi"}
    return lc.OAI_PATH, lc._oai({"role": "user", "content": "hi"})


# ---- the proxy ----

@pytest.fixture
def proxy_reply(live, monkeypatch):
    proxy, addr, sink, pg, push = live

    def run(family, reply, mode="block"):
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
        _Up.replies.append(reply)
        path, body = _request(family)
        before = len(proxy._test_handled)
        status, raw = _post(addr, body, path=path)
        assert _settled(proxy, before + 1)
        return status, raw, _steps(sink, "response_scan")[-1]
    return run


@pytest.mark.parametrize("cid,family,reply,at,want", CASES, ids=IDS)
def test_the_proxy_never_sends_a_secret_back(proxy_reply, cid, family, reply, at, want):
    status, raw, step = proxy_reply(family, reply)
    assert status == 200, raw
    assert K.encode() not in raw, "a secret reached the client"
    out = json.loads(raw)
    assert _at(out, at) == want, cid
    assert step["action"] == "blocked"
    detail = json.loads(step["detail"])
    assert detail["blocked"] >= 1 and detail["scans"] >= detail["blocked"]
    assert K not in json.dumps(step)


@pytest.mark.parametrize("cid,family,reply,at,want", CASES, ids=IDS)
def test_the_proxy_warn_mode_forwards_and_records(proxy_reply, cid, family, reply, at, want):
    status, raw, step = proxy_reply(family, reply, mode="warn")
    assert status == 200 and json.loads(raw) == reply
    assert step["action"] == "warned" and json.loads(step["detail"])["blocked"] == 0
    assert K not in json.dumps(step)


@pytest.mark.parametrize("cid,family,reply", CLEAN, ids=[c[0] for c in CLEAN])
def test_the_proxy_forwards_a_clean_reply_byte_for_byte(proxy_reply, cid, family, reply):
    status, raw, step = proxy_reply(family, reply)
    assert status == 200 and raw == json.dumps(reply).encode()
    assert step["action"] == "passed"
    detail = json.loads(step["detail"])  # the tool_calls sub-stage rides in the same row
    assert {k: detail[k] for k in ("scans", "blocked", "warned")} == {"scans": 3 if family == "openai" else 2,
                                                                      "blocked": 0, "warned": 0}


def test_an_untouched_tool_call_keeps_its_arguments(proxy_reply):
    reply = _oai({"role": "assistant", "content": None, "tool_calls": [
        _call("c1", json.dumps({"cmd": f"echo {K}"})), _call("c2", '{"b": 1,  "a": "x"}')]})
    _, raw, _ = proxy_reply("openai", reply)
    calls = json.loads(raw)["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["arguments"] == WITHHELD_ARGS and calls[0]["id"] == "c1"
    assert calls[1]["function"]["arguments"] == '{"b": 1,  "a": "x"}'


@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_a_reply_that_cannot_be_scanned_is_refused_in_block_mode(proxy_reply, live, monkeypatch, family):
    proxy = live[0]

    class PanicException(BaseException):
        pass

    def boom(*a, **k):
        raise PanicException("walker")
    monkeypatch.setattr(proxy._core, "shape_reply_slots", boom)
    reply = CASES[0][2] if family == "anthropic" else CASES[3][2]
    status, raw, step = proxy_reply(family, reply)
    assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw
    assert step["action"] == "error"
    status, raw, step = proxy_reply(family, reply, mode="warn")  # secrets relaxed: forwarded, the error recorded
    assert status == 200 and json.loads(raw) == reply and step["action"] == "error"


# ---- embedded Python (the cc-embed runtime through the Python binding) ----

def _runtime(mode):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["provider"]["on_secrets"] = mode
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    return rt, world["config"]["now"]


@pytest.fixture(scope="module")
def runtimes():
    return {m: _runtime(m) for m in ("block", "warn")}


def embedded_reply(runtimes, family, reply, mode="block"):
    rt, now = runtimes[mode]
    call = rt.call("req-reply", now)
    path, body = _request(family)
    sent = json.dumps(body).encode()
    pre = call.pre(path, {}, sent)
    assert pre["action"] == "forward", pre["refuse"]
    admit = call.admit(pre["body"] or sent)
    assert admit["action"] == "forward", admit["refuse"]
    raw = json.dumps(reply).encode()
    out = call.reply(200, raw)
    assert out["ok"] and out["refuse"] is None, out
    steps = {(s["component"] if isinstance(s, dict) else s[0]): (s["action"] if isinstance(s, dict) else s[1])
             for s in call.close()["steps"]}
    return out["body"], (out["body"] or raw), steps


@pytest.mark.parametrize("cid,family,reply,at,want", CASES, ids=IDS)
def test_embedded_never_sends_a_secret_back(runtimes, cid, family, reply, at, want):
    changed, raw, steps = embedded_reply(runtimes, family, reply)
    assert changed is not None and K.encode() not in raw
    assert _at(json.loads(raw), at) == want, cid
    assert steps["response_scan"] == "blocked"
    _, raw, steps = embedded_reply(runtimes, family, reply, mode="warn")
    assert json.loads(raw) == reply and steps["response_scan"] == "warned"


@pytest.mark.parametrize("cid,family,reply", CLEAN, ids=[c[0] for c in CLEAN])
def test_embedded_keeps_a_clean_reply(runtimes, cid, family, reply):
    changed, _, steps = embedded_reply(runtimes, family, reply)
    assert changed is None and steps["response_scan"] == "passed"


@pytest.mark.parametrize("cid,family,reply,at,want", CASES, ids=IDS)
def test_both_placements_send_the_same_reply(proxy_reply, runtimes, cid, family, reply, at, want):
    _, raw_proxy, step = proxy_reply(family, reply)
    _, raw_embedded, steps = embedded_reply(runtimes, family, reply)
    assert json.loads(raw_proxy) == json.loads(raw_embedded), cid
    assert step["action"] == steps["response_scan"]


# ---- fix round 1: the reply block failing for any other reason never forwards an unscanned reply ----

def _raising_block(proxy, monkeypatch):
    def boom():
        raise RuntimeError("reply block failed")
    monkeypatch.setattr(proxy, "_reply_moderator", boom)  # called inside the reply-handling block


@pytest.mark.parametrize("family,reply", [("anthropic", CASES[1][2]), ("openai", CASES[6][2]),
                                          ("anthropic", f"plain text {K}")], ids=["anth", "oai", "not_json"])
def test_a_failing_reply_block_refuses_a_secret_in_block_mode(proxy_reply, live, monkeypatch, family, reply):
    _raising_block(live[0], monkeypatch)
    status, raw, step = proxy_reply(family, reply)
    assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw
    assert step["action"] == "error" and K not in json.dumps(step)


@pytest.mark.parametrize("family,reply", [("anthropic", CLEAN[0][2]), ("openai", CLEAN[1][2]),
                                          ("anthropic", "plain clean text")], ids=["anth", "oai", "not_json"])
def test_a_failing_reply_block_forwards_a_clean_reply_unchanged(proxy_reply, live, monkeypatch, family, reply):
    _raising_block(live[0], monkeypatch)
    status, raw, step = proxy_reply(family, reply)
    assert status == 200 and raw == json.dumps(reply).encode()
    assert step["action"] == "skipped"


def test_a_failing_reply_block_in_warn_mode_forwards_and_records(proxy_reply, live, monkeypatch):
    _raising_block(live[0], monkeypatch)
    status, raw, step = proxy_reply("anthropic", CASES[0][2], mode="warn")
    assert status == 200 and json.loads(raw) == CASES[0][2]
    assert step["action"] == "warned" and K not in json.dumps(step)


def test_a_failing_reply_block_with_no_working_scan_is_refused(proxy_reply, live, monkeypatch):
    proxy = live[0]
    _raising_block(proxy, monkeypatch)

    def no_scan(*a, **k):
        raise RuntimeError("guard down")
    monkeypatch.setattr(proxy, "_check_response_text", no_scan)
    status, raw, step = proxy_reply("anthropic", "plain clean text")
    assert status == 503 and b"secret_guard_unavailable" in raw
    assert step["action"] == "error"


# ---- OpenAI Responses (C3 R4 Task 5, RA18 / RA20): every scanned row of the reply table, both placements ----

def _resp(*output, **fields):
    return {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o", "output": list(output),
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}, **fields}


def _msg(*parts):
    return {"type": "message", "role": "assistant", "content": list(parts)}


def _out_text(text, annotations=()):
    return {"type": "output_text", "text": text, "annotations": list(annotations)}


RESP_CASES = [
    ("output_text", _resp(_msg(_out_text(f"key {K}"))), ["output", 0, "content", 0, "text"], MARKER),
    ("refusal", _resp(_msg({"type": "refusal", "refusal": f"no: {K}"})), ["output", 0, "content", 0, "refusal"], MARKER),
    ("function_call", _resp({"type": "function_call", "call_id": "c1", "name": "sh",
                             "arguments": json.dumps({"cmd": f"echo {K}", "n": 1})}),
     ["output", 0, "arguments"], WITHHELD_ARGS),
    ("custom_tool_call", _resp({"type": "custom_tool_call", "call_id": "c1", "name": "sh", "input": f"run {K}"}),
     ["output", 0, "input"], WITHHELD_ARGS),
    ("reasoning_summary", _resp({"type": "reasoning", "id": "rs1", "summary": [{"type": "summary_text", "text": f"think {K}"}]}),
     ["output", 0, "summary", 0, "text"], MARKER),
    ("local_shell_call", _resp({"type": "local_shell_call", "call_id": "c1", "action": {"type": "exec", "command": ["echo", K]}}),
     ["output", 0, "action", "command", 1], WITHHELD_ARGS),
    ("apply_patch_call", _resp({"type": "apply_patch_call", "call_id": "c1",
                                "operation": {"type": "update_file", "path": "a", "diff": f"+{K}"}}),
     ["output", 0, "operation", "diff"], WITHHELD_ARGS),
    ("file_search_result", _resp({"type": "file_search_call", "id": "f1", "queries": ["a"], "results": [{"text": f"doc {K}"}]}),
     ["output", 0, "results", 0, "text"], MARKER),
    ("code_interpreter_logs", _resp({"type": "code_interpreter_call", "id": "ci", "code": "1",
                                     "outputs": [{"type": "logs", "logs": f"log {K}"}]}),
     ["output", 0, "outputs", 0, "logs"], MARKER),
]
RESP_IDS = [c[0] for c in RESP_CASES]
RESP_CLEAN = _resp(_msg(_out_text("all clear")),
                   {"type": "function_call", "call_id": "c1", "name": "sh", "arguments": '{"c": "ls",  "n": 1.50}'},
                   {"type": "web_search_call", "id": "w", "status": "completed", "action": {"type": "search", "query": "rust"}})
HOLOGRAM = _resp(_msg(_out_text("fine")), {"type": "hologram", "payload": f"secret {K}"})
NOTICE = {"type": "message", "role": "assistant",
          "content": [{"type": "output_text", "text": '[cc: output item "hologram" withheld: not governed]', "annotations": []}]}


@pytest.mark.parametrize("cid,reply,at,want", RESP_CASES, ids=RESP_IDS)
def test_the_proxy_never_sends_a_secret_back_in_a_responses_reply(proxy_reply, cid, reply, at, want):
    status, raw, step = proxy_reply("openai_responses", reply)
    assert status == 200, raw
    assert K.encode() not in raw, "a secret reached the client"
    assert _at(json.loads(raw), at) == want, cid
    assert step["action"] == "blocked"
    detail = json.loads(step["detail"])
    assert detail["blocked"] >= 1 and detail["slots"] >= detail["blocked"] and detail["unknown_items"] == 0
    assert K not in json.dumps(step)


@pytest.mark.parametrize("cid,reply,at,want", RESP_CASES, ids=RESP_IDS)
def test_the_proxy_warn_mode_forwards_a_responses_reply_and_records(proxy_reply, cid, reply, at, want):
    status, raw, step = proxy_reply("openai_responses", reply, mode="warn")
    assert status == 200 and json.loads(raw) == reply
    assert step["action"] == "warned" and json.loads(step["detail"])["blocked"] == 0
    assert K not in json.dumps(step)


def test_the_proxy_forwards_a_clean_responses_reply_byte_for_byte(proxy_reply):
    status, raw, step = proxy_reply("openai_responses", RESP_CLEAN)
    assert status == 200 and raw == json.dumps(RESP_CLEAN).encode()
    assert step["action"] == "passed"
    detail = json.loads(step["detail"])
    assert {k: detail[k] for k in ("scans", "blocked", "warned", "unknown_items")} == {
        "scans": 3, "blocked": 0, "warned": 0, "unknown_items": 0}


def test_an_unknown_output_item_is_replaced_by_a_notice_in_both_placements(proxy_reply, runtimes):
    status, raw, step = proxy_reply("openai_responses", HOLOGRAM)
    assert status == 200 and K.encode() not in raw
    out = json.loads(raw)
    assert out["output"][1] == NOTICE and out["output"][0] == HOLOGRAM["output"][0]
    assert json.loads(step["detail"])["unknown_items"] == 1
    _, raw_embedded, steps = embedded_reply(runtimes, "openai_responses", HOLOGRAM)
    assert json.loads(raw_embedded) == out and steps["response_scan"] == "passed"


@pytest.mark.parametrize("cid,reply,at,want", RESP_CASES, ids=RESP_IDS)
def test_embedded_never_sends_a_secret_back_in_a_responses_reply(runtimes, cid, reply, at, want):
    changed, raw, steps = embedded_reply(runtimes, "openai_responses", reply)
    assert changed is not None and K.encode() not in raw
    assert _at(json.loads(raw), at) == want, cid
    assert steps["response_scan"] == "blocked"
    _, raw, steps = embedded_reply(runtimes, "openai_responses", reply, mode="warn")
    assert json.loads(raw) == reply and steps["response_scan"] == "warned"


def test_embedded_keeps_a_clean_responses_reply(runtimes):
    changed, _, steps = embedded_reply(runtimes, "openai_responses", RESP_CLEAN)
    assert changed is None and steps["response_scan"] == "passed"


@pytest.mark.parametrize("cid,reply,at,want", RESP_CASES, ids=RESP_IDS)
def test_both_placements_send_the_same_responses_reply(proxy_reply, runtimes, cid, reply, at, want):
    _, raw_proxy, step = proxy_reply("openai_responses", reply)
    _, raw_embedded, steps = embedded_reply(runtimes, "openai_responses", reply)
    assert json.loads(raw_proxy) == json.loads(raw_embedded), cid
    assert step["action"] == steps["response_scan"]


def test_a_responses_reply_that_cannot_be_scanned_is_refused_in_block_mode(proxy_reply, live, monkeypatch):
    proxy = live[0]

    class PanicException(BaseException):
        pass

    def boom(*a, **k):
        raise PanicException("walker")
    monkeypatch.setattr(proxy._core, "shape_reply_slots", boom)
    status, raw, step = proxy_reply("openai_responses", RESP_CASES[0][1])
    assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw
    assert step["action"] == "error"


def test_unknown_items_that_cannot_be_checked_are_never_forwarded(proxy_reply, live, monkeypatch):
    proxy = live[0]

    def boom(*a, **k):
        raise ValueError("bad_body")
    monkeypatch.setattr(proxy._core, "shape_reply_unknown_items", boom)
    for mode in ("block", "warn"):
        status, raw, _ = proxy_reply("openai_responses", HOLOGRAM, mode=mode)
        assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw
