"""The Conversations API item paths are governed (C3 R4 Task 12, RA7 / RA12 / RA34 / RA36): `POST /v1/conversations`
(with `items`), `POST /v1/conversations/{id}/items` and the conversation object calls go through the request guard,
moderation, vault and secret scan like a Responses create's input; `GET …/items` and `GET …/items/{item}` come back
through the reply scan; unknown item types are refused 400 `responses_item_unsupported`, unknown subpaths 400
`responses_path_unsupported`; nothing is charged; `server_history: refuse` refuses a conversation write. Both
placements: the proxy (proxy/cc_proxy.py, over the fake provider) and embedded Python (the cc-embed runtime)."""
from __future__ import annotations

import http.client
import json
import re
import time
from pathlib import Path

import pytest

import _leak_corpus as lc
import fake_gateways as fg
import proxy_session as ps
from context_compiler import embedded_core as ec
from context_compiler.trace import TraceWriter

K = lc.AWS
EMAIL = lc.EMAIL
MARKER = "[BLOCKED by guardrail 'secrets/detected']"
AUTH = {"Authorization": "Bearer sk-test-openai-0001"}
RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
USAGE = {"input": 500, "cache_read": 0, "output": 120}
NOTICE_TEXT = '[cc: output item "hologram" withheld: not governed]'


def _user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def _asst(text, **extra):
    return {"type": "message", "role": "assistant", "id": "msg_a",
            "content": [{"type": "output_text", "text": text, "annotations": []}], **extra}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_responses_conversations_test")


class _Policies:
    def __init__(self, policy):
        self.policy = policy

    def get(self, workspace):
        return self.policy

    def status(self):
        return {"loaded": True}


class _Env:
    def __init__(self, s, sink, fake, charges):
        self.s, self.sink, self.fake, self.charges = s, sink, fake, charges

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

    def steps(self, component):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            out = [{**r, "detail": (json.loads(r["detail"]) if isinstance(r.get("detail"), str) else r.get("detail")) or {}}
                   for r in self.sink.rows if r["component"] == component]
            if out:
                return out
            time.sleep(0.02)
        return []

    def has_step(self, component, action):
        """A trace row of `component` with `action` is written (the writer is asynchronous: wait for it)."""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if any(r["component"] == component and r["action"] == action for r in self.sink.rows):
                return True
            time.sleep(0.02)
        return False

    def upstream(self):
        return [(r["method"], r["path"]) for r in self.fake.requests]

    def sent_bodies(self):
        return [r["body"].decode("utf-8", "replace") for r in self.fake.requests if r["body"]]


@pytest.fixture
def env(proxy, monkeypatch):
    sink = ps.Sink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink))
    fake = fg.FakeProvider(corpus=[], default_usage=USAGE)
    served = fg.serve(fake)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
    charges = []
    monkeypatch.setattr(proxy, "_budget_charge", lambda meta, usage: charges.append((meta, usage)))
    try:
        yield _Env(s, sink, fake, charges)
    finally:
        s.close()
        served.close()


def _create(env, items=None):
    status, raw = env.request("POST", "/v1/conversations", {"items": items} if items is not None else {})
    assert status == 200, raw
    return json.loads(raw)["id"]


# ── the proxy: items going in ─────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("via", ["create", "add"])
def test_a_secret_in_an_item_is_blocked_before_it_reaches_the_provider(env, via):
    item = _user(f"my key is {K}")
    if via == "create":
        status, raw = env.request("POST", "/v1/conversations", {"items": [item], "metadata": {"topic": "x"}})
        cid = json.loads(raw)["id"]
    else:
        cid = _create(env)
        status, raw = env.request("POST", f"/v1/conversations/{cid}/items", {"items": [item, _user("fine")]})
    assert status == 200
    assert not any(K in b for b in env.sent_bodies()), "the secret reached the provider"
    stored = env.fake.conversations[cid]["items"]
    assert stored[0]["content"][0]["text"] == MARKER
    assert env.has_step("secret_guard", "blocked")
    if via == "create":
        assert json.loads(env.sent_bodies()[-1])["metadata"] == {"topic": "x"}, "the rest of the body is untouched"


def test_a_clean_write_is_forwarded_as_the_exact_bytes(env):
    cid = _create(env, [_user("hello there")])
    assert env.fake.conversations[cid]["items"][0]["content"][0]["text"] == "hello there"
    assert env.sent_bodies()[0] == json.dumps({"items": [_user("hello there")]})


def test_an_item_with_pii_never_reaches_the_provider_in_clear_and_comes_back_restored(env):
    cid = _create(env)
    status, raw = env.request("POST", f"/v1/conversations/{cid}/items", {"items": [_user(f"mail {EMAIL} today")]})
    assert status == 200
    assert not any(EMAIL in b for b in env.sent_bodies()), "PII reached the provider in clear"
    sent = env.fake.conversations[cid]["items"][0]["content"][0]["text"]
    assert sent != f"mail {EMAIL} today"
    echoed = json.loads(raw)["data"][0]["content"][0]["text"]
    if re.search(r"EMAIL_[0-9a-f]{12}", sent):  # the vault tokenized it: the add's reply is restored
        assert echoed == f"mail {EMAIL} today"


def test_unknown_item_types_are_refused_and_nothing_is_forwarded(env):
    cid = _create(env)
    env.fake.requests.clear()
    for path, body in (("/v1/conversations", {"items": [_user("ok"), {"type": "hologram", "payload": K}]}),
                       (f"/v1/conversations/{cid}/items", {"items": [{"type": "hologram"}]}),
                       (f"/v1/conversations/{cid}/items",
                        {"items": [{"type": "message", "role": "user", "content": [{"type": "hologram_part"}]}]})):
        status, raw = env.request("POST", path, body)
        assert status == 400 and json.loads(raw)["error"]["code"] == "responses_item_unsupported", raw
        assert K.encode() not in raw
    assert env.upstream() == []


@pytest.mark.parametrize("body", [[1], {"items": "text"}, {"items": {"a": 1}}])
def test_a_body_that_is_not_a_list_of_items_is_refused(env, body):
    status, raw = env.request("POST", "/v1/conversations", body)
    assert status == 400 and json.loads(raw)["error"]["code"] == "invalid_body"
    assert env.upstream() == []


def test_a_write_with_no_items_and_the_object_calls_are_forwarded(env):
    cid = _create(env)
    assert env.request("POST", f"/v1/conversations/{cid}", {"metadata": {"a": "b"}})[0] == 200
    status, raw = env.request("GET", f"/v1/conversations/{cid}")
    assert status == 200 and json.loads(raw)["metadata"] == {"a": "b"}
    assert env.request("DELETE", f"/v1/conversations/{cid}")[0] == 200
    assert cid not in env.fake.conversations


# ── the proxy: items coming back ──────────────────────────────────────────────────────────────────────────────────

def test_a_stored_item_is_scanned_when_read_back_one_at_a_time_and_as_a_list(env):
    cid = _create(env)
    env.fake.conversations[cid]["items"] = [_asst(f"key {K}", id="msg_1"), _user("hello"),
                                           {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "sh",
                                            "arguments": json.dumps({"cmd": f"echo {K}"})}]
    status, raw = env.request("GET", f"/v1/conversations/{cid}/items/msg_1")
    got = json.loads(raw)
    assert status == 200 and K not in raw.decode() and got["id"] == "msg_1" and "data" not in got
    assert got["content"][0]["text"] == MARKER
    status, raw = env.request("GET", f"/v1/conversations/{cid}/items")
    assert status == 200 and K not in raw.decode()
    data = json.loads(raw)["data"]
    assert data[0]["content"][0]["text"] == MARKER and data[1]["content"][0]["text"] == "hello"
    assert data[2]["arguments"] == '{"withheld_by_content_moderation":"secret"}'
    assert env.has_step("response_scan", "blocked")


def test_an_unknown_stored_item_is_replaced_by_a_notice(env):
    cid = _create(env)
    env.fake.conversations[cid]["items"] = [{"type": "hologram", "id": "h1", "payload": f"secret {K}"}, _user("x")]
    status, raw = env.request("GET", f"/v1/conversations/{cid}/items/h1")
    got = json.loads(raw)
    assert status == 200 and K not in raw.decode() and got["content"][0]["text"] == NOTICE_TEXT
    status, raw = env.request("GET", f"/v1/conversations/{cid}/items")
    assert K not in raw.decode() and json.loads(raw)["data"][0]["content"][0]["text"] == NOTICE_TEXT


def test_a_missing_item_error_is_not_mistaken_for_an_item(env):
    cid = _create(env)
    status, raw = env.request("GET", f"/v1/conversations/{cid}/items/nope")
    assert status == 404 and json.loads(raw)["error"]["message"] == "No item found"


def test_a_reply_that_cannot_be_scanned_is_refused(env, proxy, monkeypatch):
    cid = _create(env)
    env.fake.conversations[cid]["items"] = [_asst(f"key {K}", id="msg_1")]

    class PanicException(BaseException):
        pass

    def boom(*a, **k):
        raise PanicException("walker")
    monkeypatch.setattr(proxy._core, "shape_reply_slots", boom)
    for path in (f"/v1/conversations/{cid}/items", f"/v1/conversations/{cid}/items/msg_1"):
        status, raw = env.request("GET", path)
        assert status == 503 and b"secret_guard_unavailable" in raw and K.encode() not in raw


# ── the proxy: paths, charges, policy ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path,body", [
    ("GET", "/v1/conversations", None), ("DELETE", "/v1/conversations", None),
    ("POST", "/v1/conversations/c/items/i", {}), ("GET", "/v1/conversations/c/items/i/x", None),
    ("POST", "/v1/conversations/c/other", {}), ("DELETE", "/v1/conversations/c/items", None),
    ("GET", "/v1/conversations/c/foo", None)])
def test_unknown_subpaths_and_methods_stay_refused(env, method, path, body):
    status, raw = env.request(method, path, body)
    assert status == 400 and b"responses_path_unsupported" in raw
    assert env.upstream() == []


def test_nothing_in_the_conversations_api_is_ever_charged(env, proxy):
    cid = _create(env, [_user("hello")])
    env.request("POST", f"/v1/conversations/{cid}/items", {"items": [_user("more")]})
    env.request("GET", f"/v1/conversations/{cid}/items")
    env.request("GET", f"/v1/conversations/{cid}/items/{env.fake.conversations[cid]['items'][0]['id']}")
    env.request("DELETE", f"/v1/conversations/{cid}")
    time.sleep(0.2)
    assert env.s.settle(2)  # the two POSTs (create, add items)
    assert env.charges == []
    for path in ("/v1/conversations", f"/v1/conversations/{cid}", f"/v1/conversations/{cid}/items",
                 f"/v1/conversations/{cid}/items/i"):
        assert not proxy._budget_counted(path), path


def test_a_stale_core_refuses_the_conversations_routes(env, proxy, monkeypatch):
    monkeypatch.setattr(proxy, "RESPONSES_FUNCTIONS", ("not_a_binding",))
    for method, path, body in (("POST", "/v1/conversations", {"items": [_user(K)]}),
                               ("GET", "/v1/conversations/c/items", None)):
        status, raw = env.request(method, path, body)
        assert status in (400, 503) and K.encode() not in raw
    assert env.upstream() == []


def test_server_history_refuse_refuses_a_conversation_write_but_not_a_read(env, proxy, monkeypatch):
    cid = _create(env, [_user("seed")])
    env.fake.requests.clear()
    monkeypatch.setattr(proxy, "RESPONSES_POLICIES", _Policies({"server_history": "refuse"}))
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (
        {"org": "org_default", "workspace": "ws_conv", "principal": None, "role": None, "credential_id": None,
         "chain": [], "unattributed": True, "project": None, "conversation": ""}, None))
    for path, body in (("/v1/conversations", {"items": [_user("x")]}), ("/v1/conversations", {}),
                       (f"/v1/conversations/{cid}/items", {"items": [_user("x")]})):
        status, raw = env.request("POST", path, body)
        assert status == 400 and json.loads(raw)["error"]["code"] == "responses_server_history_refused", raw
    assert env.upstream() == []
    assert env.request("GET", f"/v1/conversations/{cid}/items")[0] == 200
    assert env.request("DELETE", f"/v1/conversations/{cid}")[0] == 200
    monkeypatch.setattr(proxy, "RESPONSES_POLICIES", _Policies({"server_history": "allow"}))
    assert env.request("POST", "/v1/conversations", {"items": [_user("x")]})[0] == 200


# ── embedded Python ───────────────────────────────────────────────────────────────────────────────────────────────

def _runtime(policy=None, mode="block"):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["provider"]["on_secrets"] = mode
    if policy is not None:
        bundle["body"]["responses"] = {"v": 1, **policy}
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    return rt, world["config"]["now"]


@pytest.fixture(scope="module")
def runtime():
    return _runtime()


def _sent(pre, raw):
    return json.loads(pre["body"] if pre["body"] is not None else raw)


@pytest.mark.parametrize("path", ["/v1/conversations", "/v1/conversations/conv_1/items"])
def test_embedded_blocks_a_secret_item_and_refuses_unknown_types(runtime, path):
    rt, now = runtime
    raw = json.dumps({"items": [_user(f"key {K}")]}).encode()
    pre = rt.call("req-t12", now).pre(path, {}, raw)
    assert pre["action"] == "forward"
    sent = _sent(pre, raw)
    assert K not in json.dumps(sent) and sent["items"][0]["content"][0]["text"] == MARKER
    bad = json.dumps({"items": [_user("ok"), {"type": "hologram"}]}).encode()
    pre = rt.call("req-t12", now).pre(path, {}, bad)
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400
    assert pre["refuse"]["code"] == "responses_item_unsupported"


def test_embedded_restores_a_pii_item_in_the_reply_of_an_add(runtime):
    rt, now = runtime
    call = rt.call("req-t12", now)
    raw = json.dumps({"items": [_user(f"mail {EMAIL} today")]}).encode()
    pre = call.pre("/v1/conversations/c/items", {}, raw)
    assert pre["action"] == "forward"
    sent = _sent(pre, raw)
    token_text = sent["items"][0]["content"][0]["text"]
    assert EMAIL not in token_text
    call.admit(pre["body"] or raw)
    out = call.reply(200, json.dumps({"object": "list", "data": [dict(sent["items"][0], id="msg_1")]}).encode())
    assert out["ok"] and out["refuse"] is None
    assert json.loads(out["body"])["data"][0]["content"][0]["text"] == f"mail {EMAIL} today"


def _read(runtime, path, reply, body=b""):
    rt, now = runtime
    call = rt.call("req-t12", now)
    pre = call.pre(path, {}, body)
    assert pre["action"] == "forward", pre["refuse"]
    call.admit(pre["body"] or body)
    out = call.reply(200, json.dumps(reply).encode())
    assert out["ok"] and out["refuse"] is None, out
    closed = call.close()
    steps = {(s["component"] if isinstance(s, dict) else s[0]): s for s in closed["steps"]}
    return (json.loads(out["body"]) if out["body"] is not None else reply), steps


def _action(step):
    return step["action"] if isinstance(step, dict) else step[1]


def test_embedded_scans_one_item_and_a_list_read_back(runtime):
    item = _asst(f"key {K}", id="msg_1")
    out, steps = _read(runtime, "/v1/conversations/c/items/msg_1", item)
    assert K not in json.dumps(out) and out["id"] == "msg_1" and "data" not in out
    assert out["content"][0]["text"] == MARKER
    assert _action(steps["usage_record"]) == "skipped"
    out, _ = _read(runtime, "/v1/conversations/c/items", {"object": "list", "data": [item, {"type": "hologram", "id": "h"}]})
    assert K not in json.dumps(out) and out["data"][0]["content"][0]["text"] == MARKER
    assert out["data"][1]["content"][0]["text"] == NOTICE_TEXT
    out, _ = _read(runtime, "/v1/conversations/c/items/h", {"type": "hologram", "id": "h", "payload": K})
    assert K not in json.dumps(out) and out["content"][0]["text"] == NOTICE_TEXT
    clean = {"id": "c", "object": "conversation", "metadata": {}}
    out, _ = _read(runtime, "/v1/conversations/c", clean)
    assert out == clean


@pytest.mark.parametrize("path", ["/v1/conversations/x/items/y/z", "/v1/conversations/c/other"])
def test_embedded_answers_an_unknown_subpath_like_the_proxy(runtime, path):
    rt, now = runtime
    pre = rt.call("req-t12", now).pre(path, {}, b"{}")
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400
    assert pre["refuse"]["code"] == "responses_path_unsupported"


def test_embedded_governs_native_compaction_like_the_proxy(runtime):
    """`/v1/responses/compact` is a governed route (cc-shape Route::Compact), not an unknown path: a clean history goes on."""
    rt, now = runtime
    pre = rt.call("req-t12", now).pre("/v1/responses/compact", {}, json.dumps({"model": "gpt-4o", "input": "hi"}).encode())
    assert pre["action"] != "refuse" or pre["refuse"]["code"] != "responses_path_unsupported"


def test_embedded_server_history_refuse_matches_the_proxy():
    rt, now = _runtime({"server_history": "refuse"})
    for path, body in (("/v1/conversations", {}), ("/v1/conversations", {"items": [_user("x")]}),
                       ("/v1/conversations/c/items", {"items": [_user("x")]})):
        pre = rt.call("req-t12", now).pre(path, {}, json.dumps(body).encode())
        assert pre["action"] == "refuse" and pre["refuse"]["code"] == "responses_server_history_refused", path
    assert rt.call("req-t12", now).pre("/v1/conversations/c/items", {}, b"")["action"] == "forward"
    assert rt.call("req-t12", now).pre("/v1/conversations/c", {}, b"")["action"] == "forward"


# ---- merge of context-types (final review I-1, the Responses side): a /v1/responses body that is not a JSON object
# (trailing comma, invalid UTF-8, an array, a scalar) is refused, never forwarded unscanned ----

@pytest.mark.parametrize("raw", [b'{"model":"gpt-4o","input":"key AKIAIOSFODNN7EXAMPLE",}',
                                 b'{"model":"gpt-4o","input":"hi"}\xff', b'[{"role":"user","content":"hi"}]',
                                 b'"key AKIAIOSFODNN7EXAMPLE"'])
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/responses/input_tokens"])
def test_a_responses_body_that_is_not_a_json_object_is_refused(env, raw, path):
    host, port = env.s.addr
    c = http.client.HTTPConnection(host, port, timeout=10)
    try:
        c.request("POST", path, body=raw, headers={**AUTH, "Content-Type": "application/json"})
        r = c.getresponse()
        status, body = r.status, r.read()
    finally:
        c.close()
    assert status == 400 and json.loads(body)["error"]["code"] == "invalid_body"
    assert env.upstream() == []
