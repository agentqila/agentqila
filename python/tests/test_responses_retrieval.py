"""Stored responses come back through the guard (C3 R4 Task 6, RA16 / RA17 / RA34, RM11 retrieval half): `GET
/v1/responses/{id}`, `GET …/input_items` and `POST …/cancel` replies are scanned, moderated and (for a vault token this
call did not mint) left and counted; `DELETE` is forwarded; none of them is counted or charged. A streamed retrieve is
refused 503 `stream_guard_unavailable` until the stream observer holds it (Task 7), `starting_after` 400
`responses_resume_unsupported`. `/v1/conversations*` is governed by Task 12 (test_responses_conversations.py). Both placements: the proxy
(proxy/cc_proxy.py, over the fake provider) and embedded Python (the cc-embed runtime)."""
from __future__ import annotations

import http.client
import json
import time
from pathlib import Path

import pytest

import _leak_corpus as lc
import fake_gateways as fg
import proxy_session as ps
from context_compiler import embedded_core as ec
from context_compiler.trace import TraceWriter

K = lc.AWS
MARKER = "[BLOCKED by guardrail 'secrets/detected']"
WITHHELD_ARGS = '{"withheld_by_content_moderation":"secret"}'
TOKEN = "EMAIL_0123456789ab"  # a vault token this call did not mint
AUTH = {"Authorization": "Bearer sk-test-openai-0001"}
RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
USAGE = {"input": 500, "cache_read": 0, "output": 120}


def _msg(*parts):
    return {"type": "message", "role": "assistant", "content": list(parts)}


def _text(text):
    return {"type": "output_text", "text": text, "annotations": []}


def _resp(*output, **fields):
    return {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o", "output": list(output),
            "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}, **fields}


def _items(*data):
    return {"object": "list", "data": list(data), "first_id": "i1", "last_id": "i9", "has_more": False}


def _user(text):
    return {"type": "message", "id": "m1", "role": "user", "content": [{"type": "input_text", "text": text}]}


SECRET_STORED = _resp(_msg(_text(f"key {K}")),
                      {"type": "function_call", "call_id": "c1", "name": "sh",
                       "arguments": json.dumps({"cmd": f"echo {K}"})})
SECRET_ITEMS = _items(_user(f"my key is {K}"),
                      {"type": "function_call_output", "call_id": "c1", "output": f"out {K}"},
                      {"type": "function_call", "call_id": "c2", "name": "sh",
                       "arguments": json.dumps({"cmd": f"echo {K}"})})
HOLOGRAM = _resp(_msg(_text("fine")), {"type": "hologram", "payload": f"secret {K}"})
HOLOGRAM_ITEMS = _items(_user("hello"), {"type": "hologram", "payload": f"secret {K}"})
NOTICE = {"type": "message", "role": "assistant",
          "content": [{"type": "output_text", "text": '[cc: output item "hologram" withheld: not governed]',
                       "annotations": []}]}


# ── the proxy ─────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_responses_retrieval_test")


class _Env:
    def __init__(self, s, sink, fake, charges):
        self.s, self.sink, self.fake, self.charges = s, sink, fake, charges
        self.items = _items()

    def request(self, method, path, body=None):
        host, port = self.s.addr
        c = http.client.HTTPConnection(host, port, timeout=10)
        try:
            data = None if body is None else json.dumps(body).encode()
            c.request(method, path, body=data, headers={**AUTH, **({"Content-Type": "application/json"} if data else {})})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def store(self, response):
        self.fake.stored[response["id"]] = response

    def steps(self, component):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            out = [{**r, "detail": (json.loads(r["detail"]) if isinstance(r.get("detail"), str) else r.get("detail")) or {}}
                   for r in self.sink.rows if r["component"] == component]
            if out:
                return out
            time.sleep(0.02)
        return []

    def upstream_paths(self):
        return [(r["method"], r["path"]) for r in self.fake.requests]


@pytest.fixture
def env(proxy, monkeypatch):
    sink = ps.Sink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink))
    fake = fg.FakeProvider(corpus=[], default_usage=USAGE)
    real = fake._responses_route
    holder = {}

    def route(method, path, headers, body):
        if method == "GET" and path.endswith("/input_items") and "items" in holder:
            return fg.jresp(200, holder["items"], [])
        return real(method, path, headers, body)

    fake._responses_route = route
    served = fg.serve(fake)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
    charges = []
    monkeypatch.setattr(proxy, "_budget_charge", lambda meta, usage: charges.append((meta, usage)))
    e = _Env(s, sink, fake, charges)
    e.holder = holder
    try:
        yield e
    finally:
        s.close()
        served.close()


def _at(v, path):
    for p in path:
        v = v[p]
    return v


def test_a_secret_withheld_at_create_time_is_zero_bytes_in_a_retrieve(env):
    env.store(SECRET_STORED)
    status, raw = env.request("GET", "/v1/responses/resp_1")
    assert status == 200 and K.encode() not in raw
    out = json.loads(raw)
    assert _at(out, ["output", 0, "content", 0, "text"]) == MARKER
    assert _at(out, ["output", 1, "arguments"]) == WITHHELD_ARGS
    step = env.steps("response_scan")[-1]
    assert step["action"] == "blocked" and step["detail"]["blocked"] == 2
    assert K not in json.dumps(env.sink.rows), "a secret reached the trace"


def test_a_secret_in_the_input_items_is_zero_bytes(env):
    env.store(_resp())
    env.holder["items"] = SECRET_ITEMS
    status, raw = env.request("GET", "/v1/responses/resp_1/input_items")
    assert status == 200 and K.encode() not in raw
    out = json.loads(raw)
    assert _at(out, ["data", 0, "content", 0, "text"]) == MARKER
    assert _at(out, ["data", 1, "output"]) == MARKER
    assert _at(out, ["data", 2, "arguments"]) == WITHHELD_ARGS
    assert out["first_id"] == "i1" and out["has_more"] is False
    assert env.steps("response_scan")[-1]["action"] == "blocked"


def test_a_cancel_reply_is_guarded(env):
    env.store(SECRET_STORED)
    status, raw = env.request("POST", "/v1/responses/resp_1/cancel", {})
    assert status == 200 and K.encode() not in raw
    assert json.loads(raw)["status"] == "cancelled"
    assert env.steps("response_scan")[-1]["action"] == "blocked"
    status, raw = env.request("POST", "/v1/responses/resp_1/cancel")  # no body at all
    assert status == 200 and K.encode() not in raw


def test_a_cancel_that_carries_a_body_is_refused(env):
    env.store(SECRET_STORED)
    status, raw = env.request("POST", "/v1/responses/resp_1/cancel", {"input": f"leak {K}"})
    assert status == 400 and b"invalid_body" in raw
    assert not [p for m, p in env.upstream_paths() if p.endswith("/cancel")], "a body was forwarded unscanned"


def test_unknown_items_are_replaced_by_a_notice(env):
    env.store(HOLOGRAM)
    status, raw = env.request("GET", "/v1/responses/resp_1")
    assert status == 200 and K.encode() not in raw
    assert json.loads(raw)["output"][1] == NOTICE
    env.holder["items"] = HOLOGRAM_ITEMS
    status, raw = env.request("GET", "/v1/responses/resp_1/input_items")
    assert status == 200 and K.encode() not in raw
    out = json.loads(raw)
    assert out["data"][0]["content"][0]["text"] == "hello" and out["data"][1] == NOTICE


def test_a_vault_token_in_a_stored_copy_is_left_and_counted(env):
    env.store(_resp(_msg(_text(f"mail {TOKEN} and {TOKEN}"))))
    status, raw = env.request("GET", "/v1/responses/resp_1")
    assert status == 200 and json.loads(raw)["output"][0]["content"][0]["text"] == f"mail {TOKEN} and {TOKEN}"
    d = env.steps("vault_restore")[-1]["detail"]
    assert d["restored"] == 0 and d["vault_unrestored"] == 2 and d["minted"] == 0
    assert TOKEN not in json.dumps(env.sink.rows), "a token reached the trace"


def test_a_clean_stored_copy_keeps_its_bytes(env):
    clean = _resp(_msg(_text("all clear")))
    env.store(clean)
    status, raw = env.request("GET", "/v1/responses/resp_1")
    assert status == 200 and json.loads(raw) == clean
    assert env.steps("response_scan")[-1]["action"] == "passed"


def test_delete_is_forwarded_and_nothing_is_charged(env):
    env.store(SECRET_STORED)
    status, raw = env.request("DELETE", "/v1/responses/resp_1")
    assert status == 200 and json.loads(raw)["deleted"] is True
    assert ("DELETE", "/v1/responses/resp_1") in env.upstream_paths()
    env.store(SECRET_STORED)
    for m, p, b in (("GET", "/v1/responses/resp_1", None), ("GET", "/v1/responses/resp_1/input_items", None),
                    ("POST", "/v1/responses/resp_1/cancel", {})):
        assert env.request(m, p, b)[0] == 200
    time.sleep(0.2)
    assert env.charges == [] and env.s.proxy.pg_sink.usage == []
    assert not env.s.proxy._budget_counted("/v1/responses/resp_1/cancel")


def test_a_resume_is_refused_and_never_forwarded(env):
    env.store(SECRET_STORED)
    status, raw = env.request("GET", "/v1/responses/resp_1?stream=true&starting_after=3")
    assert status == 400 and b"responses_resume_unsupported" in raw
    assert env.upstream_paths() == [], "a refused call reached the provider"


@pytest.mark.parametrize("query", ["stream=true", "stream=1", "STREAM=TRUE"])
def test_a_streamed_retrieve_is_held_by_the_observer(env, query):
    """Task 7 replaces Task 6's interim 503: a streamed retrieve goes through the Responses observer (RA22-RA27)."""
    import _stream_leak as sl
    env.store(SECRET_STORED)
    text = f"{sl.filler(300)} key {K} {sl.filler(300)}"
    env.fake.stored_streams["resp_1"] = sl.responses_sse(sl.responses_events([("output_text", sl.split(text, [305, 310]))]))
    status, raw = env.request("GET", f"/v1/responses/resp_1?{query}")
    assert status == 200 and K.encode() not in raw
    got = sl.payloads_of(raw)
    sl.assert_rm1(got, query, [("output_text", [])], K)
    assert env.steps("response_scan")[-1]["action"] == "blocked"
    del env.fake.stored_streams["resp_1"]
    status, raw = env.request("GET", "/v1/responses/resp_1?stream=false")  # a whole retrieve is unaffected
    assert status == 200 and K.encode() not in raw


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/v1/conversations/conv_1/other", None), ("DELETE", "/v1/conversations", None),
    ("POST", "/v1/responses/x/export", {}), ("GET", "/v1/responses/resp_1/other", None)])
def test_conversations_and_other_paths_stay_refused(env, method, path, body):
    status, raw = env.request(method, path, body)
    assert status == 400 and b"responses_path_unsupported" in raw
    assert env.upstream_paths() == []


def test_a_reply_that_cannot_be_scanned_is_refused(env, proxy, monkeypatch):
    env.store(SECRET_STORED)

    class PanicException(BaseException):
        pass

    def boom(*a, **k):
        raise PanicException("walker")
    monkeypatch.setattr(proxy._core, "shape_reply_slots", boom)
    for path in ("/v1/responses/resp_1", "/v1/responses/resp_1/input_items"):
        status, raw = env.request("GET", path)
        assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw


def test_a_stale_core_refuses_the_retrieval_routes(env, proxy, monkeypatch):
    env.store(SECRET_STORED)
    monkeypatch.setattr(proxy, "RESPONSES_FUNCTIONS", ("not_a_binding",))
    status, raw = env.request("GET", "/v1/responses/resp_1")
    assert status in (400, 503) and K.encode() not in raw
    assert env.upstream_paths() == []


# ── embedded Python (the cc-embed runtime through the Python binding) ────────────────────────────────────────────

def _runtime(mode="block"):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["provider"]["on_secrets"] = mode
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    return rt, world["config"]["now"]


@pytest.fixture(scope="module")
def runtime():
    return _runtime()


def _steps(closed):
    return {(s["component"] if isinstance(s, dict) else s[0]): s for s in closed["steps"]}


def embedded(runtime, path, reply, body=b"", status=200):
    rt, now = runtime
    call = rt.call("req-t6", now)
    pre = call.pre(path, {}, body)
    assert pre["action"] == "forward", pre["refuse"]
    admit = call.admit(pre["body"] or body)
    assert admit["action"] == "forward", admit["refuse"]
    raw = json.dumps(reply).encode()
    out = call.reply(status, raw)
    assert out["ok"] and out["refuse"] is None, out
    return (json.loads(out["body"]) if out["body"] is not None else reply), out["body"] is None, _steps(call.close())


def _action(step):
    return step["action"] if isinstance(step, dict) else step[1]


def test_embedded_never_returns_a_secret_in_a_retrieve(runtime):
    out, unchanged, steps = embedded(runtime, "/v1/responses/resp_1", SECRET_STORED)
    assert K not in json.dumps(out) and not unchanged
    assert _at(out, ["output", 0, "content", 0, "text"]) == MARKER and _at(out, ["output", 1, "arguments"]) == WITHHELD_ARGS
    assert _action(steps["response_scan"]) == "blocked"
    # never charged: as the proxy's retrieve (C3 R4 Task 13 golden r21), no usage step and no decision summary at all
    assert "usage_record" not in steps and "decision_summary" not in steps, "a stored response is never charged"


def test_embedded_never_returns_a_secret_in_the_input_items(runtime):
    out, _, steps = embedded(runtime, "/v1/responses/resp_1/input_items", SECRET_ITEMS)
    assert K not in json.dumps(out)
    assert _at(out, ["data", 0, "content", 0, "text"]) == MARKER and _at(out, ["data", 1, "output"]) == MARKER
    assert _at(out, ["data", 2, "arguments"]) == WITHHELD_ARGS
    assert _action(steps["response_scan"]) == "blocked"


def test_embedded_guards_a_cancel_reply_and_accepts_an_empty_object_body(runtime):
    out, _, _ = embedded(runtime, "/v1/responses/resp_1/cancel", dict(SECRET_STORED, status="cancelled"), body=b"{}")
    assert K not in json.dumps(out) and out["status"] == "cancelled"


def test_embedded_replaces_unknown_items_with_a_notice(runtime):
    out, _, _ = embedded(runtime, "/v1/responses/resp_1", HOLOGRAM)
    assert out["output"][1] == NOTICE and K not in json.dumps(out)
    out, _, _ = embedded(runtime, "/v1/responses/resp_1/input_items", HOLOGRAM_ITEMS)
    assert out["data"][1] == NOTICE and K not in json.dumps(out)


def test_embedded_leaves_and_counts_a_vault_token(runtime):
    reply = _resp(_msg(_text(f"mail {TOKEN} and {TOKEN}")))
    out, unchanged, steps = embedded(runtime, "/v1/responses/resp_1", reply)
    assert unchanged and out == reply
    assert _action(steps["vault_restore"]) == "skipped", "nothing was minted by this call"
    # the count itself (`vault_unrestored`) is step detail, which the embedded surface does not carry (the cc-embed
    # integration test checks it on the runtime's own steps)


def test_embedded_forwards_a_delete_and_a_clean_copy_unchanged(runtime):
    deleted = {"id": "resp_1", "object": "response.deleted", "deleted": True}
    out, unchanged, _ = embedded(runtime, "/v1/responses/resp_1", deleted)
    assert unchanged and out == deleted
    clean = _resp(_msg(_text("all clear")))
    out, unchanged, steps = embedded(runtime, "/v1/responses/resp_1", clean)
    assert unchanged and out == clean and _action(steps["response_scan"]) == "passed"


def test_both_placements_send_the_same_stored_copy(env, runtime):
    for response, path, items in ((SECRET_STORED, "/v1/responses/resp_1", None),
                                  (_resp(), "/v1/responses/resp_1/input_items", SECRET_ITEMS),
                                  (HOLOGRAM, "/v1/responses/resp_1", None)):
        env.store(response)
        if items is not None:
            env.holder["items"] = items
        status, raw = env.request("GET", path)
        assert status == 200
        stored = items if items is not None else response
        out, _, _ = embedded(runtime, path, stored)
        assert json.loads(raw) == out, path


@pytest.mark.parametrize("path,code,status", [
    ("/v1/responses/resp_1?starting_after=2", "responses_resume_unsupported", 400),
    ("/v1/responses/resp_1?stream=true&starting_after=2", "responses_resume_unsupported", 400)])
def test_embedded_refuses_a_resume(runtime, path, code, status):
    rt, now = runtime
    call = rt.call("req-t6", now)
    pre = call.pre(path, {}, b"")
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == status and pre["refuse"]["code"] == code
    assert code in json.dumps(pre["refuse"]["body"])


def test_embedded_holds_a_streamed_retrieve(runtime):
    """Task 7: the embedded runtime forwards a streamed retrieve and holds its events (no interim 503)."""
    import _stream_leak as sl
    rt, now = runtime
    call = rt.call("req-t7", now)
    assert call.pre("/v1/responses/resp_1?stream=true", {}, b"")["action"] == "forward"
    assert call.admit(b"")["action"] == "forward"
    text = f"{sl.filler(300)} key {K} {sl.filler(300)}"
    out = []
    for p in sl.responses_events([("output_text", sl.split(text, [305, 310]))]):
        out += [f["data"] for f in call.event(p, json.loads(p)["type"])["frames"]]
    out += [f["data"] for f in call.finish()["frames"]]
    sl.assert_rm1(out, "embedded retrieve", [("output_text", [])], K)


@pytest.mark.parametrize("path", ["/v1/responses/resp_1", "/v1/responses/resp_1/input_items",
                                  "/v1/responses/resp_1/cancel"])
def test_embedded_refuses_a_body_it_would_forward_unscanned(runtime, path):
    rt, now = runtime
    pre = rt.call("req-t6", now).pre(path, {}, json.dumps({"input": f"leak {K}"}).encode())
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400 and pre["refuse"]["code"] == "invalid_body"


@pytest.mark.parametrize("path", ["/v1/conversations/conv_1/other", "/v1/conversations/x/items/y/z",
                                  "/v1/responses/x/export"])
def test_embedded_answers_every_conversations_path_like_the_proxy(runtime, path):
    rt, now = runtime
    pre = rt.call("req-t6", now).pre(path, {}, b"{}")
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400
    assert pre["refuse"]["code"] == "responses_path_unsupported"
