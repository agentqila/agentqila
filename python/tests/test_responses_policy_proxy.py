"""The workspace's Responses API policy in the proxy and in embedded Python (C3 R4 Task 8, RA10 / RA12 / RA14 / RA15 /
RA17, RM11 policy half).

- `server_history: refuse`: every request with `previous_response_id`, `conversation`, an `item_reference` or a stored
  `prompt` is answered 400 `responses_server_history_refused` before anything reaches the provider, in both placements.
  With `allow` (and by default) it is forwarded unchanged and the trace says `history: "server_held"`.
- `store: no_store`: an explicit `store: true` is refused 400; an absent `store` is forwarded as `"store": false` and the
  `responses_store` step says `forced_off`. `background: true` is refused under every policy.
- A shared proxy whose policy snapshot never loaded refuses (503) rather than skip a policy; a snapshot once loaded
  stays in force.
- Content-free: no response id, prompt text or item id in any trace row."""
from __future__ import annotations

import json

import pytest

import _leak_corpus as lc
from test_openai_moderation_vault import RUNTIME_DIR, UA, oai, steps_of  # noqa: F401
from test_proxy_guard import _post, _settled, _steps, live, proxy  # noqa: F401
from test_proxy_guard import _Up
from context_compiler import embedded_core as ec

PATH = lc.RESP_PATH
SECRET_ID = "resp_0123456789abcdefSECRETID"
SECRET_PROMPT = "the-private-stored-prompt-name"


def base():
    return {"model": "gpt-4o", "input": "hi"}


def held():
    """Every way a request relies on state the provider holds."""
    return {
        "previous_response_id": {**base(), "previous_response_id": SECRET_ID},
        "conversation": {**base(), "conversation": "conv_0123456789abcdef"},
        "conversation object": {**base(), "conversation": {"id": "conv_0123456789abcdef"}},
        "item_reference": {"model": "gpt-4o", "input": [{"type": "item_reference", "id": "msg_0123456789"},
                                                         {"role": "user", "content": "hi"}]},
        "stored prompt": {**base(), "prompt": {"id": SECRET_PROMPT, "variables": {"a": "b"}}},
    }


class _Policies:
    """Stands in for workspace_store.ResponsesPolicyCache: the policy snapshot."""

    def __init__(self, policy=None, loaded=True):
        self.policy, self.loaded = policy, loaded

    def get(self, workspace):
        return self.policy

    def status(self):
        return {"loaded": self.loaded}


@pytest.fixture
def served(oai, monkeypatch):  # noqa: F811
    proxy, sink, run = oai

    def serve(policy, loaded=True):
        monkeypatch.setattr(proxy, "RESPONSES_POLICIES", _Policies(policy, loaded))
        monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (
            {"org": "org_default", "workspace": "ws_policy", "principal": None, "role": None, "credential_id": None,
             "chain": [], "unattributed": True, "project": None, "conversation": ""}, None))

    def call(body):
        n = len(_Up.bodies)
        status, raw, sent = run(body, path=PATH)
        return status, raw, sent, len(_Up.bodies) - n

    return proxy, sink, serve, call


def _bundle_runtime(policy):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    if policy is not None:
        bundle["body"]["responses"] = {"v": 1, **policy}
    cfg = {"vault_key": world["config"]["vault_key"]}
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), cfg)
    assert rt is not None, answer
    return rt, world["config"]["now"]


def embedded(policy, body, path=PATH):
    rt, now = _bundle_runtime(policy)
    call = rt.call("req-t8", now)
    raw = json.dumps(body).encode()
    pre = call.pre(path, {}, raw)
    steps = steps_of(call)
    if pre["action"] != "forward":
        return pre, None, steps
    return pre, json.loads(pre["body"] or raw), steps


def _error(raw):
    return json.loads(raw)["error"]


# ---- server_history ------------------------------------------------------------------------------------------

def test_refuse_refuses_every_server_held_form_before_forwarding_in_both_placements(served):
    proxy, sink, serve, call = served
    serve({"server_history": "refuse", "store": "allow"})
    for name, body in held().items():
        status, raw, sent, forwarded = call(body)
        assert (status, _error(raw)["code"], forwarded) == (400, "responses_server_history_refused", 0), name
        pre, mine, _ = embedded({"server_history": "refuse"}, body)
        assert pre["action"] != "forward" and mine is None, name
        assert pre["refuse"]["status"] == 400 and pre["refuse"]["code"] == "responses_server_history_refused", name
    # a stateless request goes through in both
    status, _, sent, forwarded = call(base())
    assert (status, forwarded) == (200, 1) and sent["input"] == "hi"
    assert embedded({"server_history": "refuse"}, base())[0]["action"] == "forward"
    # the refusals name the choice, never the id
    rows = json.dumps(sink.rows)
    assert SECRET_ID not in rows and SECRET_PROMPT not in rows


def test_allow_and_the_default_forward_unchanged_and_say_server_held(served):
    proxy, sink, serve, call = served
    for policy in (None, {"server_history": "allow", "store": "allow"}):
        serve(policy)
        for name, body in held().items():
            status, _, sent, forwarded = call(body)
            assert (status, forwarded) == (200, 1), name
            assert sent == body, f"{name}: forwarded unchanged"
            pre, mine, steps = embedded(policy, body)
            assert pre["action"] == "forward" and mine == body, name
            assert steps["responses_store"] == "applied"
    rows = [r for r in sink.rows if r["component"] == "secret_guard" and "server_held" in json.dumps(r["detail"])]
    assert len(rows) == 2 * len(held())
    detail = json.loads(rows[0]["detail"]) if isinstance(rows[0]["detail"], str) else rows[0]["detail"]
    assert detail["history"] == "server_held"
    # content-free: booleans and a count only
    assert SECRET_ID not in json.dumps(sink.rows) and SECRET_PROMPT not in json.dumps(sink.rows)


def test_a_stateless_request_records_no_history(served):
    proxy, sink, serve, call = served
    serve(None)
    assert call(base())[0] == 200
    assert not [r for r in sink.rows if "server_held" in json.dumps(r["detail"])]


# ---- store and background ------------------------------------------------------------------------------------

def test_no_store_refuses_true_and_forces_false(served):
    proxy, sink, serve, call = served
    serve({"store": "no_store", "server_history": "allow"})
    for bad in (True, "true", 1):
        status, raw, _, forwarded = call({**base(), "store": bad})
        assert (status, _error(raw)["code"], forwarded) == (400, "responses_store_refused", 0), bad
        assert embedded({"store": "no_store"}, {**base(), "store": bad})[0]["refuse"]["code"] == "responses_store_refused"
    status, _, sent, forwarded = call(base())
    assert (status, forwarded, sent["store"], sent["input"]) == (200, 1, False, "hi")
    assert embedded({"store": "no_store"}, base())[1] == {"model": "gpt-4o", "input": "hi", "store": False}
    row = [r for r in sink.rows if r["component"] == "responses_store"][-1]
    detail = json.loads(row["detail"]) if isinstance(row["detail"], str) else row["detail"]
    assert row["action"] == "applied" and detail == {"stored": False, "background": False, "forced_off": True}
    # an explicit false is forwarded as sent
    _, _, sent, _ = call({**base(), "store": False})
    assert sent["store"] is False
    # the count route carries no `store`
    n = len(_Up.bodies)
    pre, mine, steps = embedded({"store": "no_store"}, base(), path=PATH + "/input_tokens")
    assert pre["action"] == "forward" and "store" not in mine and "responses_store" not in steps


def test_the_default_records_that_the_provider_stores(served):
    proxy, sink, serve, call = served
    serve(None)
    assert call(base())[0] == 200
    row = [r for r in sink.rows if r["component"] == "responses_store"][-1]
    detail = json.loads(row["detail"]) if isinstance(row["detail"], str) else row["detail"]
    assert detail == {"stored": True, "background": False}
    status, _, sent, _ = call({**base(), "store": False})
    assert status == 200 and sent["store"] is False
    row = [r for r in sink.rows if r["component"] == "responses_store"][-1]
    detail = json.loads(row["detail"]) if isinstance(row["detail"], str) else row["detail"]
    assert detail["stored"] is False


@pytest.mark.parametrize("policy", [None, {"server_history": "allow", "store": "allow"},
                                    {"server_history": "refuse", "store": "no_store"}])
def test_background_is_refused_under_every_policy(served, policy):
    proxy, sink, serve, call = served
    serve(policy)
    for bg in (True, "true"):
        status, raw, _, forwarded = call({**base(), "background": bg})
        assert (status, _error(raw)["code"], forwarded) == (400, "responses_background_unsupported", 0)
        assert embedded(policy, {**base(), "background": bg})[0]["refuse"]["code"] == "responses_background_unsupported"
    assert call({**base(), "background": False})[0] == 200


# ---- fail closed -------------------------------------------------------------------------------------------------

def test_a_snapshot_that_never_loaded_refuses_and_a_loaded_one_stays_in_force(served):
    proxy, sink, serve, call = served
    serve(None, loaded=False)
    status, raw, _, forwarded = call(base())
    assert (status, _error(raw)["code"], forwarded) == (503, "responses_policy_unavailable", 0)
    serve({"server_history": "refuse", "store": "allow"}, loaded=True)
    assert call(held()["previous_response_id"])[0] == 400


def test_a_core_that_cannot_decide_refuses(served, monkeypatch):
    proxy, sink, serve, call = served
    serve(None)

    def boom(*a):
        raise ValueError("bad_policy")
    monkeypatch.setattr(proxy._core, "responses_policy", boom)
    status, raw, _, forwarded = call(base())
    assert (status, _error(raw)["code"], forwarded) == (503, "responses_policy_unavailable", 0)


def test_an_unknown_policy_value_is_never_read_as_allow():
    from context_compiler import _core
    for bad in ('{"server_history": "maybe"}', '{"store": true}', '{"x": "allow"}', "[]", "not json"):
        with pytest.raises(ValueError, match="bad_policy"):
            _core.responses_policy('{"input": "hi"}', bad, False)
    out = json.loads(_core.responses_policy(json.dumps(held()["stored prompt"]), "", False))
    assert out["refuse"] is None and out["facts"]["server_history"] is True and out["facts"]["stored_prompt"] is True
    assert SECRET_PROMPT not in json.dumps(out)


def test_the_core_and_the_embedded_runtime_agree_on_the_facts():
    from context_compiler import _core
    body = {**held()["item_reference"], "previous_response_id": SECRET_ID, "weird": 1}
    f = json.loads(_core.responses_policy(json.dumps(body), "", False))["facts"]
    assert f == {"server_history": True, "previous_response_id": True, "conversation": False, "item_references": 1,
                 "stored_prompt": False, "response_stored": True, "background": False, "unknown_fields": 1}
    facts = json.loads(_core.context_facts("openai_responses", json.dumps(body), ""))
    assert (facts["server_history"], facts["item_references"], facts["response_stored"],
            facts["responses_unknown_fields"]) == (True, 1, True, 1)
