"""Every error the proxy writes itself has one body: {"error": {type, code, message, request_id}}, the type follows the
status (authentication_error only for 401), the code is the stable one, and the request id is also the X-Request-Id
header."""
import http.client
import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_refusal_bodies_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _handler(proxy, request_id=None):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.headers, h.wfile = "/v1/messages", http.client.HTTPMessage(), io.BytesIO()
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    h.close_connection, h._seen_status, h._cc_request_id = False, 0, request_id
    return h


def _parse(h):
    raw = h.wfile.getvalue()
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:])}
    return int(lines[0].split()[1]), hdrs, json.loads(body)


CASES = [  # family, status, code, the type the status calls for
    ("anthropic", 401, "invalid_credential", "authentication_error"),
    ("anthropic", 401, "credential_required", "authentication_error"),
    ("anthropic", 403, "workspace_not_permitted", "permission_error"),
    ("anthropic", 400, "invalid_body", "invalid_request_error"),
    ("anthropic", 503, "attribution_unavailable", "api_error"),
    ("anthropic", 503, "provider_key_missing", "api_error"),
    ("anthropic", 503, "replica_not_ready", "overloaded_error"),
    ("anthropic", 503, "secret_guard_unavailable", "api_error"),
    ("anthropic", 429, "workspace_quota", "rate_limit_error"),
    ("openai", 401, "invalid_credential", "authentication_error"),
    ("openai", 503, "attribution_unavailable", "server_error"),
    ("openai", 400, "invalid_body", "invalid_request_error"),
]


@pytest.mark.parametrize("family,status,code,kind", CASES)
def test_send_refusal_body_and_header(proxy, family, status, code, kind):
    h = _handler(proxy, "req-fixed-1")
    h._send_refusal(family, status, code)
    got, hdrs, body = _parse(h)
    err = body["error"]
    assert got == status
    assert err["type"] == kind and err["code"] == code
    assert err["request_id"] == "req-fixed-1" == hdrs["x-request-id"]
    assert err["message"].endswith(".")
    assert err["message"] != f"AgentQila: {code}"


def test_refuse_makes_an_id_when_the_request_has_none(proxy):
    h = _handler(proxy)
    h._refuse(None, "anthropic", 503, "attribution_unavailable")
    got, hdrs, body = _parse(h)
    assert got == 503 and body["error"]["type"] != "authentication_error"
    assert body["error"]["request_id"] and body["error"]["request_id"] == hdrs["x-request-id"]
    assert body["type"] == "error"  # the Anthropic SDKs read the top-level type


def test_a_given_message_is_kept_and_an_unknown_code_gets_a_sentence_for_its_status(proxy):
    h = _handler(proxy, "r")
    h._send_refusal("anthropic", 400, "some_new_code", message="Budget B is used up; raise it.")
    assert _parse(h)[2]["error"]["message"] == "Budget B is used up; raise it."
    h = _handler(proxy, "r")
    h._send_refusal("anthropic", 403, "some_new_code")
    err = _parse(h)[2]["error"]
    assert err["code"] == "some_new_code" and err["type"] == "permission_error" and " " in err["message"]


def test_a_guard_block_carries_a_code_and_the_request_id(proxy):
    h = _handler(proxy, "r2")
    h._cc_request_id = "r2"
    h._send_guard_block(type("T", (), {"mark": lambda *a: None})(), None, "blocked by rule", "throttle")
    got, hdrs, body = _parse(h)
    assert got == 400 and body["error"]["request_id"] == "r2" == hdrs["x-request-id"]
    assert body["error"]["type"] == "invalid_request_error" and body["error"]["code"]


def test_a_public_error_also_sends_x_request_id(proxy):
    h = _handler(proxy, "r3")
    h._send_public_error("upstream_unreachable")
    got, hdrs, body = _parse(h)
    assert got == 502 and body["error"]["request_id"] == "r3" == hdrs["x-request-id"] == hdrs["x-cc-request-id"]


def test_block_messages_name_the_safety_page_not_the_guard_page():
    """The dashboard page that holds the rules is called Safety; the block text sends people there."""
    from context_compiler import runtime_guard
    src = Path(runtime_guard.__file__).read_text(encoding="utf-8")
    assert "on the Safety page" in src and "on the Guard page" not in src
