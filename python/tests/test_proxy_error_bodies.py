"""Proxy hardening Task 9 (plan D9, H9): stable public error codes and request ids; exception details only in the
proxy's log."""
import http.client
import importlib.util
import io
import json
import logging
import os
import re
import socket
import sys
from pathlib import Path

import pytest

from context_compiler import upstream_deadline as ud

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_error_bodies_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def test_no_caller_passes_exception_text():
    src = (_DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert not re.search(r"_send_error\(\s*str\(", src)
    assert not re.search(r"_send_error\(\s*f?[\"']", src)  # a free-text message is no kind either


@pytest.mark.parametrize("exc,kind", [
    (ConnectionRefusedError(10061, "refused"), "upstream_unreachable"),
    (socket.gaierror(11001, "getaddrinfo failed"), "upstream_unreachable"),
    (http.client.BadStatusLine("x"), "upstream_protocol_error"),
    (http.client.RemoteDisconnected("gone"), "upstream_protocol_error"),
    (RuntimeError("bug"), "internal_error"),
])
def test_public_kind(exc, kind):
    assert ud.public_kind(exc, None) == kind


def test_public_kind_keeps_the_timeout_kinds():
    d = ud.Deadline(ud.Timeouts())
    d.phase = "header"
    assert ud.public_kind(socket.timeout(), d) == "upstream_header_timeout"


def _handler(proxy):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.headers, h.wfile, h.rfile = "/v1/messages", http.client.HTTPMessage(), io.BytesIO(), io.BytesIO()
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    h._cc_request_id = "rid-123"
    return h


def test_send_error_writes_the_public_body_and_logs_the_detail(proxy, caplog):
    h = _handler(proxy)
    exc = ConnectionRefusedError(10061, "[WinError 10061] No connection could be made to 127.0.0.1:8795")
    with caplog.at_level(logging.WARNING):
        h._send_error("upstream_unreachable", exc)
    raw = h.wfile.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.split(b" ", 2)[1] == b"502"
    err = json.loads(body)["error"]
    assert err == {"type": "proxy_error", "code": "upstream_unreachable",
                   "message": "The upstream provider could not be reached.", "request_id": "rid-123"}
    assert b"x-cc-request-id: rid-123" in head
    assert b"WinError" not in raw and b"127.0.0.1" not in raw and b"8795" not in raw
    line = [r.getMessage() for r in caplog.records if "proxy_error" in r.getMessage()]
    assert line and "rid-123" in line[0] and "upstream_unreachable" in line[0] and "10061" in line[0]


def test_status_has_a_public_errors_section(proxy):
    st = proxy._public_errors_status()
    assert set(st["codes"]) == {"upstream_unreachable", "upstream_header_timeout", "upstream_deadline",
                                "upstream_protocol_error", "upstream_redirect", "body_too_large", "body_timeout", "proxy_busy", "upstream_unavailable",
                                "internal_error"}
    assert st["binding"] is True


@pytest.mark.parametrize("verb", ["GET", "DELETE"])
def test_a_keep_alive_request_never_reuses_an_earlier_request_id(proxy, monkeypatch, verb):
    h = _handler(proxy)  # carries rid-123 from an earlier request on this connection
    h.command = verb
    monkeypatch.setattr(proxy.CCProxyHandler, "_do_get" if verb == "GET" else "_do_delete",
                        lambda self: None, raising=False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_misconfigured", lambda self: False)
    h.path = "/v1/models"
    (h.do_GET if verb == "GET" else h.do_DELETE)()
    assert getattr(h, "_cc_request_id", None) is None
