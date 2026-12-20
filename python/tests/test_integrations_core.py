"""Connector framework, Python side (track E4): the Rust core through its binding, the host glue against a stub vendor
(a local HTTP server, never a real one), and parity with the existing alert senders and OTLP settings. No database.
The decisions themselves are tested in Rust (`cargo test -p cc-integrations`); here: the wiring and that behaviour did not change."""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from context_compiler import integrations_core as core
from context_compiler import otel_config, rule_actions


class Stub:
    """A vendor stand-in: records requests, answers a scripted status (a list is consumed one per request)."""

    def __init__(self, status=200, delay=0.0):
        self.got, self.status, self.delay = [], status, delay
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.got.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if outer.delay:
                    time.sleep(outer.delay)
                st = outer.status.pop(0) if isinstance(outer.status, list) else outer.status
                self.send_response(st)
                self.end_headers()
                self.wfile.write(b"vendor-secret-reply")

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/hook"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def local_mode(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.delenv("CC_CONNECTORS", raising=False)


ALERT = {"rule_id": "r1", "rule_name": "Budget", "matched": {"session.cost_usd": 12.5, "session.turns": 40}, "run_id": "run-1",
         "root_run_id": "root-1", "message": "over budget", "at": 100.0}


def test_contract_and_schema_come_from_rust():
    assert core._core.integrations_contract() == 1
    s = core.schema()
    ids = {k["id"] for k in s["kinds"]}
    assert {"alert_webhook", "alert_slack", "alert_teams", "otlp_export"} <= ids
    assert [f["id"] for f in s["families"]][:2] == ["telemetry", "alerts"]


def test_flag_is_on_local_off_shared(monkeypatch):
    assert core.flag_on({}) is True
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    assert core.flag_on({}) is False
    assert core.flag_on({"CC_CONNECTORS": "on"}) is True
    monkeypatch.delenv("CC_INSTALL_MODE")
    assert core.flag_on({"CC_CONNECTORS": "off"}) is False


def test_otlp_fixed_sets_match_the_existing_exporter_settings():
    otlp = next(k for k in core.schema()["kinds"] if k["id"] == "otlp_export")
    f = {x["name"]: x for x in otlp["fields"]}
    assert tuple(f["protocol"]["options"]) == otel_config.PROTOCOLS
    assert tuple(f["level"]["options"]) == otel_config.LEVELS
    for name in ("my-service", "svc_1", "Bad Name", "x" * 80, "ok"):
        v = core.op("validate", {"kind": "otlp_export", "config": {"endpoint": "http://127.0.0.1:4318", "service_name": name}, "scope": "org"})
        if v["ok"]:  # whatever the connector accepts, the exporter's own guard lets through as service.name
            assert otel_config._valid_service_name(name), name
    assert not core.op("validate", {"kind": "otlp_export", "config": {"endpoint": "http://127.0.0.1:4318", "service_name": "Bad Name"}, "scope": "org"})["ok"]


@pytest.mark.parametrize("fmt,kind,cfg", [("slack", "alert_slack", {}), ("teams", "alert_teams", {}), ("json", "alert_webhook", {"format": "json"})])
def test_envelope_equals_the_existing_notify_formatter(fmt, kind, cfg):
    text, payload = rule_actions.notify_message("r1", "Budget", {"matched": ALERT["matched"]}, {"run_id": "run-1", "root_run_id": "root-1"},
                                                "over budget", None, fmt, at=100.0)
    got = core.op("envelope", {"kind": kind, "config": cfg, "event": ALERT})
    assert got["body"] == payload and got["text"] == text


def test_delivery_matches_the_existing_webhook_sender_on_the_wire(stub, monkeypatch):
    monkeypatch.setenv("E4_TOKEN", "tok-123")
    cfg = {"url": stub.url, "format": "slack", "headers": {"X-Token": "env:E4_TOKEN"}}
    out = core.deliver("alert_webhook", cfg, ALERT, sleep=lambda s: None)
    assert out["delivered"] and out["attempts"] == 1
    _, payload = rule_actions.notify_message("r1", "Budget", {"matched": ALERT["matched"]}, {"run_id": "run-1", "root_run_id": "root-1"},
                                             "over budget", None, "slack", at=100.0)
    assert rule_actions.send_webhook({"url": stub.url, "headers": {"X-Token": "tok-123"}}, payload, backoff=()) == "done"
    mine, old = stub.got
    assert mine["body"] == old["body"] and mine["path"] == old["path"]
    assert mine["headers"]["X-Token"] == old["headers"]["X-Token"] == "tok-123" and mine["headers"]["Content-Type"] == "application/json"


@pytest.mark.parametrize("status", [200, 204, 400, 401, 404, 429, 500, 502, 503])
def test_retry_classes_match_the_existing_sender(status):
    s = Stub(status=status)
    try:
        old = rule_actions.send_webhook({"url": s.url}, {"a": 1}, sleep=lambda x: None, backoff=(0, 0))
        old_n, s.got = len(s.got), []
        out = core.deliver("alert_webhook", {"url": s.url}, ALERT, sleep=lambda x: None)
        retried_old, retried_new = old_n > 1, len(s.got) > 1
        assert retried_old == retried_new, status
        assert out["delivered"] == (old == "done")
    finally:
        s.close()


def test_retry_then_success_and_exhaustion(stub):
    stub.status = [503, 503, 200]
    sleeps = []
    out = core.deliver("alert_webhook", {"url": stub.url}, ALERT, sleep=sleeps.append)
    assert out["delivered"] and out["attempts"] == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0] >= 0.5
    stub.status, stub.got = 500, []
    out = core.deliver("alert_webhook", {"url": stub.url}, ALERT, sleep=lambda s: None, connector_id="cn_1")
    assert not out["delivered"] and out["attempts"] == 4 and len(stub.got) == 4
    dl = out["dead_letter"]
    assert dl["reason"] == "attempts_exhausted" and dl["error_class"] == "server_error"
    assert set(dl) == {"connector_id", "event_id", "event_class", "error_class", "reason", "attempts", "at_ms"}
    assert "vendor-secret-reply" not in json.dumps(out) and "over budget" not in json.dumps(dl)


def test_a_forbidden_target_is_refused_before_any_byte_and_dead_lettered():
    out = core.deliver("alert_webhook", {"url": "http://169.254.169.254/latest"}, ALERT, sleep=lambda s: None)
    assert not out["delivered"] and out["dead_letter"]["reason"] == "refused"


def test_redirects_are_not_followed(stub):
    # a 302 is an HTTP failure that is not retried: no second hop to an unchecked place
    stub.status = 302
    out = core.deliver("alert_webhook", {"url": stub.url}, ALERT, sleep=lambda s: None)
    assert not out["delivered"] and len(stub.got) == 1 and out["dead_letter"]["reason"] == "not_retryable"


def test_a_missing_secret_is_never_sent_unauthenticated(stub, monkeypatch):
    monkeypatch.delenv("E4_MISSING", raising=False)
    out = core.deliver("alert_webhook", {"url": stub.url, "headers": {"X-Token": "env:E4_MISSING"}}, ALERT, sleep=lambda s: None)
    assert not out["delivered"] and stub.got == []


def test_file_references_resolve_and_oversize_files_do_not(tmp_path):
    f = tmp_path / "tok"
    f.write_text("  abc\n", encoding="utf-8")
    assert core.resolve_secret("file:" + str(f).replace("\\", "/")) == "abc"
    big = tmp_path / "big"
    big.write_bytes(b"x" * (core.SECRET_MAX_BYTES + 1))
    assert core.resolve_secret("file:" + str(big).replace("\\", "/")) is None
    assert core.resolve_secret("not-a-ref") is None and core.resolve_secret("env:UNSET_E4_VAR") is None


def test_stub_vendor_test_operation_is_content_free(stub, monkeypatch):
    monkeypatch.setenv("E4_HOOK", stub.url)
    for kind, cfg in (("alert_slack", {"webhook_url": "env:E4_HOOK"}), ("alert_webhook", {"url": stub.url, "format": "teams"})):
        r = core.run_test(kind, cfg)
        assert r["ok"] is True and r["error_class"] == "" and r["latency_bucket"] in ("lt_100ms", "lt_500ms", "lt_2s", "gte_2s")
        assert set(r) == {"ok", "latency_bucket", "error_class"}  # nothing the vendor said
    assert len(stub.got) == 2 and "connector test" in json.dumps(stub.got[0]["body"])
    stub.status = 403
    assert core.run_test("alert_webhook", {"url": stub.url})["error_class"] == "auth"
    assert core.run_test("alert_slack", {"webhook_url": "env:E4_UNSET"})["error_class"] == "secret_unavailable"
    assert core.run_test("alert_webhook", {"url": "http://169.254.169.254/"})["error_class"] == "refused"


def test_a_hung_vendor_times_out_instead_of_blocking(monkeypatch):
    s = Stub(delay=1.5)
    try:
        monkeypatch.setattr(core, "POST_TIMEOUT_S", 0.2)
        t0 = time.monotonic()
        outcome, _ = core.post_once(s.url, {}, {"a": 1}, timeout=0.2)
        assert outcome == "timeout" and time.monotonic() - t0 < 1.2
    finally:
        s.close()
