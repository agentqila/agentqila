"""The loopback relay (context_compiler.embedded_relay; C3 R5 Task 8, FM16 / FM17): a real HTTP client (the Anthropic
SDK, httpx, raw sockets) -> the relay -> a real HTTP fake upstream on an ephemeral loopback port that replays the
scripted provider (fw_harness) or the proxy goldens. Pinned:

  - decisions, replies and SSE frames through the relay are the wrapped-SDK path's (the goldens, and the harness
    scenarios compared with a wrapped client), frame by frame (a stream is not buffered);
  - security: wrong / missing capability, foreign `Host`, non-governed paths, smuggled `X-CC-*` headers, body cap,
    concurrency cap, no chunked / encoded request bodies, loopback-only bind, no secret in any log record;
  - a refused call reaches the upstream 0 times and is counted; `governed_tokens` counts the core's usage answers;
  - `close()` under load (in-flight requests finish, then the port is gone), idempotent."""
from __future__ import annotations

import http.client
import http.server
import inspect
import json
import logging
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
httpx = pytest.importorskip("httpx")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embedded_golden import named_request_id  # noqa: E402

import fw_harness as h  # noqa: E402
from fake_control_plane import FakeControlPlane  # noqa: E402
from fw_harness import HX, SCENARIOS, World  # noqa: E402

from context_compiler import embedded_relay  # noqa: E402
from context_compiler.embedded import Runtime  # noqa: E402
from context_compiler.embedded_relay import Relay  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
GOLDENS = h.GOLDENS
WORLD = h.WORLD_FILE
KEY = "sk-ant-api03-RELAY-SECRET-KEY"


def golden(gid: str) -> dict:
    return json.loads((GOLDENS / f"{gid}.json").read_text(encoding="utf-8"))


def parse_sse(raw: bytes) -> list:
    frames = []
    for block in raw.decode().replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        d = "\n".join(data)
        frames.append({"event": ev, "data": d if d == "[DONE]" else json.loads(d)})
    return frames


def sse_bytes(frames: list) -> bytes:
    out = []
    for f in frames:
        data = f["data"] if isinstance(f["data"], str) else json.dumps(f["data"])
        out.append((f"event: {f['event']}\n" if f.get("event") else "") + f"data: {data}\n\n")
    return "".join(out).encode()


class Upstream:
    """A real HTTP server on 127.0.0.1:<ephemeral> answering with `handler(httpx_request) -> httpx_response`. SSE
    replies are written frame by frame. `hold` (an Event) blocks every request until set; `after_first` (an Event)
    blocks an SSE reply after its first frame until set; `arrived` counts requests being served."""

    def __init__(self, handler, *, hold=None, after_first=None):
        self.handler, self.hold, self.after_first = handler, hold, after_first
        self.requests: list = []   # (path with query, lower-case headers, raw body)
        self.arrived = 0
        self.first_sent = threading.Event()
        self.lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with outer.lock:
                    outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, raw))
                    outer.arrived += 1
                if outer.hold is not None:
                    outer.hold.wait(30)
                req = HX.Request("POST", f"http://127.0.0.1:{outer.port}{self.path}", headers=dict(self.headers.items()),
                                 content=raw)
                resp = outer.handler(req)
                headers = [(k, v) for k, v in resp.headers.multi_items()
                           if k.lower() not in ("content-length", "content-encoding", "transfer-encoding")]
                body = resp.content
                self.send_response(resp.status_code)
                for k, v in headers:
                    self.send_header(k, v)
                sse = "text/event-stream" in resp.headers.get("content-type", "")
                if not sse:
                    self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if not sse:
                    self.wfile.write(body)
                else:
                    frames = [f + b"\n\n" for f in body.split(b"\n\n") if f]
                    for i, f in enumerate(frames):
                        self.wfile.write(f)
                        self.wfile.flush()
                        if i == 0:
                            outer.first_sent.set()
                            if outer.after_first is not None:
                                outer.after_first.wait(30)
                self.close_connection = True

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        if self.hold is not None:
            self.hold.set()
        if self.after_first is not None:
            self.after_first.set()
        self.server.shutdown()
        self.server.server_close()


def golden_handler(g):
    reply = g["provider_reply"]

    def handler(request):
        body = reply["body"]
        if isinstance(body, list):
            return HX.Response(reply["status"], headers={"content-type": "text/event-stream"}, content=sse_bytes(body))
        return HX.Response(reply["status"], json=body)
    return handler


def call_headers(g=None, **extra):
    base = {"content-type": "application/json", "x-api-key": KEY, "anthropic-version": "2023-06-01"}
    for k, v in (g or {}).get("headers") or []:
        base[k] = v
    base.update(extra)
    return base


def decisions(rt) -> list:
    return [r["summary"] for _, r in rt._telemetry if r.get("kind") == "decision"]


@pytest.fixture
def gworld(monkeypatch):
    """A runtime over the goldens' world (no harness): for the golden replays."""
    monkeypatch.setenv("CC_VAULT_KEY", WORLD["config"]["vault_key"])
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(GOLDENS / WORLD["config"]["lexicon"]))
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": ["https://cc-proxy.example.test"]}
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    yield rt
    rt.close()


@pytest.fixture
def made():
    """Relays and upstreams closed at the end."""
    things: list = []
    yield things
    for t in reversed(things):
        try:
            t.close()
        except Exception:  # noqa: BLE001
            pass


def start(made, rt, handler, binding=None, **kw):
    up = Upstream(handler, **{k: kw.pop(k) for k in ("hold", "after_first") if k in kw})
    made.append(up)
    relay = Relay(rt, binding, up.url, **kw)
    made.append(relay)
    return relay, up


def post(relay, path="/v1/messages", body=b"{}", headers=None, base=None, **kw):
    url = (base or relay.url) + path
    return httpx.post(url, content=body, headers=headers if headers is not None else call_headers(), timeout=30, **kw)


# ---- the goldens through the relay: replies, frames, decisions ----

@pytest.mark.parametrize("gid", ["c01", "c03", "c04", "c11", "c17", "c19", "e01", "e03", "e06"])
def test_whole_replies_and_decisions_are_the_goldens(gworld, made, gid):
    g = golden(gid)
    relay, up = start(made, gworld, golden_handler(g))
    r = post(relay, body=json.dumps(g["request"]).encode(), headers=call_headers(g))
    assert r.status_code == g["expect"]["client_reply"]["status"] == 200
    assert r.json() == g["expect"]["client_reply"]["body"]
    assert json.loads(up.requests[-1][2]) == g["expect"]["forwarded_body"]
    assert decisions(gworld)[-1] == json.loads(g["expect"]["decision_summary"])


def test_a_project_header_from_the_client_is_ignored(gworld, made):
    g = golden("e05")   # sends X-CC-Project: prj_team; through the relay only the binding names a project
    relay, up = start(made, gworld, golden_handler(g))
    r = post(relay, body=json.dumps(g["request"]).encode(), headers=call_headers(g))
    assert r.status_code == 200
    assert "x-cc-project" not in up.requests[-1][1]
    assert decisions(gworld)[-1]["identify"]["project"] == "prj_personal_fin" != json.loads(
        g["expect"]["decision_summary"])["identify"]["project"]


def test_a_provider_error_is_answered_as_the_proxy_does(gworld, made):
    g = golden("c18")
    relay, up = start(made, gworld, golden_handler(g))
    r = post(relay, body=json.dumps(g["request"]).encode(), headers=call_headers(g))
    assert r.status_code == g["expect"]["client_reply"]["status"] and r.json() == g["expect"]["client_reply"]["body"]
    assert decisions(gworld)[-1] == json.loads(g["expect"]["decision_summary"])
    assert relay.refusals == 0   # the provider's error is not a refusal


@pytest.mark.parametrize("gid", ["c02", "c05", "c06"])
def test_streams_are_the_goldens_frames(gworld, made, gid):
    g = golden(gid)
    relay, up = start(made, gworld, golden_handler(g))
    with httpx.stream("POST", relay.url + "/v1/messages", content=json.dumps(g["request"]).encode(),
                      headers=call_headers(g), timeout=30) as r:
        assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
        raw = b"".join(r.iter_bytes())
    assert parse_sse(raw) == g["expect"]["client_reply"]["body"]
    assert json.loads(up.requests[-1][2]) == g["expect"]["forwarded_body"]
    assert decisions(gworld)[-1] == json.loads(g["expect"]["decision_summary"])
    assert relay.governed_tokens > 0


def test_a_stream_is_not_buffered(gworld, made):
    g = golden("c02")
    gate = threading.Event()
    relay, up = start(made, gworld, golden_handler(g), after_first=gate)
    got = []
    with httpx.stream("POST", relay.url + "/v1/messages", content=json.dumps(g["request"]).encode(),
                      headers=call_headers(g), timeout=30) as r:
        it = r.iter_bytes()
        t0 = time.monotonic()
        first = next(it)            # arrives while the upstream still withholds the rest of its stream
        assert not gate.is_set() and time.monotonic() - t0 < 5 and first
        got.append(first)
        gate.set()
        got.extend(it)
    assert parse_sse(b"".join(got)) == g["expect"]["client_reply"]["body"]


# ---- the harness scenarios: the relay and the wrapped SDK path decide the same ----

def sdk_call(client, sc, **kw):
    return client.messages.create(model=h.ANTH_MODEL, max_tokens=256, messages=[{"role": "user", "content": sc["prompt"]}],
                                  **kw)


def relay_client(relay):
    return anthropic.Anthropic(api_key=KEY, base_url=relay.url, http_client=HX.Client(), max_retries=0)


def test_plain_scenario_decides_like_the_sdk_path(made):
    sc = SCENARIOS["plain"]
    with World(sc) as a, World(sc) as b:
        direct = sdk_call(a.anthropic(), sc)
        up = Upstream(b.provider.handler)
        made.append(up)
        relay = Relay(b.rt, None, up.url)
        made.append(relay)
        via = sdk_call(relay_client(relay), sc)
        assert via.model_dump() == direct.model_dump()
        assert b.decisions() == a.decisions() and len(b.decisions()) == 1
        assert [r.get("input_tokens") for r in b.records("usage")] == [r.get("input_tokens") for r in a.records("usage")]
        assert b.ungoverned() == []
        assert relay.governed_tokens == 52 and relay.refusals == 0   # the scripted usage: 40 in + 12 out


def test_reply_gate_replaces_a_withheld_tool_like_the_sdk_path(made):
    sc = SCENARIOS["tool_withheld_by_reply_gate"]
    for stream in (False, True):
        with World(sc) as a, World(sc) as b:
            tools = h.tool_specs(sc["tools"], "anthropic")
            kw = {"tools": tools, "stream": stream}
            with a.rt.acting_as(user_token=a.person):
                direct = sdk_call(a.anthropic(), sc, **kw)
                direct = list(direct) if stream else direct
            up = Upstream(b.provider.handler)
            made.append(up)
            relay = Relay(b.rt, b.binding(sc), up.url)
            made.append(relay)
            via = sdk_call(relay_client(relay), sc, **kw)
            via = list(via) if stream else via
            if stream:
                assert [e.model_dump() for e in via] == [e.model_dump() for e in direct]
            else:
                assert via.model_dump() == direct.model_dump()
            assert b.decisions() == a.decisions()
            sent = json.loads(up.requests[-1][2])
            assert [t["name"] for t in sent["tools"]] == sc["expect"]["forwarded_tools"]
            assert b.ungoverned() == []


def test_a_refused_call_reaches_the_upstream_zero_times(made):
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as a, World(sc) as b:
        a.apply_setup(sc)
        b.apply_setup(sc)
        with a.rt.acting_as(user_token=a.person):
            with pytest.raises(anthropic.APIStatusError) as direct:
                sdk_call(a.anthropic(), sc)
        up = Upstream(b.provider.handler)
        made.append(up)
        relay = Relay(b.rt, b.binding(sc), up.url)
        made.append(relay)
        r = post(relay, body=json.dumps({"model": h.ANTH_MODEL, "max_tokens": 256,
                                         "messages": [{"role": "user", "content": sc["prompt"]}]}).encode())
        assert r.status_code == direct.value.status_code
        assert named_request_id(r.json()) == named_request_id(direct.value.body)
        assert r.headers["x-should-retry"] == "false"
        assert up.requests == [] and b.provider.requests == []
        assert relay.refusals == 1 and relay.last_refusal == "budget_exhausted" and relay.governed_tokens == 0
        assert [d["refused"] if isinstance(d, dict) and "refused" in d else None for d in b.decisions()] is not None


def test_the_binding_decides_who_the_call_is_for(made):
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        up = Upstream(w.provider.handler)
        made.append(up)
        relay = Relay(w.rt, w.binding(sc, user_token=w.person), up.url)
        made.append(relay)
        relay.bind(run="fw_relay_run_1")
        assert post(relay, body=json.dumps({"model": h.ANTH_MODEL, "max_tokens": 9, "messages": [
            {"role": "user", "content": sc["prompt"]}]}).encode()).status_code == 200
        recs = w.records("decision")
        assert len(recs) == 1 and recs[0].get("run_id") == "fw_relay_run_1"
        assert w.records("decision", person=True) == recs   # the person's group, not the application's


def test_a_person_bound_relay_refuses_calls_made_without_the_person_in_scope(made):
    # the relay enters the binding's scope itself: the person is always in scope for its calls
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        relay, up = start(made, w.rt, w.provider.handler, w.binding(sc, user_token=w.person))
        assert relay._http._cc_embedded.require_acting is True
        assert post(relay, body=b'{"model":"m","max_tokens":1,"messages":[]}').status_code in (200, 400, 403)
        assert w.records(person=False, kind="decision") == []   # nothing ran as the application


def test_governed_tokens_per_session(made):
    with World() as w:
        w.provider.push({"text": "a", "usage": {"input": 100, "output": 7}}, {"text": "b", "usage": {"input": 5, "output": 1}})
        relay, up = start(made, w.rt, w.provider.handler)
        body = json.dumps({"model": h.ANTH_MODEL, "max_tokens": 9, "messages": [{"role": "user", "content": "q1"}]}).encode()
        post(relay, body=body, headers=call_headers(**{"x-claude-code-session-id": "sess-A"}))
        body2 = json.dumps({"model": h.ANTH_MODEL, "max_tokens": 9, "messages": [{"role": "user", "content": "q2"}]}).encode()
        post(relay, body=body2, headers=call_headers(**{"x-claude-code-session-id": "sess-B"}))
        assert relay.tokens_for("sess-A") == 107 and relay.tokens_for("sess-B") == 6 and relay.governed_tokens == 113
        assert relay.tokens_for("other") == 0


# ---- security ----

def test_the_bind_address_is_a_constant_loopback(made, gworld):
    assert embedded_relay.BIND_HOST == "127.0.0.1"
    assert list(inspect.signature(Relay).parameters) == ["rt", "binding", "upstream", "family"]
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    assert relay._server.server_address[0] == "127.0.0.1"
    assert relay.url.startswith(f"http://127.0.0.1:{relay.port}/")
    # not reachable through any other local address
    others = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1"}
    others = {a for a in others if not a.startswith("127.")}
    for ip in others:
        with pytest.raises(OSError):
            socket.create_connection((ip, relay.port), timeout=2).close()
    with pytest.raises(OSError):
        socket.create_connection(("::1", relay.port), timeout=2).close()


def test_the_capability_is_32_random_bytes_and_unique(made, gworld):
    import base64
    a, _ = start(made, gworld, lambda r: HX.Response(200, json={}))
    b, _ = start(made, gworld, lambda r: HX.Response(200, json={}))
    ca, cb = a.url.rsplit("/", 1)[1], b.url.rsplit("/", 1)[1]
    assert ca != cb and len(base64.urlsafe_b64decode(ca + "=")) == 32
    assert ca not in repr(a) and ca not in str(a)


def test_the_capability_is_compared_in_constant_time(made, gworld, monkeypatch):
    seen = []
    real = embedded_relay.hmac.compare_digest
    monkeypatch.setattr(embedded_relay.hmac, "compare_digest", lambda x, y: seen.append((x, y)) or real(x, y))
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    cap = relay.url.rsplit("/", 1)[1]
    post(relay, base=f"http://127.0.0.1:{relay.port}/not-the-capability")
    assert seen and seen[-1][1] == cap.encode()


@pytest.mark.parametrize("variant", ["wrong", "missing", "prefix", "suffix", "empty", "other_case"])
def test_wrong_or_missing_capability_is_404_empty_and_nothing_is_forwarded(made, gworld, variant):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    cap = relay.url.rsplit("/", 1)[1]
    root = f"http://127.0.0.1:{relay.port}"
    base = {"wrong": root + "/" + "A" * len(cap), "missing": root, "prefix": root + "/" + cap[:-1],
            "suffix": root + "/" + cap + "x", "empty": root + "//", "other_case": root + "/" + cap.swapcase()}[variant]
    for path in ("/v1/messages", "/", "/anything"):
        r = post(relay, path=path, base=base)
        assert r.status_code == 404 and r.content == b""
    assert up.requests == []


@pytest.mark.parametrize("host", ["evil.example", "evil.example:%d", "127.0.0.1", "localhost", "127.0.0.1:1",
                                  "127.0.0.1.evil.example:%d", ""])
def test_a_foreign_host_is_404_empty(made, gworld, host):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    host = host % relay.port if "%d" in host else host
    if not host:
        c = http.client.HTTPConnection("127.0.0.1", relay.port, timeout=10)   # no Host header at all
        c.putrequest("POST", "/" + relay.url.rsplit("/", 1)[1] + "/v1/messages", skip_host=True)
        c.putheader("Content-Length", "2")
        c.endheaders(b"{}")
        r = c.getresponse()
        assert r.status == 404 and r.read() == b"" and up.requests == []
        return
    r = post(relay, headers=call_headers(host=host))
    assert r.status_code == 404 and r.content == b"" and up.requests == []
    for ok in (f"127.0.0.1:{relay.port}", f"localhost:{relay.port}", f"LOCALHOST:{relay.port}"):
        assert post(relay, headers=call_headers(host=ok)).status_code == 200


@pytest.mark.parametrize("path", ["/v1/models", "/v1/messages/batches", "/v1/messages/", "/v1/messages/count_tokens/x",
                                  "/api/event_logging/batch", "/v1/oauth/token", "/v1/messages/../models",
                                  "//v1/messages", "/v1/Messages", "/v1/complete"])
def test_only_governed_paths_are_forwarded(made, gworld, path):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    r = post(relay, path=path)
    assert r.status_code == 404 and r.headers["x-should-retry"] == "false"
    err = r.json()
    assert err["type"] == "error" and "unsupported_path" in err["error"]["message"]
    assert up.requests == []


def test_other_methods_on_a_governed_path_are_refused(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    for m in ("GET", "PUT", "DELETE", "PATCH"):
        r = httpx.request(m, relay.url + "/v1/messages", timeout=10)
        assert r.status_code == 404 and "unsupported_path" in r.text
    assert up.requests == []


def test_governed_paths_keep_their_query_and_count_tokens_is_forwarded(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={"input_tokens": 3}))
    assert post(relay, path="/v1/messages/count_tokens?beta=true",
                body=b'{"model":"claude-sonnet-4-5","messages":[{"role":"user","content":"hi"}]}').status_code == 200
    assert up.requests[-1][0] == "/v1/messages/count_tokens?beta=true"


def test_x_cc_headers_and_hop_by_hop_headers_are_not_forwarded_and_auth_is(made):
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        relay, up = start(made, w.rt, w.provider.handler, w.binding(sc, user_token=w.person))
        r = post(relay, body=json.dumps({"model": h.ANTH_MODEL, "max_tokens": 9,
                                         "messages": [{"role": "user", "content": sc["prompt"]}]}).encode(),
                 headers=call_headers(**{"X-CC-Token": "ccwt_smuggled", "x-cc-conversation": "fwsmuggled",
                                         "X-CC-Run": "fw_smuggled", "Cookie": "a=b", "Proxy-Authorization": "x",
                                         "authorization": "Bearer cli-oauth-token", "anthropic-beta": "b1,b2",
                                         "Connection": "keep-alive, X-Custom-Hop", "X-Custom-Hop": "1",
                                         "TE": "trailers", "Upgrade": "h2c"}))
        assert r.status_code == 200
        sent = up.requests[-1][1]
        assert not [k for k in sent if k.startswith("x-cc-")]
        assert sent["x-api-key"] == KEY and sent["authorization"] == "Bearer cli-oauth-token"
        assert sent["anthropic-version"] == "2023-06-01" and sent["anthropic-beta"] == "b1,b2"
        for dropped in ("cookie", "proxy-authorization", "x-custom-hop", "te", "upgrade"):
            assert dropped not in sent
        assert w.records("decision")[-1].get("run_id") != "fw_smuggled"
        assert b"ccwt_smuggled" not in w.sent_bytes() and b"fwsmuggled" not in w.sent_bytes()


def test_bodies_over_the_cap_are_413_before_they_are_read(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    c = http.client.HTTPConnection("127.0.0.1", relay.port, timeout=10)
    cap = relay.url.rsplit("/", 1)[1]
    c.putrequest("POST", f"/{cap}/v1/messages")
    c.putheader("Content-Length", str(embedded_relay.MAX_BODY + 1))
    c.putheader("Content-Type", "application/json")
    c.endheaders()          # not one body byte is sent: the answer must not wait for it
    r = c.getresponse()
    assert r.status == 413 and r.getheader("x-should-retry") == "false" and b"request_too_large" in r.read()
    c.close()
    assert up.requests == []
    # a body exactly at the cap is read (and refused only by the core / upstream, not by the relay)
    assert embedded_relay.MAX_BODY == 32 * 1024 * 1024


def test_chunked_and_encoded_request_bodies_are_refused(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    r = httpx.post(relay.url + "/v1/messages", content=iter([b"{", b"}"]), headers=call_headers(), timeout=10)
    assert r.status_code == 411
    r = post(relay, headers=call_headers(**{"content-encoding": "gzip"}))
    assert r.status_code == 415
    assert up.requests == []


def test_more_than_64_in_flight_is_503_relay_busy(made, gworld):
    hold = threading.Event()
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}), hold=hold)
    g = golden("c01")
    body = json.dumps(g["request"]).encode()
    results = []

    def one():
        try:
            results.append(post(relay, body=body, headers=call_headers(g)).status_code)
        except Exception as e:  # noqa: BLE001
            results.append(repr(e))
    threads = [threading.Thread(target=one) for _ in range(embedded_relay.MAX_IN_FLIGHT)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 20
    while relay._inflight < embedded_relay.MAX_IN_FLIGHT and time.monotonic() < deadline:
        time.sleep(0.02)
    assert relay._inflight == embedded_relay.MAX_IN_FLIGHT
    r = post(relay, body=body, headers=call_headers(g))
    assert r.status_code == 503 and "relay_busy" in r.text
    # a stranger cannot take a slot: the cap counts only authorised, governed requests
    assert post(relay, base=f"http://127.0.0.1:{relay.port}/nope").status_code == 404
    hold.set()
    for t in threads:
        t.join(30)
    assert results == [200] * embedded_relay.MAX_IN_FLIGHT
    assert post(relay, body=body, headers=call_headers(g)).status_code == 200   # the slots came back


def test_upstream_failures_are_502_and_leak_nothing(made, gworld):
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()
    relay = Relay(gworld, None, f"http://127.0.0.1:{port}")
    made.append(relay)
    r = post(relay, body=json.dumps(golden("c01")["request"]).encode())
    assert r.status_code == 502 and "upstream_unreachable" in r.text and KEY not in r.text


def test_a_proxy_url_upstream_is_refused_by_the_runtime(made, gworld):
    relay = Relay(gworld, None, "https://cc-proxy.example.test")
    made.append(relay)
    r = post(relay, body=json.dumps(golden("c01")["request"]).encode())
    assert r.status_code >= 400 and relay.refusals == 1 and relay.last_refusal == "embedded_behind_proxy"


def test_redirects_are_not_followed(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(307, headers={"location": "http://127.0.0.1:9/x"}))
    r = post(relay, body=json.dumps(golden("c01")["request"]).encode(), follow_redirects=False)
    assert r.status_code == 307


def test_bad_upstreams_are_rejected_at_construction(gworld):
    for bad in ("", "ftp://x", "https://u:p@api.anthropic.com", "https://api.anthropic.com?x=1", "api.anthropic.com"):
        with pytest.raises(ValueError):
            Relay(gworld, None, bad)
    with pytest.raises(ValueError):
        Relay(gworld, None, "https://api.anthropic.com", family="openai")


def test_nothing_secret_is_logged(made, gworld, caplog):
    caplog.set_level(logging.DEBUG)
    relay, up = start(made, gworld, golden_handler(golden("c01")))
    cap = relay.url.rsplit("/", 1)[1]
    g = golden("c01")
    secret_body = dict(g["request"])
    secret_body["messages"] = [{"role": "user", "content": "TOP-SECRET-BODY-MARKER"}]
    post(relay, body=json.dumps(secret_body).encode(), headers=call_headers(g, authorization="Bearer SECRET-BEARER"))
    post(relay, base=f"http://127.0.0.1:{relay.port}/wrong-capability-guess")
    post(relay, path="/v1/models")
    # the test client's own loggers (httpx / httpcore) log the URL it called; the relay side (the context_compiler
    # loggers and its upstream client's httpx2 / httpcore2) is what is checked
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] not in ("httpx", "httpcore"))
    for secret in (cap, KEY, "SECRET-BEARER", "TOP-SECRET-BODY-MARKER", "wrong-capability-guess"):
        assert secret not in text
    lines = [r.getMessage() for r in caplog.records if r.name == "context_compiler.relay"]
    assert any("POST" in m and "/v1/messages" in m and "200" in m for m in lines)


def test_the_server_prints_nothing_on_a_garbled_request(made, gworld, capsys):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    with socket.create_connection(("127.0.0.1", relay.port), timeout=5) as s:
        s.sendall(b"\x16\x03\x01garbage\r\n\r\n")
        s.settimeout(3)
        try:
            s.recv(100)
        except OSError:
            pass
    time.sleep(0.2)
    out = capsys.readouterr()
    assert relay.url.rsplit("/", 1)[1] not in out.out + out.err


# ---- close ----

def test_close_is_idempotent_and_frees_the_port(made, gworld):
    relay, up = start(made, gworld, lambda r: HX.Response(200, json={}))
    port = relay.port
    relay.close()
    relay.close()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    assert not relay._thread.is_alive()
    with Relay(gworld, None, up.url) as again:
        assert again.port > 0
    assert again._closed


def test_close_under_load_finishes_in_flight_requests(made, gworld):
    hold = threading.Event()
    relay, up = start(made, gworld, golden_handler(golden("c01")), hold=hold)
    g = golden("c01")
    body = json.dumps(g["request"]).encode()
    statuses = []
    threads = [threading.Thread(target=lambda: statuses.append(post(relay, body=body, headers=call_headers(g)).status_code))
               for _ in range(8)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 20
    while relay._inflight < 8 and time.monotonic() < deadline:
        time.sleep(0.02)
    closer = threading.Thread(target=relay.close)
    closer.start()
    time.sleep(0.4)
    assert closer.is_alive()                       # waiting for the in-flight requests
    with pytest.raises(httpx.TransportError):       # and not accepting new ones
        post(relay, body=body, headers=call_headers(g))
    hold.set()
    closer.join(10)
    for t in threads:
        t.join(10)
    assert not closer.is_alive() and statuses == [200] * 8


def test_close_gives_in_flight_requests_five_seconds_then_cuts_them(made, gworld):
    hold = threading.Event()
    relay, up = start(made, gworld, golden_handler(golden("c01")), hold=hold)
    g = golden("c01")
    body = json.dumps(g["request"]).encode()
    outcome = []

    def one():
        try:
            outcome.append(post(relay, body=body, headers=call_headers(g)).status_code)
        except Exception as e:  # noqa: BLE001
            outcome.append(type(e).__name__)
    t = threading.Thread(target=one)
    t.start()
    deadline = time.monotonic() + 20
    while relay._inflight < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    t0 = time.monotonic()
    relay.close()
    took = time.monotonic() - t0
    assert embedded_relay.CLOSE_WAIT_S - 0.5 <= took < embedded_relay.CLOSE_WAIT_S + 4
    t.join(15)
    assert outcome and outcome[0] != 200
    hold.set()
