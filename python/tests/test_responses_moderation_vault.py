"""Responses request moderation and the PII vault (C3 R4 Task 4, RA8 / RA9), in both placements: the proxy
(proxy/cc_proxy.py) and embedded Python (the cc-embed runtime). An email in `instructions`, a user part, a
`function_call_output` and `function_call.arguments` reaches the provider as one token; the moderation warn, the
redact-with-notice and the floor refusal (OpenAI shape) use the golden lexicon. Fail mode: a vault that cannot be built,
a failing tokenize and a failing slot walk all end in one-way redaction, never PII in clear."""
from __future__ import annotations

import json
from pathlib import Path

import _leak_corpus as lc
from test_openai_moderation_vault import (EMAIL, FLOOR, WARN, KEY, UA, RUNTIME_DIR, lexicon, no_content_in, oai,  # noqa: F401
                                          runtime, steps_of, _args)
from test_proxy_guard import _post, _settled, _steps, live, proxy  # noqa: F401

PATH = lc.RESP_PATH


def request():
    return {"model": "gpt-4o", "instructions": f"be brief, reply to {EMAIL}", "input": [
        {"role": "user", "content": [{"type": "input_text", "text": f"mail {EMAIL} please"}]},
        {"type": "function_call", "call_id": "c1", "name": "send", "arguments": _args(EMAIL)},
        {"type": "function_call_output", "call_id": "c1", "output": f"sent to {EMAIL}"},
        {"role": "user", "content": "did it work?"}]}


def embedded(runtime, body):
    rt, now = runtime
    call = rt.call("req-t4", now)
    raw = json.dumps(body).encode()
    pre = call.pre(PATH, {}, raw)
    if pre["action"] != "forward":
        return pre, None, steps_of(call)
    sent = pre["body"] or raw
    return pre, json.loads(sent), steps_of(call)


def assert_tokenized(sent):
    assert EMAIL not in json.dumps(sent), "PII reached the provider"
    t = sent["input"][2]["output"][len("sent to "):]
    assert t and t != EMAIL and "[EMAIL" not in t
    assert sent["instructions"] == f"be brief, reply to {t}"
    assert sent["input"][0]["content"][0]["text"] == f"mail {t} please"
    assert sent["input"][1]["arguments"] == _args(t), "key order and numbers kept"
    assert sent["input"][3]["content"] == "did it work?"
    return t


def test_the_provider_sees_tokens_in_every_place_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    status, _, sent = run(request(), path=PATH)
    assert status == 200
    t = assert_tokenized(sent)
    step = _steps(sink, "pii_vault")[-1]
    assert step["action"] == "applied" and json.loads(step["detail"])["minted"] == 1
    _, mine, steps = embedded(runtime, request())
    assert assert_tokenized(mine) == t and mine == sent, "both placements forward the same body"
    assert steps["pii_vault"] == "applied"
    no_content_in(sink, EMAIL, t)


def test_a_vault_that_cannot_be_built_redacts_pii_instead(oai, monkeypatch):
    proxy, sink, run = oai

    def boom(*a, **k):
        raise RuntimeError("vault")
    monkeypatch.setattr(proxy._core, "RequestVault", boom)
    status, _, sent = run(request(), path=PATH, redact_pii=None)
    assert status == 200 and EMAIL not in json.dumps(sent), "the vault-unavailable fallback sent PII in clear"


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
    status, _, sent = run(request(), path=PATH)
    assert status == 200 and EMAIL not in json.dumps(sent)


def test_a_vault_walker_failure_redacts_pii_instead(oai, monkeypatch):
    proxy, sink, run = oai

    def boom(*a, **k):
        raise RuntimeError("walker")
    monkeypatch.setattr(proxy, "_vault_tokenize_slots", boom)
    status, _, sent = run(request(), path=PATH)
    assert status == 200 and EMAIL not in json.dumps(sent)
    assert _steps(sink, "pii_vault")[-1]["action"] == "error"


def test_a_warn_forwards_and_records_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    body = {"model": "gpt-4o", "input": [{"role": "user", "content": [{"type": "input_text", "text": f"about {WARN} today"}]}]}
    status, _, sent = run(body, path=PATH)
    assert status == 200 and sent == body
    assert _steps(sink, "content_moderation")[-1]["action"] == "warned"
    _, mine, steps = embedded(runtime, body)
    assert mine == body and steps["content_moderation"] == "warned"
    no_content_in(sink, WARN)


def tool_output_body():
    return {"model": "gpt-4o", "input": [
        {"role": "user", "content": "look it up"},
        {"type": "function_call", "call_id": "c1", "name": "find",
         "arguments": json.dumps({"q": FLOOR, "n": 1}, separators=(",", ":"))},
        {"type": "function_call_output", "call_id": "c1", "output": f"found {FLOOR} here"},
        {"role": "user", "content": "and?"}]}


def test_a_blocking_match_in_tool_output_is_redacted_with_the_notice_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    status, _, sent = run(tool_output_body(), path=PATH)
    assert status == 200 and FLOOR not in json.dumps(sent)
    i = sent["input"]
    assert i[2]["output"] == "found [moderated: sexual_minors] here"
    assert i[1]["arguments"] == '{"q":"[moderated: sexual_minors]","n":1}'
    parts = i[3]["content"]
    assert parts[0] == {"type": "input_text", "text": "and?"} and len(parts) == 2 and parts[1]["type"] == "input_text"
    assert parts[1]["text"].startswith("[AgentQila]")
    assert _steps(sink, "content_moderation")[-1]["action"] == "applied"
    _, mine, steps = embedded(runtime, tool_output_body())
    assert mine == sent and steps["content_moderation"] == "applied"
    no_content_in(sink, FLOOR)


def _no_request_id(body):
    """The proxy adds a request_id to its refusal; the embedded placement has none. Everything else must match."""
    return {**body, "error": {k: v for k, v in body["error"].items() if k != "request_id"}}

def test_a_floor_match_the_user_typed_is_refused_in_the_openai_shape_in_both_placements(oai, runtime, lexicon):
    proxy, sink, run = oai
    for body in ({"model": "gpt-4o", "input": f"x {FLOOR}"},
                 {"model": "gpt-4o", "input": [{"role": "user", "content": [{"type": "input_text", "text": f"x {FLOOR}"}]}]}):
        status, raw, sent = run(body, path=PATH)
        assert status == 400 and sent is None, "a blocked request is never forwarded"
        err = json.loads(raw)
        assert set(err) == {"error"} and err["error"]["type"] == "invalid_request_error"
        assert err["error"]["code"] == "content_moderation" and FLOOR not in raw.decode()
        assert _steps(sink, "content_moderation")[-1]["action"] == "blocked"
        pre, _, steps = embedded(runtime, body)
        assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400
        assert _no_request_id(pre["refuse"]["body"]) == _no_request_id(err), "both placements answer the same body"
        assert steps["content_moderation"] == "blocked"
    no_content_in(sink, FLOOR)


def test_instructions_are_not_moderated(oai, runtime, lexicon):
    proxy, sink, run = oai
    body = {"model": "gpt-4o", "instructions": f"never say {FLOOR}", "input": "hi"}
    status, _, sent = run(body, path=PATH)
    assert status == 200 and sent is not None


# ---- Task 5: the whole reply (RA19 / RA21) ----

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "responses_annotations.json").read_text(encoding="utf-8"))


def reply_for(t):
    """A reply echoing the token in every restored place, with the recorded citations after a leading mention."""
    part = FIXTURE["reply"]["output"][1]["content"][0]
    lead = f"Mail {t} first. "
    shift = len(lead)  # Python len() is code points, the unit the fixture pins
    anns = [{**a, "start_index": a["start_index"] + shift, "end_index": a["end_index"] + shift}
            for a in part["annotations"]]
    return {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o",
            "instructions": f"be brief, reply to {t}",
            "output": [
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": lead + part["text"], "annotations": anns},
                    {"type": "refusal", "refusal": f"not {t}"}]},
                {"type": "function_call", "call_id": "c2", "name": "send", "arguments": _args(t)},
                {"type": "reasoning", "id": "r1", "summary": [{"type": "summary_text", "text": f"tell {t}"}]},
                {"type": "local_shell_call", "call_id": "c3", "action": {"type": "exec", "command": ["mail", t]}}],
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}}


def assert_restored(out, t):
    assert t not in json.dumps(out), "a vault token reached the client"
    assert out["instructions"] == f"be brief, reply to {EMAIL}"
    content = out["output"][0]["content"]
    assert content[0]["text"].startswith(f"Mail {EMAIL} first. ") and content[1]["refusal"] == f"not {EMAIL}"
    assert json.loads(out["output"][1]["arguments"]) == {"to": EMAIL, "n": 2, "cc": [EMAIL]}
    assert out["output"][2]["summary"][0]["text"] == f"tell {EMAIL}"
    assert out["output"][3]["action"]["command"] == ["mail", EMAIL]
    anns = content[0]["annotations"]
    assert [content[0]["text"][a["start_index"]:a["end_index"]] for a in anns] == FIXTURE["cited"]  # code points


def test_the_client_gets_the_originals_in_a_whole_responses_reply_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    _, _, first = run(request(), path=PATH)
    t = first["instructions"][len("be brief, reply to "):]
    status, raw, _ = run(request(), reply_for(t), path=PATH)
    assert status == 200
    assert_restored(json.loads(raw), t)
    step = _steps(sink, "vault_restore")[-1]
    assert step["action"] == "applied" and json.loads(step["detail"])["restored"] == 7
    rt, now = runtime
    call = rt.call("req-t5r", now)
    pre = call.pre(PATH, {}, json.dumps(request()).encode())
    sent = pre["body"] or json.dumps(request()).encode()
    assert call.admit(sent)["action"] == "forward"
    r = call.reply(200, json.dumps(reply_for(t)).encode())
    assert r["ok"] and r["refuse"] is None and r["body"] is not None
    assert json.loads(r["body"]) == json.loads(raw), "both placements send the client the same reply"
    assert steps_of(call)["vault_restore"] == "applied"
    no_content_in(sink, EMAIL, t)


def guarded_reply():
    """C3 R4 Task 13 (the Task 5 ruling): the fixture's `guarded` part: an emoji in the lead, a secret, and a citation
    over the secret plus one over the emoji word, in code points."""
    g = FIXTURE["guarded"]
    text = g["lead"] + lc.AWS + g["tail"]
    start = len(g["lead"])  # code points (Python len), the unit the fixture pins
    anns = []
    for a in g["annotations"]:
        a = {k: v for k, v in a.items() if k != "start_from"}
        if "start_index" not in a:
            a.update(start_index=start, end_index=start + len(lc.AWS))
        anns.append(a)
    return {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o",
            "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": text, "annotations": anns}]}],
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}}


def test_a_citation_over_guard_replaced_text_is_dropped_in_both_placements(oai, runtime):
    proxy, sink, run = oai
    status, raw, _ = run({"model": "gpt-4o", "input": "what is the key?"}, guarded_reply(), path=PATH)
    assert status == 200
    out = json.loads(raw)
    part = out["output"][0]["content"][0]
    assert lc.AWS not in raw.decode() and part["text"] == "[BLOCKED by guardrail 'secrets/detected']"
    assert part["annotations"] == [], "no index into replaced text reaches the client"
    rt, now = runtime
    call = rt.call("req-t13a", now)
    body = json.dumps({"model": "gpt-4o", "input": "what is the key?"}).encode()
    pre = call.pre(PATH, {}, body)
    assert call.admit(pre["body"] or body)["action"] == "forward"
    r = call.reply(200, json.dumps(guarded_reply()).encode())
    assert r["ok"] and r["body"] is not None
    assert json.loads(r["body"]) == out, "both placements send the client the same reply"
