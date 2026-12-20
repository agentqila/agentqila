"""C3 R3 gateways: the LiteLLM hook (context_compiler.integrations.litellm_gateway) that signs `X-CC-Assertion` for
the `asserted` inbound identity mode (G10, G11). It signs through the Rust core, maps LiteLLM users to AQ principals
from a map file, takes the workspace from the key's metadata, removes any client-supplied assertion, and on any error
adds no header (so AQ refuses forwarded_identity_required)."""
from __future__ import annotations

import asyncio
import json
import types

import pytest

from context_compiler import gateway_core
from context_compiler.integrations import litellm_gateway as lg

GW = "gw_0123456789abcdef"
SECRET = "assertion-secret-for-tests-0123456789"
NOW = 1_800_000_000


def _key(user_id="lu-fin", ws="ws_fin"):
    return types.SimpleNamespace(user_id=user_id, metadata={lg.WORKSPACE_KEY: ws} if ws else {}, api_key="hashed")


def _hook(tmp_path, **kw):
    m = tmp_path / "users.json"
    m.write_text(json.dumps({"lu-fin": "fin", "lu-bad": "not an id!"}), encoding="utf-8")
    args = {"gateway_id": GW, "secret": SECRET, "user_map": str(m), "env": {}, "now": lambda: NOW, **kw}
    return lg.CCAssertionHook(**args)


def _run(hook, key, data):
    return asyncio.run(hook.async_pre_call_hook(key, None, data, "completion"))


def _verify(a, secret=SECRET, gw=GW):
    return gateway_core.assert_verify(assertion=a, secret=gateway_core.secret_b64(secret), gw=gw, now=NOW)


def test_signs_the_mapped_user_in_the_key_s_workspace(tmp_path):
    data = _run(_hook(tmp_path), _key(), {"model": "m"})
    a = data["extra_headers"][lg.HEADER]
    v = _verify(a)
    assert v["ok"] and v["valid"], v
    c = v["claims"]
    assert (c["gw"], c["sub"], c["ws"], c["iat"]) == (GW, "fin", "ws_fin", NOW)
    b = _run(_hook(tmp_path), _key(), {"model": "m"})["extra_headers"][lg.HEADER]
    assert _verify(b)["claims"]["nonce"] != c["nonce"]  # a fresh nonce per request


def test_a_client_supplied_assertion_is_removed_and_replaced(tmp_path):
    forged = "v1.client.made"
    data = {"headers": {"x-cc-assertion": forged, "X-CC-ASSERTION": forged, "x-other": "kept"},
            "extra_headers": {"X-Cc-Assertion": forged}}
    out = _run(_hook(tmp_path), _key(), data)
    assert out["headers"] == {"x-other": "kept"}
    assert list(out["extra_headers"]) == [lg.HEADER] and out["extra_headers"][lg.HEADER] != forged
    assert _verify(out["extra_headers"][lg.HEADER])["valid"]


@pytest.mark.parametrize("why", ["unmapped user", "bad mapped id", "no workspace", "bad workspace", "no secret",
                                 "weak secret", "no gateway", "bad gateway", "no map", "unreadable map",
                                 "core error"])
def test_any_error_adds_no_assertion_and_still_strips_the_client_s(tmp_path, monkeypatch, why):
    kw, key = {}, _key()
    if why == "unmapped user":
        key = _key(user_id="lu-nobody")
    elif why == "bad mapped id":
        key = _key(user_id="lu-bad")
    elif why == "no workspace":
        key = _key(ws=None)
    elif why == "bad workspace":
        key = _key(ws="ws fin; drop")
    elif why == "no secret":
        kw["secret"] = None
    elif why == "weak secret":
        kw["secret"] = "x" * 31
    elif why == "no gateway":
        kw["gateway_id"] = None
    elif why == "bad gateway":
        kw["gateway_id"] = "gw_nothex"
    elif why == "no map":
        kw["user_map"] = None
    elif why == "unreadable map":
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        kw["user_map"] = str(bad)
    elif why == "core error":
        monkeypatch.setattr(gateway_core, "assert_sign", lambda **f: (_ for _ in ()).throw(RuntimeError("x")))
    out = _run(_hook(tmp_path, **kw), key, {"headers": {"X-CC-Assertion": "v1.client.made"}})
    assert out["headers"] == {}
    assert lg.HEADER not in (out.get("extra_headers") or {})


def test_configuration_from_the_environment(tmp_path):
    m = tmp_path / "users.json"
    m.write_text(json.dumps({"lu-fin": "fin"}), encoding="utf-8")
    sf = tmp_path / "secret"
    sf.write_text(SECRET + "\n", encoding="utf-8")
    env = {lg.ENV_GATEWAY: GW, lg.ENV_SECRET_FILE: str(sf), lg.ENV_USER_MAP: str(m)}
    hook = lg.CCAssertionHook(env=env, now=lambda: NOW)
    a = _run(hook, _key(), {})["extra_headers"][lg.HEADER]
    assert _verify(a)["claims"]["sub"] == "fin"
    env[lg.ENV_SECRET] = "y" * 40  # the value wins over the file
    a = _run(hook, _key(), {})["extra_headers"][lg.HEADER]
    assert _verify(a, secret="y" * 40)["valid"] and not _verify(a)["valid"]
    # a changed map file is read again
    m.write_text(json.dumps({"lu-fin": "pat"}), encoding="utf-8")
    import os
    os.utime(m, (NOW + 10, NOW + 10))
    a = _run(hook, _key(), {})["extra_headers"][lg.HEADER]
    assert _verify(a, secret="y" * 40)["claims"]["sub"] == "pat"


def test_the_module_instance_and_dict_shaped_key():
    assert isinstance(lg.proxy_handler_instance, lg.CCAssertionHook)
    hook = lg.CCAssertionHook(gateway_id=GW, secret=SECRET, user_map={"lu-fin": "fin"}, env={}, now=lambda: NOW)
    out = _run(hook, {"user_id": "lu-fin", "metadata": {"cc_workspace": "ws_fin"}}, {})
    assert _verify(out["extra_headers"][lg.HEADER])["valid"]


def test_litellm_s_call_id_is_sent_for_reconciliation(tmp_path):
    """I2c: LiteLLM's call id (`data["litellm_call_id"]`, the id its spend log row carries) goes to AQ as
    `X-CC-Gateway-Call-Id`, so the inbound request matches its log row by call id. A client's copy is removed; an id
    that is not 1-128 of `A-Z a-z 0-9 _ . : -` is not sent. Independent of the assertion."""
    cid = "0b5c1e1e-8a39-4d0e-9a54-6c1d1f6a7e21"
    data = {"model": "m", "litellm_call_id": cid,
            "headers": {"x-cc-gateway-call-id": "client-made", "x-other": "kept"},
            "extra_headers": {"X-CC-GATEWAY-CALL-ID": "client-made"}}
    out = _run(_hook(tmp_path), _key(), data)
    assert out["headers"] == {"x-other": "kept"}
    assert out["extra_headers"][lg.CALL_ID_HEADER] == cid
    assert [k for k in out["extra_headers"] if k.lower() == lg.CALL_ID_HEADER.lower()] == [lg.CALL_ID_HEADER]
    unmapped = _run(_hook(tmp_path), _key(user_id="lu-nobody"), {"model": "m", "litellm_call_id": cid})
    assert unmapped["extra_headers"] == {lg.CALL_ID_HEADER: cid}  # no assertion, the call id still goes
    for bad in ("has space", "x" * 129, "", None, 7, "ccwt_0123"):
        out = _run(_hook(tmp_path), _key(), {"model": "m", "litellm_call_id": bad,
                                             "headers": {"X-CC-Gateway-Call-Id": "client-made"}})
        assert lg.CALL_ID_HEADER not in out.get("extra_headers", {}) and out["headers"] == {}, bad
