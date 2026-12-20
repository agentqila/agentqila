"""S8 through real HTTP listeners; all credentials are synthetic and all upstreams loopback."""
import base64
import json
import time

import pytest

from context_compiler import _core, client_profiles, upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts
from test_proxy_multi_upstream import (ANT_KEY, OAI_KEY, CODEX_UA, CLAUDE_UA, RESPONSES, MESSAGES,
                                       Fake, _doc, _send, _serve, proxy, fakes)  # noqa: F401


def jwt():
    payload = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {}}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{payload}.fake"


@pytest.fixture
def account(proxy, fakes, monkeypatch):
    client_profiles.reset()
    a, o = fakes
    c = Fake("chatgpt")
    doc = _doc(a, o)
    doc["upstreams"].append({"id": "chatgpt", "base": f"http://{c.host}/backend-api/codex",
                             "family": "openai_responses", "provider": "chatgpt"})
    table = ur.Table.from_text(json.dumps(doc), sandbox=True, env={},
                              default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY}, base_timeouts=Timeouts())
    assert table.ok, table.audit
    srv = _serve(proxy, monkeypatch, table)
    yield srv.server_address[:2], a, o, c, table
    srv.shutdown()
    srv.server_close()
    c.close()
    _core.upstreams_reset()
    client_profiles.reset()


def test_account_relay_uses_only_client_signin(account):
    addr, a, o, c, table = account
    token = jwt()
    headers = {"User-Agent": CODEX_UA, "Authorization": f"Bearer {token}", "ChatGPT-Account-ID": "acct-fake"}
    status, _, _ = _send(addr, "/v1/responses", RESPONSES, headers)
    assert status == 200
    assert c.seen[0]["path"] == "/backend-api/codex/responses"
    assert c.header(0, "Authorization") == [f"Bearer {token}"]
    assert c.header(0, "ChatGPT-Account-ID") == ["acct-fake"]
    assert not table.rows["chatgpt"].key and not table.rows["chatgpt"].refs
    assert not a.seen and not o.seen
    assert _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CLAUDE_UA, "x-api-key": "sk-ant-fake"})[0] == 200
    assert _send(addr, "/v1/responses", RESPONSES,
                 {"User-Agent": "python-httpx", "Authorization": "Bearer sk-proj-fake"})[0] == 200
    assert token not in a.values() + o.values()
    assert ANT_KEY not in c.values() and OAI_KEY not in c.values()


@pytest.mark.parametrize("headers,status", [
    ({}, 401), ({"Authorization": "Bearer "}, 401), ({"Authorization": "Basic ZmFrZQ=="}, 401),
    ({"Authorization": "Bearer sk-proj-fake"}, 400),
    ({"Authorization": "Bearer sk-ant-fake"}, 400),
    ({"x-api-key": "sk-ant-fake"}, 400),
    ({"Authorization": f"Bearer {jwt()}", "api-key": "azure-fake"}, 400),
    ({"Authorization": f"Bearer {jwt()}", "x-goog-api-key": "google-fake"}, 400),
])
def test_account_refuses_missing_or_wrong_credentials(account, headers, status):
    addr, _a, _o, c, _table = account
    assert _send(addr, "/v1/responses", RESPONSES, {"User-Agent": CODEX_UA, **headers})[0] == status
    assert not c.seen


@pytest.mark.parametrize("path,ua", [("/v1/messages", CLAUDE_UA), ("/v1/responses", "python-httpx")])
def test_account_credentials_never_cross_provider(account, path, ua):
    addr, a, o, c, _table = account
    status, _, _ = _send(addr, path, MESSAGES if path.endswith("messages") else RESPONSES,
                      {"User-Agent": ua, "Authorization": f"Bearer {jwt()}"})
    assert status == 400
    assert not a.seen and not o.seen and not c.seen


def test_account_usage_is_unpriced_even_for_a_known_api_model(account, proxy, monkeypatch):
    from test_proxy_upstreams_s5_s7 import _Pg
    pg = _Pg()
    monkeypatch.setattr(proxy, "pg_sink", pg)
    monkeypatch.setattr(proxy, "_cache_guard_usage", lambda *a, **kw: None)
    # Directly exercise the recorder with a priced model, so an unknown model cannot hide a missing flag.
    meta = {"model": "gpt-4.1", "upstream_id": "chatgpt", "upstream_wire": "openai", "upstream_unpriced": True}
    proxy._record_llm_usage(meta, {"model": "gpt-4.1", "input_tokens": 100, "output_tokens": 10})
    deadline = time.monotonic() + 5
    while not pg.usage and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pg.usage and pg.usage[0]["upstream_id"] == "chatgpt" and pg.usage[0]["unpriced"] is True


def test_usage_persistence_keeps_upstream_and_unpriced_but_drops_unknown_fields():
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink.__new__(PostgresSink)
    written = []
    sink._insert_usage = written.append
    sink.emit_llm_usage({"model": "gpt-4.1", "upstream_id": "chatgpt", "unpriced": True,
                         "authorization": "never-store-this"})
    assert written[0]["upstream_id"] == "chatgpt" and written[0]["unpriced"] is True
    assert "authorization" not in written[0]


def test_token_mode_never_sends_the_account_header_to_a_non_account_row(proxy, monkeypatch):
    """A CC-token request skips the passthrough scan; chatgpt-account-id must still be refused off an account row."""
    from types import SimpleNamespace

    handler = object.__new__(proxy.CCProxyHandler)
    handler.headers = {"Authorization": "Bearer ccwt_0123456789abcdef_x", "ChatGPT-Account-ID": "acct-fake"}
    monkeypatch.setattr(proxy._identity, "presented_tokens", lambda items: ["t"])
    # the core rule: the account header belongs to an account-backend row only
    monkeypatch.setattr(proxy._upstream_routes, "credential_refused",
                        lambda up, fam, h, v: h.lower() == "chatgpt-account-id" and up != "chatgpt")
    row = lambda i: SimpleNamespace(id=i, account_backend=(i == "chatgpt"))
    route = lambda i: SimpleNamespace(upstream=row(i), family="openai_responses", auth=None)
    assert handler._auth_refusal(route("openai"))[0] == "credential_provider_mismatch"
    assert handler._auth_refusal(route("chatgpt"))[0] == "auth_not_supported"  # token mode on an account row stays refused
    handler.headers = {"Authorization": "Bearer ccwt_0123456789abcdef_x"}
    assert handler._auth_refusal(route("openai")) == (None, None, None)
