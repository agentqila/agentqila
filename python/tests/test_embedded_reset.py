"""`embedded_auto.reset()` / `embedded_egress.uninstall()` undo every process-wide hook, so one test cannot leak into the next."""
import sys

import httpx
import pytest

from context_compiler import embedded_auto, embedded_egress as eg


class StubRt:
    def __init__(self):
        self.events = []

    def exec_event(self, *a, **kw):
        self.events.append((a, kw))

    def proxy_urls(self):
        return None


def test_uninstall_restores_the_http_classes_and_import_hook():
    before = (httpx.Client.send, httpx.AsyncClient.send)
    eg.install(StubRt())
    assert httpx.Client.send is not before[0]
    eg.uninstall()
    assert (httpx.Client.send, httpx.AsyncClient.send) == before
    assert not any(isinstance(f, eg._LateHook) for f in sys.meta_path)
    assert eg.active() is None and not eg._PATCHED


def test_install_after_uninstall_hooks_again():
    eg.install(StubRt())
    eg.uninstall()
    tw = eg.install(StubRt(), strict=True)
    try:
        with pytest.raises(eg.EgressBlocked):
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))).get("https://api.openai.com/v1/x")
        assert tw.bypasses == 1
    finally:
        eg.uninstall()


def test_reset_restores_client_constructors_and_clears_the_runtime():
    openai = pytest.importorskip("openai")
    from context_compiler import embedded_clients as ec
    original = openai.OpenAI.__init__
    cc = embedded_auto.auto_instrument(rt=StubRt())
    assert cc.egress is not None and openai.OpenAI.__init__ is not original
    embedded_auto.reset()
    assert openai.OpenAI.__init__ is original
    assert ec._CTOR_RT[0] is None and eg.active() is None
    openai.OpenAI(api_key="k")  # no "embedded runtime is gone" error once reset
