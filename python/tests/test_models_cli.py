"""`agentqila models list|test|explain` (no database needed): the roles in force from the settings, the explanation, and the
content-free Test against a local stub that speaks the Ollama format. No provider is reached."""
from __future__ import annotations

import http.server
import io
import json
import threading

import pytest

from context_compiler import models_cli as mc


class _Ollama(http.server.BaseHTTPRequestHandler):
    bodies: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        _Ollama.bodies.append(self.rfile.read(int(self.headers.get("content-length", 0))))
        raw = b'{"response": "pong"}'
        self.send_response(200)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def ollama():
    _Ollama.bodies = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Ollama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def no_db(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def run(*a, **k):
    out = io.StringIO()
    rc = mc.models_cli(*a, out=out, **k)
    return rc, out.getvalue()


def test_list_shows_every_role_and_where_it_comes_from(monkeypatch):
    monkeypatch.setenv("CC_EVAL_JUDGE_MODEL", "claude-sonnet-5-5")
    rc, text = run("list")
    assert rc == 0
    for role in mc.ROLES:
        assert role in text
    assert "claude-sonnet-5-5" in text and "not configured" in text
    rc, js = run("list", as_json=True)
    d = json.loads(js)
    assert {r["role"] for r in d["roles"]} == set(mc.ROLES) and d["stored_connections"] == []
    assert next(r for r in d["roles"] if r["role"] == "judge")["from"] == "settings"


def test_explain_names_the_setting_and_the_guard(monkeypatch):
    monkeypatch.setenv("CC_EVAL_JUDGE_MODEL", "claude-sonnet-5-5")
    rc, text = run("explain", "judge", content="full")
    assert rc == 0 and "CC_EVAL_JUDGE_MODEL" in text and "third party" in text
    rc, text = run("explain", "compressor")
    assert "not bound" in text and "deterministic" in text
    assert run("explain", "nope")[0] == 2


def test_test_hits_only_the_connections_own_endpoint_with_a_synthetic_word(monkeypatch, ollama):
    monkeypatch.setenv("CC_EVAL_JUDGE_PROVIDER", "local_ollama")
    monkeypatch.setenv("CC_EVAL_JUDGE_BASE_URL", f"http://127.0.0.1:{ollama}")
    monkeypatch.setenv("CC_EVAL_JUDGE_MODEL", "qwen2.5:3b")
    rc, text = run("test", "judge")
    assert rc == 0 and text.startswith("OK"), text
    assert json.loads(_Ollama.bodies[-1])["prompt"] == "ping"
    assert run("test", "no-such-connection")[0] == 2


def test_a_dead_endpoint_is_a_failure_with_a_class(monkeypatch):
    monkeypatch.setenv("CC_EVAL_JUDGE_PROVIDER", "local_ollama")
    monkeypatch.setenv("CC_EVAL_JUDGE_BASE_URL", "http://127.0.0.1:1")
    rc, text = run("test", "judge")
    assert rc == 1 and "FAILED" in text and "unreachable" in text
