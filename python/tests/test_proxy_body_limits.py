"""Proxy hardening Task 3 (plan D4, D9, H2, H3): body-size cap (413), body-read deadline (408), bounded admission
(503 `proxy_busy`), and /__cc_status `timeouts`."""
import http.client
import importlib.util
import io
import json
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from context_compiler import ingress

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_body_limits_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _msg(**headers):
    m = http.client.HTTPMessage()
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    return m


class _NoRead:
    def read(self, *a):
        raise AssertionError("body read")

    readline = read1 = read


# ── public errors (D9) ──

def test_public_error_matches_the_rust_table_and_the_fallback(monkeypatch):
    for kind, (status, code, message) in ingress._FALLBACK_ERRORS.items():
        assert ingress.public_error(kind) == (status, code, message)
    assert ingress.public_error("nope")[1] == "internal_error"
    monkeypatch.setattr(ingress, "_core_mod", None)  # an old _core without the binding
    assert ingress.public_error("proxy_busy") == (503, "proxy_busy", "The proxy is busy. Retry shortly.")


def test_error_response_shape():
    status, headers, payload = ingress.error_response("proxy_busy", "rid1", retry_after=1)
    h = dict(headers)
    assert status == 503 and h["x-cc-request-id"] == "rid1" and h["Retry-After"] == "1"
    assert json.loads(payload) == {"error": {"type": "proxy_error", "code": "proxy_busy",
                                             "message": "The proxy is busy. Retry shortly.", "request_id": "rid1"}}


# ── the body reader ──

def test_content_length_over_the_cap_is_413_before_any_read():
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Content_Length="1001"), _NoRead(), limit=1000)
    assert (e.value.status, e.value.code) == (413, "body_too_large")


def test_chunked_body_is_cut_at_the_cap():
    raw = b"200\r\n" + b"a" * 0x200 + b"\r\n" + b"200\r\n" + b"b" * 0x200 + b"\r\n0\r\n\r\n"
    rf = io.BytesIO(raw)
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Transfer_Encoding="chunked"), rf, limit=0x300)
    assert e.value.code == "body_too_large"
    assert rf.tell() < len(raw)  # cut, the second chunk never read
    assert ingress.read_body(_msg(Transfer_Encoding="chunked"), io.BytesIO(raw), limit=0x400) == \
        b"a" * 0x200 + b"b" * 0x200


def test_malformed_bodies_keep_their_statuses():
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Transfer_Encoding="gzip"), io.BytesIO(b""))
    assert e.value.status == 411 and e.value.code is None
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Content_Length="x"), io.BytesIO(b""))
    assert e.value.status == 400


def test_stalled_body_is_408_after_the_total_deadline_and_the_timeout_is_restored():
    srv, cli = socket.socketpair()
    try:
        srv.settimeout(None)
        stop = threading.Event()

        def trickle():  # 10 bytes every 0.3 s: each recv is quick, the total is not
            for _ in range(20):
                if stop.is_set():
                    return
                try:
                    cli.sendall(b"x" * 10)
                except OSError:
                    return
                time.sleep(0.3)

        threading.Thread(target=trickle, daemon=True).start()
        t0 = time.monotonic()
        with pytest.raises(ingress.BodyError) as e:
            ingress.read_body(_msg(Content_Length="200"), srv.makefile("rb"), timeout=1.0, sock=srv)
        took = time.monotonic() - t0
        stop.set()
        assert (e.value.status, e.value.code) == (408, "body_timeout")
        assert 0.9 <= took < 2.0  # total deadline, not per recv
        assert srv.gettimeout() is None  # the connection's own timeout restored
    finally:
        srv.close()
        cli.close()


def test_body_within_the_deadline_is_read():
    srv, cli = socket.socketpair()
    try:
        cli.sendall(b"hello")
        assert ingress.read_body(_msg(Content_Length="5"), srv.makefile("rb"), timeout=1.0, sock=srv) == b"hello"
    finally:
        srv.close()
        cli.close()


def test_effective_limit_is_the_stricter():
    assert ingress.effective_limit(4, 10) == 4
    assert ingress.effective_limit(None, 10) == 10
    assert ingress.effective_limit(40, 10) == 10
    assert ingress.effective_limit(None, None) is None


# ── configuration ──

def test_env_parsing(caplog):
    lim = ingress.Limits.from_env({})
    assert (lim.max_body, lim.body_read_timeout, lim.max_inflight) == (32 * 1024 * 1024, 30.0, 256)
    lim = ingress.Limits.from_env({"CC_PROXY_MAX_BODY": "102400", "CC_PROXY_BODY_READ_TIMEOUT": "2",
                                   "CC_PROXY_MAX_INFLIGHT": "2"})
    assert (lim.max_body, lim.body_read_timeout, lim.max_inflight) == (102400, 2.0, 2)
    assert ingress.Limits.from_env({"CC_PROXY_BODY_READ_TIMEOUT": "inf"}).body_read_timeout is None
    assert ingress.Limits.from_env({"CC_PROXY_BODY_READ_TIMEOUT": "off"}).body_read_timeout is None
    with caplog.at_level(logging.WARNING, logger="cc_proxy.ingress"):
        bad = ingress.Limits.from_env({"CC_PROXY_MAX_BODY": "0", "CC_PROXY_BODY_READ_TIMEOUT": "-1",
                                       "CC_PROXY_MAX_INFLIGHT": "off"})
    assert (bad.max_body, bad.body_read_timeout, bad.max_inflight) == (32 * 1024 * 1024, 30.0, 256)  # 0 is invalid
    assert len(caplog.records) == 3
    assert ingress.Limits.from_env({"CC_PROXY_MAX_BODY": "abc"}).max_body == 32 * 1024 * 1024


# ── admission ──

def test_admission_counts_and_rejects():
    a = ingress.Admission(2)
    assert a.try_enter() and a.try_enter() and not a.try_enter()
    assert (a.inflight_now, a.rejected_busy) == (2, 1)
    a.leave()
    assert a.try_enter()
    a.leave()
    a.leave()
    assert a.inflight_now == 0


def _handler(proxy, path="/v1/messages", headers=None, body=b""):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.headers, h.wfile, h.rfile = path, _msg(**(headers or {})), io.BytesIO(), io.BytesIO(body)
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", f"POST {path} HTTP/1.1", "POST"
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    return h


def _reply(h):
    head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdr = {k.lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
    return int(lines[0].split(" ", 2)[1]), hdr, body


def test_busy_is_503_with_retry_after_and_the_body_is_not_read(proxy, monkeypatch):
    adm = ingress.Admission(1)
    monkeypatch.setattr(proxy, "ADMISSION", adm)
    assert adm.try_enter()  # one request in flight
    h = _handler(proxy, headers={"Content-Length": "10"})
    h.rfile = _NoRead()
    h.do_POST()
    status, hdr, body = _reply(h)
    err = json.loads(body)["error"]
    assert status == 503 and hdr["retry-after"] == "1" and err["code"] == "proxy_busy"
    assert err["type"] == "proxy_error" and hdr["x-cc-request-id"] == err["request_id"]
    assert adm.rejected_busy == 1 and adm.inflight_now == 1
    adm.leave()


@pytest.mark.parametrize("how", ["exception", "return", "client_gone"])
def test_slot_released_on_every_exit_path(proxy, monkeypatch, how):
    adm = ingress.Admission(1)
    monkeypatch.setattr(proxy, "ADMISSION", adm)

    def inner(self):
        assert adm.inflight_now == 1
        if how == "exception":
            raise RuntimeError("boom")
        if how == "client_gone":
            raise ConnectionResetError()

    monkeypatch.setattr(proxy.CCProxyHandler, "_do_post_admitted", inner)
    h = _handler(proxy)
    if how == "return":
        h.do_POST()
    else:
        with pytest.raises((RuntimeError, ConnectionResetError)):
            h.do_POST()
    assert adm.inflight_now == 0 and adm.try_enter()


def test_status_route_is_not_counted(proxy, monkeypatch):
    adm = ingress.Admission(1)
    monkeypatch.setattr(proxy, "ADMISSION", adm)
    assert adm.try_enter()  # full
    seen = []
    monkeypatch.setattr(proxy.CCProxyHandler, "_handle_status", lambda self, q: seen.append(q))
    h = _handler(proxy, path="/__cc_status")
    h.command = "GET"
    h.do_GET()
    assert seen and adm.rejected_busy == 0
    assert proxy._timeouts_status()["inflight_now"] == 1
    adm.leave()


def test_status_section(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "INGRESS_LIMITS", ingress.Limits(1000, 2.0, 3))
    monkeypatch.setattr(proxy, "ADMISSION", ingress.Admission(3))
    st = proxy._timeouts_status()
    assert {k: st[k] for k in ("max_body", "body_read_timeout_s", "max_inflight", "inflight_now", "rejected_busy")} == {"max_body": 1000, "body_read_timeout_s": 2.0, "max_inflight": 3,
                                        "inflight_now": 0, "rejected_busy": 0}


def test_proxy_body_errors_use_the_public_shape(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "INGRESS_LIMITS", ingress.Limits(100, 2.0, 3))
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    h = _handler(proxy, headers={"Content-Length": "101"})
    h.rfile = _NoRead()
    h.do_POST()
    status, hdr, body = _reply(h)
    err = json.loads(body)["error"]
    assert status == 413 and err["code"] == "body_too_large" and hdr["x-cc-request-id"] == err["request_id"]
    assert h.close_connection is True
    # a route's own stricter cap still wins over the global one
    with pytest.raises(proxy._BodyError) as e:
        proxy._read_body(_msg(Content_Length="50"), _NoRead(), limit=10)
    assert e.value.status == 413


# ── fix round 1 ──

def test_trickled_chunk_size_line_is_408_near_the_deadline():
    srv, cli = socket.socketpair()
    try:
        stop = threading.Event()

        def trickle():  # a chunk-size line, one byte every 0.3 s, never ending
            while not stop.is_set():
                try:
                    cli.sendall(b"0")
                except OSError:
                    return
                time.sleep(0.3)

        threading.Thread(target=trickle, daemon=True).start()
        t0 = time.monotonic()
        with pytest.raises(ingress.BodyError) as e:
            ingress.read_body(_msg(Transfer_Encoding="chunked"), srv.makefile("rb"), timeout=1.0, sock=srv)
        stop.set()
        assert e.value.code == "body_timeout" and 0.9 <= time.monotonic() - t0 < 1.8
    finally:
        srv.close()
        cli.close()


def test_chunk_size_line_over_4k_is_400():
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Transfer_Encoding="chunked"), io.BytesIO(b"0" * 5000 + b"\r\n"))
    assert e.value.status == 400


@pytest.mark.parametrize("cl", ["1_0", "+5", "0x5", " -0"])
def test_content_length_digits_only(cl):
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Content_Length=cl), io.BytesIO(b"x" * 20))
    assert e.value.status == 400


def test_default_inflight_and_high_water_warning(caplog):
    assert ingress.Limits.from_env({}).max_inflight == 256
    a = ingress.Admission(5)
    with caplog.at_level(logging.WARNING, logger="cc_proxy.ingress"):
        for _ in range(5):
            a.try_enter()
        for _ in range(5):
            a.leave()
        for _ in range(5):
            a.try_enter()
    assert sum("80%" in r.getMessage() for r in caplog.records) == 1  # once


def test_busy_drains_the_unread_body(proxy, monkeypatch):
    adm = ingress.Admission(1)
    monkeypatch.setattr(proxy, "ADMISSION", adm)
    assert adm.try_enter()
    drained = []
    monkeypatch.setattr(proxy.CCProxyHandler, "_drain_unread", lambda self: drained.append(adm.inflight_now))
    h = _handler(proxy, headers={"Content-Length": "10"})
    h.do_POST()
    assert _reply(h)[0] == 503 and drained == [1]  # drained; no extra slot taken
    adm.leave()


def test_unsupported_upstream_drains_instead_of_reading(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAM_REFUSAL", "unsupported_upstream")
    drained = []
    monkeypatch.setattr(proxy.CCProxyHandler, "_drain_unread", lambda self: drained.append(1))
    h = _handler(proxy, headers={"Content-Length": "10"})
    h.rfile = _NoRead()
    assert h._refuse_unsupported_upstream() is True and drained == [1]


def test_misconfigured_drains_instead_of_reading(proxy, monkeypatch):
    class R:
        def refusal(self):
            return "replica_not_ready"
    monkeypatch.setattr(proxy, "READY", R())
    drained = []
    monkeypatch.setattr(proxy.CCProxyHandler, "_drain_unread", lambda self: drained.append(1))
    h = _handler(proxy, headers={"Content-Length": "10"})
    h.rfile = _NoRead()
    assert h._refuse_misconfigured() is True and drained == [1]


def test_delete_reads_a_stored_route_body_once(proxy, monkeypatch):
    calls = []

    def rb(headers, rfile, *a, **k):
        calls.append(1)
        return b"{}"

    monkeypatch.setattr(proxy, "_read_body", rb)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_ungoverned_responses", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    sent = {}

    def stop(*a, **k):
        raise RuntimeError("stop")

    monkeypatch.setattr(proxy, "_connect", stop)
    h = _handler(proxy, path="/v1/responses/resp_1", headers={"Content-Length": "2"})
    h.command = "DELETE"
    try:
        h._do_delete()
    except RuntimeError:
        pass
    assert calls == [1]


@pytest.mark.parametrize("size", [b"+5", b"1_0", b" 5", b"5 ", b"", b"-0", b"0x5"])
def test_chunk_size_hex_digits_only(size):
    raw = size + b"\r\nhello\r\n0\r\n\r\n"
    with pytest.raises(ingress.BodyError) as e:
        ingress.read_body(_msg(Transfer_Encoding="chunked"), io.BytesIO(raw))
    assert e.value.status == 400


def test_chunk_extensions_stay_allowed():
    raw = b"5;name=val\r\nhello\r\nA\r\n0123456789\r\n0\r\n\r\n"
    assert ingress.read_body(_msg(Transfer_Encoding="chunked"), io.BytesIO(raw)) == b"hello0123456789"


# ── follow-ups: drain + Connection: close on every early refusal ──

def _drains(proxy, monkeypatch):
    drained = []
    monkeypatch.setattr(proxy.CCProxyHandler, "_drain_unread", lambda self: drained.append(1))
    return drained


def test_ungoverned_responses_refusal_drains_and_closes(proxy, monkeypatch):
    drained = _drains(proxy, monkeypatch)
    h = _handler(proxy, path="/v1/responses/resp_1", headers={"Content-Length": "10"})
    h.rfile = _NoRead()
    assert h._refuse_ungoverned_responses() is True
    status, hdr, _ = _reply(h)
    assert status == 400 and hdr.get("connection") == "close" and drained == [1]


def test_identity_refusal_with_a_body_sends_connection_close(proxy, monkeypatch):
    h = _handler(proxy, headers={"Content-Length": "10"})
    h._refuse(None, "anthropic", 401, "invalid_credential")
    assert _reply(h)[1].get("connection") == "close"
    h = _handler(proxy)  # no body: keep-alive as before
    h._refuse(None, "anthropic", 401, "invalid_credential")
    assert "connection" not in _reply(h)[1]


@pytest.mark.parametrize("verb", ["DELETE", "GET"])
def test_delete_and_get_drain_when_identity_refuses(proxy, monkeypatch, verb):
    drained = _drains(proxy, monkeypatch)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: None)
    h = _handler(proxy, path="/v1/files/file_1", headers={"Content-Length": "10"})
    h.rfile = _NoRead()
    h.command = verb
    if verb == "DELETE":
        h._do_delete()
    else:
        monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_misconfigured", lambda self: False)
        monkeypatch.setattr(proxy.CCProxyHandler, "_loopback", lambda self: True, raising=False)
        h.do_GET()
    assert drained == [1]


def test_stored_body_is_reset_per_keep_alive_request(proxy, monkeypatch):
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    sent = []

    class Conn:
        def request(self, method, path, body=None, headers=None):
            sent.append(body)

        def getresponse(self):
            raise RuntimeError("stop")

        def close(self):
            pass

    monkeypatch.setattr(proxy, "_connect", lambda: Conn())
    h = _handler(proxy, path="/v1/files/file_1")
    h.command = "DELETE"
    h._stored_body = b'{"stale":1}'  # left by an earlier request on this connection
    try:
        h._do_delete()
    except RuntimeError:
        pass
    assert sent == [None]
