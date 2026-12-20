"""The Responses route table and its use (C3 R4 Task 3, RA1 / RA7 / RA39): `cc_shape::responses::route` is the one
answer to "is this path governed" for the proxy and the embedded runtime; the embedded adapters map `/responses` behind
any base-URL prefix; `client.responses.create` through an embedded OpenAI client is governed (the request side:
the secret guard, the refusals) and no longer fails with `engine_error`."""
from __future__ import annotations

import json

import pytest

openai = pytest.importorskip("openai")

import _leak_corpus as lc  # noqa: E402
from context_compiler import _core, embedded_clients  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from test_embedded_clients import Provider, oai, world  # noqa: E402,F401

MARKER = "[BLOCKED by guardrail 'secrets/detected']"
RESP_REPLY = {"id": "resp_1", "object": "response", "created_at": 1, "status": "completed", "model": "gpt-4o",
              "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
              "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": "Done.", "annotations": []}]}],
              "usage": {"input_tokens": 9, "output_tokens": 2, "total_tokens": 11,
                        "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}

ROUTES = [
    ("POST", "/v1/responses", "create"),
    ("POST", "/v1/responses/", "create"),
    ("POST", "/openai/v1/responses", "create"),
    ("POST", "/V1/Responses", "create"),
    ("POST", "/v1/%72esponses", "create"),
    ("POST", "/v1/responses/input_tokens", "count"),
    ("GET", "/v1/responses/resp_1", "retrieve"),
    ("GET", "/v1/responses/resp_1/input_items", "input_items"),
    ("POST", "/v1/responses/resp_1/cancel", "cancel"),
    ("DELETE", "/v1/responses/resp_1", "delete"),
    ("POST", "/v1/responses/compact", "compact"),
    ("GET", "/v1/responses/input_tokens", "unsupported"),
    ("POST", "/v1/responses/resp_1/other", "unsupported"),
    ("PUT", "/v1/responses", "unsupported"),
    ("POST", "/v1/conversations", "conversation_items"),
    ("POST", "/v1/conversations/conv_1/items", "conversation_items"),
    ("POST", "/v1/chat/completions", "other"),
    ("POST", "/v1/messages", "other"),
    ("POST", "/v1/embeddings", "other"),
]


@pytest.mark.parametrize("method,path,route", ROUTES)
def test_the_route_table(method, path, route):
    assert _core.shape_route(method, path) == route


def test_the_proxy_reads_the_same_table():
    import importlib.util
    import sys
    from pathlib import Path
    demo = Path(__file__).resolve().parents[2] / "proxy"
    sys.path.insert(0, str(demo))
    spec = importlib.util.spec_from_file_location("cc_proxy_routes_test", demo / "cc_proxy.py")
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    for method, path, route in ROUTES:
        assert proxy._responses_route(method, path) == route, (method, path)
    assert proxy._responses_missing() == []
    assert proxy.RESPONSES_FUNCTIONS == ("shape_route", "shape_try_slots", "shape_reply_slots", "shape_reply_unknown_items",
                                       "shape_rebase_annotations", "responses_policy", "responses_builtin_facts", "shape_has_duplicate_keys")


@pytest.mark.parametrize("path,family,want", [
    ("/v1/responses", "openai", "/v1/responses"),
    ("/proxy/v1/responses", "openai", "/v1/responses"),
    ("/proxy/v1/responses/input_tokens", "openai", "/v1/responses/input_tokens"),
    ("/responses", "openai", "/v1/responses"),
    ("/responses/input_tokens", "openai", "/v1/responses/input_tokens"),
    ("/v1/chat/completions", "openai", "/v1/chat/completions"),
    ("/chat/completions", "openai", "/v1/chat/completions"),
    ("/v1/messages", "anthropic", "/v1/messages"),
    ("/responses", "anthropic", "/responses"),
])
def test_the_adapter_maps_responses_behind_any_prefix(path, family, want):
    assert embedded_clients._governed_path(path, family) == want


# ---- the embedded OpenAI client ----

def test_client_responses_create_is_governed_and_no_longer_an_engine_error(world):
    cp, rt = world
    prov = Provider()
    prov.reply = {"status": 200, "body": RESP_REPLY}
    client = oai(rt, prov)
    out = client.responses.create(model="gpt-4o", input=f"use {lc.AWS} now", instructions="be brief")
    assert out.id == "resp_1"
    sent = prov.requests[-1]
    assert sent["path"].endswith("/responses")
    assert sent["body"]["input"] == MARKER and sent["body"]["instructions"] == "be brief"
    assert lc.AWS not in json.dumps(sent["body"])


def test_client_responses_create_forwards_a_clean_request_untouched(world):
    cp, rt = world
    prov = Provider()
    prov.reply = {"status": 200, "body": RESP_REPLY}
    client = oai(rt, prov)
    client.responses.create(model="gpt-4o", input=[{"role": "user", "content": "hi"}], store=False)
    assert prov.requests[-1]["body"] == {"model": "gpt-4o", "input": [{"role": "user", "content": "hi"}], "store": False}


def test_client_responses_refuses_an_unknown_item_type_before_any_provider_request(world):
    cp, rt = world
    prov = Provider()
    prov.reply = {"status": 200, "body": RESP_REPLY}
    client = oai(rt, prov, max_retries=0)
    with pytest.raises(openai.APIStatusError) as e:
        client.responses.create(model="gpt-4o", input=[{"type": "quantum_call", "text": "x"}])
    assert isinstance(e.value, Refused) and e.value.status_code == 400
    assert "responses_item_unsupported" in json.dumps(e.value.body) and "quantum_call" in json.dumps(e.value.body)
    assert prov.requests == []


def test_client_responses_compact_is_governed_not_refused_as_an_unsupported_path(world):
    """Native compaction is a governed route (cc-shape Route::Compact): never the unsupported-path refusal."""
    cp, rt = world
    prov = Provider()
    client = oai(rt, prov, max_retries=0)
    try:
        client.post("/responses/compact", body={"model": "gpt-4o", "input": "hi"}, cast_to=object)
    except openai.APIStatusError as e:
        assert "responses_path_unsupported" not in json.dumps(e.body)
