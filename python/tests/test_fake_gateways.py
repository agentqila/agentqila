"""The fake gateways and the 20-request corpus (C3 R3 Task 5): the fakes behave like the documented gateways, and
price the corpus on their own, without any AQ price table."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from decimal import Decimal
from pathlib import Path

import pytest

import fake_gateways as fg
from fake_gateways import FakeLiteLLM, FakePortkey, FakeProvider, corpus_request, load_corpus, serve

# An independent copy of the public list prices (USD / MTok): input, output, cache read, 5m write, 1h write.
LIST = {"claude-sonnet-4-5": (3, 15, "0.30", "3.75", 6), "claude-haiku-4-5": (1, 5, "0.10", "1.25", 2),
        "gpt-4o": ("2.5", 10, "1.25", 0, 0), "gpt-4o-mini": ("0.15", "0.6", "0.075", 0, 0)}
CORPUS = load_corpus()
SENT = [e for e in CORPUS if e["reaches_provider"]]
LL_KEY, PK_KEY = "sk-team-a", "pk-team-a"


def list_cost(model: str, u: dict) -> Decimal:
    i, o, r, w5, w1 = (Decimal(str(x)) for x in LIST[model])
    return (u["input"] * i + u["output"] * o + u["cache_read"] * r + u["cache_write_5m"] * w5 + u["cache_write_1h"] * w1) / 1_000_000


def near(a: float, b: Decimal, tol: str = "1e-12") -> bool:
    return abs(Decimal(repr(a)) - b) <= Decimal(tol)


def litellm_stack(**kw):
    prov = FakeProvider()
    ll = FakeLiteLLM(prov, **kw)
    ll.add_key(LL_KEY, alias="team-a", team_id="t-a")
    return prov, ll


def ll_post(ll: FakeLiteLLM, entry: dict, key: str = LL_KEY, extra=()):
    path, headers, body = corpus_request(entry, "litellm")
    return ll.handle("POST", path, [("authorization", "Bearer " + key)] + headers + list(extra), body)


def portkey_stack(**kw):
    prov = FakeProvider()
    pk = FakePortkey(prov, **kw)
    pk.add_api_key(PK_KEY)
    pk.add_virtual_key("vk-anthropic", "anthropic", "sk-ant-real-held-by-portkey")
    pk.add_virtual_key("vk-openai", "openai", "sk-openai-real-held-by-portkey")
    return prov, pk


def pk_post(pk: FakePortkey, entry: dict, extra=(), vk: bool = True):
    path, headers, body = corpus_request(entry, "portkey")
    h = [("x-portkey-api-key", PK_KEY)] + headers + list(extra)
    if vk:
        h.append(("x-portkey-virtual-key", "vk-" + entry["family"]))
    return pk.handle("POST", path, h, body)


# --- independence and the corpus -----------------------------------------------------------------------------------
def test_fakes_do_not_import_cc_rules_or_any_cc_code():
    src = Path(fg.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines() if re.match(r"\s*(import|from)\s", line))
    assert "cc_rules" not in code and "context_compiler" not in code and "contextcompiler" not in code


def test_corpus_has_twenty_entries_covering_every_required_case():
    assert len(CORPUS) == 20 and len({e["id"] for e in CORPUS}) == 20
    fam = {e["family"] for e in CORPUS}
    assert fam == {"anthropic", "openai"}
    assert {e["stream"] for e in CORPUS} == {True, False}
    sent = [e for e in CORPUS if e["reaches_provider"]]
    assert any(e["family"] == "anthropic" and e["usage"]["cache_read"] for e in sent)
    assert any(e["usage"]["cache_write_5m"] for e in sent) and any(e["usage"]["cache_write_1h"] for e in sent)
    assert any(e["family"] == "openai" and e["usage"]["cache_read"] for e in sent)
    assert [e for e in CORPUS if e["tools"] and e["tools"]["withheld"] and e["reaches_provider"]]
    assert sorted(e["outcome"] for e in CORPUS if not e["reaches_provider"]) == [
        "budget_blocked", "guard_blocked", "tool_refused", "tool_refused"]
    for e in CORPUS:
        if e["outcome"] == "tool_refused":  # the forced withheld tool is named in tool_choice
            assert "delete_repo" in json.dumps(e["request"]["body"]["tool_choice"])
    assert any(e["final_model"] != e["model"] for e in sent)  # the gateway fallback
    assert sum(1 for e in sent if e["usage"]["input"] + e["usage"]["cache_read"] > 200_000) == 1  # long context
    meta = [e for e in sent if e["preserved"]["body_fields"]]
    assert len(meta) == 2 and all(e["request"]["headers_litellm"] and e["request"]["headers_portkey"] for e in meta)
    for e in CORPUS:
        assert "[corpus:%s]" % e["id"] in json.dumps(e["request"]["body"])


@pytest.mark.parametrize("e", SENT, ids=lambda e: e["id"])
def test_corpus_expected_cost_matches_an_independent_calculation(e):
    assert Decimal(e["expected_cost_usd"]) == list_cost(e["final_model"], e["usage"])
    assert fg.usage_cost_usd(e["final_model"], e["usage"]) == list_cost(e["final_model"], e["usage"])


# --- the provider --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("e", SENT, ids=lambda e: e["id"])
def test_provider_reports_the_corpus_usage_json_and_sse(e):
    prov = FakeProvider(keys=["k1"])
    path, headers, body = corpus_request(e)
    key = ("x-api-key", "k1") if e["family"] == "anthropic" else ("authorization", "Bearer k1")
    r = prov.handle("POST", path, [key] + headers, body)
    assert r.status == 200
    assert r.header("content-type") == ("text/event-stream" if e["stream"] else "application/json")
    usage, model, rid = fg.parse_usage(e["family"], r.body, e["stream"])
    assert usage == e["usage"]
    assert model == fg.RESPONSE_MODEL[e["model"]] and rid
    if e["provider_tool_call"]:
        assert e["provider_tool_call"].encode() in r.body
    assert prov.requests_for(e["id"])[0]["body"] == body


def test_provider_wire_usage_shapes():
    a = fg.anthropic_usage({"input": 5, "cache_read": 7, "cache_write_5m": 3, "cache_write_1h": 2, "output": 9})
    assert a == {"input_tokens": 5, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 7,
                 "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 2}, "output_tokens": 9}
    o = fg.openai_usage({"input": 5, "cache_read": 7, "output": 9})
    assert o == {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21, "prompt_tokens_details": {"cached_tokens": 7}}


def test_provider_rejects_a_wrong_key_and_records_every_header():
    prov = FakeProvider(keys=["good"])
    e = CORPUS[0]
    path, headers, body = corpus_request(e)
    assert prov.handle("POST", path, [("x-api-key", "bad")] + headers, body).status == 401
    assert prov.handle("POST", "/v1/messages", headers, body).status == 401
    assert prov.handle("POST", path, [("X-Api-Key", "good"), ("X-Dup", "1"), ("X-Dup", "2")] + headers, body).status == 200
    assert hall_values(prov, "x-dup") == ["1", "2"] and prov.requests[-1]["headers"][0][0] == "X-Api-Key"


def hall_values(ep, name):
    return ep.header_values(name)


def test_provider_fail_model_and_failure_hooks():
    prov = FakeProvider()
    e = CORPUS[0]
    path, headers, body = corpus_request(e)
    h = [("x-api-key", "k")] + headers
    prov.fail_model(e["model"], 529, times=1)
    assert prov.handle("POST", path, h, body).status == 529
    assert prov.handle("POST", path, h, body).status == 200
    prov.fail("redirect", "http://elsewhere.example/x", times=1)
    r = prov.handle("POST", path, h, body)
    assert r.status == 307 and r.header("location") == "http://elsewhere.example/x"
    prov.fail("status", 503, times=1)
    assert prov.handle("POST", path, h, body).status == 503
    prov.fail("slow", 0.2, times=1)
    t0 = time.time()
    prov.handle("POST", path, h, body)
    assert time.time() - t0 >= 0.19


def test_a_fake_is_callable_like_the_http_hook_and_can_be_served():
    prov = FakeProvider()
    e = CORPUS[0]
    path, headers, body = corpus_request(e)
    status, data = prov("POST", "http://x" + path, dict(headers, **{"x-api-key": "k"}), body)
    assert status == 200 and json.loads(data)["usage"]["input_tokens"] == e["usage"]["input"]
    with serve(prov) as s:
        req = urllib.request.Request(s.url + path, data=body, headers=dict(headers, **{"x-api-key": "k"}), method="POST")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200 and json.loads(resp.read())["type"] == "message"


# --- LiteLLM -------------------------------------------------------------------------------------------------------
def v2(ll: FakeLiteLLM, **params):
    q = "&".join("%s=%s" % (k, str(v).replace(" ", "%20")) for k, v in params.items())
    return ll.handle("GET", "/spend/logs/v2?" + q, [("authorization", "Bearer " + ll.master_key)])


def test_litellm_prices_the_whole_corpus_on_its_own_and_logs_it():
    prov, ll = litellm_stack()
    ll.set_fallback("claude-sonnet-4-5", "claude-haiku-4-5")
    for e in SENT:
        if e["id"] == "c18":
            prov.fail_model("claude-sonnet-4-5", 529)
        r = ll_post(ll, e)
        assert r.status == 200, (e["id"], r.body)
        if e["id"] == "c18":
            prov._model_failures.clear()
    assert len(ll.spend_logs) == len(SENT)
    page = v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00", page_size=1000).json()
    assert page["total"] == len(SENT) and set(page) >= {"data", "total", "page", "page_size", "total_pages", "total_is_capped"}
    by_cost = sorted((row["spend"], row["prompt_tokens"], row["completion_tokens"]) for row in page["data"])
    want = sorted((float(Decimal(e["expected_cost_usd"])), fg.input_side_total(e["usage"]), e["usage"]["output"]) for e in SENT)
    for (c1, p1, o1), (c2, p2, o2) in zip(by_cost, want):
        assert abs(c1 - c2) < 1e-12 and (p1, o1) == (p2, o2)


def test_litellm_spend_logs_count_is_capped_at_10000_but_later_pages_hold_rows():
    """LiteLLM caps its count query at 10,000: `total` stops there, `total_is_capped` is true and `total_pages` is
    computed from the capped total, while pages past it still return rows."""
    _, ll = litellm_stack()
    ll.add_spend_rows(10_500, 1_790_000_000.0)
    first = v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00", page=1, page_size=1000).json()
    assert first["total"] == 10_000 and first["total_is_capped"] is True and first["total_pages"] == 10
    past = v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00", page=11, page_size=1000).json()
    assert len(past["data"]) == 500 and past["total_pages"] == 10
    assert v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00", page=12,
              page_size=1000).json()["data"] == []
    small = FakeLiteLLM(FakeProvider())
    small.add_spend_rows(3, 1_790_000_000.0)
    assert v2(small, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00").json()["total_is_capped"] is False


def test_litellm_log_row_shape_and_field_locations():
    prov, ll = litellm_stack()
    e = next(x for x in SENT if x["id"] == "c06")  # anthropic stream, cache read + 5m write
    r = ll_post(ll, e)
    row = v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00").json()["data"][0]
    assert row["request_id"].startswith("msg_") and row["litellm_call_id"] == r.header("x-litellm-call-id")
    assert row["cache_hit"] == "False" and isinstance(row["spend"], float)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+00:00", row["startTime"])
    md = row["metadata"]
    assert md["usage_object"]["cache_read_input_tokens"] == 2500 and md["usage_object"]["cache_creation_input_tokens"] == 800
    assert row["prompt_tokens"] == 60 + 2500 + 800 and row["completion_tokens"] == 400
    assert row["messages"] == {} and row["response"] == {} and row["proxy_server_request"] == {}
    assert row["api_key"] != LL_KEY and len(row["api_key"]) == 64  # hashed


def test_litellm_spend_logs_metadata_and_tags_from_headers_and_body():
    prov, ll = litellm_stack()
    e = next(x for x in SENT if x["id"] == "c19")
    ll_post(ll, e)
    row = ll.spend_logs[0][1]
    assert row["metadata"]["spend_logs_metadata"] == {"project": "apollo", "ticket": "AB-12"}
    assert row["request_tags"] == ["team-a", "exp-7"]
    assert ll.last_options["timeout"] == "30" and ll.last_options["num-retries"] == "2"


def test_litellm_metadata_can_be_a_json_string_and_prompts_are_stored_on_request():
    prov, ll = litellm_stack(metadata_as_string=True, store_prompts=True)
    ll_post(ll, SENT[0])
    row = ll.spend_logs[0][1]
    assert isinstance(row["metadata"], str) and json.loads(row["metadata"])["usage_object"]
    assert "[corpus:c01]" in json.dumps(row["messages"]) and row["response"]["usage"]["input_tokens"] == 1200
    assert "[corpus:c01]" in json.dumps(row["proxy_server_request"])


def test_litellm_response_headers_nonstream_and_stream():
    prov, ll = litellm_stack(dedupe_cost_header=False)
    r = ll_post(ll, SENT[0])
    for n in ("x-litellm-call-id", "x-litellm-model-id", "x-litellm-version", "x-litellm-key-spend", "x-litellm-response-cost",
              "x-litellm-response-cost-original"):
        assert r.header(n), n
    assert near(float(r.header("x-litellm-response-cost")), Decimal("0.00885"))
    assert r.header("llm_provider-anthropic-ratelimit-requests-remaining") == "99"
    s = ll_post(ll, next(x for x in SENT if x["id"] == "c02"))
    assert s.header("x-litellm-call-id") and s.header("x-litellm-response-cost") is None
    assert s.header("x-litellm-response-cost-original") is None and s.header("x-litellm-response-cost-input") is None
    assert s.header("content-type") == "text/event-stream"


def test_litellm_since_198_leaves_out_the_cost_header_when_equal_to_original_and_discounts_differ():
    prov, ll = litellm_stack()
    r = ll_post(ll, SENT[0])
    assert r.header("x-litellm-response-cost") is None and r.header("x-litellm-response-cost-original")
    prov2, ll2 = litellm_stack(discount="0.1")
    r2 = ll_post(ll2, SENT[0])
    assert near(float(r2.header("x-litellm-response-cost")), Decimal("0.00885"))
    assert near(float(r2.header("x-litellm-response-cost-original")), Decimal("0.00885") / Decimal("0.9"), "1e-9")


def test_litellm_auth_routes_and_key_spend():
    prov, ll = litellm_stack()
    e = SENT[0]
    path, headers, body = corpus_request(e, "litellm")
    assert ll.handle("POST", path, headers, body).status == 401
    assert ll.handle("POST", path, [("authorization", "Bearer nope")] + headers, body).status == 401
    for h in (("x-litellm-api-key", LL_KEY), ("x-api-key", LL_KEY), ("authorization", "Bearer " + ll.master_key)):
        assert ll.handle("POST", path, [h] + headers, body).status == 200
    assert ll.handle("POST", "/v1/chat/completions", [("authorization", "Bearer " + LL_KEY)] + headers, body).status == 400
    assert ll.handle("POST", path, [("authorization", "Bearer " + LL_KEY)] + headers,
                     json.dumps({"model": "no-such", "max_tokens": 1}).encode()).status == 400
    assert ll.keys[LL_KEY]["spend"] == Decimal("0.00885") * 2  # two requests used the team key
    # reading logs needs the master key
    assert ll.handle("GET", "/spend/logs/v2", [("authorization", "Bearer " + LL_KEY)]).status == 401


def test_litellm_model_alias_and_openai_route():
    prov, ll = litellm_stack()
    ll.add_model("smart", "gpt-4o")
    e = dict(next(x for x in SENT if x["id"] == "c07"))
    body = json.loads(json.dumps(e["request"]["body"]))
    body["model"] = "smart"
    r = ll.handle("POST", "/v1/chat/completions", [("authorization", "Bearer " + LL_KEY)], json.dumps(body).encode())
    assert r.status == 200 and r.header("x-litellm-model-group") == "smart"
    assert json.loads(prov.requests[-1]["body"])["model"] == "gpt-4o"
    assert hdr(prov.requests[-1], "authorization") == "Bearer sk-openai-litellm-held"


def hdr(req: dict, name: str):
    return fg.hget(req["headers"], name)


def test_litellm_paging_window_and_cap():
    prov, ll = litellm_stack()
    base = 1_800_000_000.0
    for i in range(5):
        ll.clock = lambda i=i: base + i * 60
        ll_post(ll, SENT[0])
    got = []
    for p in (1, 2, 3, 4):
        r = v2(ll, start_date="2027-01-15 08:00:00", end_date="2027-01-15 08:10:00", page=p, page_size=2).json()
        assert r["total"] == 5 and r["total_pages"] == 3 and r["page"] == p
        got += [x["startTime"] for x in r["data"]]
    assert len(got) == 5 and got == sorted(got, reverse=True)
    window = v2(ll, start_date="2027-01-15 08:01:00", end_date="2027-01-15 08:02:30", page_size=10).json()
    assert window["total"] == 2
    assert v2(ll, page_size=1001).status == 422 and v2(ll, start_date="yesterday").status == 422


def test_litellm_response_cache_hit():
    prov, ll = litellm_stack(cache=True, dedupe_cost_header=False)
    e = SENT[0]
    first = ll_post(ll, e)
    second = ll_post(ll, e)
    assert len(prov.requests) == 1  # the provider saw one call
    assert second.body == first.body and second.header("x-litellm-cache-key")
    assert second.header("x-litellm-call-id") != first.header("x-litellm-call-id")
    a, b = (row for _, row in ll.spend_logs)
    assert a["cache_hit"] == "False" and b["cache_hit"] == "True" and b["spend"] == 0.0 and a["spend"] > 0
    assert "_cache_hit" in b["request_id"] and b["prompt_tokens"] == a["prompt_tokens"]
    assert near(float(second.header("x-litellm-response-cost")), Decimal("0.00885"))  # the header still shows the price


def test_litellm_fallback_to_another_model():
    prov, ll = litellm_stack()
    ll.set_fallback("claude-sonnet-4-5", "claude-haiku-4-5")
    prov.fail_model("claude-sonnet-4-5", 529)
    e = next(x for x in SENT if x["id"] == "c18")
    r = ll_post(ll, e)
    assert r.status == 200 and r.header("x-litellm-attempted-fallbacks") == "1" and r.header("x-litellm-model-group") == "claude-haiku-4-5"
    assert [json.loads(q["body"])["model"] for q in prov.requests] == ["claude-sonnet-4-5", "claude-haiku-4-5"]
    row = ll.spend_logs[0][1]
    assert row["model"] == "claude-haiku-4-5-20251001" and near(row["spend"], Decimal(e["expected_cost_usd"]))
    assert row["metadata"]["attempted_fallbacks"] == 1


def test_litellm_forwards_client_headers_only_when_configured():
    e = next(x for x in SENT if x["id"] == "c19")
    extra = [("x-cc-user-token", "ccwt_user"), ("x-stainless-lang", "py"), ("x-pass-anthropic-beta", "b1"), ("user-agent", "ua")]
    prov, ll = litellm_stack()
    ll_post(ll, e, extra=extra)
    sent = prov.requests[-1]
    assert hdr(sent, "x-cc-user-token") is None and hdr(sent, "x-corpus-extra") is None and hdr(sent, "anthropic-beta") == "b1"
    assert hdr(sent, "authorization") is None and hdr(sent, "x-api-key") == "sk-ant-litellm-held"
    prov, ll = litellm_stack(forward_client_headers=True)
    ll_post(ll, e, extra=extra)
    sent = prov.requests[-1]
    assert hdr(sent, "x-cc-user-token") == "ccwt_user" and hdr(sent, "x-corpus-extra") == "kept"
    assert hdr(sent, "x-stainless-lang") is None and hdr(sent, "x-litellm-tags") is None and hdr(sent, "user-agent") is None
    # the gateway's own inbound record has everything
    assert "x-litellm-tags" in {k.lower() for k, _ in ll.requests[-1]["headers"]}


def test_litellm_routes_to_a_cc_proxy_url_with_its_gateway_key():
    stand_in = FakeProvider(keys=["ccwt_gateway_key"])  # plays the AQ proxy
    with serve(stand_in) as proxy:
        ll = FakeLiteLLM(proxy.url, gateway_key="ccwt_gateway_key", forward_client_headers=True)
        ll.add_key(LL_KEY)
        r = ll_post(ll, SENT[0], extra=[("x-cc-user-token", "ccwt_person")])
        assert r.status == 200
        sent = stand_in.requests[-1]
        assert hdr(sent, "x-api-key") == "ccwt_gateway_key" and hdr(sent, "x-cc-user-token") == "ccwt_person"
        oa = next(x for x in SENT if x["id"] == "c07")
        assert ll_post(ll, oa).status == 200 and hdr(stand_in.requests[-1], "authorization") == "Bearer ccwt_gateway_key"
        stand_in.keys = {"other"}
        assert ll_post(ll, SENT[0]).status == 401  # the proxy's refusal comes through as is
        ll2 = FakeLiteLLM("http://127.0.0.1:1", gateway_key="k")
        ll2.add_key(LL_KEY)
        assert ll_post(ll2, SENT[0]).status == 502


def test_litellm_failure_hooks_and_price_drift():
    prov, ll = litellm_stack()
    ll_post(ll, SENT[0])
    win = dict(start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00")
    ll.fail("status", 503, path="/spend/logs", times=1)
    assert v2(ll, **win).status == 503
    ll.fail("redirect", "https://elsewhere.example/", path="/spend/logs", times=1)
    assert v2(ll, **win).status == 307
    ll.fail("malformed_page", times=1)
    with pytest.raises(ValueError):
        v2(ll, **win).json()
    assert v2(ll, **win).json()["total"] == 1
    ll.price_drift("claude-sonnet-4-5", 1.5)
    ll_post(ll, SENT[0])
    spends = sorted(row["spend"] for _, row in ll.spend_logs)
    assert near(spends[0], Decimal("0.00885")) and near(spends[1], Decimal("0.013275"))
    assert fg.usage_cost_usd("claude-sonnet-4-5", SENT[0]["usage"]) == Decimal("0.00885")  # the module table is untouched


# --- Portkey -------------------------------------------------------------------------------------------------------
def export_all(pk: FakePortkey, fields=("id", "trace_id", "metadata", "cost", "cost_currency", "ai_model", "req_units", "res_units", "created_at"),
               **filters):
    created = pk.request("POST", "/v1/logs/exports", [("x-portkey-api-key", PK_KEY)], {"filters": filters, "requested_data": list(fields)})
    assert created.status == 200
    eid = created.json()["id"]
    assert pk.request("POST", "/v1/logs/exports/%s/start" % eid, [("x-portkey-api-key", PK_KEY)]).status == 200
    return eid, created.json()


def poll(pk, eid):
    return pk.request("GET", "/v1/logs/exports/" + eid, [("x-portkey-api-key", PK_KEY)]).json()


def test_portkey_prices_the_whole_corpus_in_cents_and_exports_jsonl():
    prov, pk = portkey_stack()
    pk.add_config("pc-fallback", {"targets": [{"virtual_key": "vk-anthropic"},
                                              {"virtual_key": "vk-anthropic", "override_params": {"model": "claude-haiku-4-5"}}]})
    for e in SENT:
        if e["id"] == "c18":
            prov.fail_model("claude-sonnet-4-5", 529)
            r = pk_post(pk, e, extra=[("x-portkey-config", "pc-fallback")], vk=False)
            prov._model_failures.clear()
            assert r.header("x-portkey-last-used-option-index") == "1"
        else:
            r = pk_post(pk, e)
        assert r.status == 200, (e["id"], r.body)
    eid, created = export_all(pk)
    assert created["total"] == len(SENT) and created["object"] == "export"
    assert poll(pk, eid)["status"] == "in_progress"
    assert poll(pk, eid)["status"] == "success"
    url = pk.request("GET", "/v1/logs/exports/%s/download" % eid, [("x-portkey-api-key", PK_KEY)]).json()["signed_url"]
    status, data = pk("GET", url, {})
    assert status == 200
    rows = [json.loads(line) for line in data.decode().splitlines()]
    assert len(rows) == len(SENT) and all(set(r) == {"id", "trace_id", "metadata", "cost", "cost_currency", "ai_model", "req_units", "res_units", "created_at"} for r in rows)
    got = sorted((r["cost"], r["req_units"], r["res_units"]) for r in rows)
    want = sorted((float(Decimal(e["expected_cost_usd"]) * 100), fg.input_side_total(e["usage"]), e["usage"]["output"]) for e in SENT)
    for (c1, p1, o1), (c2, p2, o2) in zip(got, want):
        assert abs(c1 - c2) < 1e-9 and (p1, o1) == (p2, o2)
    assert {r["cost_currency"] for r in rows} == {"USD"} and all(r["created_at"].endswith("Z") for r in rows)


def test_portkey_headers_trace_id_metadata_and_cache_status():
    prov, pk = portkey_stack()
    pk.add_config("pc-cache", {"cache": {"mode": "simple"}, "targets": [{"virtual_key": "vk-anthropic"}]})
    e = next(x for x in SENT if x["id"] == "c19")
    r = pk_post(pk, e, extra=[("x-portkey-config", "pc-cache")], vk=False)
    assert r.header("x-portkey-trace-id") == "trace-corpus-19" and r.header("x-portkey-cache-status") == "MISS"
    r2 = pk_post(pk, e, extra=[("x-portkey-config", "pc-cache")], vk=False)
    assert r2.header("x-portkey-cache-status") == "HIT" and len(prov.requests) == 1
    r3 = pk_post(pk, e, extra=[("x-portkey-config", "pc-cache"), ("x-portkey-cache-force-refresh", "true")], vk=False)
    assert r3.header("x-portkey-cache-status") == "REFRESH" and len(prov.requests) == 2
    assert pk_post(pk, e).header("x-portkey-cache-status") == "DISABLED"
    logs = [x["row"] for x in pk.logs]
    assert logs[0]["metadata"] == {"_user": "u-42", "env": "prod"} and logs[0]["trace_id"] == "trace-corpus-19"
    assert logs[1]["cost"] == 0.0 and logs[0]["cost"] > 0  # a hit costs nothing
    assert pk_post(pk, SENT[0]).header("x-portkey-trace-id")  # generated when absent


def test_portkey_semantic_cache_hit_on_a_reworded_case():
    prov, pk = portkey_stack()
    pk.add_config("pc-sem", {"cache": {"mode": "semantic"}, "targets": [{"virtual_key": "vk-openai"}]})
    e = next(x for x in SENT if x["id"] == "c07")
    path, headers, body = corpus_request(e)
    h = [("x-portkey-api-key", PK_KEY), ("x-portkey-config", "pc-sem")] + headers
    assert pk.handle("POST", path, h, body).header("x-portkey-cache-status") == "SEMANTIC MISS"
    again = json.loads(body)
    again["messages"][0]["content"] = again["messages"][0]["content"].upper()
    assert pk.handle("POST", path, h, json.dumps(again).encode()).header("x-portkey-cache-status") == "SEMANTIC HIT"


def test_portkey_forwards_only_the_named_headers_and_uses_the_virtual_key():
    prov, pk = portkey_stack()
    e = next(x for x in SENT if x["id"] == "c19")
    pk_post(pk, e, extra=[("x-cc-user-token", "ccwt_person"), ("x-other", "no"), ("x-portkey-forward-headers", '["x-cc-user-token"]')])
    sent = prov.requests[-1]
    assert hdr(sent, "x-cc-user-token") == "ccwt_person" and hdr(sent, "x-other") is None and hdr(sent, "x-corpus-extra") is None
    assert hdr(sent, "x-api-key") == "sk-ant-real-held-by-portkey" and hdr(sent, "x-portkey-metadata") is None
    pk_post(pk, e, extra=[("x-cc-user-token", "ccwt_p2"), ("x-portkey-forward-headers", "x-cc-user-token, x-corpus-extra")])
    assert hdr(prov.requests[-1], "x-cc-user-token") == "ccwt_p2" and hdr(prov.requests[-1], "x-corpus-extra") == "kept"
    assert "x-portkey-metadata" in {k.lower() for k, _ in pk.requests[-1]["headers"]}  # recorded inbound


def test_portkey_custom_host_sends_the_clients_token_to_a_cc_proxy():
    stand_in = FakeProvider(keys=["ccwt_gateway_key"])
    pk = FakePortkey(FakeProvider())
    pk.add_api_key(PK_KEY)
    with serve(stand_in) as proxy:
        e = SENT[0]
        path, headers, body = corpus_request(e, "portkey")
        h = [("x-portkey-api-key", PK_KEY), ("x-portkey-provider", "anthropic"), ("x-portkey-custom-host", proxy.url),
             ("x-api-key", "ccwt_gateway_key"), ("x-portkey-forward-headers", '["x-cc-user-token"]'),
             ("x-cc-user-token", "ccwt_person")] + headers
        r = pk.handle("POST", path, h, body)
        assert r.status == 200 and hdr(stand_in.requests[-1], "x-api-key") == "ccwt_gateway_key"
        assert hdr(stand_in.requests[-1], "x-cc-user-token") == "ccwt_person"
        assert hdr(stand_in.requests[-1], "x-portkey-api-key") is None
        oa = next(x for x in SENT if x["id"] == "c07")
        p2, h2, b2 = corpus_request(oa)
        r2 = pk.handle("POST", p2, [("x-portkey-api-key", PK_KEY), ("x-portkey-provider", "openai"),
                                    ("x-portkey-custom-host", proxy.url), ("authorization", "Bearer ccwt_gateway_key")] + h2, b2)
        assert r2.status == 200 and hdr(stand_in.requests[-1], "authorization") == "Bearer ccwt_gateway_key"
        strict = FakePortkey(FakeProvider(), block_private_hosts=True)
        strict.add_api_key(PK_KEY)
        assert strict.handle("POST", path, h, body).status == 400  # loopback is blocked by default, as in Portkey


def test_portkey_auth_and_unknown_config():
    prov, pk = portkey_stack()
    path, headers, body = corpus_request(SENT[0])
    assert pk.handle("POST", path, headers, body).json() == {"status": "failure", "message": "Invalid API Key"}
    assert pk.handle("POST", path, [("x-portkey-api-key", PK_KEY), ("x-portkey-config", "missing")] + headers, body).status == 400
    assert pk.handle("POST", path, [("x-portkey-api-key", PK_KEY)] + headers, body).status == 400  # no provider or virtual key
    inline = json.dumps({"targets": [{"virtual_key": "vk-anthropic"}]})
    assert pk.handle("POST", path, [("x-portkey-api-key", PK_KEY), ("x-portkey-config", inline)] + headers, body).status == 200


def test_portkey_retry_count_header():
    prov, pk = portkey_stack()
    pk.add_config("pc-retry", {"retry": {"attempts": 2}, "targets": [{"virtual_key": "vk-anthropic"}]})
    prov.fail_model("claude-sonnet-4-5", 503, times=2)
    r = pk_post(pk, SENT[0], extra=[("x-portkey-config", "pc-retry")], vk=False)
    assert r.status == 200 and r.header("x-portkey-retry-attempt-count") == "2" and len(prov.requests) == 3


def test_portkey_export_state_machine_errors_and_field_rules():
    prov, pk = portkey_stack(polls_until_done=2, denied_fields=("request",))
    pk_post(pk, SENT[0])
    k = [("x-portkey-api-key", PK_KEY)]
    bad = pk.request("POST", "/v1/logs/exports", k, {"filters": {}, "requested_data": ["id", "cache_status"]})
    assert bad.status == 400 and bad.json()["status"] == "failure"
    assert pk.request("POST", "/v1/logs/exports", k, {"filters": {}, "requested_data": ["request"]}).status == 400
    assert pk.request("POST", "/v1/logs/exports", k, {"requested_data": ["id"]}).status == 400
    assert pk.request("POST", "/v1/logs/exports", [], {"filters": {}, "requested_data": ["id"]}).status == 401
    eid, _ = export_all(pk)
    assert pk.request("GET", "/v1/logs/exports/%s/download" % eid, k).status == 400  # not ready
    assert [poll(pk, eid)["status"] for _ in range(3)] == ["in_progress", "in_progress", "success"]
    item = poll(pk, eid)
    assert set(item) >= {"id", "organisation_id", "filters", "requested_data", "status", "description", "created_at",
                         "last_updated_at", "created_by", "workspace_id", "object"}
    # the signed URL needs no credentials and is not an API route
    url = pk.request("GET", "/v1/logs/exports/%s/download" % eid, k).json()["signed_url"]
    assert url.startswith("https://exports.portkey.fake/_signed/") and pk("GET", url, {})[0] == 200
    assert not [v for r in pk.requests if r["path"].startswith("/_signed") for k2, v in r["headers"] if k2.lower() == "x-portkey-api-key"]
    assert pk("GET", "https://exports.portkey.fake/_signed/" + eid, {})[0] == 403  # no signature
    pk.fail_export()
    eid2, _ = export_all(pk)
    assert [poll(pk, eid2)["status"] for _ in range(3)] == ["in_progress", "in_progress", "failed"]
    assert poll(pk, eid2)["error"]


def test_portkey_export_window_paging_snapshot_and_cap():
    prov, pk = portkey_stack(polls_until_done=0, export_cap=2)
    base = 1_800_000_000.0
    for i in range(5):
        pk.clock = lambda i=i: base + i * 60
        pk_post(pk, SENT[0])
    k = [("x-portkey-api-key", PK_KEY)]
    lines = []
    for page in range(3):
        eid, created = export_all(pk, ("id", "created_at"), time_of_generation_min="2027-01-15T08:00:00Z",
                                  time_of_generation_max="2027-01-15T08:10:00Z", page_size=5, current_page=page)
        poll(pk, eid)
        poll(pk, eid)
        url = pk.request("GET", "/v1/logs/exports/%s/download" % eid, k).json()["signed_url"]
        lines.append([json.loads(x) for x in pk("GET", url, {})[1].decode().splitlines()])
    assert [len(x) for x in lines] == [2, 2, 1]  # the cap of 2 per job wins over page_size
    stamps = [r["created_at"] for page in lines for r in page]
    assert stamps == sorted(stamps) and len(set(stamps)) == 5
    # rows logged after start are not in the export
    eid, _ = export_all(pk, ("id",))
    pk.clock = lambda: base + 9999
    pk_post(pk, SENT[0])
    poll(pk, eid), poll(pk, eid)
    url = pk.request("GET", "/v1/logs/exports/%s/download" % eid, k).json()["signed_url"]
    assert len(pk("GET", url, {})[1].decode().splitlines()) == 2


def test_portkey_failure_hooks_and_price_drift():
    prov, pk = portkey_stack(polls_until_done=0)
    pk_post(pk, SENT[0])
    eid, _ = export_all(pk, ("id", "cost"))
    poll(pk, eid)
    poll(pk, eid)
    k = [("x-portkey-api-key", PK_KEY)]
    url = pk.request("GET", "/v1/logs/exports/%s/download" % eid, k).json()["signed_url"]
    pk.fail("malformed_page", times=1)
    cut = pk("GET", url, {})[1].decode()
    with pytest.raises(ValueError):
        json.loads(cut.splitlines()[0])
    assert json.loads(pk("GET", url, {})[1].decode().splitlines()[0])["cost"] > 0
    pk.fail("status", 503, path="/v1/logs/exports", times=1)
    assert pk.request("GET", "/v1/logs/exports/" + eid, k).status == 503
    pk.fail("redirect", "https://elsewhere.example/", path="/v1/logs/exports", times=1)
    assert pk.request("GET", "/v1/logs/exports/" + eid, k).status == 307
    pk.price_drift("claude-sonnet-4-5", 2)
    pk_post(pk, SENT[0])
    costs = [x["row"]["cost"] for x in pk.logs]
    assert abs(costs[0] - 0.885) < 1e-9 and abs(costs[1] - 1.77) < 1e-9


def test_both_gateways_record_every_inbound_header_in_order_and_case():
    prov, ll = litellm_stack()
    ll.handle("POST", SENT[0]["route"], [("Authorization", "Bearer " + LL_KEY), ("X-Weird-Case", "a"), ("x-weird-case", "b")],
              json.dumps(SENT[0]["request"]["body"]).encode())
    assert ll.requests[-1]["headers"][:3] == [("Authorization", "Bearer " + LL_KEY), ("X-Weird-Case", "a"), ("x-weird-case", "b")]
    prov, pk = portkey_stack()
    pk_post(pk, SENT[0], extra=[("X-CC-Token", "ccwt_x")])
    assert "ccwt_x" in pk.header_values("x-cc-token")


def test_cc_parse_logs_reads_a_fake_litellm_row_with_metadata_as_object_or_string():
    """The Rust parser (through the binding) keeps the same allow-listed facts from both metadata forms."""
    from context_compiler import gateway_core

    parsed = []
    for as_string in (False, True):
        prov, ll = litellm_stack(metadata_as_string=as_string, store_prompts=True)
        r = ll_post(ll, SENT[0])
        page = v2(ll, start_date="2000-01-01 00:00:00", end_date="2100-01-01 00:00:00").json()
        out = gateway_core.parse_logs("litellm", page)
        assert out["rejected"] == {} and len(out["rows"]) == 1, out
        row = out["rows"][0]
        assert row["call_id"] == r.header("x-litellm-call-id") and row["gw_id"] != row["call_id"]
        assert "[corpus:" not in json.dumps(out) and "team-a" not in json.dumps(out)
        parsed.append({k: v for k, v in row.items() if k not in ("gw_id", "call_id", "at_ms")})
    assert parsed[0] == parsed[1]
