"""The embedded client adapters (context_compiler.embedded_clients): the real `anthropic` and `openai` SDKs, wrapped by
`Runtime.wrap`, against a fake provider on the SDKs' own HTTP transport (no network) that replays the proxy goldens'
provider replies (crates/cc-embed/tests/runtime). Each API surface must give the client the goldens' client reply and
queue the goldens' decision summary; refusals raise `Refused` (also the SDK's own error class) before any provider
request; streams always close their call (abandoned, cancelled, failed)."""
from __future__ import annotations

import asyncio
import gc
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embedded_golden import named_request_id  # noqa: E402

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded_clients  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402
from context_compiler.wrapper import cc_wrap  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
GOLDENS = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD = json.loads((GOLDENS / "world.json").read_text(encoding="utf-8"))
HX = embedded_clients.http_module(anthropic.Anthropic(api_key="x")._client)
ANTH_URL = "https://api.anthropic.test"
OPENAI_URL = "https://api.openai.test/v1"
ANTH_TOKEN_URL = "https://api.anthropic.com"  # token fetches pass only to the provider's own hosts
PROXY_URL = "https://cc-proxy.example.test"

ANTH_KW = {"model", "messages", "max_tokens", "stream", "tools", "tool_choice", "metadata", "system"}
OPENAI_KW = {"model", "messages", "stream", "tools", "tool_choice", "metadata", "user", "stream_options"}


def golden(gid: str) -> dict:
    return json.loads((GOLDENS / f"{gid}.json").read_text(encoding="utf-8"))


def sse(frames: list) -> bytes:
    out = []
    for f in frames:
        data = f["data"] if isinstance(f["data"], str) else json.dumps(f["data"])
        out.append((f"event: {f['event']}\n" if f.get("event") else "") + f"data: {data}\n\n")
    return "".join(out).encode()


def parse_sse(raw: bytes) -> list:
    frames = []
    for block in raw.decode().replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        d = "\n".join(data)
        frames.append({"event": ev, "data": d if d == "[DONE]" else json.loads(d)})
    return frames


class Provider:
    """The provider: answers every request with `reply` ({status, body}; a list body is an SSE stream)."""

    def __init__(self):
        self.reply: dict = {"status": 200, "body": {}}
        self.requests: list = []
        self.fail: BaseException | None = None
        self.gate: asyncio.Event | None = None

    def _response(self, request):
        self.requests.append({"path": request.url.path, "headers": dict(request.headers),
                              "body": json.loads(request.content or b"null")})
        if self.fail is not None:
            raise self.fail
        body = self.reply["body"]
        if isinstance(body, list):
            return HX.Response(self.reply["status"], headers={"content-type": "text/event-stream"}, content=sse(body))
        return HX.Response(self.reply["status"], json=body)

    def __call__(self, request):
        return self._response(request)


class AsyncProvider(Provider):
    arrived = 0

    async def __call__(self, request):
        self.arrived += 1
        if self.gate is not None:
            await self.gate.wait()
        return self._response(request)


@pytest.fixture
def world(monkeypatch, tmp_path):
    lex = GOLDENS / WORLD["config"]["lexicon"]
    monkeypatch.setenv("CC_VAULT_KEY", WORLD["config"]["vault_key"])
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(lex))
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    yield cp, rt
    rt.close()


def anth(rt, prov, *, aio=False, wrap=True, base_url=ANTH_URL, **kw):
    cls, hcls = (anthropic.AsyncAnthropic, HX.AsyncClient) if aio else (anthropic.Anthropic, HX.Client)
    c = cls(api_key="sk-ant-test", base_url=base_url, http_client=hcls(transport=HX.MockTransport(prov)), **kw)
    return rt.wrap(c) if wrap else c


def oai(rt, prov, *, aio=False, wrap=True, base_url=OPENAI_URL, **kw):
    cls, hcls = (openai.AsyncOpenAI, HX.AsyncClient) if aio else (openai.OpenAI, HX.Client)
    c = cls(api_key="sk-test", base_url=base_url, http_client=hcls(transport=HX.MockTransport(prov)), **kw)
    return rt.wrap(c) if wrap else c


def kwargs(g: dict, known: set) -> dict:
    req = g["request"]
    kw = {k: v for k, v in req.items() if k in known}
    extra = {k: v for k, v in req.items() if k not in known}
    if extra:
        kw["extra_body"] = extra
    if g["headers"]:
        kw["extra_headers"] = dict(g["headers"])
    return kw


def decisions(rt) -> list:
    return [r["summary"] for _, r in rt._telemetry if r.get("kind") == "decision"]


def usages(rt) -> list:
    # Agent metadata shares the durable queue, but is not a token-usage record.
    return [r for _, r in rt._usage if r.get("kind") == "usage"]


def expect_summary(rt, g):
    assert decisions(rt)[-1] == json.loads(g["expect"]["decision_summary"])


def frames_of(events) -> list:
    return [{"event": e.type, "data": e.model_dump(mode="json", exclude_unset=True)} for e in events]


# ---- whole replies ----

ANTH_WHOLE = ["c01", "c03", "c04", "c11", "c17", "c19", "e01", "e03", "e05", "e06"]
OPENAI_WHOLE = ["c07", "c09", "c12", "c20"]


@pytest.mark.parametrize("gid", ANTH_WHOLE)
def test_anthropic_create_gives_the_goldens_reply_and_summary(world, gid):
    cp, rt = world
    g, prov = golden(gid), Provider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov)
    raw = client.messages.with_raw_response.create(**kwargs(g, ANTH_KW))
    assert json.loads(raw.http_response.content) == g["expect"]["client_reply"]["body"]
    assert raw.parse().id == g["expect"]["client_reply"]["body"]["id"]
    assert prov.requests[-1]["body"] == g["expect"]["forwarded_body"]
    assert not any(k.lower().startswith("x-cc-") for k in prov.requests[-1]["headers"])
    expect_summary(rt, g)


def test_a_provider_error_reaches_the_client_as_the_proxy_answers_it(world):
    cp, rt = world
    g, prov = golden("c18"), Provider()
    prov.reply = g["provider_reply"]
    with pytest.raises(anthropic.APIStatusError) as e:
        anth(rt, prov, max_retries=0).messages.create(**kwargs(g, ANTH_KW))
    assert not isinstance(e.value, Refused)
    assert e.value.status_code == g["expect"]["client_reply"]["status"]
    assert e.value.body == g["expect"]["client_reply"]["body"]
    expect_summary(rt, g)


@pytest.mark.parametrize("gid", OPENAI_WHOLE)
def test_openai_create_gives_the_goldens_reply_and_summary(world, gid):
    cp, rt = world
    g, prov = golden(gid), Provider()
    prov.reply = g["provider_reply"]
    client = oai(rt, prov)
    raw = client.chat.completions.with_raw_response.create(**kwargs(g, OPENAI_KW))
    assert json.loads(raw.http_response.content) == g["expect"]["client_reply"]["body"]
    assert raw.parse().id == g["expect"]["client_reply"]["body"]["id"]
    assert prov.requests[-1]["body"] == g["expect"]["forwarded_body"]
    expect_summary(rt, g)


def test_async_whole_replies(world):
    cp, rt = world
    for gid, mk, known, call in (("c01", anth, ANTH_KW, lambda c: c.messages),
                                 ("c07", oai, OPENAI_KW, lambda c: c.chat.completions)):
        g, prov = golden(gid), AsyncProvider()
        prov.reply = g["provider_reply"]
        client = mk(rt, prov, aio=True)

        async def go():
            return await call(client).with_raw_response.create(**kwargs(g, known))

        raw = asyncio.run(go())
        assert json.loads(raw.http_response.content) == g["expect"]["client_reply"]["body"]
        assert prov.requests[-1]["body"] == g["expect"]["forwarded_body"]
        expect_summary(rt, g)


# ---- streams ----

@pytest.mark.parametrize("gid", ["c02", "c05", "c06"])
def test_anthropic_create_stream(world, gid):
    cp, rt = world
    g, prov = golden(gid), Provider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov)
    stream = client.messages.create(**kwargs(g, ANTH_KW))
    assert frames_of(stream) == g["expect"]["client_reply"]["body"]
    assert prov.requests[-1]["body"] == g["expect"]["forwarded_body"]
    expect_summary(rt, g)
    with client.messages.with_streaming_response.create(**kwargs(g, ANTH_KW)) as resp:
        assert parse_sse(resp.read()) == g["expect"]["client_reply"]["body"]
    expect_summary(rt, g)


def test_anthropic_messages_stream_context_manager(world):
    cp, rt = world
    g, prov = golden("c02"), Provider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov)
    kw = kwargs(g, ANTH_KW)
    kw.pop("stream")
    with client.messages.stream(**kw) as s:
        events = list(s)
        final = s.get_final_message()
    assert frames_of(events)[0]["event"] == "message_start"
    assert [e.type for e in events if e.type in {f["event"] for f in g["expect"]["client_reply"]["body"]}] \
        == [f["event"] for f in g["expect"]["client_reply"]["body"]]
    assert final.content[0].text == "ok" and final.usage.output_tokens == 220
    expect_summary(rt, g)
    assert usages(rt)[-1]["input_tokens"] == 800


def test_async_anthropic_streams(world):
    cp, rt = world
    g, prov = golden("c02"), AsyncProvider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov, aio=True)
    kw = kwargs(g, ANTH_KW)

    async def go():
        s = await client.messages.create(**kw)
        created = frames_of([e async for e in s])
        kw2 = dict(kw)
        kw2.pop("stream")
        async with client.messages.stream(**kw2) as ms:
            text = await ms.get_final_text()
        return created, text

    created, text = asyncio.run(go())
    assert created == g["expect"]["client_reply"]["body"]
    assert text == "ok"
    assert len(decisions(rt)) == 2
    expect_summary(rt, g)


@pytest.mark.parametrize("gid", ["c08", "c10", "e04"])
def test_openai_stream_requests_usage_and_strips_the_usage_chunk(world, gid):
    cp, rt = world
    g, prov = golden(gid), Provider()
    prov.reply = g["provider_reply"]
    client = oai(rt, prov)
    with client.chat.completions.with_streaming_response.create(**kwargs(g, OPENAI_KW)) as resp:
        assert parse_sse(resp.read()) == g["expect"]["client_reply"]["body"]
    sent = prov.requests[-1]["body"]
    assert sent == g["expect"]["forwarded_body"] and sent["stream_options"] == {"include_usage": True}
    expect_summary(rt, g)
    usage = [f for f in g["provider_reply"]["body"] if isinstance(f["data"], dict) and f["data"].get("usage")][0]
    u = usages(rt)[-1]
    assert u["input_tokens"] + u.get("cache_read_tokens", 0) == usage["data"]["usage"]["prompt_tokens"]
    assert u["cache_read_tokens"] == usage["data"]["usage"]["prompt_tokens_details"]["cached_tokens"]
    assert not u.get("partial")
    chunks = list(client.chat.completions.create(**kwargs(g, OPENAI_KW)))
    assert [c.model_dump(mode="json", exclude_unset=True) for c in chunks] == \
        [f["data"] for f in g["expect"]["client_reply"]["body"] if f["data"] != "[DONE]"]


def test_openai_stream_keeps_the_usage_chunk_when_the_client_asked(world):
    cp, rt = world
    g, prov = golden("c08"), Provider()
    prov.reply = g["provider_reply"]
    client = oai(rt, prov)
    chunks = list(client.chat.completions.create(**kwargs(g, OPENAI_KW), stream_options={"include_usage": True}))
    assert chunks[-1].usage.prompt_tokens == 700


def test_async_openai_stream(world):
    cp, rt = world
    g, prov = golden("c08"), AsyncProvider()
    prov.reply = g["provider_reply"]
    client = oai(rt, prov, aio=True)

    async def go():
        s = await client.chat.completions.create(**kwargs(g, OPENAI_KW))
        return [c.model_dump(mode="json", exclude_unset=True) async for c in s]

    assert asyncio.run(go()) == [f["data"] for f in g["expect"]["client_reply"]["body"] if f["data"] != "[DONE]"]
    expect_summary(rt, g)


def withheld_tool_stream() -> list:
    def f(ev, data):
        return {"event": ev, "data": {"type": ev, **data}}
    return [
        f("message_start", {"message": {"id": "msg_w", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                                        "content": [], "stop_reason": None, "stop_sequence": None,
                                        "usage": {"input_tokens": 600, "output_tokens": 1}}}),
        f("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        f("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "Deleting it."}}),
        f("content_block_stop", {"index": 0}),
        f("content_block_start", {"index": 1, "content_block": {"type": "tool_use", "id": "toolu_w", "name": "delete_repo",
                                                                "input": {}}}),
        f("content_block_delta", {"index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"q\": \"prod-"}}),
        f("content_block_delta", {"index": 1, "delta": {"type": "input_json_delta", "partial_json": "repo\"}"}}),
        f("content_block_stop", {"index": 1}),
        f("message_delta", {"delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 40}}),
        f("message_stop", {}),
    ]


def test_a_withheld_tool_never_reaches_the_stream(world):
    cp, rt = world
    g, prov = golden("c11"), Provider()
    prov.reply = {"status": 200, "body": withheld_tool_stream()}
    client = anth(rt, prov)
    with client.messages.with_streaming_response.create(**kwargs(g, ANTH_KW), stream=True) as resp:
        raw = resp.read()
    frames = parse_sse(raw)
    assert not [f for f in frames if (f["data"].get("content_block") or {}).get("type") == "tool_use"]
    assert b"prod-" not in raw and b"input_json_delta" not in raw
    assert any("withheld" in json.dumps(f["data"]) for f in frames)  # the gate's notice in its place
    assert "delete_repo" not in json.dumps(prov.requests[-1]["body"]["tools"])
    with client.messages.stream(**kwargs(g, ANTH_KW)) as s:
        final = s.get_final_message()
    assert all(getattr(b, "name", None) != "delete_repo" for b in final.content)
    assert decisions(rt)[-1]["forwarded"] is True


# ---- async: the cold path runs off the event loop ----

def test_async_cold_start_does_not_block_the_event_loop(world, monkeypatch):
    import threading
    import time as _time
    cp, _ = world
    slow = {"policy": 0.0}

    def transport(method, url, headers, body):
        if "/api/runtime/policy" in url and slow["policy"]:
            _time.sleep(slow["policy"])
        return cp(method, url, headers, body)

    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=transport, background=False, keys=cp.keys, iss="inst_test")
    threads = []
    begin = rt.begin
    monkeypatch.setattr(rt, "begin", lambda *a, **k: (threads.append(threading.get_ident()), begin(*a, **k))[1])
    g, prov = golden("c01"), AsyncProvider()
    prov.reply = g["provider_reply"]
    cp.down = True
    client = anth(rt, prov, aio=True)  # no bundle at wrap time: the first call is cold
    cp.down = False
    slow["policy"] = 0.6

    async def go():
        ticks = 0
        done = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        t = asyncio.ensure_future(ticker())
        cold = await client.messages.create(**kwargs(g, ANTH_KW))
        cold_ticks = ticks
        await client.messages.create(**kwargs(g, ANTH_KW))  # warm
        done.set()
        await t
        return cold, cold_ticks

    main = threading.get_ident()
    cold, cold_ticks = asyncio.run(go())
    assert cold.content[0].text == "ok"
    assert cold_ticks >= 20  # the loop kept running through the 0.6 s bundle fetch
    assert threads[0] != main and threads[1] == main  # cold off the loop, warm inline
    assert len(decisions(rt)) == 2
    # compression is work too: with a compression level the call runs off the loop
    rt.close()
    cp.compression_level = 2
    rt2 = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False, keys=cp.keys, iss="inst_test",
                  compressor=lambda level: (lambda b: (threads.append(threading.get_ident()), b)[1]))
    client2 = anth(rt2, prov, aio=True)
    threads.clear()
    asyncio.run(client2.messages.create(**kwargs(g, ANTH_KW)))
    assert threads and threads[-1] != main
    rt2.close()


# ---- abandoned, cancelled and failed calls are closed ----

def test_an_abandoned_stream_finishes_with_partial_usage(world):
    cp, rt = world
    g, prov = golden("c02"), Provider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov)
    s = client.messages.create(**kwargs(g, ANTH_KW))
    first = next(iter(s))
    assert first.type == "message_start"
    s.close()
    assert len(decisions(rt)) == 1 and usages(rt)[-1]["input_tokens"] == 800 and usages(rt)[-1]["partial"] is True
    # dropped without close: the call is still closed (garbage collection)
    s = client.messages.create(**kwargs(g, ANTH_KW))
    it = iter(s)
    next(it)
    del s, it
    gc.collect()
    assert len(decisions(rt)) == 2 and len(usages(rt)) == 2 and usages(rt)[-1]["partial"] is True
    rt.tick()
    rt._upload(rt._clock(), force=True)
    assert [r for r in cp.records if r.get("kind") == "usage" and r.get("partial")]  # ingest accepts the mark


def test_a_sync_openai_stream_read_to_its_done_frame_is_complete_and_a_break_stays_partial(world):
    # openai's SDK stops at `[DONE]` and closes the stream without resuming it: that is the end of the reply
    cp, rt = world
    g, prov = golden("c08"), Provider()
    prov.reply = g["provider_reply"]
    client = oai(rt, prov)
    with client.chat.completions.create(**kwargs(g, OPENAI_KW)) as s:
        assert len(list(s)) > 1
    assert len(usages(rt)) == 1 and not usages(rt)[-1].get("partial")
    s = client.chat.completions.create(**kwargs(g, OPENAI_KW))
    next(iter(s))
    s.close()
    assert len(usages(rt)) == 2 and usages(rt)[-1]["partial"] is True


def test_an_abandoned_async_stream_and_a_cancelled_task_close_their_calls(world):
    cp, rt = world
    g, prov = golden("c02"), AsyncProvider()
    prov.reply = g["provider_reply"]
    client = anth(rt, prov, aio=True)

    async def abandon():
        s = await client.messages.create(**kwargs(g, ANTH_KW))
        async for _ in s:
            break
        await s.close()

    asyncio.run(abandon())
    assert len(decisions(rt)) == 1 and usages(rt)[-1]["input_tokens"] == 800

    async def cancel():
        prov.gate = asyncio.Event()
        task = asyncio.ensure_future(client.messages.create(**kwargs(g, ANTH_KW)))
        while prov.arrived < 2:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert len(decisions(rt)) == 2


def test_a_provider_failure_closes_the_call_and_is_not_retried_ungoverned(world):
    cp, rt = world
    g, prov = golden("c01"), Provider()
    prov.fail = HX.ConnectError("boom")
    client = anth(rt, prov, max_retries=1)
    with pytest.raises(anthropic.APIConnectionError):
        client.messages.create(**kwargs(g, ANTH_KW))
    assert len(prov.requests) == 2 and len(decisions(rt)) == 2  # each attempt governed and closed


# ---- refusals ----

@pytest.mark.parametrize("gid,mk,known,err", [
    ("c13", anth, ANTH_KW, anthropic.PermissionDeniedError),
    ("c14", oai, OPENAI_KW, openai.PermissionDeniedError),
    ("e02", anth, ANTH_KW, anthropic.BadRequestError),
])
def test_refusals_raise_before_any_provider_request(world, gid, mk, known, err):
    cp, rt = world
    g, prov = golden(gid), Provider()
    client = mk(rt, prov)
    method = client.messages if mk is anth else client.chat.completions
    with pytest.raises(Refused) as e:
        method.create(**kwargs(g, known))
    assert isinstance(e.value, err)
    assert prov.requests == []
    assert e.value.code == (g["expect"]["refused"]["code"] or e.value.code)
    assert e.value.status == g["expect"]["refused"]["status"] == e.value.status_code
    assert named_request_id(e.value.body) == g["expect"]["client_reply"]["body"]
    assert named_request_id(json.loads(e.value.response.content)) == g["expect"]["client_reply"]["body"]
    expect_summary(rt, g)


def test_a_guard_block_refuses_with_the_proxys_body(world):
    cp, rt = world
    g = golden("c16")
    cp.bundle_body["guard"] = {"rules": g["setup"]["guard_rules"], "fail": "open"}
    prov = Provider()
    client = anth(rt, prov, aio=True)

    async def go():
        await client.messages.create(**kwargs(g, ANTH_KW))

    with pytest.raises(Refused) as e:
        asyncio.run(go())
    assert isinstance(e.value, anthropic.BadRequestError) and prov.requests == []
    assert named_request_id(e.value.body) == g["expect"]["client_reply"]["body"]
    expect_summary(rt, g)


def test_non_core_refusals_are_shaped_per_client_family_and_not_retried(world):
    cp, rt = world
    cp.placement = "proxy_only"
    prov = Provider()
    with pytest.raises(Refused) as e:
        oai(rt, prov).chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])
    assert isinstance(e.value, openai.APIStatusError) and e.value.code == "embedded_not_permitted"
    assert e.value.body["error"]["code"] == "embedded_not_permitted"
    assert json.loads(e.value.response.content) == e.value.body
    client = anth(rt, prov)
    polls = cp.calls["/api/runtime/policy"]
    with pytest.raises(Refused) as e:
        client.messages.create(model="claude-sonnet-4-5", max_tokens=5,
                                       messages=[{"role": "user", "content": "hi"}])
    assert isinstance(e.value, anthropic.APIStatusError) and e.value.code == "embedded_not_permitted"
    assert e.value.body["type"] == "error" and e.value.body["error"]["type"] == "permission_error"
    assert cp.calls["/api/runtime/policy"] == polls + 1  # one try: x-should-retry false, no SDK retries
    assert prov.requests == []


def test_derived_clients_stay_governed(world):
    cp, rt = world
    g, prov = golden("c13"), Provider()
    client = anth(rt, prov).with_options(max_retries=0)
    with pytest.raises(Refused):
        client.messages.create(**kwargs(g, ANTH_KW))
    other = Provider()
    client2 = anth(rt, prov).with_options(http_client=HX.Client(transport=HX.MockTransport(other)))
    with pytest.raises(Refused):
        client2.messages.create(**kwargs(g, ANTH_KW))
    assert prov.requests == [] and other.requests == []


# ---- EM27: no double governance ----

def test_wrapping_a_client_pointed_at_the_proxy_is_refused(world):
    cp, rt = world
    prov = Provider()
    with pytest.raises(Refused) as e:
        anth(rt, prov, base_url=PROXY_URL)
    assert e.value.code == "embedded_behind_proxy"
    with pytest.raises(Refused) as e:
        oai(rt, prov, base_url=PROXY_URL + "/v1")
    assert e.value.code == "embedded_behind_proxy"
    with pytest.raises(Refused) as e:  # a derived client is wrapped (and checked) too
        anth(rt, prov).with_options(base_url=PROXY_URL)
    assert e.value.code == "embedded_behind_proxy"
    # no bundle at wrap time (control plane down): the check runs per call instead
    rt2 = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False, keys=cp.keys, iss="inst_test")
    cp.down = True
    client = anth(rt2, prov, base_url=PROXY_URL)
    cp.down = False
    with pytest.raises(Refused) as e:
        client.messages.create(model="claude-sonnet-4-5", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert e.value.code == "embedded_behind_proxy" and isinstance(e.value, anthropic.BadRequestError)
    assert prov.requests == []
    rt2.close()
    assert anth(rt, prov, base_url="https://cc-proxy.example.test.evil") is not None


# ---- cc_wrap(runtime=) and auto ----

def test_cc_wrap_with_a_runtime_governs_the_same_client(world):
    cp, rt = world
    g, prov = golden("c01"), Provider()
    prov.reply = g["provider_reply"]
    raw = anth(rt, prov, wrap=False)
    client = cc_wrap(raw, runtime=rt)
    assert client is raw
    client.messages.create(**kwargs(g, ANTH_KW))
    expect_summary(rt, g)
    with pytest.raises(TypeError):
        cc_wrap(object(), runtime=rt)


def test_cc_wrap_without_a_runtime_is_unchanged(world):
    cp, rt = world
    client = cc_wrap(anth(rt, Provider(), wrap=False))
    assert type(client.messages).__name__ == "_CCAnthropicMessages"
    assert embedded_clients.governed_by(client) is None


def test_patch_constructors_wraps_all_four_clients(world, monkeypatch, restore_sdk_constructors):
    cp, rt = world
    for cls in (anthropic.Anthropic, anthropic.AsyncAnthropic, openai.OpenAI, openai.AsyncOpenAI):
        monkeypatch.setattr(cls, "__init__", cls.__init__)  # restored after the test
    embedded_clients.patch_constructors(rt)
    for c in (anth(rt, Provider(), wrap=False), anth(rt, AsyncProvider(), aio=True, wrap=False),
              oai(rt, Provider(), wrap=False), oai(rt, AsyncProvider(), aio=True, wrap=False)):
        assert embedded_clients.governed_by(c) is rt


def test_patched_constructors_keep_their_signature_for_getfullargspec(world, monkeypatch, restore_sdk_constructors):
    """AutoGen (and others) pick the keyword arguments they pass on with inspect.getfullargspec(AsyncOpenAI.__init__),
    which does not follow __wrapped__. A patched constructor that shows (self, *args, **kwargs) made them drop base_url
    and api_key, so the call went to the public API."""
    import inspect
    cp, rt = world
    before = {cls: inspect.getfullargspec(cls.__init__) for cls in (openai.OpenAI, openai.AsyncOpenAI, anthropic.Anthropic)}
    for cls in before:
        monkeypatch.setattr(cls, "__init__", cls.__init__)  # restored after the test
    embedded_clients.patch_constructors(rt)
    for cls, spec in before.items():
        assert getattr(cls.__init__, "_cc_embedded", False)
        now = inspect.getfullargspec(cls.__init__)
        assert now.kwonlyargs == spec.kwonlyargs and "base_url" in now.kwonlyargs


AUTO_SCRIPT = textwrap.dedent("""
    import json, sys
    sys.path.insert(0, {tests!r})
    import anthropic
    from fake_control_plane import FakeControlPlane
    from context_compiler import embedded, embedded_clients
    hx = embedded_clients.http_module(anthropic.Anthropic(api_key="x")._client)  # the httpx flavour the SDK takes
    cp = FakeControlPlane()
    tok = cp.token()
    if {shared!r}:
        embedded.Runtime.from_env = classmethod(
            lambda cls, *a, **k: cls(cp.url, tok, "ws_fin", transport=cp, background=False))
    import context_compiler.auto as auto
    init = anthropic.Anthropic.__init__
    out = {{"rt": auto.runtime is not None, "embedded_init": getattr(init, "_cc_embedded", False),
            "patched": hasattr(init, "__wrapped__")}}
    g = json.loads(open({golden!r}, encoding="utf-8").read())
    sent = []

    def provider(r):
        sent.append(json.loads(r.content))
        return hx.Response(200, json=g["provider_reply"]["body"])

    c = anthropic.Anthropic(api_key="k", http_client=hx.Client(transport=hx.MockTransport(provider)))
    out["governed"] = embedded_clients.governed_by(c) is not None and embedded_clients.governed_by(c) is auto.runtime
    out["local"] = hasattr(c, "_cc")
    msg = c.messages.create(model=g["request"]["model"], max_tokens=g["request"]["max_tokens"],
                            messages=g["request"]["messages"])
    out["reply"] = msg.content[0].text
    out["sent"] = len(sent)
    print(json.dumps(out))
""")


@pytest.mark.parametrize("shared", [True, False])
def test_auto_with_cc_runtime_embedded(tmp_path, shared):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(CC_RUNTIME="embedded", HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONUTF8="1",
               PYTHONPATH=str(ROOT / "python"))
    script = AUTO_SCRIPT.format(tests=str(Path(__file__).resolve().parent), shared=shared,
                                golden=str(GOLDENS / "c01.json"))
    out = subprocess.run([sys.executable, "-c", script], env=env, cwd=str(tmp_path), capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    if shared:
        assert got == {"rt": True, "embedded_init": True, "patched": True, "governed": True, "local": False,
                       "reply": "ok", "sent": 1}
    else:  # local mode: no control plane configured -> today's constructor patch (cc_wrap), nothing embedded
        assert got == {"rt": False, "embedded_init": False, "patched": True, "governed": False, "local": True,
                       "reply": "ok", "sent": 1}


def test_provider_token_endpoints_pass_ungoverned_and_other_paths_still_refuse(world):
    """Credential-profile token fetches (Anthropic `POST {base}/v1/oauth/token`, OpenAI workload identity `POST
    https://auth.openai.com/oauth/token`) are not model calls: they reach the provider as sent, ungoverned. Every other
    non-model path, and a look-alike of the token path, still refuses."""
    cp, rt = world
    prov = Provider()
    prov.reply = {"status": 200, "body": {"access_token": "at", "token_type": "Bearer", "expires_in": 3600}}
    c = anth(rt, prov)
    policy = cp.calls["/api/runtime/policy"]  # wrap fetched the bundle (EM27)
    r = c._client.post(f"{ANTH_TOKEN_URL}/v1/oauth/token", json={"grant_type": "refresh_token"},
                       headers={"x-cc-anything": "kept"})
    assert r.status_code == 200 and r.json()["access_token"] == "at"
    assert len(prov.requests) == 1 and prov.requests[0]["path"] == "/v1/oauth/token"
    assert prov.requests[0]["body"] == {"grant_type": "refresh_token"}
    assert cp.calls["/api/runtime/policy"] == policy and cp.calls["/api/runtime/records"] == 0  # not governed
    for method, url in (("GET", f"{ANTH_TOKEN_URL}/v1/oauth/token"),
                        ("POST", f"{ANTH_TOKEN_URL}/v1/oauth/token/extra"),
                        ("POST", f"{ANTH_TOKEN_URL}/v1/oauth/tokens"), ("GET", f"{ANTH_URL}/v1/models"),
                        ("POST", "https://auth.openai.com/oauth/token"),
                        # pinned to https and the provider's own hosts
                        ("POST", f"{ANTH_URL}/v1/oauth/token"), ("POST", "http://api.anthropic.com/v1/oauth/token"),
                        ("POST", "https://anthropic.com.evil.test/v1/oauth/token"),
                        ("POST", "https://notanthropic.com/v1/oauth/token")):
        r = c._client.request(method, url, json={})
        assert r.status_code >= 400 and r.extensions.get(embedded_clients._MARK) is not None, (method, url)
    assert len(prov.requests) == 1
    o = oai(rt, prov)
    r = o._client.post("https://auth.openai.com/oauth/token", json={"grant_type": "x"})
    assert r.status_code == 200 and len(prov.requests) == 2
    for url in (f"{OPENAI_URL}/oauth/token", "http://auth.openai.com/oauth/token",
                "https://auth.openai.com.evil.test/oauth/token", "https://auth.openai.com/v1/oauth/token"):
        r = o._client.post(url, json={"grant_type": "x"})
        assert r.extensions.get(embedded_clients._MARK) is not None and len(prov.requests) == 2, url


def test_provider_token_endpoints_pass_on_async_clients(world):
    cp, rt = world
    prov = AsyncProvider()
    prov.reply = {"status": 200, "body": {"access_token": "at"}}
    c = anth(rt, prov, aio=True)

    async def go():
        ok = await c._client.post(f"{ANTH_TOKEN_URL}/v1/oauth/token", json={})
        no = await c._client.get(f"{ANTH_URL}/v1/models")
        return ok, no

    ok, no = asyncio.run(go())
    assert ok.status_code == 200 and no.extensions.get(embedded_clients._MARK) is not None
    assert len(prov.requests) == 1


# ---- provider profiles: the host must be a listed provider (cc-policy), else nothing is sent ----

MSG = {"model": "claude-opus-5-5", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
CHAT = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("mk,base,err", [
    (anth, "https://llm.unlisted.example.net", anthropic.BadRequestError),
    (oai, "https://llm.unlisted.example.net/v1", openai.BadRequestError),
    (oai, "https://api.openai.com.evil.example.net/v1", openai.BadRequestError),
])
def test_an_unlisted_provider_host_is_refused_before_any_request(world, mk, base, err):
    cp, rt = world
    prov = Provider()
    client = mk(rt, prov, base_url=base)
    method = client.messages if mk is anth else client.chat.completions
    with pytest.raises(Refused) as e:
        method.create(**(MSG if mk is anth else CHAT))
    assert isinstance(e.value, err) and e.value.code == "unsupported_provider" and e.value.status == 400
    assert prov.requests == [], "the unsupported host was never contacted"


def test_a_listed_provider_host_is_governed_and_forwarded(world):
    cp, rt = world
    prov = Provider()
    prov.reply = {"status": 200, "body": {"id": "c", "object": "chat.completion", "model": "deepseek-chat", "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1}}}
    out = oai(rt, prov, base_url="https://api.deepseek.com").chat.completions.create(**CHAT)
    assert out.choices[0].message.content == "ok" and len(prov.requests) == 1


# ---- the run client: a valid `client=` argument, else embedded_sdk (never the adapter's id); resolved in Rust ----

def _run_clients(rt) -> list:
    return [r.get("client") for _, r in rt._usage if r.get("kind") == "run_begin"]


def _one_anthropic_call(rt):
    prov = Provider()
    prov.reply = {"status": 200, "body": {"id": "msg_1", "type": "message", "role": "assistant",
                                          "model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "hi"}],
                                          "stop_reason": "end_turn", "usage": {"input_tokens": 5, "output_tokens": 2}}}
    anth(rt, prov).messages.create(model="claude-sonnet-4-5", max_tokens=10,
                                   messages=[{"role": "user", "content": "hi"}])


def _runtime(cp, **kw):
    return Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False, **kw)


def test_wrapping_the_anthropic_client_records_the_embedded_sdk_client(world):
    cp, rt = world
    _one_anthropic_call(rt)
    assert _run_clients(rt) == ["embedded_sdk"]
    kinds = [r["kind"] for _, r in rt._usage]
    assert kinds.index("run_begin") < kinds.index("usage")


@pytest.mark.parametrize("arg, expect", [("My_Bot", ["my_bot"]), ("bad\x01label", ["embedded_sdk"]),
                                         ("x" * 33, ["embedded_sdk"])])
def test_a_client_argument_wins_and_an_invalid_one_falls_back(world, arg, expect):
    cp, _ = world
    rt = _runtime(cp, client=arg)
    try:
        _one_anthropic_call(rt)  # never refused for a bad label
        assert _run_clients(rt) == expect
    finally:
        rt.close()


@pytest.mark.parametrize("path,billable", [
    ("/v1/messages", True), ("/v1/chat/completions", True), ("/v1/responses", True), ("/v2/chat", True),
    ("/v1beta/models/m:generateContent", True), ("/v1/responses/resp_1", True),
    ("/v1/messages/count_tokens", False), ("/v1/responses/input_tokens", False),
    ("/openai/v1/responses/input_tokens", False), ("/v1/responses/input_tokens/", False),
    ("/v1beta/models/m:countTokens", False),
])
def test_token_count_requests_are_not_billable_model_calls(path, billable):
    assert embedded_clients.billable_model_path(path) is billable
