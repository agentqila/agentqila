"""Profile `auth` enforced per upstream (plan 2026-11-08, slice S3): passthrough, proxy_key and ref:<name>, each only
toward the request's routed upstream. Uses the recording fakes of test_proxy_multi_upstream."""
import json

import pytest

from context_compiler import _core, client_profiles
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

from test_proxy_multi_upstream import (ANT_KEY, CLIENT_ANT, CLIENT_OAI, OAI_KEY, _claude, _codex, _doc, _send,  # noqa: F401
                                       _serve, fakes, proxy)

TEAM_KEY = "sk-openai-team-a-0005"


@pytest.fixture
def table_live(proxy, fakes, monkeypatch):
    servers = []

    def make(profiles, default_keys=None, **extra_oai):
        client_profiles.reset()
        if profiles:
            client_profiles.load_text(json.dumps({"clients": profiles}))
        a, o = fakes
        t = ur.Table.from_text(json.dumps(_doc(a, o, **extra_oai)), sandbox=True, env={"CC_TEST_TEAM_A": TEAM_KEY},
                               default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY} if default_keys is None
                               else default_keys, base_timeouts=Timeouts())
        srv = _serve(proxy, monkeypatch, t)
        servers.append(srv)
        return srv.server_address[:2], a, o

    yield make
    for s in servers:
        s.shutdown()
        s.server_close()
    _core.upstreams_reset()
    client_profiles.reset()


def test_builtin_profiles_are_passthrough(table_live):
    addr, a, o = table_live({})
    assert _claude(addr, Authorization="Bearer sk-ant-oat01-subscription")[0] == 200
    assert a.header(0, "Authorization") == ["Bearer sk-ant-oat01-subscription"] and a.header(0, "x-api-key") == []
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200
    assert o.header(0, "Authorization") == [f"Bearer {CLIENT_OAI}"]
    # a ChatGPT account header never leaves for an upstream that is not an account backend (S8): refused, nothing forwarded
    st, _, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}", **{"chatgpt-account-id": "acct_1"})
    assert st == 400 and json.loads(body)["error"]["code"] == "credential_provider_mismatch" and len(o.seen) == 1


def test_proxy_key_replaces_the_client_credential(table_live):
    addr, a, o = table_live({"codex": {"auth": "proxy_key"}})
    st, _, _ = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}", **{"x-api-key": "sk-other", "chatgpt-account-id": "a"})
    assert st == 200
    assert o.header(0, "Authorization") == [f"Bearer {OAI_KEY}"]
    assert o.header(0, "x-api-key") == [] and o.header(0, "chatgpt-account-id") == []
    assert CLIENT_OAI not in " ".join(o.values()) and ANT_KEY not in " ".join(o.values())


def test_proxy_key_without_an_install_key_is_refused_before_sending(table_live):
    addr, a, o = table_live({"codex": {"auth": "proxy_key"}}, default_keys={})
    st, _, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    assert st == 503 and json.loads(body)["error"]["code"] == "provider_key_missing"
    assert CLIENT_OAI.encode() not in body
    assert o.seen == [] and a.seen == []


def test_ref_uses_the_routed_upstreams_reference_only(table_live):
    addr, a, o = table_live({"codex": {"auth": "ref:team_a"}, "claude_code": {"auth": "ref:team_a"}},
                            refs={"team_a": {"env": "CC_TEST_TEAM_A"}})
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200
    assert o.header(0, "Authorization") == [f"Bearer {TEAM_KEY}"]
    # the anthropic row registers no `team_a`: never borrowed from the OpenAI row
    st, _, body = _claude(addr, **{"x-api-key": CLIENT_ANT})
    assert st == 503 and b"credential_ref_unavailable" in body and TEAM_KEY.encode() not in body
    assert a.seen == []


def test_passthrough_without_a_client_credential_uses_the_routed_install_key(table_live):
    addr, a, o = table_live({})
    assert _send(addr, "/v1/chat/completions", {"model": "gpt-4.1", "messages": [{"role": "user", "content": "x"}]},
                 {"User-Agent": "python-httpx/0.27"})[0] == 200
    assert o.header(0, "Authorization") == [f"Bearer {OAI_KEY}"]
    assert a.seen == []
