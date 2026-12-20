"""Network hardening of the eval judge and HTTP target: no redirects, no metadata/link-local, capped replies, a total
time budget. Local fake servers only."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from context_compiler import eval_judge as ej
from context_compiler import eval_net
from context_compiler import eval_runner as er
from test_eval_judge import Fake, ON, RUBRIC


class Redirector:
    def __init__(self, target_url):
        self.hits = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                outer.hits += 1
                self.rfile.read(int(self.headers.get("content-length", 0)))
                self.send_response(302)
                self.send_header("location", target_url)
                self.send_header("content-length", "0")
                self.end_headers()

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Big:
    def __init__(self, n):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                body = b"x" * n
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


POL = ej.JudgePolicy(ON, "standard", {})


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest", "http://169.254.1.1", "http://[fe80::1]/x",
                                 "http://metadata.google.internal/", "file:///etc/passwd", "ftp://example.com/",
                                 "http://user:pw@127.0.0.1/", "http://[::ffff:169.254.169.254]/", "http:///nohost"])
def test_judge_and_target_refuse_unsafe_urls(url):
    with pytest.raises(ValueError):
        ej.HttpJudge(api="openai", base_url=url, model="m", policy=POL)
    with pytest.raises(ValueError):
        er.HttpTarget(url)


def test_loopback_and_private_are_allowed():
    ej.HttpJudge(api="openai", base_url="http://127.0.0.1:8760", model="m", policy=POL)
    er.HttpTarget("http://localhost:9000/x")
    eval_net.check_url("http://10.1.2.3/")


def test_a_redirect_is_not_followed_and_the_key_is_not_forwarded():
    sink = Fake()
    red = Redirector(sink.url + "/v1/chat/completions")
    try:
        j = ej.HttpJudge(api="openai", base_url=red.url, model="m", policy=POL, api_key_env="K", environ={"K": "sekret"},
                         sleep=lambda s: None)
        r = j.score(RUBRIC, input="q", output="a", expected="a")
        assert r.error == "http_302" and r.raw == ""
        assert red.hits == 1 and sink.requests == [], "the redirect target must never be contacted"
        t = er.HttpTarget(red.url)
        with pytest.raises(urllib_error()):
            t({"item_id": "a", "input": "q"})
        assert sink.requests == []
    finally:
        red.close()
        sink.close()


def urllib_error():
    import urllib.error
    return urllib.error.HTTPError


def test_an_oversize_reply_is_cut_off_as_an_error():
    big = Big(2 * 1024 * 1024)
    try:
        r = ej.HttpJudge(api="openai", base_url=big.url, model="m", policy=POL, sleep=lambda s: None).score(
            RUBRIC, input="q", output="a", expected="a")
        assert r.error == "reply_too_large" and r.raw == ""
        with pytest.raises(eval_net.NetError):
            er.HttpTarget(big.url)({"item_id": "a", "input": "q"})
    finally:
        big.close()


def test_a_reply_just_under_the_cap_is_read():
    f = Fake()
    f.ok = lambda: {"choices": [{"message": {"content": "y" * 900_000}}], "usage": {}}
    try:
        r = ej.HttpJudge(api="openai", base_url=f.url, model="m", policy=POL, sleep=lambda s: None).score(
            RUBRIC, input="q", output="a", expected="a")
        assert r.error is None and len(r.raw) == 900_000
    finally:
        f.close()


def test_total_time_budget_bounds_the_retries():
    f = Fake([(500, {})] * 5)
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s + 30  # each failed attempt "took" 30 s on top of the backoff

    try:
        j = ej.HttpJudge(api="openai", base_url=f.url, model="m", policy=POL, sleep=sleep, clock=lambda: now[0],
                         item_budget_s=60.0)
        r = j.score(RUBRIC, input="q", output="a", expected="a")
        assert r.error in ("time_budget", "http_500")
        assert len(f.requests) < ej.MAX_ATTEMPTS and sum(sleeps) < 60
    finally:
        f.close()


# --- review round 2: address spellings, DNS pinning, shared mode, total time ----------------------------------------

@pytest.mark.parametrize("host", ["2852039166", "0xa9fea9fe", "0251.0376.0251.0376", "169.254.43518", "100.100.100.200",
                                  "100.64.0.1", "[fd00:ec2::254]", "[::ffff:a9fe:a9fe]", "0.0.0.0", "[::]"])
def test_every_spelling_of_a_metadata_or_shared_address_is_refused(host):
    with pytest.raises(eval_net.NetRefused):
        eval_net.check_url(f"http://{host}/")
    with pytest.raises(ValueError):
        ej.HttpJudge(api="openai", base_url=f"http://{host}", model="m", policy=POL)


def test_a_name_with_a_safe_then_a_metadata_address_is_refused_and_never_connected(monkeypatch):
    import socket as _s
    connects = []
    real = _s.create_connection
    monkeypatch.setattr(_s, "create_connection", lambda *a, **k: connects.append(a) or real(*a, **k))
    monkeypatch.setattr(_s, "getaddrinfo", lambda host, port, *a, **k: [
        (_s.AF_INET, _s.SOCK_STREAM, 6, "", ("93.184.216.34", port)), (_s.AF_INET, _s.SOCK_STREAM, 6, "", ("169.254.169.254", port))])
    import urllib.request
    with pytest.raises(eval_net.NetRefused):
        eval_net.fetch(urllib.request.Request("http://rebind.example/x", data=b"{}"), 5)
    assert connects == [], "no connection may be opened when any resolved address is refused"


def test_the_connection_goes_to_the_checked_address_and_keeps_the_hostname_in_host(monkeypatch):
    import socket as _s
    f = Fake()
    try:
        monkeypatch.setattr(_s, "getaddrinfo", lambda host, port, *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
        import urllib.request
        port = f.srv.server_port
        body = eval_net.fetch(urllib.request.Request(f"http://judge.internal.example:{port}/v1/chat/completions", data=b"{}",
                                                      headers={"content-type": "application/json"}, method="POST"), 5)
        assert json.loads(body)["choices"]
        assert f.requests[0]["headers"]["host"] == f"judge.internal.example:{port}"
    finally:
        f.close()


def test_a_second_lookup_is_never_made(monkeypatch):
    import socket as _s
    calls = []
    monkeypatch.setattr(_s, "getaddrinfo", lambda host, port, *a, **k: calls.append(host) or [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    f = Fake()
    try:
        import urllib.request
        eval_net.fetch(urllib.request.Request(f"http://x.example:{f.srv.server_port}/", data=b"{}", method="POST"), 5, local_ok=True)
        # check_url resolves once to vet the name and the connection step once more is NOT allowed to use the resolver
        assert calls.count("x.example") == 1 and f.requests
    finally:
        f.close()


def test_loopback_and_private_are_refused_in_shared_mode_unless_opted_in(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.delenv("CC_EVAL_ALLOW_PRIVATE_URLS", raising=False)
    for url in ("http://127.0.0.1:8760", "http://localhost:9", "http://10.0.0.5/", "http://192.168.1.1/", "http://[::1]/"):
        with pytest.raises(eval_net.NetRefused):
            eval_net.check_url(url)
        with pytest.raises(ValueError):
            er.HttpTarget(url)
    eval_net.check_url("http://93.184.216.34/")  # a public literal is fine
    monkeypatch.setenv("CC_EVAL_ALLOW_PRIVATE_URLS", "1")
    eval_net.check_url("http://127.0.0.1:8760")


def test_a_slow_drip_reply_cannot_outlast_the_total_budget_for_judge_or_target():
    import time

    class Drip(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(200)
            self.send_header("content-length", "100")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.3)
            except OSError:
                pass

    srv = HTTPServer(("127.0.0.1", 0), Drip)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    try:
        t0 = time.monotonic()
        with pytest.raises(eval_net.NetError) as e:
            er.HttpTarget(url, timeout=1.0)({"item_id": "a", "input": "q"})
        assert e.value.code == "time_budget" and time.monotonic() - t0 < 4
        t0 = time.monotonic()
        r = ej.HttpJudge(api="openai", base_url=url, model="m", policy=POL, timeout=1.0, item_budget_s=1.5,
                         sleep=lambda s: None).score(RUBRIC, input="q", output="a", expected="a")
        assert r.error in ("time_budget", "bad_json") and time.monotonic() - t0 < 5
    finally:
        srv.shutdown()
        srv.server_close()
