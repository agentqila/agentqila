"""`agentqila doctor` against a scratch Postgres (shared mode, two replica rows) and a fake status server: the
database, key, replica and clock checks read real rows, a key mismatch is a failure, and the run writes nothing."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
psycopg = pytest.importorskip("psycopg")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import doctor, versioning  # noqa: E402

SCHEMA_SQL = (Path(doctor.__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
STATUS = {
    "version": {**versioning.info()}, "core_build": {"status": "match", "warnings": []},
    "loader": {"failures": 0, "last_error": None, "rules_error": None}, "guard_enabled": True,
    "tool_decisions": {"enabled": True, "recording": True, "exported": False}, "secret_guard": {"available": True},
    "content_recording": {"store_content": False, "content_protection": None, "debug_log": False},
    "scale": {"keys": {"mismatch": []}},
}


class _Handler(BaseHTTPRequestHandler):
    paths: list = []

    def do_GET(self):  # noqa: N802
        type(self).paths.append(("GET", self.path))
        routes = {"/__cc_live": {"live": True}, "/__cc_ready": {"ready": True, "checks": []}, "/__cc_status": STATUS,
                  "/api/live": {"live": True}, "/api/ready": {"ready": True, "checks": []},
                  "/api/health": {"ok": True, "install_mode": "shared"}}
        body = routes.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body or {}).encode())

    def log_message(self, *a):
        pass


@pytest.fixture()
def fake_services():
    _Handler.paths = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _seed(dsn, fps_a, fps_b):
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)  # the runs tables (what the metrics sink applies)
        store.ensure_schema(c)
        for rid, fps in (("px_a", fps_a), ("px_b", fps_b)):
            c.execute("INSERT INTO cc_dataplane_replicas (replica_id, kind) VALUES (%s, 'proxy')", (rid,))
            c.execute("INSERT INTO cc_dataplane_replica_state (replica_id, kind, key_fps, ready) VALUES (%s, 'proxy', %s::jsonb, TRUE)",
                      (rid, json.dumps(fps)))


def _counts(dsn):
    with psycopg.connect(dsn) as c:
        return [c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("cc_dataplane_replicas", "cc_dataplane_replica_state", "cc_schema_migrations")]


def _run(dsn, base, tmp_path):
    g = doctor.Gatherer({"CC_INSTALL_MODE": "shared"}, mode="shared", dsn=dsn, proxy_url=base, dashboard_url=base,
                        home=tmp_path)
    return {r["id"]: r for r in doctor.run_checks(g)}


def test_shared_install_agrees_and_nothing_is_written(tmp_path, fake_services):
    fps = {"checkpoint": "aaaaaaaa", "vault": "bbbbbbbb"}
    with scratch_dsn("cc_doctor") as dsn:
        _seed(dsn, fps, fps)
        before = _counts(dsn)
        r = _run(dsn, fake_services, tmp_path)
        assert _counts(dsn) == before
    for cid in ("database", "proxy", "proxy_status", "dashboard", "keys", "clock", "replicas"):
        assert r[cid]["status"] == "pass", (cid, r[cid])
    assert all(m == "GET" for m, _ in _Handler.paths)


def test_key_fingerprints_that_differ_fail_without_printing_them(tmp_path, fake_services):
    with scratch_dsn("cc_doctor") as dsn:
        _seed(dsn, {"checkpoint": "aaaaaaaa", "vault": "11111111"}, {"checkpoint": "aaaaaaaa", "vault": "22222222"})
        r = _run(dsn, fake_services, tmp_path)
    assert (r["keys"]["status"], r["keys"]["code"]) == ("fail", "key_mismatch")
    text = json.dumps(r)
    assert "11111111" not in text and "22222222" not in text


def test_missing_tables_fail_the_database_check(tmp_path, fake_services):
    with scratch_dsn("cc_doctor") as dsn:
        r = _run(dsn, fake_services, tmp_path)  # an empty database: nothing applied
    assert (r["database"]["status"], r["database"]["code"]) == ("fail", "schema_missing")
