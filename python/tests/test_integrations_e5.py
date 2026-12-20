"""Connector delivery, Python host side (track E5), against stub vendors only (local HTTP and SMTP servers; no real vendor is
ever called). The decisions are tested in Rust (`cargo test -p cc-integrations`); here: the wire executed for each kind,
wire parity with the existing alert senders, SSRF refusal, the preset round trip and the OTLP fan-out parity. No database."""
from __future__ import annotations

import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from context_compiler import integrations_core as core
from context_compiler import otel_fanout, rule_actions


class Stub:
    def __init__(self, status=200):
        self.got, self.status = [], status
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.got.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "raw": raw})
                st = outer.status.pop(0) if isinstance(outer.status, list) else outer.status
                self.send_response(st)
                self.end_headers()
                self.wfile.write(b"vendor-secret-reply")

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/in"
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
def _local(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.delenv("CC_CONNECTORS", raising=False)


ROWS = {"audit": [{"id": 5, "ts_ms": 2000, "action": "connector.create", "actor": "alice", "resource_id": "cn_1", "ip": "10.0.0.7", "detail": "{}"}],
        "guard": [{"id": 2, "ts_ms": 2500, "kind": "loop", "action": "block", "usd": 1.5, "run_id": "r1", "root_run_id": "r0", "request_id": "q1", "message": "SECRET CONTENT"}]}


def deliver(kind, cfg, env, rows=ROWS):
    plan = core.wire(kind, cfg, rows=rows)
    return plan, core.run_wire(kind, cfg, plan, env)


def test_ndjson_to_a_generic_sink_with_signature_and_header_refs(stub):
    env = {"SINK_SECRET": "s3cret", "SINK_TOKEN": "Bearer t0k"}
    cfg = {"url": stub.url, "format": "ndjson", "signing_secret": "env:SINK_SECRET", "headers": {"Authorization": "env:SINK_TOKEN"}}
    plan, (outcome, _) = deliver("siem_webhook", cfg, env)
    assert outcome == "ok" and plan["count"] == 2
    got = stub.got[0]
    lines = got["raw"].decode().splitlines()
    assert [json.loads(l)["event_id"] for l in lines] == ["cc:audit:5", "cc:guard:2"]
    assert got["headers"]["content-type"] == "application/x-ndjson" and got["headers"]["authorization"] == "Bearer t0k"
    assert got["headers"]["x-cc-signature"] == core.op("sign", {"secret": "s3cret", "body": got["raw"].decode()})
    assert b"SECRET CONTENT" not in got["raw"], "a guard message never leaves"


def test_cef_and_splunk_hec_and_secret_url(stub):
    plan, (o, _) = deliver("siem_webhook", {"webhook_url": "env:SUMO_URL", "format": "cef"}, {"SUMO_URL": stub.url})
    assert o == "ok" and stub.got[0]["raw"].decode().startswith("CEF:0|ContextCompiler|ContextCompiler|")
    assert stub.got[0]["headers"]["content-type"] == "text/plain"
    _, (o, _) = deliver("siem_splunk_hec", {"url": stub.url, "token": "env:HEC", "index": "main"}, {"HEC": "abc"})
    hec = stub.got[1]
    assert o == "ok" and hec["headers"]["authorization"] == "Splunk abc"
    first = json.loads(hec["raw"].decode().splitlines()[0])
    assert first["index"] == "main" and first["event"]["event_id"] == "cc:audit:5" and first["sourcetype"] == "cc_audit"


def test_an_unreadable_secret_sends_nothing(stub):
    _, (o, _) = deliver("siem_splunk_hec", {"url": stub.url, "token": "env:MISSING"}, {})
    assert o == "refused" and stub.got == []


def test_file_sink_appends_and_rotates(tmp_path):
    p = tmp_path / "audit.ndjson"
    cfg = {"path": str(p), "max_mb": 1}
    for _ in range(2):
        _, (o, _) = deliver("siem_file", cfg, {})
        assert o == "ok"
    assert len(p.read_text().splitlines()) == 4
    big = {"audit": [{"id": i, "ts_ms": i, "action": "x" * 60, "actor": "a"} for i in range(1, 20000)], "guard": []}
    p.write_text("")
    for _ in range(2):
        deliver("siem_file", cfg, {}, rows=big)
    assert (tmp_path / "audit.ndjson.1").exists()


def test_ssrf_is_refused_before_any_byte_is_sent():
    for url in ("http://169.254.169.254/latest", "http://metadata.google.internal/x", "ftp://example.com/x"):
        plan = core.wire("siem_webhook", {"url": url}, rows=ROWS)
        assert core.run_wire("siem_webhook", {"url": url}, plan, {})[0] == "refused", url
    # shared mode also refuses loopback
    import os
    os.environ["CC_INSTALL_MODE"] = "shared"
    try:
        plan = core.wire("siem_webhook", {"url": "https://127.0.0.1:9/x"}, rows=ROWS)
        assert core.run_wire("siem_webhook", {"url": "https://127.0.0.1:9/x"}, plan, {})[0] == "refused"
    finally:
        del os.environ["CC_INSTALL_MODE"]


# ── alerts: wire parity with the existing senders ──

FIRING = {"matched": {"cost_usd": 12.5, "turns": 3}}
CTX = {"run_id": "run-1", "root_run_id": "root-1"}


@pytest.mark.parametrize("kind,fmt,cfg_extra", [("alert_webhook", "json", {}), ("alert_webhook", "slack", {}), ("alert_webhook", "teams", {}),
                                                  ("alert_slack", "slack", {}), ("alert_teams", "teams", {})])
def test_alert_wire_is_byte_identical_to_the_existing_sender(stub, kind, fmt, cfg_extra):
    event = {"rule_id": "r1", "rule_name": "Budget", "matched": FIRING["matched"], "run_id": "run-1", "root_run_id": "root-1", "message": "over budget", "at": 100.0, "class": "alert"}
    cfg = ({"webhook_url": "env:HOOK"} if kind in ("alert_slack", "alert_teams") else {"url": stub.url, "format": fmt})
    env = {"HOOK": stub.url}
    plan = core.wire(kind, cfg, event=event)
    assert core.run_wire(kind, cfg, plan, env)[0] == "ok"
    _, payload = rule_actions.notify_message("r1", "Budget", FIRING, CTX, "over budget", None, fmt, at=100.0)
    assert rule_actions.send_webhook({"url": stub.url}, payload) == "done"
    new, old = stub.got
    assert json.loads(new["raw"]) == json.loads(old["raw"])
    assert new["headers"]["content-type"] == old["headers"]["content-type"] == "application/json"


def test_pagerduty_and_opsgenie_on_the_wire(stub):
    event = {"rule_id": "r1", "rule_name": "Budget", "matched": {}, "run_id": "run-1", "message": "over budget", "at": 1.0, "class": "alert"}
    cfg = {"routing_key": "env:PD", "severity": "critical", "url": stub.url}
    assert core.run_wire("alert_pagerduty", cfg, core.wire("alert_pagerduty", cfg, event=event), {"PD": "KEY123"})[0] == "ok"
    body = json.loads(stub.got[0]["raw"])
    assert body["routing_key"] == "KEY123" and body["event_action"] == "trigger" and body["dedup_key"] == "cc:r1:run-1" and body["payload"]["severity"] == "critical"
    cfg = {"api_key": "env:OG", "url": stub.url}
    assert core.run_wire("alert_opsgenie", cfg, core.wire("alert_opsgenie", cfg, event=event), {"OG": "K"})[0] == "ok"
    assert stub.got[1]["headers"]["authorization"] == "GenieKey K" and json.loads(stub.got[1]["raw"])["priority"] == "P3"


def test_5xx_and_rate_limits_map_to_outcomes(stub):
    stub.status = [503, 429, 400]
    cfg = {"routing_key": "env:PD", "url": stub.url}
    plan = core.wire("alert_pagerduty", cfg, event={"rule_id": "r", "message": "m", "class": "alert"})
    assert [core.run_wire("alert_pagerduty", cfg, plan, {"PD": "k"})[0] for _ in range(3)] == ["http:503", "http:429", "http:400"]


class SmtpStub:
    """A minimal SMTP server (no TLS) that records the envelope and data."""

    def __init__(self):
        self.mail = []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                w = lambda s: self.wfile.write((s + "\r\n").encode())  # noqa: E731
                w("220 stub")
                rec = {"to": [], "data": ""}
                while True:
                    line = self.rfile.readline().decode(errors="replace").rstrip("\r\n")
                    if not line:
                        return
                    cmd = line.split(" ")[0].upper()
                    if cmd in ("EHLO", "HELO"):
                        w("250 stub")
                    elif cmd == "MAIL":
                        rec["from"] = line
                        w("250 ok")
                    elif cmd == "RCPT":
                        rec["to"].append(line)
                        w("250 ok")
                    elif cmd == "DATA":
                        w("354 go")
                        buf = []
                        while True:
                            l = self.rfile.readline().decode(errors="replace")
                            if l.rstrip("\r\n") == ".":
                                break
                            buf.append(l)
                        rec["data"] = "".join(buf)
                        outer.mail.append(rec)
                        w("250 queued")
                    elif cmd == "QUIT":
                        w("221 bye")
                        return
                    else:
                        w("250 ok")

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_email_through_a_stub_smtp_server():
    s = SmtpStub()
    try:
        cfg = {"smtp_host": "127.0.0.1", "smtp_port": s.port, "security": "none", "from": "cc@example.com", "to": "a@example.com, b@example.com"}
        plan = core.wire("alert_email", cfg, event={"rule_id": "r1", "rule_name": "Budget", "message": "over budget", "at": 1.0, "class": "alert"})
        assert core.run_wire("alert_email", cfg, plan, {})[0] == "ok"
        m = s.mail[0]
        assert len(m["to"]) == 2 and "Subject: [AgentQila]" in m["data"] and "over budget" in m["data"]
        # a connection error is a network failure, not an exception
        s.close()
        assert core.run_wire("alert_email", cfg, plan, {})[0] == "network"
    finally:
        s.close()


def test_email_to_a_forbidden_host_is_refused(monkeypatch):
    cfg = {"smtp_host": "169.254.169.254", "smtp_port": 25, "security": "none", "from": "cc@example.com", "to": "a@example.com"}
    plan = core.wire("alert_email", cfg, event={"rule_id": "r", "message": "m", "class": "alert"})
    assert core.run_wire("alert_email", cfg, plan, {})[0] == "refused"


# ── Test operation and presets ──

def test_test_operation_for_the_new_kinds_is_content_free(stub):
    for kind, cfg, env in (("siem_webhook", {"url": stub.url}, {}), ("siem_splunk_hec", {"url": stub.url, "token": "env:T"}, {"T": "x"}),
                            ("alert_pagerduty", {"routing_key": "env:T", "url": stub.url}, {"T": "x"})):
        res = core.run_test(kind, cfg, env)
        assert res == {"ok": True, "latency_bucket": res["latency_bucket"], "error_class": ""}, kind
    assert "vendor-secret-reply" not in json.dumps(res)
    stub.status = 401
    assert core.run_test("siem_webhook", {"url": stub.url}, {})["error_class"] == "auth"
    assert b"cc:test:" in stub.got[0]["raw"]


def test_create_from_preset_round_trip_against_a_stub(stub, monkeypatch):
    monkeypatch.setenv("CC_PRESET_KEY", "k")
    built = core.op("preset_build", {"id": "splunk_hec", "values": {"url": stub.url, "token": "env:CC_PRESET_KEY"}})
    assert built["ok"] and built["kind"] == "siem_webhook" or built["kind"] == "siem_splunk_hec"
    v = core.op("validate", {"kind": built["kind"], "config": built["config"], "scope": "org", "shared": False, "failure_mode": built["failure_mode"]})
    assert v["ok"], v
    assert core.run_test(built["kind"], v["config"], None)["ok"] is True
    # a pasted secret is refused by the preset and never echoed
    bad = core.op("preset_build", {"id": "splunk_hec", "values": {"url": stub.url, "token": "abcdef-PLAIN-VALUE"}})
    assert not bad["ok"] and "PLAIN-VALUE" not in json.dumps(bad)
    # an SSRF target in a templated endpoint is refused by the ordinary validation
    ssrf = core.op("preset_build", {"id": "elastic_bulk", "values": {"url": "http://169.254.169.254", "auth": "env:A"}})
    assert not core.op("validate", {"kind": ssrf["kind"], "config": ssrf["config"], "scope": "org", "shared": False})["ok"]


def test_cli_presets_list_and_show(capsys):
    from context_compiler import cli
    assert cli.main(["connectors", "presets", "list"]) == 0
    out = capsys.readouterr().out
    assert "splunk_hec" in out and "pagerduty" in out
    assert cli.main(["connectors", "presets", "show", "slack"]) == 0
    assert "webhook_url" in capsys.readouterr().out
    assert cli.main(["connectors", "presets", "show", "nope"]) == 2
    capsys.readouterr()
    assert cli.main(["connectors", "presets", "create", "slack", "--set", "webhook_url=https://hooks.slack.com/services/T/B/SECRETVALUE"]) == 1
    assert "SECRETVALUE" not in capsys.readouterr().err


# ── OTLP: several destinations, the primary unchanged ──

class FakeExp:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail
        self.guard = object()

    def record(self, *a):
        if self.fail:
            raise RuntimeError("boom")
        self.calls.append(("record", a))

    def record_firings(self, *a):
        self.calls.append(("firings", a))

    def status(self):
        return {"enabled": True, "available": True, "level": "info", "traces": {"exported": 3, "failed": 1, "dropped": 0}, "metrics": {}, "logs": {}}

    def force_flush(self, t=2.0):
        return True

    def shutdown(self, t=2.0):
        return True


def row(cid, endpoint, **cfg):
    return {"connector_id": cid, "name": cid, "kind": "otlp_export", "config": {"endpoint": endpoint, **cfg}}


def test_no_connector_destination_returns_the_primary_object_unchanged():
    primary = FakeExp()
    assert otel_fanout.extend(primary, [], {}) is primary
    assert otel_fanout.extend(None, [], {}) is None
    # an unusable destination (forbidden target, unreadable header ref) is skipped: still the primary itself
    bad = [row("a", "http://169.254.169.254:4318"), row("b", "http://127.0.0.1:4318", headers={"x-key": "env:NOPE"})]
    assert otel_fanout.extend(primary, bad, {}, make=lambda s, **k: FakeExp()) is primary


def test_fanout_sends_to_every_destination_and_one_failure_does_not_block_another():
    primary, extra_ok, extra_bad = FakeExp(), FakeExp(), FakeExp(fail=True)
    made = iter([extra_bad, extra_ok])
    seen = []
    out = otel_fanout.extend(primary, [row("c1", "http://127.0.0.1:4318", headers={"api-key": "env:K"}, level="debug"), row("c2", "http://localhost:4319")], {"K": "v"},
                             make=lambda s, **k: (seen.append(s), next(made))[1])
    assert isinstance(out, otel_fanout.FanoutExporter)
    assert seen[0].headers == {"api-key": "v"} and seen[0].level == "debug" and seen[0].endpoint == "http://127.0.0.1:4318" and seen[0].enabled
    out.record("t", [], None, [])
    assert len(primary.calls) == 1 and len(extra_ok.calls) == 1, "a failing destination never stops the others"
    st = out.status()
    assert [d["name"] for d in st["destinations"]] == ["primary", "c1", "c2"] and st["enabled"] is True
    assert out.totals() == [("c1", 3, 1, 0), ("c2", 3, 1, 0)]
    assert out.force_flush() and out.shutdown()


def test_connector_destination_settings_never_hold_a_value_in_the_row():
    s, why = otel_fanout.destination_settings(row("c", "http://127.0.0.1:4318", headers={"api-key": "env:K"}), {"K": "v"})
    assert why == "" and s.headers == {"api-key": "v"} and s.protocol == "http/protobuf" and s.service_name == "context-compiler"
    assert otel_fanout.destination_settings(row("c", "http://127.0.0.1:4318", headers={"api-key": "env:K"}), {})[1] == "secret_unavailable"
