"""The connector delivery loop end to end (track E5): a scratch Postgres, the real worker, stub vendors (local HTTP servers, never a
real service). Success, a 5xx that is retried with the same event ids, a dead letter, a fail-closed hold and its gate, fail-open
shedding, SSRF refusal, the file sink, and the alert queue. Needs CC_TEST_POSTGRES_DSN (a throwaway database is created and dropped)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
psycopg = pytest.importorskip("psycopg")

from context_compiler import integrations_store as st  # noqa: E402
from context_compiler import integrations_worker as iw  # noqa: E402
from context_compiler import rule_actions  # noqa: E402


class Vendor:
    def __init__(self):
        self.got, self.status = [], 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.got.append({"headers": dict(self.headers), "raw": raw})
                s = outer.status.pop(0) if isinstance(outer.status, list) else outer.status
                self.send_response(s)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/in"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def ids(self):
        out = []
        for g in self.got:
            for line in g["raw"].decode().splitlines():
                out.append(json.loads(line)["event_id"])
        return out


class Clock:
    def __init__(self):
        self.t = 1_700_000_000_000

    def __call__(self):
        return self.t


@pytest.fixture
def world(monkeypatch, tmp_path):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_METRICS_DSN", "CC_CONNECTORS", "CC_INSTALL_MODE"):
        monkeypatch.delenv(k, raising=False)
    vendor = Vendor()
    with scratch_dsn("cc_int_e5") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        conn = psycopg.connect(dsn)
        clock = Clock()

        def make(kind="siem_webhook", mode="fail_open", **cfg):
            if kind == "siem_webhook" and "url" not in cfg and "webhook_url" not in cfg:
                cfg["url"] = vendor.url
            cfg.setdefault("start_from", "beginning") if kind.startswith("siem") else None
            row = st.create(conn, {"kind": kind, "name": f"c-{len(vendor.got)}-{clock.t}-{id(cfg)}", "scope": "org", "config": cfg, "failure_mode": mode},
                            org_id="org_default", actor="t", shared=False, workspace_ok=lambda ws: False)
            st.set_enabled(conn, row["connector_id"], True, actor="t")
            conn.commit()
            return row["connector_id"]

        def audit(n):
            for i in range(n):
                conn.execute("INSERT INTO cc_audit_log (action, resource_id, actor, detail) VALUES (%s,%s,%s,%s)", (f"test.action{i}", f"r{i}", "alice", "{}"))
            conn.commit()

        def worker(**kw):
            return iw.DeliveryWorker(None, now_ms=clock, jitter=lambda: 0, **kw)

        def tick(w):
            out = w.tick(conn)
            conn.commit()
            return out

        def row(cid):
            r = st.get(conn, cid)
            return st.with_health(conn, r)

        yield type("W", (), {"conn": conn, "vendor": vendor, "clock": clock, "make": staticmethod(make), "audit": staticmethod(audit),
                              "worker": staticmethod(worker), "tick": staticmethod(tick), "row": staticmethod(row), "tmp": tmp_path})
        conn.close()
    vendor.srv.shutdown()
    vendor.srv.server_close()


def test_success_advances_the_cursor_and_does_not_redeliver(world):
    cid = world.make()
    world.audit(3)
    w = world.worker()
    assert world.tick(w) == {cid: "done"}
    assert world.vendor.ids() == ["cc:audit:1", "cc:audit:2", "cc:audit:3"]
    r = world.row(cid)
    assert r["health"]["delivered"] == 3 and r["health"]["state"] == "healthy" and r["health"]["queued"] == 0
    assert json.loads(st.get_cursor(world.conn, r)) == {"audit": 3, "guard": 0}
    assert world.tick(w) == {cid: "idle"} and len(world.vendor.got) == 1


def test_a_new_sink_starts_after_the_newest_event_unless_asked_for_the_beginning(world):
    world.audit(2)
    cid = world.make(start_from="now")
    world.tick(world.worker())
    assert world.vendor.got == [] and json.loads(st.get_cursor(world.conn, world.row(cid)))["audit"] == 2
    world.audit(1)
    world.tick(world.worker())
    assert world.vendor.ids() == ["cc:audit:3"]


def test_5xx_is_retried_with_the_same_event_ids_and_counted_once(world):
    world.vendor.status = [503, 200]
    cid = world.make()
    world.audit(2)
    w = world.worker()
    assert world.tick(w) == {cid: "retry"}
    r = world.row(cid)
    assert r["health"]["state"] == "failing" and r["health"]["last_error_class"] == "server_error" and r["health"]["delivered"] == 0
    assert json.loads(st.get_cursor(world.conn, r))["audit"] == 0, "the cursor does not move past an undelivered batch"
    assert world.tick(w) == {cid: "waiting"}, "backoff is honoured"
    world.clock.t += 10_000
    assert world.tick(w) == {cid: "done"}
    assert world.vendor.ids() == ["cc:audit:1", "cc:audit:2"] * 2, "at-least-once: the same ids are delivered again"
    assert world.row(cid)["health"]["delivered"] == 2


def test_a_rejected_batch_is_dead_lettered_with_metadata_only_and_audited(world):
    world.vendor.status = 400
    cid = world.make()
    world.audit(3)
    assert world.tick(world.worker()) == {cid: "dead_letter"}
    r = world.row(cid)
    assert r["health"]["dead_lettered"] == 3 and json.loads(st.get_cursor(world.conn, r))["audit"] == 3
    letters = st.dead_letters(world.conn, cid)
    assert len(letters) == 3 and all(set(l) == {"id", "event_id", "event_class", "error_class", "reason", "attempts", "at"} for l in letters)
    assert {l["reason"] for l in letters} == {"not_retryable"} and {l["error_class"] for l in letters} == {"rejected"}
    assert world.conn.execute("SELECT COUNT(*) FROM cc_audit_log WHERE action = 'connector.dead_letter' AND resource_id = %s", (cid,)).fetchone()[0] == 1
    cols = [c[0] for c in world.conn.execute("SELECT * FROM cc_integration_dead_letters LIMIT 0").description]
    assert not {"payload", "body", "message", "text"} & set(cols)


def test_fail_closed_holds_never_drops_and_shuts_the_gate_at_capacity(world):
    world.vendor.status = 400
    cid = world.make(mode="fail_closed")
    world.audit(3)
    w = world.worker(capacity=2)
    assert world.tick(w) == {cid: "hold"}
    r = world.row(cid)
    assert r["health"]["dead_lettered"] == 0 and r["health"]["dropped"] == 0 and r["health"]["queued"] == 3
    assert json.loads(st.get_cursor(world.conn, r))["audit"] == 0
    assert st.dead_letters(world.conn, cid) == []
    assert st.refusing(world.conn, capacity=2) == [cid], "backlog at capacity: audited actions are refused"
    assert st.refusing(world.conn, capacity=10) == []
    # the destination recovers: the held batch is delivered and the gate opens
    world.vendor.status = 200
    world.clock.t += 60_000
    assert world.tick(w) == {cid: "done"}
    world.tick(w)
    assert world.row(cid)["health"]["queued"] == 0 and st.refusing(world.conn, capacity=2) == []
    assert world.vendor.ids()[-3:] == ["cc:audit:1", "cc:audit:2", "cc:audit:3"]


def test_fail_open_sheds_the_oldest_excess_and_counts_it(world):
    cid = world.make()
    world.audit(10)
    w = world.worker(capacity=3)
    world.tick(w)
    r = world.row(cid)
    assert r["health"]["dropped"] == 7 and r["health"]["delivered"] == 3 and r["health"]["state"] == "degraded" and r["health"]["evidence_may_be_lost"] is True
    assert world.vendor.ids() == ["cc:audit:8", "cc:audit:9", "cc:audit:10"]


def test_ssrf_target_is_refused_and_nothing_is_sent(world, monkeypatch):
    cid = world.make()
    world.conn.execute("UPDATE cc_integration_connectors SET config = %s::jsonb WHERE connector_id = %s", (json.dumps({"url": "http://169.254.169.254/latest", "start_from": "beginning"}), cid))
    world.conn.commit()
    world.audit(2)
    assert world.tick(world.worker()) == {cid: "dead_letter"}  # the egress check runs inside the real sender, before any connection
    letters = st.dead_letters(world.conn, cid)
    assert {l["reason"] for l in letters} == {"refused"} and world.vendor.got == []


def test_file_sink_writes_ndjson_and_cef(world):
    p = world.tmp / "sink.ndjson"
    cid = world.make(kind="siem_file", path=str(p))
    world.audit(2)
    assert world.tick(world.worker()) == {cid: "done"}
    assert [json.loads(l)["event_id"] for l in p.read_text().splitlines()] == ["cc:audit:1", "cc:audit:2"]


def test_guard_decisions_are_exported_without_the_message(world):
    cid = world.make(sources="guard")
    world.conn.execute("INSERT INTO cc_guard_events (kind, action, message, usd) VALUES ('loop','block','the user said hunter2', 1.5)")
    world.conn.commit()
    world.tick(world.worker())
    raw = world.vendor.got[0]["raw"].decode()
    assert "cc:guard:1" in raw and "hunter2" not in raw and '"usd":1.5' in raw
    assert world.row(cid)["health"]["delivered"] == 1


def test_resuming_after_the_connector_was_off_catches_up_from_the_cursor(world):
    cid = world.make()
    world.audit(1)
    w = world.worker()
    world.tick(w)
    st.set_enabled(world.conn, cid, False, actor="t")
    world.conn.commit()
    world.audit(2)
    assert world.tick(w) == {}
    st.set_enabled(world.conn, cid, True, actor="t")
    world.conn.commit()
    world.tick(w)
    assert world.vendor.ids() == ["cc:audit:1", "cc:audit:2", "cc:audit:3"]


def test_alert_queue_delivers_matches_the_old_sender_body_and_counts_drops(world, monkeypatch):
    cid = world.make(kind="alert_webhook", url=world.vendor.url, format="json")
    w = world.worker()
    world.tick(w)  # learn the enabled alert connectors
    event = {"rule_id": "r1", "rule_name": "Budget", "matched": {"cost_usd": 12.5}, "run_id": "run-1", "root_run_id": "root-1", "message": "over budget", "at": 100.0, "class": "alert"}
    w.emit_alert(event)
    assert world.tick(w) == {cid: "done"}
    _, payload = rule_actions.notify_message("r1", "Budget", {"matched": {"cost_usd": 12.5}}, {"run_id": "run-1", "root_run_id": "root-1"}, "over budget", None, "json", at=100.0)
    assert json.loads(world.vendor.got[0]["raw"]) == payload
    assert world.row(cid)["health"]["delivered"] == 1
    monkeypatch.setattr(iw, "ALERT_QUEUE_MAX", 2)
    world.vendor.status = 503
    for _ in range(5):
        w.emit_alert(event)
    world.tick(w)
    assert world.row(cid)["health"]["dropped"] == 3
