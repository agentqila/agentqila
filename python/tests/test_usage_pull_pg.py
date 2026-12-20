"""Usage-pull connectors end to end: a scratch Postgres, the real puller and worker, a stub provider on loopback serving
recorded response shapes (never a real service, no real key). Pages, both reports merged, idempotent replace, Retry-After on a
429, an auth failure (dead letter and run history without a key or a body), a missing key (no request), Test connection, the
Reconciliation listing, and the admin routes. Needs CC_TEST_POSTGRES_DSN (a throwaway database is created and dropped)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
psycopg = pytest.importorskip("psycopg")

from context_compiler import integrations_core as core  # noqa: E402
from context_compiler import integrations_store as st  # noqa: E402
from context_compiler import integrations_worker as iw  # noqa: E402
from context_compiler import reconcile as rc  # noqa: E402
from context_compiler import usage_pull as up  # noqa: E402

KEY = "sk-ant-admin-SECRETVALUE-123"
DAY = 86_400_000
NOW = 1_795_000_000_000 + 7 * 3_600_000  # a morning in Nov 2026 (UTC)


def usage(days, token, has_more=False, nxt=None):
    return json.dumps({"data": [{"starting_at": f"{d}T00:00:00Z", "ending_at": f"{d}T23:59:59Z", "results": [
        {"model": "claude-sonnet-4-5-20250929", "uncached_input_tokens": token, "output_tokens": 10, "cache_read_input_tokens": 5,
         "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 2}}]} for d in days], "has_more": has_more, "next_page": nxt})


def cost(days, cents):
    return json.dumps({"data": [{"starting_at": f"{d}T00:00:00Z", "results": [
        {"amount": cents, "currency": "USD", "cost_type": "tokens", "model": "claude-sonnet-4-5-20250929", "description": "x"}]} for d in days],
        "has_more": False, "next_page": None})


class Provider:
    """GET stub. `script` maps a path to a list of (status, headers, body) answered in order (the last repeats)."""

    def __init__(self):
        self.seen, self.script = [], {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?")[0]
                outer.seen.append({"path": path, "query": self.path.partition("?")[2], "headers": {k.lower(): v for k, v in self.headers.items()}})
                q = outer.script.get(path) or [(404, {}, "{}")]
                status, headers, body = q.pop(0) if len(q) > 1 else q[0]
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    USAGE = "/v1/organizations/usage_report/messages"
    COST = "/v1/organizations/cost_report"


@pytest.fixture
def world(monkeypatch):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_METRICS_DSN", "CC_CONNECTORS", "CC_INSTALL_MODE"):
        monkeypatch.delenv(k, raising=False)
    prov = Provider()
    with scratch_dsn("cc_pull") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            from context_compiler import catalog_store as store
            store.ensure_schema(conn)
            conn.commit()
        conn = psycopg.connect(dsn)
        clock = type("Clock", (), {"t": NOW, "__call__": lambda self: self.t})()
        sleeps: list = []

        def make(preset="anthropic_usage_pull", key="env:ANTH_ADMIN", **values):
            built = core.op("preset_build", {"id": preset, "values": {"admin_key": key, "base_url": prov.url, **values}})
            assert built["ok"], built
            row = st.create(conn, {"kind": built["kind"], "name": f"p-{len(prov.seen)}-{id(values)}", "scope": "org", "config": built["config"]},
                            org_id="org_default", actor="t", shared=False, workspace_ok=lambda ws: False)
            st.set_enabled(conn, row["connector_id"], True, actor="t")
            conn.commit()
            return st.get(conn, row["connector_id"])

        def run(row, **kw):
            out = up.run(conn, row, env={"ANTH_ADMIN": KEY}, now_ms=clock, sleep=sleeps.append, jitter=lambda: 0, **kw)
            conn.commit()
            return out

        def lines(row):
            iid = rc.pulled_import_id("org_default", row["connector_id"])
            return conn.execute("SELECT day::text, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd FROM cc_invoice_lines "
                                "WHERE import_id = %s ORDER BY day, model", (iid,)).fetchall()

        yield type("W", (), {"conn": conn, "prov": prov, "clock": clock, "make": staticmethod(make), "run": staticmethod(run), "lines": staticmethod(lines),
                              "sleeps": sleeps, "dsn": dsn})
        conn.close()
    prov.srv.shutdown()
    prov.srv.server_close()


def serve_window(w, n_days=3):
    """Serve the pages the first run asks for: usage in two pages, cost in one."""
    days = ["2026-11-19", "2026-11-20", "2026-11-21"][:n_days]
    w.prov.script = {Provider.USAGE: [(200, {}, usage(days[:2], 100, True, "page_2")), (200, {}, usage(days[2:], 100))],
                     Provider.COST: [(200, {}, cost(days, "250"))]}


def test_first_pull_pages_merges_tokens_and_cost_and_stores_idempotently(world):
    serve_window(world)
    row = world.make()
    out = world.run(row)
    assert out["outcome"] == "ok" and out["rows"] == 3 and out["pages"] == 3 and out["requests"] == 3, out
    got = world.lines(row)
    assert got[0][:6] == ("2026-11-19", "claude-sonnet-4-5-20250929", 100, 10, 5, 2) and abs(got[0][6] - 2.5) < 1e-9
    # the calls: the documented paths, the key in x-api-key, the version header, the page cursor on the second usage call
    seen = world.prov.seen
    assert [s["path"] for s in seen] == [Provider.USAGE, Provider.USAGE, Provider.COST]
    assert seen[0]["headers"]["x-api-key"] == KEY and seen[0]["headers"]["anthropic-version"] and "page=page_2" in seen[1]["query"]
    assert "group_by[]=model" in seen[0]["query"] and "group_by[]=description" in seen[2]["query"]
    # the import is the connector's standing import and says how it got there
    imp = rc.list_imports(world.conn, "org_default")[0]
    assert (imp["source"], imp["connector_id"], imp["provider"], imp["row_count"]) == ("pulled", row["connector_id"], "anthropic", 3)
    assert imp["period_start"] == "2026-11-19" and imp["last_pulled_at"]
    # run history: counts and an outcome, nothing else
    r = up.runs(world.conn, row["connector_id"])[0]
    assert (r["outcome"], r["trigger_kind"], r["pages"], r["day_rows"], r["error_class"]) == ("ok", "schedule", 3, 3, "")
    # not due again until the schedule; a manual pull ignores the schedule and changes nothing (same rows)
    assert world.run(st.get(world.conn, row["connector_id"]))["outcome"] == "not_due"
    serve_window(world)
    assert world.run(st.get(world.conn, row["connector_id"]), trigger="manual")["outcome"] == "ok"
    assert world.lines(row) == got
    # the provider revises a day: the repeat replaces it (no double counting), and the key never reached any stored row
    world.clock.t += DAY + 1000
    world.prov.script = {Provider.USAGE: [(200, {}, usage(["2026-11-21"], 999))], Provider.COST: [(200, {}, cost(["2026-11-21"], "100"))]}
    assert world.run(st.get(world.conn, row["connector_id"]))["outcome"] == "ok"
    after = {l[0]: l for l in world.lines(row)}
    assert after["2026-11-21"][2] == 999 and abs(after["2026-11-21"][6] - 1.0) < 1e-9 and len(after) >= 1
    dump = json.dumps([list(map(str, r)) for r in world.conn.execute("SELECT * FROM cc_usage_pull_runs").fetchall()]
                      + [list(map(str, r)) for r in world.conn.execute("SELECT * FROM cc_integration_state").fetchall()]
                      + [list(map(str, r)) for r in world.conn.execute("SELECT * FROM cc_invoice_imports").fetchall()])
    assert "SECRETVALUE" not in dump


def test_a_429_waits_at_least_retry_after_then_succeeds(world):
    serve_window(world)
    world.prov.script[Provider.USAGE].insert(0, (429, {"Retry-After": "7"}, "{}"))
    out = world.run(world.make())
    assert out["outcome"] == "ok" and out["requests"] == 4
    assert world.sleeps == [7.0]


def test_auth_failure_fails_the_run_without_data_with_a_metadata_only_dead_letter_and_backs_off(world):
    world.prov.script = {Provider.USAGE: [(401, {}, '{"error":{"message":"invalid key SECRETBODY"}}')]}
    row = world.make()
    out = world.run(row)
    assert (out["outcome"], out["error_class"]) == ("failed", "auth")
    assert world.lines(row) == [] and rc.list_imports(world.conn, "org_default") == []
    dl = st.dead_letters(world.conn, row["connector_id"])
    assert len(dl) == 1 and dl[0]["event_class"] == "usage_pull" and dl[0]["error_class"] == "auth" and dl[0]["event_id"].startswith("pull:anthropic:")
    assert "SECRETBODY" not in json.dumps(dl) and KEY not in json.dumps(dl)
    h = st.with_health(world.conn, st.get(world.conn, row["connector_id"]))["health"]
    assert h["last_error_class"] == "auth"
    # the next try waits its backoff, not the day
    again = world.run(st.get(world.conn, row["connector_id"]))
    assert (again["outcome"], again["reason"]) == ("not_due", "backoff")
    world.clock.t += 16 * 60_000
    serve_window(world)
    assert world.run(st.get(world.conn, row["connector_id"]))["outcome"] == "ok"


def test_server_errors_are_retried_with_backoff_then_the_run_fails(world):
    world.prov.script = {Provider.USAGE: [(503, {}, "{}")]}
    out = world.run(world.make())
    assert (out["outcome"], out["error_class"], out["requests"]) == ("failed", "server_error", 5)
    assert world.sleeps == [1.0, 2.0, 4.0, 8.0]


def test_a_missing_key_makes_no_request(world):
    out = world.run(world.make(key="env:NOT_SET_ANYWHERE"))
    assert (out["outcome"], out["error_class"], out["requests"]) == ("failed", "secret_unavailable", 0)
    assert world.prov.seen == []


def test_a_garbled_page_is_a_bad_response_and_stores_nothing(world):
    world.prov.script = {Provider.USAGE: [(200, {}, "<html>maintenance</html>")]}
    row = world.make()
    out = world.run(row)
    assert (out["outcome"], out["error_class"]) == ("failed", "bad_response") and world.lines(row) == []


def test_openai_pull_reads_tokens_per_model(world):
    body = json.dumps({"object": "page", "data": [{"object": "bucket", "start_time": 1795046400, "end_time": 1795132800, "results": [
        {"object": "organization.usage.completions.result", "input_tokens": 1000, "output_tokens": 500, "input_cached_tokens": 400, "model": "gpt-4o-2024-08-06"}]}],
        "has_more": False, "next_page": None})
    world.prov.script = {"/v1/organization/usage/completions": [(200, {}, body)]}
    row = world.make("openai_usage_pull", key="env:ANTH_ADMIN")
    out = world.run(row)
    assert out["outcome"] == "ok" and out["requests"] == 1
    s = world.prov.seen[0]
    assert s["headers"]["authorization"] == f"Bearer {KEY}" and "group_by=model" in s["query"] and "start_time=" in s["query"]
    assert [l[:6] for l in world.lines(row)] == [("2026-11-19", "gpt-4o-2024-08-06", 600, 500, 400, 0)]


def test_test_connection_is_a_one_day_probe_and_reports_class_only(world):
    world.prov.script = {Provider.USAGE: [(200, {}, usage(["2026-11-21"], 1))]}
    cfg = core.op("preset_build", {"id": "anthropic_usage_pull", "values": {"admin_key": "env:ANTH_ADMIN", "base_url": world.prov.url}})["config"]
    import os
    os.environ["ANTH_ADMIN"] = KEY
    try:
        res = core.run_test("usage_pull_anthropic", cfg)
        assert res["ok"] is True and "limit=1" in world.prov.seen[0]["query"]
        world.prov.script = {Provider.USAGE: [(403, {}, "{}")]}
        assert core.run_test("usage_pull_anthropic", cfg)["error_class"] == "auth"
    finally:
        os.environ.pop("ANTH_ADMIN", None)
    assert core.run_test("usage_pull_anthropic", cfg) == {"ok": False, "latency_bucket": "lt_100ms", "error_class": "secret_unavailable"}


def test_the_worker_pulls_on_its_tick_and_waits_until_due(world):
    serve_window(world)
    row = world.make()
    w = iw.DeliveryWorker(None, env={"ANTH_ADMIN": KEY}, now_ms=world.clock, jitter=lambda: 0, siem=False, alerts=False, sleep=world.sleeps.append)
    assert w.tick(world.conn) == {row["connector_id"]: "ok"}
    world.conn.commit()
    assert w.tick(world.conn) == {row["connector_id"]: "not_due"} or w.tick(world.conn) == {row["connector_id"]: "waiting"}
    world.clock.t += DAY + 1000
    serve_window(world)
    assert w.tick(world.conn) == {row["connector_id"]: "ok"}


def test_a_pulled_import_compares_in_reconciliation_and_says_how_it_arrived(world):
    serve_window(world)
    row = world.make()
    world.run(row)
    imp = rc.list_imports(world.conn, "org_default")[0]
    rep = rc.report(world.conn, "org_default", imp["import_id"])
    assert rep["import"]["source"] == "pulled" and rep["import"]["file_name"] == "Pulled automatically from anthropic"
    assert rep["totals"] and {r["presence"] for r in rep["rows"]} <= {"both", "only_invoice", "only_recorded"}


def test_schema_lists_the_presets_and_what_is_coming(world):
    s = core.schema()
    ids = {p["id"] for p in s["presets"] if p["purpose"] == "pull"}
    assert ids == {"openai_usage_pull", "anthropic_usage_pull"}
    assert {c["id"] for c in s["coming"]} == {"azure_cost_management", "aws_cost_explorer", "gcp_billing_bigquery"}
