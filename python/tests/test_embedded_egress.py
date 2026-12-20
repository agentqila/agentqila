"""The egress tripwire: a provider request that did not come through a governed client is detected, recorded without
content, and refused in strict mode. (The positive side, that every governed framework run has zero bypasses, is the
lab's `test_egress_invariant.py`.)"""
import asyncio

import httpx
import pytest

from context_compiler import embedded_egress as eg


class StubRt:
    def __init__(self):
        self.events = []

    def exec_event(self, type, phase, **kw):
        self.events.append((type, phase, kw))


@pytest.fixture
def rt():
    stub = StubRt()
    yield stub
    eg.uninstall()


def _client(seen):
    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_an_ungoverned_provider_request_is_recorded_without_content_and_still_sent(rt):
    tw = eg.install(rt, strict=False)
    seen = []
    r = _client(seen).post("https://api.openai.com/v1/responses/input_tokens?secret=sk-abc", json={"input": "TOP SECRET"})
    assert r.status_code == 200 and len(seen) == 1
    assert tw.bypasses == 1 and tw.checked == 1
    (kind, phase, kw), = rt.events
    assert (kind, phase) == ("custom", "failed")
    assert kw["label"] == "bypass:api.openai.com/v1/responses/input_tokens"
    assert "sk-abc" not in str(rt.events) and "SECRET" not in str(rt.events)


def test_strict_refuses_before_the_request_is_sent(rt):
    tw = eg.install(rt, strict=True)
    seen = []
    with pytest.raises(eg.EgressBlocked):
        _client(seen).post("https://api.anthropic.com/v1/messages", json={"x": 1})
    assert seen == [] and tw.bypasses == 1
    assert rt.events[0][1] == "denied"


def test_strict_refuses_an_ungoverned_async_request_too(rt):
    eg.install(rt, strict=True)
    seen = []

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: seen.append(1) or httpx.Response(200))) as c:
            await c.get("https://api.openai.com/v1/models")
    with pytest.raises(eg.EgressBlocked):
        asyncio.run(go())
    assert seen == []


def test_a_governed_send_and_a_non_provider_host_are_not_bypasses(rt):
    tw = eg.install(rt, strict=True)
    seen = []
    c = _client(seen)
    with eg.governed():
        assert c.get("https://api.openai.com/v1/models").status_code == 200
    assert c.get("https://example.com/").status_code == 200
    assert tw.bypasses == 0 and tw.checked == 1 and rt.events == []


def test_extra_hosts_make_a_gateway_a_provider(rt):
    tw = eg.install(rt, strict=True, extra_hosts=["gateway.internal"])
    with pytest.raises(eg.EgressBlocked):
        _client([]).get("http://gateway.internal:8080/v1/chat/completions")
    assert tw.bypasses == 1


def test_nothing_is_checked_before_install_or_after_uninstall(rt):
    eg.install(rt, strict=True)
    eg.uninstall()
    assert _client([]).get("https://api.openai.com/v1/models").status_code == 200


def test_urllib3_requests_are_hooked_too(rt):
    urllib3 = pytest.importorskip("urllib3")
    eg.install(rt, strict=True)
    with pytest.raises(eg.EgressBlocked):
        urllib3.PoolManager().request("POST", "https://api.openai.com/v1/responses")


def test_auto_instrument_installs_the_tripwire_and_reports_bypasses(monkeypatch):
    from context_compiler import embedded_auto
    from context_compiler.embedded_clients import _CTOR_RT
    stub = StubRt()
    stub.proxy_urls = lambda: None
    try:
        cc = embedded_auto.auto_instrument(rt=stub, strict=False, wire_clients=False)
        assert cc.egress is not None and "egress.record" in cc.hooks and cc.bypasses == 0
        _client([]).get("https://api.openai.com/v1/models")
        assert cc.bypasses == 1
    finally:
        eg.uninstall()
        _CTOR_RT[0] = None


def test_an_installed_framework_without_an_adapter_is_reported_not_wired(monkeypatch, caplog):
    from context_compiler import embedded_auto
    monkeypatch.setitem(embedded_auto.FRAMEWORKS, "ghostfw", (("json",), "pip install ghostfw", "context_compiler.embedded_ghostfw"))
    stub = StubRt()
    try:
        with caplog.at_level("WARNING", logger="context_compiler.embedded_auto"):
            cc = embedded_auto.auto_instrument(rt=stub, wire_clients=False)
        assert cc.not_wired == ["ghostfw"]
        assert "not wired" in caplog.text
    finally:
        eg.uninstall()
