"""Per-request state on a keep-alive handler (branch review H1, M3): nothing a request set is visible to the next
request on the same connection, and a request whose header block did not parse whole is refused and closed."""
import json

import pytest

import proxy_session as ps
from context_compiler.trace import TraceWriter
from proxy_raw import Client

PER_REQUEST = {
    "_cc_application_identity": "identity-A", "_cc_up": object(), "_cc_route": object(),
    "_cc_refusal": "x", "_cc_refusal_status": 503, "_stored_body": b"stored", "_ckpt_wt": None,
    "_guard_slot": ("r", "r", "q"), "_scale_held": ["held"], "_seen_model": "model-x",
}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_request_state_test")


@pytest.fixture
def live(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "KEEPALIVE", True)
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 5.0)
    monkeypatch.setattr(proxy, "KEEPALIVE_MAX_REQUESTS", 1000)
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    yield s
    s.close()


@pytest.fixture
def client(live):
    made = []

    def make():
        c = Client(live.addr)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def test_every_per_request_attribute_starts_clean_on_the_next_request(live, proxy, monkeypatch, client):
    seen = []

    def answer(self):
        seen.append({k: getattr(self, k, "<unset>") for k in PER_REQUEST})
        for k, v in PER_REQUEST.items():
            if k != "_ckpt_wt":  # a held write-through is waited for by send_response
                setattr(self, k, v)
        self._send_json(200, {"live": True})

    monkeypatch.setattr(proxy.CCProxyHandler, "_handle_live", answer)
    c = client()
    for _ in range(2):
        assert c.ask(c.req("GET", "/__cc_live")).status == 200
    second = seen[1]
    assert second["_cc_application_identity"] is None
    for k in ("_cc_up", "_cc_route", "_cc_refusal", "_stored_body", "_guard_slot"):
        assert second[k] is None, k
    assert second["_scale_held"] == [] and second["_seen_model"] == "" and second["_cc_refusal_status"] == 400


def test_identify_never_uses_the_previous_requests_identity(live, proxy, monkeypatch, client):
    """Request 1 leaves a resolved identity; request 2 (a route that never runs the upstream decision, as
    /federation-send) must resolve its own."""
    resolved = []

    class Ident:
        pool = None

        def resolve(self, headers, peer):
            resolved.append(dict(headers).get("Authorization"))
            raise RuntimeError("resolver down")  # a refusal path that needs no trace

    monkeypatch.setattr(proxy, "IDENTITY", Ident())

    def answer(self):
        try:
            self._identify(None, self.path)  # refuses (no trace here); only the resolver call matters
        except Exception:
            pass
        self._cc_application_identity = "identity-A"  # what the upstream decision leaves behind
        self._send_json(200, {"live": True})

    monkeypatch.setattr(proxy.CCProxyHandler, "_handle_live", answer)
    tok = "Bearer ccwt_0123456789abcdef_" + "a" * 32
    c = client()
    c.ask(c.req("GET", "/__cc_live", headers={"Authorization": tok}))
    c.ask(c.req("GET", "/__cc_live", headers={"Authorization": tok}))
    assert resolved == [tok, tok], "the second request reused the first request's identity"


def test_a_malformed_header_line_is_refused_and_the_connection_closes(live, client):
    c = client()
    smuggled = c.req("GET", "/__cc_live")
    head = b"GET /x HTTP/1.1\r\nHost: localhost\r\nFoo : bar\r\nContent-Length: %d\r\n\r\n" % len(smuggled)
    c.send(head + smuggled)
    raw = c.f.read()  # to the close
    assert raw.startswith(b"HTTP/1.1 400"), raw[:80]
    assert b"connection: close" in raw.lower()
    assert raw.count(b"HTTP/1.") == 1 and b'{"live": true}' not in raw
    body = json.loads(raw.split(b"\r\n\r\n", 1)[1])
    assert "error" in body
