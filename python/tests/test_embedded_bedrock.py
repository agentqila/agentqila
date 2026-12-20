"""AWS Bedrock Converse through the embedded runtime (provider adapters P2), the Python side: a real boto3
`bedrock-runtime` client wrapped by `Runtime.wrap`, against a local fake Bedrock (tests/bedrock_fake.py, no network).

- The 20-request corpus (fixtures/bedrock_corpus.json, shared with crates/cc-embed/tests/runtime_bedrock.rs and the Node
  suite): every request decides as the same content in the OpenAI Chat shape does (refusal code / status / component,
  decision summary, the texts forwarded, the usage read); a refused request never reaches the endpoint; usage and its
  cost reconcile with the OpenAI reading within 1%.
- The honesty gate: with the wrapper switched off the same corpus must fail (a request that has to be refused reaches
  the endpoint), so a green corpus means the wrapper did the work.
- Streams (held-back text, the tool gate, an early close), every other operation refused `unsupported_path`, the refusal
  as a ClientError that is also a Refused, `require_acting`, the proxy URL refusal.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

boto3 = pytest.importorskip("boto3")
from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bedrock_fake import FakeBedrock  # noqa: E402
from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler.embedded import Refused, Runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
GOLDENS = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD = json.loads((GOLDENS / "world.json").read_text(encoding="utf-8"))
CORPUS = json.loads((Path(__file__).resolve().parent / "fixtures" / "bedrock_corpus.json").read_text(encoding="utf-8"))["cases"]
PROXY_URL = "https://cc-proxy.example.test"
OPENAI_TARGET = "https://api.openai.com/v1/chat/completions"


@pytest.fixture(autouse=True)
def lexicon(monkeypatch):
    monkeypatch.setenv("CC_VAULT_KEY", WORLD["config"]["vault_key"])
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(GOLDENS / WORLD["config"]["lexicon"]))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def fake():
    f = FakeBedrock()
    yield f
    f.close()


def runtime(setup: dict) -> tuple:
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
    if "lease" in setup:
        lease = setup["lease"]
        cp.budget = {"limit_micros": lease["limit_micros"], "warn_pct": lease["warn_pct"], "enforce": lease["enforce"]}
        cp.spent_micros = lease["spent_snapshot_micros"]
    if "guard_rules" in setup:
        cp.bundle_body["guard"] = {"rules": setup["guard_rules"], "fail": "open"}
    return cp, Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)


def client(rt, fake, *, wrap: bool = True, **kw):
    c = boto3.client("bedrock-runtime", region_name="us-east-1", endpoint_url=fake.url,
                     aws_access_key_id="AKIDEXAMPLEFAKEKEY", aws_secret_access_key="fakesecretfakesecretfakesecret0000",
                     config=Config(retries={"max_attempts": 0}, read_timeout=10, connect_timeout=5))
    return rt.wrap(c, **kw) if wrap else c


def model_of(route: str) -> str:
    return unquote(route.split("/")[2])


def decisions(rt) -> list:
    return [r["summary"] for _, r in rt._telemetry if r.get("kind") == "decision"]


def usages(rt) -> list:
    return [r for _, r in rt._usage if r.get("kind") == "usage"]


# ---- what a request forwarded, read the same way in both shapes ----

def texts_openai(body: dict) -> list:
    out = []
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            out += [p.get("text", "") for p in c if isinstance(p, dict)]
        for t in m.get("tool_calls") or []:
            out.append(json.dumps(json.loads(t["function"]["arguments"]), sort_keys=True, separators=(",", ":")))
    return sorted(out)


def texts_bedrock(body: dict) -> list:
    out = [b["text"] for b in body.get("system", []) if "text" in b]
    for m in body.get("messages", []):
        for b in m.get("content", []):
            if "text" in b:
                out.append(b["text"])
            elif "toolUse" in b:
                out.append(json.dumps(b["toolUse"]["input"], sort_keys=True, separators=(",", ":")))
            elif "toolResult" in b:
                out += [p["text"] for p in b["toolResult"].get("content", []) if "text" in p]
    return sorted(out)


# ---- one corpus case in each shape ----

def run_openai(case: dict) -> dict:
    cp, rt = runtime(case["setup"])
    try:
        body = json.dumps(case["openai"]["request"])
        try:
            call = rt.begin("/v1/chat/completions", [], body, target=OPENAI_TARGET)
        except Refused as r:
            return {"refused": (r.code, r.status, r.component), "decisions": decisions(rt), "usage": usages(rt), "sent": None}
        sent = json.loads(call.body)
        out = call.reply(200, json.dumps(case["openai"]["reply"]))
        call.close()
        ref = out.get("refuse")
        return {"refused": (ref["code"], ref["status"], ref.get("component")) if ref else None,
                "decisions": decisions(rt), "usage": usages(rt), "sent": sent}
    finally:
        rt.close()


def run_bedrock(case: dict, fake, *, wrap: bool = True) -> dict:
    cp, rt = runtime(case["setup"])
    fake.requests.clear()
    fake.reply = case["bedrock"]["reply"]
    c = client(rt, fake, wrap=wrap)
    try:
        refused = None
        try:
            c.converse(modelId=model_of(case["bedrock"]["route"]), **case["bedrock"]["request"])
        except Refused as r:
            refused = (r.code, r.status, r.component)
            assert isinstance(r, ClientError), "a refusal is also the SDK's ClientError"
        sent = json.loads(fake.requests[-1][1]) if fake.requests else None
        return {"refused": refused, "decisions": decisions(rt), "usage": usages(rt), "sent": sent, "arrived": fake.arrived}
    finally:
        rt.close()


def tokens(rows: list) -> list:
    return [(r["input_tokens"], r["cache_read_tokens"], r["cache_write_tokens"], r["output_tokens"]) for r in rows]


def violations(case: dict, fake, *, wrap: bool = True) -> list:
    """Everything the corpus holds the Bedrock path to for one case; empty when it holds."""
    oa, br = run_openai(case), run_bedrock(case, fake, wrap=wrap)
    out = []
    if oa["refused"] != br["refused"]:
        out.append(f"refusal {oa['refused']} != {br['refused']}")
    if oa["refused"] is not None and br["arrived"]:
        out.append("a refused request reached the endpoint")
    if oa["decisions"] != br["decisions"]:
        out.append(f"decision summaries differ: {oa['decisions']} != {br['decisions']}")
    if oa["sent"] is not None and br["sent"] is not None and texts_openai(oa["sent"]) != texts_bedrock(br["sent"]):
        out.append(f"forwarded texts differ: {texts_openai(oa['sent'])} != {texts_bedrock(br['sent'])}")
    if tokens(oa["usage"]) != tokens(br["usage"]):
        out.append(f"usage differs: {tokens(oa['usage'])} != {tokens(br['usage'])}")
    return out


@pytest.mark.parametrize("case", CORPUS, ids=[c["id"] for c in CORPUS])
def test_the_corpus_decides_as_the_same_content_in_the_openai_shape(case, fake):
    assert violations(case, fake) == []


def test_the_corpus_refuses_and_edits_and_passes():
    kinds = set()
    fake = FakeBedrock()
    try:
        for case in CORPUS:
            br = run_bedrock(case, fake)
            kinds.add(br["refused"][0] if br["refused"] else "served")
            if br["refused"]:
                assert br["arrived"] == 0, case["id"]
    finally:
        fake.close()
    assert {"served", "tool_not_permitted", "budget_exhausted"} <= kinds, kinds
    assert len(kinds) >= 4, kinds


def test_honesty_gate_the_corpus_fails_with_the_wrapper_switched_off(fake):
    """Without `wrap` a request that must be refused reaches the endpoint, the decisions are never recorded and the
    usage is never read: the corpus, run against an unwrapped client, reports violations for every refusal case."""
    refusing = [c for c in CORPUS if run_openai(c)["refused"] is not None]
    assert len(refusing) >= 4
    for case in refusing:
        found = violations(case, fake, wrap=False)
        assert found, f"{case['id']}: the corpus passes with the wrapper switched off"
        assert any("reached the endpoint" in v for v in found), (case["id"], found)
    served = next(c for c in CORPUS if run_openai(c)["refused"] is None)
    assert violations(served, fake, wrap=False), "usage and decisions are not recorded without the wrapper"


def test_usage_and_cost_reconcile_with_the_openai_reading_within_one_percent(fake):
    from context_compiler import spend  # noqa: PLC0415  (the one price table, in Rust)
    case = CORPUS[0]
    oa, br = run_openai(case), run_bedrock(case, fake)
    assert tokens(oa["usage"]) == tokens(br["usage"]) and len(br["usage"]) == 1
    row = br["usage"][0]
    assert row["family"] == "bedrock" and row["model"] == "anthropic.claude-3-5-sonnet-20240620-v1:0"
    model = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"  # a Claude model id on Bedrock is priced by the one table

    def priced(r: dict) -> float:
        group = {"key": "k", "model": model, "miss": False, "requests": 1, "billed": 1, "approx": 0,
                 "input_tokens": r["input_tokens"], "cache_read_tokens": r["cache_read_tokens"],
                 "cache_write_tokens": r["cache_write_tokens"], "cache_write_1h_tokens": 0,
                 "output_tokens": r["output_tokens"]}
        out = spend.price([group])["k"]
        assert out["unpriced_requests"] == 0
        return out["cost_usd"]

    a, b = priced(oa["usage"][0]), priced(row)
    assert a > 0 and abs(a - b) / a < 0.01


# ---- streams ----

def stream_events(text_parts: list, *, usage=None, tool: dict = None) -> list:
    ev = [("messageStart", {"role": "assistant"})]
    if tool is not None:
        ev += [("contentBlockStart", {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "t1", "name": tool["name"]}}}),
               ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolUse": {"input": json.dumps(tool["input"])}}}),
               ("contentBlockStop", {"contentBlockIndex": 0}),
               ("messageStop", {"stopReason": "tool_use"})]
    else:
        ev += [("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": t}}) for t in text_parts]
        ev += [("contentBlockStop", {"contentBlockIndex": 0}), ("messageStop", {"stopReason": "end_turn"})]
    ev.append(("metadata", {"usage": usage or {"inputTokens": 60, "outputTokens": 20, "totalTokens": 80},
                            "metrics": {"latencyMs": 5}}))
    return ev


def stream_text(resp) -> str:
    out = ""
    for e in resp["stream"]:
        if "contentBlockDelta" in e:
            out += e["contentBlockDelta"]["delta"].get("text", "")
    return out


def test_a_stream_is_held_back_and_a_secret_split_across_deltas_never_reaches_the_client(fake):
    secret = "AKIAIOSFODNN7EXAMPLE"
    text = "lorem ipsum dolor sit amet " * 12 + f"key {secret} and " + "more words here " * 12
    at = text.index(secret) + 7
    fake.events = stream_events([text[:at], text[at:]])
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        resp = c.converse_stream(modelId="anthropic.claude-3-5-sonnet-20240620-v1:0",
                                 messages=[{"role": "user", "content": [{"text": "hi"}]}])
        got = stream_text(resp)
        assert secret not in got and len(got) > 100
        rows = usages(rt)
        assert len(rows) == 1 and (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (60, 20)
    finally:
        rt.close()


def tool_body() -> dict:
    return {"messages": [{"role": "user", "content": [{"text": "hi"}]}],
            "toolConfig": {"tools": [{"toolSpec": {"name": "search_docs", "description": "d", "inputSchema": {"json": {"type": "object"}}}},
                                     {"toolSpec": {"name": "delete_repo", "description": "d", "inputSchema": {"json": {"type": "object"}}}}]}}


def test_a_stream_that_calls_a_withheld_tool_gets_the_notice_and_a_normal_stop(fake):
    fake.events = stream_events([], tool={"name": "delete_repo", "input": {"repo": "x"}})
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        resp = c.converse_stream(modelId="m", **tool_body())
        events = list(resp["stream"])
        names = [next(iter(e)) for e in events]
        assert "messageStop" in names
        assert not any("toolUse" in json.dumps(e.get("contentBlockStart", {})) and "delete_repo" in json.dumps(e) for e in events)
        assert "withheld" in "".join(e.get("contentBlockDelta", {}).get("delta", {}).get("text", "") for e in events).lower()
        # the request declared delete_repo: it was dropped from the tool list before the endpoint saw it
        sent = json.loads(fake.requests[-1][1])
        assert [t["toolSpec"]["name"] for t in sent["toolConfig"]["tools"]] == ["search_docs"]
    finally:
        rt.close()


def test_a_whole_reply_that_calls_a_withheld_tool_gets_the_notice_and_a_normal_stop(fake):
    case = next(c for c in CORPUS if c["id"] == "b11")
    cp, rt = runtime(case["setup"])
    try:
        fake.reply = case["bedrock"]["reply"]
        c = client(rt, fake)
        out = c.converse(modelId=model_of(case["bedrock"]["route"]), **case["bedrock"]["request"])
        content = out["output"]["message"]["content"]
        assert not any("toolUse" in b for b in content), content
        assert "delete_repo" in json.dumps(content) and out["stopReason"] != "tool_use"
        assert out["ResponseMetadata"]["HTTPStatusCode"] == 200
    finally:
        rt.close()


def test_a_stream_closed_early_closes_its_call_with_partial_usage(fake):
    fake.events = stream_events(["one ", "two ", "three"])
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        resp = c.converse_stream(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        it = iter(resp["stream"])
        next(it)
        resp["stream"].close()
        resp["stream"].close()  # idempotent
        assert len(usages(rt)) <= 1
        assert len([r for _, r in rt._telemetry if r.get("kind") == "decision"]) == 1
    finally:
        rt.close()


def test_a_stream_the_endpoint_cuts_closes_its_call(fake):
    fake.events = stream_events(["a", "b", "c"])
    fake.fail_after = 3
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        resp = c.converse_stream(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        try:
            list(resp["stream"])
        except Exception:  # noqa: BLE001 - botocore may or may not raise on a clean end; the call is closed either way
            pass
        resp["stream"].close()
        assert len([r for _, r in rt._telemetry if r.get("kind") == "decision"]) == 1
    finally:
        rt.close()


# ---- the rest of the surface ----

@pytest.mark.parametrize("op,kwargs", [
    ("invoke_model", {"modelId": "anthropic.claude-3-5-sonnet-20240620-v1:0", "body": b"{}"}),
    ("invoke_model_with_response_stream", {"modelId": "m", "body": b"{}"}),
    ("apply_guardrail", {"guardrailIdentifier": "g", "guardrailVersion": "1", "source": "INPUT",
                         "content": [{"text": {"text": "hi"}}]}),
    ("list_async_invokes", {}),
])
def test_every_other_operation_is_refused_unsupported_path(op, kwargs, fake):
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        with pytest.raises(Refused) as e:
            getattr(c, op)(**kwargs)
        assert e.value.code == "unsupported_path" and e.value.status == 400
        assert isinstance(e.value, ClientError) and e.value.response["Error"]["Code"] == "ValidationException"
        assert fake.arrived == 0
    finally:
        rt.close()


def test_a_refusal_is_a_client_error_with_the_aws_shape(fake):
    case = next(c for c in CORPUS if c["id"] == "b08")
    cp, rt = runtime(case["setup"])
    try:
        c = client(rt, fake)
        with pytest.raises(ClientError) as e:
            c.converse(modelId=model_of(case["bedrock"]["route"]), **case["bedrock"]["request"])
        assert isinstance(e.value, Refused) and fake.arrived == 0
        assert e.value.response["Error"]["Code"] in ("ValidationException", "AccessDeniedException")
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == e.value.status
    finally:
        rt.close()


def test_require_acting_refuses_a_call_with_no_person(fake):
    cp, rt = runtime({})
    try:
        c = client(rt, fake, require_acting=True)
        with pytest.raises(Refused) as e:
            c.converse(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        assert e.value.code == "acting_required" and e.value.status == 403 and fake.arrived == 0
    finally:
        rt.close()


def test_a_client_at_a_proxy_url_is_refused_and_wrap_is_idempotent(fake):
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        assert rt.wrap(c) is c
        from context_compiler import embedded_clients
        assert embedded_clients.governed_by(c) is rt
        proxied = boto3.client("bedrock-runtime", region_name="us-east-1", endpoint_url=PROXY_URL,
                               aws_access_key_id="a", aws_secret_access_key="b")
        with pytest.raises(Refused) as e:
            rt.wrap(proxied)
        assert e.value.code == "embedded_behind_proxy"
    finally:
        rt.close()


def test_blobs_cross_the_core_as_base64_and_arrive_as_bytes(fake):
    fake.reply = CORPUS[0]["bedrock"]["reply"]
    cp, rt = runtime({})
    try:
        c = client(rt, fake)
        png = bytes(range(16))
        c.converse(modelId="m", messages=[{"role": "user", "content": [
            {"text": "look"}, {"image": {"format": "png", "source": {"bytes": png}}}]}])
        sent = json.loads(fake.requests[-1][1])
        import base64
        assert base64.b64decode(sent["messages"][0]["content"][1]["image"]["source"]["bytes"]) == png
    finally:
        rt.close()


def test_auto_patching_governs_a_bedrock_client_created_afterwards(fake, monkeypatch, restore_sdk_constructors):
    from context_compiler import embedded_clients
    cp, rt = runtime({})
    session_client = boto3.session.Session.client
    try:
        embedded_clients.patch_constructors(rt)
        c = boto3.client("bedrock-runtime", region_name="us-east-1", endpoint_url=fake.url,
                         aws_access_key_id="a", aws_secret_access_key="b")
        assert embedded_clients.governed_by(c) is rt
        other = boto3.client("sts", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b")
        assert embedded_clients.governed_by(other) is None
    finally:
        boto3.session.Session.client = session_client
        rt.close()


# ---- Converse compression (docs/superpowers/specs/2026-12-03-converse-compression-design.md), fixtures only ----

import base64  # noqa: E402

PNG = bytes(range(32)) + b"\x89PNG\r\n\x1a\n"
GUARD = {"text": {"text": "do not touch this guard text   with   odd   spacing", "qualifiers": ["guard_content"]}}
BIG = json.dumps([{"id": i, "name": f"item{i}", "status": "ok", "region": "us-east-1"} for i in range(200)], indent=2)


def large_tool_result_request() -> dict:
    """A Converse request with a large JSON tool result, an image, guard content, tool ids and a cache point."""
    return {"messages": [
        {"role": "user", "content": [{"text": "list them"}, {"image": {"format": "png", "source": {"bytes": PNG}}},
                                     {"guardContent": GUARD}, {"cachePoint": {"type": "default"}}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "tu_one", "name": "list_items", "input": {"all": True}}}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "tu_one", "content": [{"text": BIG}]}}]},
    ]}


def compressing_runtime(level: int = 2) -> tuple:
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
    cp.compression_level = level
    return cp, Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)


def compression_steps(rt) -> list:
    return [r for _, r in rt._telemetry if r.get("kind") == "step" and r.get("tokens_before") is not None
            and r.get("component") not in ("usage_record",)]


def sent_blocks(fake) -> list:
    return [m["content"] for m in json.loads(fake.requests[-1][1])["messages"]]


def test_converse_large_tool_result_is_compressed(fake):
    fake.reply = CORPUS[0]["bedrock"]["reply"]
    cp, rt = compressing_runtime()
    try:
        client(rt, fake).converse(modelId="m", **large_tool_result_request())
        text = sent_blocks(fake)[2][0]["toolResult"]["content"][0]["text"]
        assert len(text) < len(BIG)
        steps = compression_steps(rt)
        assert steps and any(s["tokens_after"] < s["tokens_before"] for s in steps), steps
    finally:
        rt.close()


def test_converse_blobs_round_trip_as_bytes(fake):
    fake.reply = CORPUS[0]["bedrock"]["reply"]
    cp, rt = compressing_runtime()
    try:
        client(rt, fake).converse(modelId="m", **large_tool_result_request())
        wire = sent_blocks(fake)[0][1]["image"]["source"]["bytes"]
        got = base64.b64decode(wire)
        assert type(got) is bytes and got == PNG  # the SDK sent the original bytes (base64 on the wire)
    finally:
        rt.close()


def test_converse_guard_and_tool_ids_unchanged(fake):
    fake.reply = CORPUS[0]["bedrock"]["reply"]
    cp, rt = compressing_runtime()
    try:
        client(rt, fake).converse(modelId="m", **large_tool_result_request())
        blocks = sent_blocks(fake)
        assert blocks[0][2] == {"guardContent": GUARD}
        assert blocks[0][3] == {"cachePoint": {"type": "default"}}
        assert blocks[1][0]["toolUse"]["toolUseId"] == "tu_one"
        assert blocks[1][0]["toolUse"]["input"] == {"all": True}
        assert blocks[2][0]["toolResult"]["toolUseId"] == "tu_one"
    finally:
        rt.close()


def test_converse_stream_is_compressed(fake):
    fake.events = stream_events(["ok"])
    cp, rt = compressing_runtime()
    try:
        resp = client(rt, fake).converse_stream(modelId="m", **large_tool_result_request())
        list(resp["stream"])
        resp["stream"].close()
        text = sent_blocks(fake)[2][0]["toolResult"]["content"][0]["text"]
        assert len(text) < len(BIG)
        steps = compression_steps(rt)
        assert steps and any(s["tokens_after"] < s["tokens_before"] for s in steps), steps
    finally:
        rt.close()


def test_converse_level_zero_sends_input(fake):
    fake.reply = CORPUS[0]["bedrock"]["reply"]
    cp, rt = compressing_runtime(0)
    try:
        client(rt, fake).converse(modelId="m", **large_tool_result_request())
        assert sent_blocks(fake)[2][0]["toolResult"]["content"][0]["text"] == BIG
        assert compression_steps(rt) == []
    finally:
        rt.close()


def test_invoke_model_still_refused(fake):
    cp, rt = compressing_runtime()
    try:
        c = client(rt, fake)
        with pytest.raises(Refused) as e:
            c.invoke_model(modelId="anthropic.claude-3-5-sonnet-20240620-v1:0",
                           body=json.dumps({"messages": [{"role": "user", "content": BIG}]}).encode())
        assert e.value.code == "unsupported_path" and e.value.response["Error"]["Code"] == "ValidationException"
        assert fake.arrived == 0
    finally:
        rt.close()


def test_converse_compressor_error_forwards_unchanged_and_records_error_step(fake):
    """R8: when the core's compressor answers an error, the original body is forwarded and the trace records one
    `compiler` error step with a fixed-word reason. The real core produces the error (a body it cannot parse)."""
    from context_compiler.embedded import _BodyCompressor
    fake.reply = CORPUS[0]["bedrock"]["reply"]

    class FailingCore:
        families = _BodyCompressor.families
        takes_budgets = True

        def __init__(self, level):
            self._real = _BodyCompressor(level)

        def __call__(self, body, family="anthropic", workspace="", budgets=None):
            self._real(b"this is not json", family=family, workspace=workspace)  # the core's own error answer
            return body  # fail open: the original

        def take_stats(self):
            return self._real.take_stats()

    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
    cp.compression_level = 2
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False, compressor=FailingCore)
    try:
        client(rt, fake).converse(modelId="m", **large_tool_result_request())
        assert sent_blocks(fake)[2][0]["toolResult"]["content"][0]["text"] == BIG  # forwarded unchanged
        errs = [r for _, r in rt._telemetry if r.get("kind") == "step" and r.get("component") == "compiler"
                and r.get("action") == "error"]
        assert len(errs) == 1, errs
        assert errs[0].get("tokens_before") in (None, 0)
    finally:
        rt.close()
