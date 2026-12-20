"""The Community catalog host half: offline-first (the bundled seed), the remote index only when every gate agrees, a signed remote index
grants tiers, a tampered or unsigned one never does, revocations merge and block, the route filters and validates. No database."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")

from context_compiler import community_api as ca  # noqa: E402
from context_compiler import ext_core as xc  # noqa: E402

SEED = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
URL = "https://registry.example.org/index.json"


def _pub() -> str:
    return xc.op("pubkey", {"seed": SEED})


def _remote_index(revoked=None, sign=True, tamper=False) -> dict:
    seed = xc.op("community_seed")
    idx = {**seed, "generated_at": "2026-12-01T00:00:00Z", "items": seed["items"][:2], "revoked": revoked or []}
    if sign:
        idx = xc.op("community_seal_index", {"index": idx, "seed": SEED, "key_id": "reg-1"})
    if tamper:
        idx["items"][0]["title"] = "Tampered"
    return idx


def _env(**over) -> dict:
    base = {"CC_EXTENSIONS": "on", "CC_EXTENSIONS_REMOTE": "on", "CC_INSTALL_MODE": "local", "CC_COMMUNITY_INDEX_URL": URL,
            "CC_COMMUNITY_INDEX_HOSTS": "registry.example.org", "CC_COMMUNITY_REGISTRY_KEYS": f"reg-1={_pub()}"}
    base.update(over)
    return base


def _serve(index, status=200):
    calls: list = []

    def call(method, url, headers, body, timeout, max_bytes=0):
        calls.append((method, url))
        return status, json.dumps(index) if not isinstance(index, str) else index, 1
    call.calls = calls
    return call


@pytest.fixture(autouse=True)
def _fresh_cache():
    ca._cache.update(at=0.0, key="", index=None, revoked=[])
    yield
    ca._cache.update(at=0.0, key="", index=None, revoked=[])


def test_offline_by_default_shows_the_seed_and_never_calls_out():
    call = _serve(_remote_index())
    out = ca.build_catalog([], {}, env={"CC_INSTALL_MODE": "local"}, shared=False, call=call, now=1000)
    assert call.calls == []
    assert out["offline"] is True and out["source"] == "bundled" and out["total"] >= 4
    assert "bundled catalog" in out["note"]
    assert out["offline_reason"] == "remote_off"
    assert {k["id"] for k in out["schema"]["kinds"]} >= {"widget", "dashboard_pack", "extension", "connector_preset", "guard_rule_pack", "judge_pack", "compliance_pack"}


@pytest.mark.parametrize("over,reason", [({"CC_COMMUNITY_INDEX_URL": ""}, "no_url"), ({"CC_COMMUNITY_INDEX_HOSTS": "other.example.org"}, "host_not_allowed"),
                                         ({"CC_COMMUNITY_INDEX_HOSTS": ""}, "host_not_allowed"), ({"CC_EXTENSIONS_REMOTE": "off"}, "remote_off"),
                                         ({"CC_COMMUNITY_INDEX_URL": "https://169.254.169.254/x", "CC_COMMUNITY_INDEX_HOSTS": "169.254.169.254"}, "host_not_allowed")])
def test_every_gate_must_agree_before_a_fetch(over, reason):
    call = _serve(_remote_index())
    out = ca.build_catalog([], {}, env=_env(**over), shared=False, call=call, now=1000)
    assert call.calls == []
    assert out["offline"] and out["offline_reason"] == reason


def test_a_signed_remote_index_is_used_and_grants_tiers():
    call = _serve(_remote_index())
    out = ca.build_catalog([], {}, env=_env(), shared=False, call=call, now=1000)
    assert call.calls == [("GET", URL)]
    assert out["source"] == "remote" and out["offline"] is False and out["index_trusted"] is True and out["note"] == ""
    # the index is trusted, but these seed manifests carry no signature of their own, so a remote index cannot make them official
    assert out["total"] == 2 and {i["tier"] for i in out["items"]} == {"community"}


def test_a_remote_item_signed_by_its_publisher_key_is_official():
    seed = xc.op("community_seed")
    it = seed["items"][0]
    it["manifest"] = xc.op("seal", {"manifest": it["manifest"], "files": {}, "seed": SEED, "key_id": "cc-1"})
    idx = {**seed, "items": [it]}
    idx["publishers"]["contextcompiler"]["keys"] = {"cc-1": _pub()}
    idx = xc.op("community_seal_index", {"index": idx, "seed": SEED, "key_id": "reg-1"})
    out = ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(idx), now=1000)
    assert out["source"] == "remote" and [i["tier"] for i in out["items"]] == ["official"]


def test_the_remote_index_is_cached_for_an_hour():
    call = _serve(_remote_index())
    ca.build_catalog([], {}, env=_env(), shared=False, call=call, now=1000)
    ca.build_catalog([], {}, env=_env(), shared=False, call=call, now=1500)
    assert len(call.calls) == 1
    ca.build_catalog([], {}, env=_env(), shared=False, call=call, now=1000 + ca.TTL_S + 1)
    assert len(call.calls) == 2


def test_an_unsigned_remote_index_shows_but_everything_is_community():
    out = ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(_remote_index(sign=False)), now=1000)
    assert out["source"] == "remote" and out["index_trusted"] is False
    assert {i["tier"] for i in out["items"]} == {"community"}


def test_a_tampered_remote_index_falls_back_to_the_seed():
    out = ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(_remote_index(tamper=True)), now=1000)
    assert out["offline"] and out["offline_reason"] == "remote_rejected" and out["total"] >= 4


@pytest.mark.parametrize("served", [(500, "boom"), (200, "not json"), (200, "{}")])
def test_a_failing_or_garbage_fetch_falls_back_to_the_seed(served):
    status, body = served
    out = ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(body, status), now=1000)
    assert out["offline"] and out["total"] >= 4


def test_a_trusted_remote_revocation_blocks_install_even_offline_later():
    item = xc.op("community_seed")["items"][0]
    rev = [{"id": item["id"], "versions": "<2.0.0", "reason": "key stolen", "at": "2026-12-02"}]
    ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(_remote_index(revoked=rev)), now=1000)
    m = item["manifest"]
    assert ca.check_revoked(m["id"], m["version"], m["integrity"]["content_hash"])["revoked"] is True
    off = ca.build_catalog([], {}, env={"CC_INSTALL_MODE": "local"}, shared=False, now=1001)
    st = {i["id"]: i["state"] for i in off["items"]}
    assert st[item["id"]] == "revoked"
    assert ca.check_revoked("someone.else", "1.0.0", "")["revoked"] is False


def test_an_unsigned_remote_index_cannot_revoke_anything():
    item = xc.op("community_seed")["items"][0]
    rev = [{"id": item["id"], "reason": "denial of service"}]
    ca.build_catalog([], {}, env=_env(), shared=False, call=_serve(_remote_index(revoked=rev, sign=False)), now=1000)
    m = item["manifest"]
    assert ca.check_revoked(m["id"], m["version"], m["integrity"]["content_hash"])["revoked"] is False


def test_installed_state_is_marked():
    item = xc.op("community_seed")["items"][0]
    m = item["manifest"]
    out = ca.build_catalog([{"id": m["id"], "version": m["version"], "content_hash": m["integrity"]["content_hash"], "status": "enabled"}],
                           {}, env={"CC_INSTALL_MODE": "local"}, shared=False, now=1)
    assert {i["id"]: i["state"] for i in out["items"]}[m["id"]] == "installed"


def test_registry_keys_parsing():
    assert ca.registry_keys({"CC_COMMUNITY_REGISTRY_KEYS": "a=11, b = 22,junk,=x"}) == {"a": "11", "b": "22"}


def test_the_route_filters_validates_and_works_without_a_database():
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    app = FastAPI()
    ca.register_routes(app, lambda: None)
    c = TestClient(app)
    full = c.get("/api/community/catalog").json()
    assert full["total"] == full["shown"] >= 4
    assert c.get("/api/community/catalog", params={"kind": "widget"}).json()["shown"] == 1
    assert c.get("/api/community/catalog", params={"q": "splunk"}).json()["shown"] == 1
    assert c.get("/api/community/catalog", params={"tier": "verified"}).json()["shown"] == 0
    assert c.get("/api/community/catalog", params={"kind": "app"}).status_code == 422
    assert c.get("/api/community/catalog", params={"tier": "gold"}).status_code == 422
    assert c.get("/api/community/catalog", params={"q": "x" * 101}).status_code == 422
    for card in full["items"]:
        assert "manifest" in card and card["permissions"] is not None and card["tier"] and card["license"]


def test_every_seed_item_passes_the_real_install_review():
    """What the Community install button posts is exactly what /api/extensions/install reviews: valid, hash ok, no integrity problem."""
    from context_compiler import ext_api
    for it in xc.op("community_seed")["items"]:
        rv = ext_api.review(it["manifest"], None, {})
        assert rv["ok"], (it["id"], rv["problems"], rv.get("integrity"))
        assert rv["integrity"]["hash_ok"] and rv["integrity"]["signature"] == "unsigned"


def test_every_community_example_validates():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2] / "examples" / "community"
    found = sorted(root.glob("*/cc-extension.json"))
    assert len(found) >= 3
    for f in found:
        v = xc.op("validate_text", {"text": f.read_text(encoding="utf-8")})
        assert v["ok"], (f, v["problems"])


def test_a_revoked_manifest_is_refused_by_the_install_hook():
    item = xc.op("community_seed")["items"][0]
    m = item["manifest"]
    ca._cache.update(revoked=[{"id": m["id"], "versions": "<=1.0.0", "reason": "test"}])
    assert ca.check_revoked(m["id"], m["version"], m["integrity"]["content_hash"])["revoked"] is True
    assert ca.check_revoked(m["id"], "1.0.1", "")["revoked"] is False