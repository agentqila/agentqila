"""The Bedrock Lambda helper against a local stub HTTP server: allowed and denied tool checks, fail closed / open, the token
never in a log, and trace forwarding in batches under 1 MiB. No AWS, no database."""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from context_compiler import bedrock_agents as ba

TOKEN = "ccwt_secret_token_value"
EVENT = {"messageVersion": "1.0", "actionGroup": "orders", "function": "lookup", "parameters": [{"name": "id", "value": "7"}]}
DENY = {"messageVersion": "1.0", "response": {"actionGroup": "orders", "function": "lookup", "functionResponse": {
    "responseState": "FAILURE", "responseBody": {"TEXT": {"body": "AgentQila refused this tool call (not_registered)."}}}}}


class _Stub:
    def __init__(self):
        self.requests: list = []
        self.verdict: dict = {"allowed": True, "code": "allowed", "tool": "orders.lookup", "text": None, "response": None}
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append((self.path, self.headers.get("Authorization"), body))
                out = stub.verdict if self.path.endswith("tool-check") else {"accepted": len(body["trace"]), "refused": 0, "duplicates": 0}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def stub(monkeypatch):
    s = _Stub()
    monkeypatch.setenv("CC_URL", s.url)
    monkeypatch.setenv("CC_TOKEN", TOKEN)
    monkeypatch.delenv("CC_BEDROCK_FAIL_OPEN", raising=False)
    monkeypatch.delenv("CC_AGENT", raising=False)
    yield s
    s.server.shutdown()


def _handler():
    calls: list = []

    @ba.governed
    def handler(event, context):
        calls.append(event)
        return {"ran": True}
    return handler, calls


def test_allowed_calls_handler(stub, monkeypatch):
    monkeypatch.setenv("CC_AGENT", "order_agent")
    handler, calls = _handler()
    assert handler(EVENT, None) == {"ran": True} and calls == [EVENT]
    path, auth, body = stub.requests[0]
    assert path == ba.CHECK_PATH and auth == f"Bearer {TOKEN}" and body == {"event": EVENT, "agent": "order_agent"}


def test_denied_returns_failure_response_without_calling(stub):
    stub.verdict = {"allowed": False, "code": "not_registered", "tool": "orders.lookup",
                    "text": "AgentQila refused this tool call (not_registered).", "response": DENY}
    handler, calls = _handler()
    assert handler(EVENT, None) == DENY and calls == []


def test_unreachable_fails_closed(monkeypatch):
    monkeypatch.setenv("CC_URL", "http://127.0.0.1:1")  # nothing listens
    monkeypatch.setenv("CC_TOKEN", TOKEN)
    monkeypatch.delenv("CC_BEDROCK_FAIL_OPEN", raising=False)
    handler, calls = _handler()
    out = handler(EVENT, None)
    assert calls == [] and out["response"]["functionResponse"]["responseState"] == "FAILURE"
    v = ba.check(EVENT, timeout_s=0.5)
    assert (v["allowed"], v["code"]) == (False, "check_unavailable")
    api = {"actionGroup": "g", "apiPath": "/orders/{id}", "httpMethod": "GET"}
    assert ba.check(api, timeout_s=0.5)["response"]["response"]["responseState"] == "FAILURE"


def test_fail_open_env_calls_handler(monkeypatch):
    monkeypatch.setenv("CC_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("CC_TOKEN", TOKEN)
    monkeypatch.setenv("CC_BEDROCK_FAIL_OPEN", "1")
    handler, calls = _handler()
    assert handler(EVENT, None) == {"ran": True} and calls == [EVENT]
    assert ba.check(EVENT, timeout_s=0.5)["code"] == "unchecked"


def test_missing_credentials_fail_closed(monkeypatch):
    monkeypatch.delenv("CC_URL", raising=False)
    monkeypatch.delenv("CC_TOKEN", raising=False)
    monkeypatch.delenv("CC_BEDROCK_FAIL_OPEN", raising=False)
    assert ba.check(EVENT)["allowed"] is False


def test_token_never_logged(monkeypatch, caplog):
    monkeypatch.setenv("CC_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("CC_TOKEN", TOKEN)
    with caplog.at_level(logging.DEBUG):
        ba.check(EVENT, timeout_s=0.5)
    assert TOKEN not in caplog.text and caplog.text  # a warning is logged, by exception type only


def test_forward_trace_batches_under_1mib(stub):
    big = "x" * 300_000
    events = [{"trace": {"orchestrationTrace": {"rationale": {"text": big, "traceId": f"t-{i}"}}}} for i in range(7)]
    events.append({"pad": "y" * (ba.MAX_BATCH_BYTES + 10)})  # alone over the limit: skipped, not sent
    out = ba.forward_trace("sess", "AGENT1", "ALIAS1", events)
    assert out["skipped"] == 1 and out["accepted"] == 7 and out["batches"] == len(stub.requests) >= 3
    for path, auth, body in stub.requests:
        assert path == ba.TRACES_PATH and auth == f"Bearer {TOKEN}"
        assert len(json.dumps(body)) < 1024 * 1024
        assert (body["session_id"], body["agent_id"], body["agent_alias_id"]) == ("sess", "AGENT1", "ALIAS1")
