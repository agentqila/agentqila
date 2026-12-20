"""The scaling harness's own parts, without Postgres: the round-robin balancer, the fault relay, the fake provider,
the load generator and the report schema example."""
from __future__ import annotations

import asyncio
import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from . import _http1, fake_provider, loadgen, report
from .fault_relay import FaultRelay
from .rr_balancer import RRBalancer


# ── upstreams for the balancer ───────────────────────────────────────────────────────────────────────────────────

def _upstream(name: str, protocol: str = "HTTP/1.0", mode: str = "length"):
    seen: list = []

    class H(BaseHTTPRequestHandler):
        protocol_version = protocol

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, [(k, v) for k, v in self.headers.items()], raw))
            self._reply(json.dumps({"from": name, "len": len(raw)}).encode())

        def do_GET(self):
            seen.append((self.path, [(k, v) for k, v in self.headers.items()], b""))
            self._reply(json.dumps({"from": name}).encode())

        def _reply(self, out):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Up", name)
            if mode == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for piece in (out[:5], out[5:]):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                    self.wfile.flush()
                    time.sleep(0.02)
                self.wfile.write(b"0\r\n\r\n")
            elif mode == "close":
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(out)
                self.close_connection = True
            else:
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


@pytest.fixture
def three():
    made = [_upstream(n) for n in ("a", "b", "c")]
    bal = RRBalancer([(n, "127.0.0.1", s.server_address[1]) for n, (s, _) in zip("abc", made)]).start()
    yield bal, made
    bal.stop()
    for s, _ in made:
        s.shutdown()


def _req(port, method="POST", path="/v1/messages", body=b"{}", headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, body=body if method == "POST" else None, headers=headers or {})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


def test_the_balancer_goes_round_robin_per_request_and_names_the_replica(three):
    bal, made = three
    got = [_req(bal.port)[1]["x-scale-replica"] for _ in range(6)]
    assert got == ["a", "b", "c", "a", "b", "c"]
    assert bal.counts() == {"a": 2, "b": 2, "c": 2}


def test_the_balancer_passes_headers_and_body_unchanged(three):
    bal, made = three
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 70000}]}).encode()
    status, h, out = _req(bal.port, body=body, headers={"x-api-key": "ccwt_secret", "x-scale-req": "r00-00001",
                                                        "X-Mixed-Case": "Kept", "Content-Type": "application/json"})
    assert status == 200 and json.loads(out) == {"from": "a", "len": len(body)}
    assert h["X-Up"] == "a"  # the upstream's own headers come back
    path, headers, raw = made[0][1][0]
    names = {k.lower(): v for k, v in headers}
    assert raw == body and path == "/v1/messages"
    assert names["x-api-key"] == "ccwt_secret" and names["x-scale-req"] == "r00-00001"
    assert names["x-mixed-case"] == "Kept"


def test_a_pin_sends_the_request_to_the_named_or_numbered_upstream(three):
    bal, made = three
    assert _req(bal.port, headers={"x-scale-pin": "2"})[1]["x-scale-replica"] == "c"
    assert _req(bal.port, headers={"x-scale-pin": "b"})[1]["x-scale-replica"] == "b"
    assert _req(bal.port)[1]["x-scale-replica"] == "a"  # pins do not move the rotation
    assert _req(bal.port, headers={"x-scale-pin": "9"})[0] == 502
    assert bal.pinned == 2 and bal.unknown_pins == 1


@pytest.mark.parametrize("mode,protocol", [("chunked", "HTTP/1.1"), ("close", "HTTP/1.1"), ("length", "HTTP/1.1")])
def test_streamed_and_close_delimited_replies_pass_whole(mode, protocol):
    srv, _ = _upstream("s", protocol, mode)
    bal = RRBalancer([("s", "127.0.0.1", srv.server_address[1])]).start()
    try:
        for _ in range(2):
            status, h, out = _req(bal.port)
            assert status == 200 and json.loads(out)["from"] == "s" and h["x-scale-replica"] == "s"
    finally:
        bal.stop()
        srv.shutdown()


def test_a_keep_alive_client_sends_several_requests_on_one_connection(three):
    bal, _ = three
    srv, _ = _upstream("k", "HTTP/1.1", "length")
    b2 = RRBalancer([("k", "127.0.0.1", srv.server_address[1])]).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", b2.port, timeout=10)
        for _ in range(3):
            c.request("GET", "/x")
            r = c.getresponse()
            assert r.status == 200 and json.loads(r.read())["from"] == "k"
        c.close()
        assert b2.counts() == {"k": 3}
    finally:
        b2.stop()
        srv.shutdown()


def test_an_unreachable_upstream_answers_502_and_is_counted():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    bal = RRBalancer([("dead", "127.0.0.1", dead)], connect_timeout=1).start()
    try:
        status, h, _ = _req(bal.port)
        assert status == 502 and h["x-scale-replica"] == "dead" and bal.upstreams[0].errors == 1
    finally:
        bal.stop()


def test_the_balancer_can_skip_upstreams_that_are_not_ready():
    class R(BaseHTTPRequestHandler):
        ok = True

        def do_GET(self):
            out = b"{}"
            self.send_response(200 if R.ok or self.path != "/__cc_ready" else 503)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass
    a, _ = _upstream("a")
    b = ThreadingHTTPServer(("127.0.0.1", 0), R)
    threading.Thread(target=b.serve_forever, daemon=True).start()
    bal = RRBalancer([("a", "127.0.0.1", a.server_address[1]), ("b", "127.0.0.1", b.server_address[1])],
                     ready_path="/__cc_ready").start()
    try:
        R.ok = False
        time.sleep(0.4)
        assert {_req(bal.port, "GET", "/x")[1]["x-scale-replica"] for _ in range(4)} == {"a"}
    finally:
        bal.stop()
        a.shutdown()
        b.shutdown()


def test_dechunk_and_keep_alive_rules():
    assert _http1.dechunk(b"5\r\nhello\r\n1;ext=1\r\n!\r\n0\r\n\r\n") == b"hello!"
    req = _http1.Head("GET / HTTP/1.1", [], b"")
    assert _http1.keep_alive(req, _http1.Head("HTTP/1.1 200 OK", [], b""), "length")
    assert not _http1.keep_alive(req, _http1.Head("HTTP/1.0 200 OK", [], b""), "length")
    assert _http1.keep_alive(req, _http1.Head("HTTP/1.0 200 OK", [("Connection", "keep-alive")], b""), "length")
    assert not _http1.keep_alive(req, _http1.Head("HTTP/1.1 200 OK", [], b""), "close")


# ── the fault relay ──────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def echo():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=_echo, args=(c,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    yield srv.getsockname()[1]
    stop.set()
    srv.close()


def _echo(c):
    try:
        while True:
            d = c.recv(4096)
            if not d:
                return
            c.sendall(d)
    except OSError:
        pass
    finally:
        c.close()


def _roundtrip(port, data=b"ping", timeout=2.0):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.sendall(data)
    return s, s.recv(64)


def test_the_relay_relays_cuts_and_restores(echo):
    relay = FaultRelay("127.0.0.1", echo)
    try:
        s, got = _roundtrip(relay.port)
        assert got == b"ping"
        relay.cut()
        assert relay.is_cut and relay.cut_at is not None
        try:  # the open connection is reset or closed
            s.sendall(b"again")
            assert s.recv(64) == b""
        except OSError:
            pass
        s.close()
        n = socket.create_connection(("127.0.0.1", relay.port), timeout=2)
        try:  # a new connection is accepted and closed at once, never relayed
            n.sendall(b"x")
            assert n.recv(64) == b""
        except OSError:
            pass
        n.close()
        relay.restore()
        s2, got = _roundtrip(relay.port, b"back")
        assert got == b"back" and not relay.is_cut
        s2.close()
        assert [e[0] for e in relay.events] == ["cut", "restore"] and relay.restored_at > relay.cut_at
    finally:
        relay.close()


def test_cut_for_times_the_outage(echo):
    relay = FaultRelay("127.0.0.1", echo)
    try:
        cut, restored = relay.cut_for(0.2)
        assert 0.19 <= restored - cut < 1.0
    finally:
        relay.close()


def test_the_relay_rewrites_url_and_key_value_dsns(echo):
    from psycopg.conninfo import conninfo_to_dict
    relay = FaultRelay.for_dsn(f"postgresql://u:pw@127.0.0.1:{echo}/scratch?application_name=x")
    try:
        assert relay.target == ("127.0.0.1", echo)
        for dsn in (f"postgresql://u:pw@localhost:{echo}/scratch", f"host=localhost port={echo} user=u password=pw "
                                                                   "dbname=scratch"):
            d = conninfo_to_dict(relay.dsn(dsn))
            assert (d["host"], d["port"], d["dbname"], d["user"], d["password"]) == (
                "127.0.0.1", str(relay.port), "scratch", "u", "pw")
    finally:
        relay.close()


# ── the fake provider ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def provider():
    p = fake_provider.FakeProvider().start()
    yield p
    p.stop()


def _post_provider(p, body: dict, headers=None):
    raw = json.dumps(body).encode()
    c = http.client.HTTPConnection("127.0.0.1", p.port, timeout=10)
    t0 = time.perf_counter()
    try:
        c.request("POST", "/v1/messages", body=raw, headers={"Content-Type": "application/json", **(headers or {})})
        r = c.getresponse()
        return r.status, r.getheader("Content-Type"), r.read(), time.perf_counter() - t0, raw
    finally:
        c.close()


def test_the_provider_answers_with_a_fixed_usage_and_records_the_body_by_request_id(provider):
    import hashlib
    body = {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "hi"}]}
    status, ctype, out, took, raw = _post_provider(provider, body, {"x-scale-req": "r01-00002"})
    reply = json.loads(out)
    assert status == 200 and ctype == "application/json" and took >= 0.05
    assert reply["usage"] == fake_provider.USAGE and reply["model"] == "claude-opus-5-5"
    rec = provider.get("r01-00002")
    assert rec.keyed_by == "header" and rec.digest == hashlib.sha256(raw).hexdigest() and rec.length == len(raw)
    assert 0.05 <= rec.provider_s < 1.0 and not rec.stream


def test_the_provider_streams_well_formed_events(provider):
    body = {"model": "claude-sonnet-4-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    status, ctype, out, _, _ = _post_provider(provider, body, {"x-scale-req": "s1"})
    events = [ln[7:] for ln in out.decode().splitlines() if ln.startswith("event: ")]
    data = [json.loads(ln[6:]) for ln in out.decode().splitlines() if ln.startswith("data: ")]
    assert status == 200 and ctype == "text/event-stream"
    assert events[0] == "message_start" and events[-1] == "message_stop" and len(events) == len(data)
    assert data[0]["message"]["usage"]["input_tokens"] == fake_provider.USAGE["input_tokens"]
    assert data[-2]["usage"]["output_tokens"] == fake_provider.USAGE["output_tokens"]
    assert provider.get("s1").stream


def test_the_provider_falls_back_to_the_marker_then_to_unkeyed(provider):
    _post_provider(provider, {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "see [scale-req:r09-00042] here"}]}]})
    _post_provider(provider, {"messages": [{"role": "user", "content": "nothing"}]})
    assert provider.get("r09-00042").keyed_by == "marker"
    assert provider.unkeyed == 1 and provider.get("unkeyed-1").keyed_by == "none"
    _post_provider(provider, {"messages": []}, {"x-scale-req": "r09-00042"})
    assert provider.duplicates == 1


def test_a_probe_skips_the_latency(provider):
    _, _, _, took, _ = _post_provider(provider, {"messages": []}, {"x-scale-req": "p", "x-scale-probe": "1"})
    assert provider.get("p").provider_s < 0.04


# ── the load generator ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def plan():
    return loadgen.plan_corpus(20261025)


def test_the_corpus_is_3000_requests_over_40_lanes_of_8_to_30_turn_conversations(plan):
    reqs = list(plan.requests())
    assert len(reqs) == plan.total == 3000 and len(plan.lanes) == 40
    assert len({r.id for r in reqs}) == 3000
    for items in plan.lanes:
        for it in items:
            if isinstance(it, loadgen.ConvSpec):
                assert 8 <= it.turns <= 30
    s = plan.summary()
    assert set(s["by_kind"]) == set(loadgen.KINDS) | set(loadgen.REFUSALS)
    assert s["by_kind"]["revoked"] + s["by_kind"]["unknown"] <= loadgen.CREDENTIAL_FAILURES_MAX
    assert s["streamed"] > 0 and s["conversations"] >= 120


def test_the_corpus_is_a_function_of_its_seed(plan):
    assert loadgen.digest(plan) == loadgen.digest(loadgen.plan_corpus(20261025))
    assert loadgen.digest(plan) != loadgen.digest(loadgen.plan_corpus(20261026))


def test_each_turn_resends_the_previous_history_and_streams_where_planned(plan):
    convs: dict = {}
    for r in plan.iter_lane(3):
        if not r.refusal:
            convs.setdefault(r.conv, []).append(r)
    assert convs
    for turns in convs.values():
        bodies = [json.loads(t.body) for t in turns]
        for a, b in zip(bodies, bodies[1:]):
            assert b["messages"][:len(a["messages"])] == a["messages"]
        sess = {t.headers[loadgen.SESSION_HEADER] for t in turns}
        assert len(sess) == 1
        for t, b in zip(turns, bodies):
            assert (b.get("stream") is True) == t.stream and t.headers[loadgen.REQ_HEADER] == t.id


def test_the_kinds_carry_what_they_test(plan):
    seen = {}
    for r in plan.requests():
        seen.setdefault(r.kind, r)
    tools = json.loads(seen["tools"].body)
    names = [t["name"] for t in tools["tools"]]
    ws = loadgen.workspace_of(seen["tools"].identity)
    assert set(loadgen.tool_names(ws)) <= set(names)
    forced = json.loads(seen["forced_withheld"].body)
    assert forced["tool_choice"]["name"] == loadgen.tool_names(loadgen.workspace_of(seen["forced_withheld"]
                                                                                    .identity))[2]
    assert seen["foreign_project"].headers["x-cc-project"] == "@foreign"
    assert seen["revoked"].identity == "revoked" and seen["unknown"].identity == "unknown"
    big = max((r for r in plan.iter_lane(0) if r.kind == "oversized"), key=lambda r: len(r.body), default=None)
    if big is not None:
        assert len(big.body) > 40 * 1024
    pii = next(r for r in plan.requests() if r.kind == "pii")
    assert b"@example" in pii.body


def test_the_corpus_refuses_more_credential_failures_than_the_limiter_allows():
    with pytest.raises(ValueError):
        loadgen.plan_corpus(1, refusals={"revoked": 10, "unknown": 10})


def test_reason_codes_are_read_from_every_refusal_shape():
    r = loadgen.reason_of
    assert r(200, b"{}") == ""
    assert r(401, json.dumps({"type": "error", "error": {"type": "authentication_error",
                                                         "message": "AgentQila: token_revoked"}}).encode()) \
        == "token_revoked"
    assert r(429, json.dumps({"error": {"message": "x", "type": "rate_limit_error",
                                        "code": "workspace_quota"}}).encode()) == "workspace_quota"
    assert r(400, json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                                         "message": "Workspace Finance is over its budget"}})
             .encode()) == "budget_exhausted"
    assert r(502, b"upstream unreachable") == "502:unparsed"


def test_the_client_times_requests_and_the_driver_counts_in_flight(provider):
    reqs = [loadgen.single(f"t-{i}", "w1_u1", f"hello {i}") for i in range(6)]
    drv = asyncio.run(loadgen.open_loop(lambda i: reqs[i] if i < len(reqs) else None, "127.0.0.1", provider.port,
                                        lambda _r: {"x-api-key": "k"}, rate=200, duration_s=0.03))
    assert [r.status for r in drv.results] == [200] * 6
    assert drv.in_flight_max >= 2 and drv.in_flight == 0
    for r in drv.results:
        assert r.ttfb >= provider.get(r.id).provider_s and r.total >= r.ttfb


def test_lanes_are_paced_and_sequential(provider):
    small = loadgen.plan_corpus(5, total=40, lanes=4, turns=(8, 10), refusals={})
    t0 = time.perf_counter()
    drv = asyncio.run(loadgen.run_lanes(small, "127.0.0.1", provider.port, lambda _r: {}, rate=100))
    took = time.perf_counter() - t0
    assert len(drv.results) == 40 and all(r.status == 200 for r in drv.results)
    assert took >= 0.38  # 40 starts at most 100/s
    by_lane: dict = {}
    for r in sorted(drv.results, key=lambda r: r.sent):
        by_lane.setdefault(r.lane, []).append(r)
    for rows in by_lane.values():  # within a lane a request starts after the previous one finished
        for a, b in zip(rows, rows[1:]):
            assert b.sent >= a.sent + a.total - 1e-3


def test_percentile_is_nearest_rank():
    assert loadgen.percentile([], 95) is None
    assert loadgen.percentile([5.0], 95) == 5.0
    assert loadgen.percentile(list(range(1, 101)), 95) == 95
    assert loadgen.percentile(list(range(1, 101)), 50) == 50


# ── the report ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_committed_example_has_the_report_schema():
    committed = json.loads(report.EXAMPLE.read_text(encoding="utf-8"))
    assert report.shape(committed) == report.shape(report.example().as_dict())
    assert committed["schema"] == report.SCHEMA and "example only" in committed["notes"]


def test_the_report_prints_every_gate_and_fails_on_one(tmp_path):
    r = report.Report(k=3, seed=1)
    r.add(report.Gate("G1", "a", 1.0, "100 %", True, "m"))
    r.add(report.Gate("G6", "b", 700, "<= 640", False, "m"))
    lines = r.lines()
    assert any("[PASS] G1" in ln for ln in lines) and any("[FAIL] G6" in ln for ln in lines)
    assert lines[-1].startswith("FAIL") and not r.passed
    out = json.loads(r.write(tmp_path / "scale-report.json").read_text())
    assert out["passed"] is False and [g["gate"] for g in out["gates"]] == ["G1", "G6"]
