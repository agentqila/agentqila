"""The embedded Gemini adapter (context_compiler.embedded_gemini, P1): the real `google-genai` SDK, wrapped by
`Runtime.wrap`, against a fake provider on the SDK's own httpx transport (no network).

The corpus is the proxy's OpenAI-chat goldens (crates/cc-embed/tests/runtime): each is translated to the Gemini request
(`contents`, `systemInstruction`, `functionDeclarations`, `functionCall` / `functionResponse` parts) and the provider's
reply to a Gemini reply (`candidates`, `usageMetadata`), then sent through `generate_content` and
`generate_content_stream`, sync and async. What must hold, because a decision depends on the content and not on the
provider:

- the decision summary is the OpenAI golden's, byte for byte;
- a refused entry never reaches the provider (and raises the SDK's own error, which is also a `Refused`);
- what the provider received is the golden's forwarded body, translated;
- the client's text is the golden reply's text, and usage is recorded once with the provider's tokens;
- usage priced by the core is within 1% of a hand computation at the price table's Gemini price.

The honesty gate: the same corpus with the wrapping switched off must FAIL (a refused request reaches the provider)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

genai = pytest.importorskip("google.genai")
pytest.importorskip("anthropic")
pytest.importorskip("openai")
from google.genai import errors as gerrors  # noqa: E402
from google.genai import types  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_embedded_corpus as corp  # noqa: E402
import test_embedded_clients as tec  # noqa: E402

from test_embedded_corpus import lexicon  # noqa: E402,F401  (fixture)
from test_embedded_clients import world  # noqa: E402,F401  (fixture)

from context_compiler import spend  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402

MODEL = "gemini-2.5-flash"
SKIP = "not translatable"


# ---- OpenAI chat -> Gemini ----

def _text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if all(isinstance(p, dict) and p.get("type") == "text" for p in content):
        return "".join(p["text"] for p in content)
    pytest.skip(SKIP)


def gemini_request(req: dict) -> dict:
    """The Gemini wire body of an OpenAI chat request (camelCase, as the SDK writes it)."""
    contents, system, names = [], [], {}
    for m in req["messages"]:
        role = m["role"]
        if role in ("system", "developer"):
            system.append(_text(m["content"]))
        elif role == "user":
            contents.append({"role": "user", "parts": [{"text": _text(m["content"])}]})
        elif role == "assistant":
            parts = [{"text": _text(m["content"])}] if m.get("content") else []
            for c in m.get("tool_calls") or []:
                names[c["id"]] = c["function"]["name"]
                parts.append({"functionCall": {"id": c["id"], "name": c["function"]["name"],
                                               "args": json.loads(c["function"]["arguments"])}})
            contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            contents.append({"role": "user", "parts": [{"functionResponse": {
                "id": m["tool_call_id"], "name": names[m["tool_call_id"]], "response": {"output": _text(m["content"])}}}]})
        else:
            pytest.skip(SKIP)
    body: dict = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n".join(system)}]}
    if req.get("tools"):
        body["tools"] = [{"functionDeclarations": [
            {"name": t["function"]["name"], "description": t["function"]["description"],
             "parametersJsonSchema": t["function"]["parameters"]} for t in req["tools"]]}]
    tc = req.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") == "function":
        body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [tc["function"]["name"]]}}
    return body


def sdk_kwargs(req: dict) -> dict:
    """The `generate_content` arguments that write `gemini_request(req)`."""
    wire = gemini_request(req)
    kw: dict = {"model": MODEL, "contents": [types.Content.model_validate(c) for c in wire["contents"]]}
    config: dict = {}
    if "systemInstruction" in wire:
        config["system_instruction"] = wire["systemInstruction"]["parts"][0]["text"]
    if "tools" in wire:
        config["tools"] = [types.Tool(function_declarations=[
            types.FunctionDeclaration(name=d["name"], description=d["description"],
                                      parameters_json_schema=d["parametersJsonSchema"])
            for d in wire["tools"][0]["functionDeclarations"]])]
        config["automatic_function_calling"] = {"disable": True}
    if "toolConfig" in wire:
        config["tool_config"] = {"function_calling_config": {"mode": "ANY", "allowed_function_names":
                                                              wire["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"]}}
    if config:
        kw["config"] = config
    return kw


def usage_meta(u: dict) -> dict:
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    out = {"promptTokenCount": u["prompt_tokens"], "candidatesTokenCount": u["completion_tokens"],
           "totalTokenCount": u["total_tokens"]}
    if cached:
        out["cachedContentTokenCount"] = cached
    return out


def _parts(message: dict) -> list:
    parts = [{"text": message["content"]}] if message.get("content") else []
    for c in message.get("tool_calls") or []:
        parts.append({"functionCall": {"id": c["id"], "name": c["function"]["name"],
                                       "args": json.loads(c["function"]["arguments"])}})
    return parts


def gemini_reply(reply: dict) -> dict:
    """The provider's reply (`{status, body}`) of an OpenAI golden as a Gemini reply."""
    body = reply["body"]
    if isinstance(body, dict):
        if reply["status"] != 200:
            pytest.skip(SKIP)
        ch = body["choices"][0]
        return {"status": 200, "body": {
            "candidates": [{"content": {"role": "model", "parts": _parts(ch["message"])}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": usage_meta(body["usage"]), "modelVersion": MODEL}}
    frames, usage = [], None
    for f in body:
        d = f["data"]
        if d == "[DONE]":
            continue
        if d.get("usage"):
            usage = d["usage"]
        for ch in d.get("choices") or []:
            text = ch["delta"].get("content")
            if ch["delta"].get("tool_calls"):
                pytest.skip(SKIP)
            if text:
                frames.append({"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "index": 0}]})
    if usage is not None:
        last = frames[-1] if frames else {"candidates": [{"content": {"role": "model", "parts": []}, "index": 0}]}
        if not frames:
            frames.append(last)
        last["candidates"][0]["finishReason"] = "STOP"
        last["usageMetadata"] = usage_meta(usage)
    return {"status": 200, "body": [{"event": None, "data": f} for f in frames]}


def reply_text(reply: dict) -> str:
    """The text an OpenAI golden's client reply carries."""
    body = reply["body"]
    if isinstance(body, dict):
        return "".join(c["message"].get("content") or "" for c in body.get("choices", []))
    return "".join(c["delta"].get("content") or "" for f in body if isinstance(f["data"], dict)
                   for c in f["data"].get("choices", []))


# ---- clients ----

def gclient(rt, prov, aio_prov=None, *, wrap=True, vertex=False):
    http = tec.HX.Client(transport=tec.HX.MockTransport(prov))
    ahttp = tec.HX.AsyncClient(transport=tec.HX.MockTransport(aio_prov or tec.AsyncProvider()))
    opts = types.HttpOptions(httpx_client=http, httpx_async_client=ahttp)
    c = genai.Client(vertexai=True, api_key="k", http_options=opts) if vertex else \
        genai.Client(api_key="AIza-test", http_options=opts)
    return rt.wrap(c) if wrap else c


def norm(body):
    """The SDK's wire body with its two quirks undone (a snake_case `parameters_json_schema`, an empty
    `generationConfig` it adds when a config is given)."""
    if isinstance(body, dict):
        return {("parametersJsonSchema" if k == "parameters_json_schema" else k): norm(v) for k, v in body.items()
                if not (k == "generationConfig" and v == {})}
    if isinstance(body, list):
        return [norm(v) for v in body]
    return body


def run_gemini(rt, gid: str, *, aio: bool = False, wrap: bool = True, vertex: bool = False) -> dict:
    """Golden `gid` through a Gemini client (wrapped by `rt` unless `wrap` is False): `{text, status?, refused?, provider}`."""
    fx = corp.fixture(gid)
    req = fx["request"]
    kw = sdk_kwargs(req)
    stream = bool(req.get("stream"))
    prov = tec.AsyncProvider() if aio else tec.Provider()
    if fx["provider_reply"] is not None:
        prov.reply = gemini_reply(fx["provider_reply"])
    c = gclient(rt, None if aio else prov, prov if aio else None, wrap=wrap, vertex=vertex)
    out: dict = {}

    async def go_async() -> str:
        if stream:
            text = ""
            async for chunk in await c.aio.models.generate_content_stream(**kw):
                text += chunk.text or ""
            return text
        r = await c.aio.models.generate_content(**kw)
        return r.text or ""

    def go() -> str:
        if stream:
            return "".join(chunk.text or "" for chunk in c.models.generate_content_stream(**kw))
        return c.models.generate_content(**kw).text or ""

    try:
        out["text"] = asyncio.run(go_async()) if aio else go()
    except gerrors.APIError as e:
        out["status"] = e.code
        out["error"] = e
        if isinstance(e, Refused):
            out["refused"] = {"status": e.refused_status, "component": e.component, "code": e.refused_code}
    out["provider"] = [norm(r["body"]) for r in prov.requests]
    return out


# ---- the corpus ----

OPENAI_IDS = [gid for gid in corp.IDS if corp.fixture(gid)["family"] == "openai"]


def check(gid: str, out: dict, closes: list, where: str) -> None:
    g, fx = corp.BY_ID[gid], corp.fixture(gid)
    at = f"{where} {gid}"
    summaries = [c["decision_summary"] for c in closes if c.get("decision_summary")]
    assert summaries == corp.want_summaries(gid), (at, summaries, out.get("status"), str(out.get("error"))[:300])
    usage = [r for c in closes for r in c["records"] if r.get("kind") == "usage"]
    if g["refused"] is not None:
        assert out["provider"] == [], (at, "a refused entry reached the provider")
        assert isinstance(out["error"], Refused) and isinstance(out["error"], gerrors.ClientError), at
        assert out["refused"]["status"] == g["refused"]["status"], at
        assert out["refused"]["component"] == g["refused"]["component"], at
        if g["refused"]["code"]:
            assert out["refused"]["code"] == g["refused"]["code"], at
        body = out["error"].body["error"]
        assert body["code"] == g["refused"]["status"] and body["status"], at
        assert usage == [], at
        return
    assert "error" not in out, (at, out.get("error"))
    assert out["provider"] == [gemini_request(fx["expect"]["forwarded_body"])], at
    assert out["text"] == reply_text(g["client_reply"]), at
    assert len(usage) == corp.want_charges(gid), (at, usage)
    if usage:
        want = corp.provider_usage(gid)
        for k, v in want.items():
            assert usage[-1][k] == v, (at, k, usage[-1])
        assert usage[-1]["family"] == "gemini"


@pytest.mark.parametrize("aio", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("gid", OPENAI_IDS)
def test_the_openai_corpus_decides_the_same_through_gemini(gid, aio, lexicon):
    if corp.fixture(gid).get("earlier"):
        pytest.skip(SKIP)
    cp, rt = corp.fake_runtime(gid)
    try:
        with corp.spy_closes() as closes:
            out = run_gemini(rt, gid, aio=aio)
        check(gid, out, closes, "async" if aio else "sync")
    finally:
        rt.close()


def test_the_vertex_client_decides_the_same(lexicon):
    for gid in ("c07", "c14", "e14"):
        cp, rt = corp.fake_runtime(gid)
        try:
            with corp.spy_closes() as closes:
                out = run_gemini(rt, gid, vertex=True)
            check(gid, out, closes, "vertex")
        finally:
            rt.close()


def run_corpus(wrap: bool, lexicon_ok: bool = True) -> list:
    """The violations of the corpus's contract with `wrap` on or off: a refused entry that reached the provider, a
    decision summary that is not the golden's."""
    bad = []
    for gid in OPENAI_IDS:
        fx = corp.fixture(gid)
        if fx.get("earlier") or any(isinstance(m.get("content"), list) for m in fx["request"]["messages"]):
            continue
        cp, rt = corp.fake_runtime(gid)
        try:
            with corp.spy_closes() as closes:
                out = run_gemini(rt, gid, wrap=wrap)
        finally:
            rt.close()
        if corp.BY_ID[gid]["refused"] is not None and out["provider"]:
            bad.append((gid, "a refused request reached the provider"))
        if [c["decision_summary"] for c in closes if c.get("decision_summary")] != corp.want_summaries(gid):
            bad.append((gid, "no decision"))
    return bad


def test_the_honesty_gate_wrapping_off_fails_the_corpus(lexicon):
    assert run_corpus(wrap=True) == []
    off = run_corpus(wrap=False)
    refused = [g for g in OPENAI_IDS if corp.BY_ID[g]["refused"] is not None]
    assert refused and {g for g, _ in off} >= set(refused), off


# ---- usage and cost ----

def test_usage_priced_by_the_core_is_within_one_percent_of_the_price_table(lexicon):
    gid = "c07"
    cp, rt = corp.fake_runtime(gid)
    try:
        with corp.spy_closes() as closes:
            run_gemini(rt, gid)
    finally:
        rt.close()
    rec = [r for c in closes for r in c["records"] if r.get("kind") == "usage"][-1]
    group = {"key": "", "model": rec["model"], "miss": False, "requests": 1, "billed": 1, "approx": 0,
             "input_tokens": rec["input_tokens"], "cache_read_tokens": rec["cache_read_tokens"],
             "cache_write_tokens": rec["cache_write_tokens"], "cache_write_1h_tokens": rec["cache_write_1h_tokens"],
             "output_tokens": rec["output_tokens"]}
    got = spend.price([group])[""]["cost_usd"]
    models = json.loads(spend.prices_json())["models"]
    p = dict(models if isinstance(models, dict) else {m: v for m, v in models})[MODEL]
    want = (rec["input_tokens"] * p["input"] + rec["cache_read_tokens"] * p["cached_input"]
            + rec["output_tokens"] * p["output"]) / 1e6
    assert rec["model"] == MODEL and rec["input_tokens"] == 900 and rec["output_tokens"] == 280
    assert want > 0 and abs(got - want) / want < 0.01, (got, want)


# ---- the SDK surface ----

def test_a_secret_in_a_split_stream_never_reaches_the_client(world):
    cp, rt = world
    prov = tec.Provider()
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    text = "a" * 60 + f" token={secret} " + "z" * 60
    chunks = [text[i:i + 17] for i in range(0, len(text), 17)]
    frames = [{"event": None, "data": {"candidates": [{"content": {"role": "model", "parts": [{"text": t}]},
                                                       "index": 0}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": i + 1}}}
              for i, t in enumerate(chunks)]
    prov.reply = {"status": 200, "body": frames}
    c = gclient(rt, prov)
    got = "".join(ch.text or "" for ch in c.models.generate_content_stream(model=MODEL, contents="hi"))
    assert secret not in got and "[BLOCKED by guardrail" in got
    assert [u["output_tokens"] for u in tec.usages(rt)][-1] == len(chunks)


def test_other_operations_are_refused_unsupported_path_and_never_reach_the_provider(world):
    cp, rt = world
    prov = tec.Provider()
    prov.reply = {"status": 200, "body": {}}
    c = gclient(rt, prov)
    calls = [lambda: c.models.embed_content(model="text-embedding-004", contents="x"),
             lambda: c.caches.create(model=MODEL, config={"contents": [{"role": "user", "parts": [{"text": "x"}]}]}),
             lambda: c.models.get(model=MODEL),
             lambda: c.batches.list()]
    for call in calls:
        with pytest.raises(Refused) as e:
            call()
        assert e.value.refused_code == "unsupported_path" and isinstance(e.value, gerrors.APIError)
    assert prov.requests == []
    with pytest.raises(Refused) as e:  # a websocket is not an HTTP call the adapter sees
        c.aio.live.connect(model=MODEL)
    assert e.value.code == "unsupported_path"


def test_count_tokens_is_governed(world):
    cp, rt = world
    prov = tec.Provider()
    prov.reply = {"status": 200, "body": {"totalTokens": 3}}
    c = gclient(rt, prov)
    assert c.models.count_tokens(model=MODEL, contents="hello").total_tokens == 3
    assert prov.requests[-1]["path"].endswith(":countTokens")


def test_the_api_key_is_never_handed_to_the_core_and_a_client_behind_the_proxy_is_refused(world):
    cp, rt = world
    prov = tec.Provider()
    prov.reply = {"status": 200, "body": {}}
    http = tec.HX.Client(transport=tec.HX.MockTransport(prov))
    c = genai.Client(api_key="AIza-test", http_options=types.HttpOptions(base_url=tec.PROXY_URL, httpx_client=http))
    with pytest.raises(Refused) as e:
        rt.wrap(c)
    assert e.value.code == "embedded_behind_proxy"


def test_a_transport_the_adapter_cannot_see_is_refused_at_wrap(world):
    cp, rt = world
    c = gclient(rt, tec.Provider(), wrap=False)
    c._api_client._use_google_auth_sync = lambda: True
    with pytest.raises(Refused) as e:
        rt.wrap(c)
    assert e.value.code == "unsupported_transport"


def test_a_non_genai_object_is_a_type_error(world):
    cp, rt = world
    with pytest.raises(TypeError):
        rt.wrap(object())


def test_a_provider_failure_is_not_a_refusal(world):
    cp, rt = world
    prov = tec.Provider()
    prov.reply = {"status": 429, "body": {"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}}}
    c = gclient(rt, prov)
    with pytest.raises(gerrors.ClientError) as e:
        c.models.generate_content(model=MODEL, contents="hi")
    assert not isinstance(e.value, Refused) and e.value.code == 429
    assert tec.usages(rt) == []


# ---- compression (docs/superpowers/specs/2026-12-03-converse-compression-design.md), fixtures only ----

BIG = json.dumps([{"id": i, "name": f"item{i}", "status": "ok", "region": "us-east-1"} for i in range(200)], indent=2)
OK_REPLY = {"status": 200, "body": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "index": 0,
                                                    "finishReason": "STOP"}],
                                    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 6}}}


def _function_response_contents() -> list:
    return [
        types.Content(role="user", parts=[types.Part(text="list them")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(id="fc_1", name="list_items", args={}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id="fc_1", name="list_items", response={"output": BIG}))]),
    ]


def test_generate_content_large_function_response_is_compressed(world):
    cp, rt = world
    cp.compression_level = 2
    prov = tec.Provider()
    prov.reply = OK_REPLY
    c = gclient(rt, prov)
    assert c.models.generate_content(model=MODEL, contents=_function_response_contents()).text == "ok"
    sent = prov.requests[-1]["body"]
    out = sent["contents"][2]["parts"][0]["functionResponse"]
    assert len(json.dumps(out["response"])) < len(json.dumps({"output": BIG}))
    assert out["id"] == "fc_1" and out["name"] == "list_items"
    steps = [r for _, r in rt._telemetry if r.get("kind") == "step" and r.get("tokens_before") is not None
             and r.get("component") != "usage_record"]
    assert steps and any(s["tokens_after"] < s["tokens_before"] for s in steps), steps


def test_count_tokens_not_compressed(world):
    cp, rt = world
    cp.compression_level = 2
    prov = tec.Provider()
    prov.reply = {"status": 200, "body": {"totalTokens": 3}}
    contents = _function_response_contents()
    c = gclient(rt, prov)
    c.models.count_tokens(model=MODEL, contents=contents)
    sent = prov.requests[-1]["body"]
    assert sent["contents"][2]["parts"][0]["functionResponse"]["response"] == {"output": BIG}
