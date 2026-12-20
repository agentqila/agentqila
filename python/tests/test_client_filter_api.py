"""Client filter on the analytics endpoints (`clients=a,b`) and GET /api/clients (Rust cc_rules::client_filter).

Client names in this file are fixtures only: the code under test names none (S10)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

CLIENTS = ("claude_code", "codex", "legacy", "", "gemini_cli")
# per client: (models, calls per model) -- every client gets distinct models so the partition is visible
PLAN = {"claude_code": (("claude-opus-5-5",), 3), "codex": (("gpt-5.5",), 2), "legacy": (("claude-opus-5-5",), 1),
        "": (("claude-opus-5-5",), 1), "gemini_cli": (("gemini-3-pro",), 4)}


def _seed(dsn):
    """Runs for each client (one root run each, started an hour ago) with timed calls, plus one call with no run."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.dashboard.server import _DashboardDB
    PostgresSink(dsn, pool_size=1).close()  # schema
    _DashboardDB(dsn)._pool.close()  # the catalog tables (cc_request_gateways, cc_workspaces)
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    runs = {}
    with psycopg.connect(dsn) as conn:
        for i, client in enumerate(CLIENTS):
            rid = str(uuid.uuid4())
            runs[client] = rid
            start = t0 + timedelta(seconds=i)
            conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 't', %s, %s, %s)",
                         (rid, client, start, start + timedelta(seconds=300)))
            models, n = PLAN[client]
            for m in models:
                for k in range(n):
                    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id,
                                    run_id, turn_seq, latency_ms) VALUES (%s, %s, 1000, 100, %s, %s, %s, 2000)""",
                                 (start + timedelta(seconds=10 + 20 * k), m, str(uuid.uuid4()), rid, k + 1))
        # a call with no run, and an orphan: a run id with no cc_runs row (both count under the unknown client)
        for rid in (None, str(uuid.uuid4())):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id,
                            turn_seq) VALUES (%s, 'claude-opus-5-5', 1000, 100, %s, %s, 1)""", (t0, str(uuid.uuid4()), rid))
        # a relay on the codex run: already charged by the outer request, so neither the filter nor the chip counts it
        relay = str(uuid.uuid4())
        conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id,
                        turn_seq, latency_ms) VALUES (%s, 'gpt-5.5', 1000, 100, %s, %s, 9, 2000)""",
                     (t0 + timedelta(seconds=200), relay, runs["codex"]))
        conn.execute("INSERT INTO cc_request_gateways (request_id, gateway_id, direction, relay_of) "
                     "VALUES (%s, 'gw', 'inbound', 'outer')", (relay,))
        # a claude_code run that started before the 24 h window with one call inside it
        early = str(uuid.uuid4())
        runs["early"] = early
        conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 't', 'claude_code', "
                     "%s, %s)", (early, t0 - timedelta(hours=30), t0))
        conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id,
                        turn_seq, latency_ms) VALUES (%s, 'claude-opus-5-5', 1000, 100, %s, %s, 1, 2000)""",
                     (t0 - timedelta(minutes=1), str(uuid.uuid4()), early))
        # a span on the codex run, for /api/llm-usage/calls
        span = str(uuid.uuid4())
        runs["codex_span"] = span
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata)
                        VALUES (%s, 'h-test', %s, %s, %s, 'run', 'main', '{}'::jsonb)""",
                     (span, t0, t0 + timedelta(seconds=300), runs["codex"]))
        conn.execute("UPDATE cc_llm_usage SET span_id = %s WHERE run_id = %s", (span, runs["codex"]))
        conn.commit()
    return runs


@pytest.fixture(scope="module")
def pg():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_test_clients") as dsn:
        runs = _seed(dsn)
        yield dsn, runs


@pytest.fixture
def app(pg, monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    dsn, runs = pg
    db = server._DashboardDB(dsn)
    monkeypatch.setattr(server, "_get_db", lambda d: db)
    from _dash import LOCAL  # an allowed Host, as the dashboard now requires
    c = TestClient(server.create_app(""), raise_server_exceptions=False, **LOCAL)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    yield c, runs
    db._pool.close()


def _models(d):
    return {m["model"]: m["requests"] for m in d["models"]}


def _day_wall(d):
    return sum(x["wall_ms"] for x in d["days"])


@requires_postgres
def test_clients_endpoint_lists_distinct_with_counts(app):
    c, _ = app
    rows = c.get("/api/clients?hours=24").json()
    by = {r["client"]: r for r in rows}
    assert set(by) == set(CLIENTS)
    # runs: started in the window; calls: in the window, also of the run that started before it (the filter's rule)
    assert (by["claude_code"]["runs"], by["claude_code"]["calls"]) == (1, 4)
    assert [r["calls"] for r in rows] == sorted((r["calls"] for r in rows), reverse=True)
    assert c.get("/api/clients?days=7").status_code == 200
    for bad in ("hours=0", "hours=721", "days=31", "days=0"):
        assert c.get("/api/clients?" + bad).status_code == 422


@requires_postgres
def test_new_client_listed_without_code(app):
    c, _ = app
    by = {r["client"]: r for r in c.get("/api/clients").json()}
    assert by["gemini_cli"] == {"client": "gemini_cli", "label": "gemini_cli", "runs": 1, "calls": 4}
    assert _models(c.get("/api/llm-usage?clients=gemini_cli").json()) == {"gemini-3-pro": 4}


@requires_postgres
def test_unknown_and_legacy_are_entries(app):
    c, _ = app
    by = {r["client"]: r for r in c.get("/api/clients").json()}
    # 1 in the run + 1 with no run + 1 orphan (a run id with no cc_runs row)
    assert by[""]["label"] == "(unknown)" and by[""]["runs"] == 1 and by[""]["calls"] == 3
    assert by["legacy"]["label"] == "legacy" and by["legacy"]["calls"] == 1
    assert c.get("/api/llm-usage?clients=(unknown)").json()["totals"]["requests"] == 3
    assert c.get("/api/llm-usage?clients=legacy").json()["totals"]["requests"] == 1


@requires_postgres
def test_codex_only_changes_models_and_calls(app):
    """Decision 18 join cost (2026-11-07, throwaway postgres:16; the live dev database is off limits to tests): 2000
    runs over 5 clients, 60k cc_llm_usage rows in 24 h. query_llm_usage(24) best of 5: unfiltered 236 ms, one client
    101 ms, (unknown) 106 ms (0.43x / 0.45x: the filter prices fewer rows). EXPLAIN (ANALYZE) of the filtered spend
    scan: planning 2.9 ms, execution 57.4 ms. Far under the 2x threshold, so no cc_llm_usage.client column."""
    c, runs = app
    d = c.get("/api/llm-usage?clients=codex").json()
    assert _models(d) == {"gpt-5.5": 2} and d["totals"]["requests"] == 2
    days = c.get("/api/time-use/daily?clients=codex").json()
    assert _day_wall(days) == 300_000
    assert c.get(f"/api/llm-usage?clients=codex&runs={runs['codex']}").json()["totals"]["requests"] == 2
    assert c.get(f"/api/llm-usage?clients=codex&runs={runs['legacy']}").json()["totals"]["requests"] == 0  # intersection


@requires_postgres
def test_chip_counts_equal_filtered_requests(app):
    """The chip count of every client (unknown included) is the filtered request count: same window (calls of runs
    that started earlier count), relays left out, no-run and orphan rows under (unknown)."""
    c, _ = app
    for r in c.get("/api/clients").json():
        tok = r["client"] or "(unknown)"
        assert r["calls"] == c.get(f"/api/llm-usage?clients={tok}").json()["totals"]["requests"], tok
    assert {r["client"]: r["calls"] for r in c.get("/api/clients").json()}["codex"] == 2  # the relay is not counted


@requires_postgres
def test_clients_partition_sums_to_total(app):
    c, _ = app
    listed = [r["client"] for r in c.get("/api/clients").json()]
    whole = c.get("/api/llm-usage").json()
    whole_days = c.get("/api/time-use/daily").json()
    req, cost, wall, sent = 0, 0.0, 0, 0
    for name in listed:
        tok = name or "(unknown)"
        d = c.get(f"/api/llm-usage?clients={tok}").json()
        req += sum(m["requests"] for m in d["models"])
        cost += d["totals"]["cost"]
        sent += d["totals"]["request_bytes_original"]
        wall += _day_wall(c.get(f"/api/time-use/daily?clients={tok}").json())
    assert req == whole["totals"]["requests"] == sum(m["requests"] for m in whole["models"])
    assert cost == pytest.approx(whole["totals"]["cost"])
    assert sent == whole["totals"]["request_bytes_original"]
    assert wall == _day_wall(whole_days)
    every = ",".join(n or "(unknown)" for n in listed)
    assert c.get(f"/api/llm-usage?clients={every}").json()["totals"] == whole["totals"]
    assert _day_wall(c.get(f"/api/time-use/daily?clients={every}").json()) == _day_wall(whole_days)


@requires_postgres
def test_empty_and_absent_clients_unchanged(app):
    c, _ = app
    base = c.get("/api/llm-usage").json()
    for q in ("clients=", "clients=%20,%20,"):
        got = c.get("/api/llm-usage?" + q).json()
        assert (got["totals"], got["models"]) == (base["totals"], base["models"])
    assert c.get("/api/time-use/daily?clients=").json() == c.get("/api/time-use/daily").json()


@requires_postgres
def test_case_sensitive_and_literal_tokens(app):
    """Client names match exactly: `Codex` is not `codex`, `(Unknown)` is a literal name (not the unknown client),
    whitespace around a token is trimmed."""
    c, _ = app
    get = lambda q: c.get("/api/llm-usage", params={"clients": q}).json()["totals"]["requests"]  # noqa: E731
    assert get("Codex") == 0 and get("(Unknown)") == 0
    assert get("  codex  ") == 2 and get(" (unknown) ") == 3


@requires_postgres
def test_llm_calls_filtered_by_client(app):
    c, runs = app
    span = runs["codex_span"]
    every = len(c.get(f"/api/llm-usage/calls?span_id={span}").json()["calls"])
    assert every == 3  # the per-call list shows every row of the tree, the relay included
    assert len(c.get(f"/api/llm-usage/calls?span_id={span}&clients=codex").json()["calls"]) == every
    assert c.get(f"/api/llm-usage/calls?span_id={span}&clients=legacy").json()["calls"] == []


@requires_postgres
def test_unknown_token_is_empty_not_total(app):
    c, _ = app
    d = c.get("/api/llm-usage?clients=nobody").json()
    assert d["totals"]["requests"] == 0 and d["models"] == []
    assert c.get("/api/time-use/daily?clients=nobody").json()["days"] == []


@requires_postgres
def test_clients_value_is_bound(app):
    c, _ = app
    for v in ("x'y", "%", "a' OR '1'='1", "codex; DROP TABLE cc_runs"):
        r = c.get("/api/llm-usage", params={"clients": v})
        assert r.status_code == 200 and r.json()["totals"]["requests"] == 0
    assert len(c.get("/api/clients").json()) == len(CLIENTS)  # the table is still there


def test_too_many_or_long_tokens_422(monkeypatch):
    c = _fake_client(monkeypatch, FakeDB())
    many = ",".join(f"c{i}" for i in range(17))
    for path in ("/api/llm-usage", "/api/time-use/daily", "/api/llm-usage/calls?span_id=" + RUN):
        sep = "&" if "?" in path else "?"
        assert c.get(path + sep + "clients=" + many).status_code == 422
        assert c.get(path + sep + "clients=" + "a" * 33).status_code == 422
        assert c.get(path + sep + "clients=a%01b").status_code == 422


def test_cache_key_includes_clients(monkeypatch):
    db = FakeDB()
    c = _fake_client(monkeypatch, db)
    a = c.get("/api/time-use/daily?clients=codex").json()
    b = c.get("/api/time-use/daily?clients=legacy").json()
    assert a["clients"] == ["codex"] and b["clients"] == ["legacy"]
    n = db.daily
    assert c.get("/api/time-use/daily?clients=codex").json() == a and db.daily == n  # same filter: the cached entry
    c.get("/api/time-use/daily?clients=codex,legacy")
    assert db.daily == n + 1  # another filter: its own entry
    c.get(f"/api/llm-usage?runs={RUN}&clients=codex")
    c.get(f"/api/llm-usage?runs={RUN}&clients=legacy")
    assert [x for x in db.usage if x] == [["codex"], ["legacy"]]


def test_old_core_rejects_only_a_given_filter(monkeypatch):
    from context_compiler import _core
    monkeypatch.delattr(_core, "parse_clients", raising=False)
    monkeypatch.delattr(_core, "client_rows", raising=False)
    c = _fake_client(monkeypatch, FakeDB())
    assert c.get("/api/llm-usage").status_code == 200
    assert c.get("/api/time-use/daily").status_code == 200
    r = c.get("/api/llm-usage?clients=codex")
    assert r.status_code == 503 and "client filter unavailable" in r.json()["error"]
    assert c.get("/api/time-use/daily?clients=codex").status_code == 503
    assert c.get("/api/clients").status_code == 503


@requires_postgres
def test_run_time_use_reports_its_client(app):
    c, runs = app
    d = c.get(f"/api/runs/{runs['codex']}/time-use").json()
    assert (d["client"], d["client_label"]) == ("codex", "codex")
    d = c.get(f"/api/runs/{runs['']}/time-use").json()
    assert (d["client"], d["client_label"]) == ("", "(unknown)")


@requires_postgres
def test_shared_mode_scope_still_applies(pg):
    from context_compiler.dashboard import server
    dsn, runs = pg
    import psycopg
    # a codex run in another workspace, with one call: never counted or shown for the default workspace
    ws, other = "ws_cf_" + uuid.uuid4().hex[:8], str(uuid.uuid4())
    t0 = datetime.now(timezone.utc) - timedelta(minutes=50)
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s)", (ws, ws))
        conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 't', 'codex', %s, %s)",
                     (other, t0, t0 + timedelta(seconds=300)))
        conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id,
                        turn_seq, latency_ms) VALUES (%s, 'gpt-5.5', 1000, 100, %s, %s, 1, 2000)""",
                     (t0 + timedelta(seconds=10), str(uuid.uuid4()), other))
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (other, ws))
        conn.commit()
    db = server._DashboardDB(dsn)
    try:
        mine = {"workspace": "ws_default", "namespaces": ["ns_unassigned"]}
        theirs = {**mine, "workspace": ws}
        nothing = {"namespaces": []}
        by = {r["client"]: r for r in db.query_clients(24, mine)}
        assert (by["codex"]["runs"], by["codex"]["calls"]) == (1, 2)  # the other workspace's run is not counted
        assert {r["client"]: (r["runs"], r["calls"]) for r in db.query_clients(24, theirs)}["codex"] == (1, 1)
        # no run visible: nothing; calls with no (known) run belong to no workspace (Decision 24), as the filtered
        # shared-mode /api/llm-usage leaves them out
        assert db.query_clients(24, nothing) == []
        assert db.query_time_use_daily(7, {**nothing, "clients": ["codex"]})["days"] == []
        assert _day_wall(db.query_time_use_daily(7, {**mine, "clients": ["codex"]})) == 300_000
        assert _day_wall(db.query_time_use_daily(7, {**theirs, "clients": ["codex"]})) == 300_000
    finally:
        db._pool.close()


# ── Fake DB (routes only) ─────────────────────────────────────

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"


class FakeDB:
    def __init__(self):
        self.usage = []
        self.daily = 0

    def reap_stale_spans(self, *a, **k):
        return 0

    def resolve_scope(self, scope, f=None):
        return [(RUN,)]

    def query_llm_usage(self, hours, span_id=None, since=None, run_ids=None, clients=None):
        self.usage.append(clients)
        return {"hours": hours, "totals": {}, "models": [], "hourly": []}

    def query_llm_calls(self, span_id, limit=500, clients=None):
        return {"calls": []}

    def query_time_use_daily(self, days, f=None):
        self.daily += 1
        return {"available": True, "days": [], "clients": (f or {}).get("clients")}

    def query_clients(self, hours, f=None):
        return []


def _fake_client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    from _dash import LOCAL  # an allowed Host, as the dashboard now requires
    c = TestClient(server.create_app(""), raise_server_exceptions=False, **LOCAL)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_scope_org_in_local_mode_is_the_default_view(monkeypatch):
    db = FakeDB()
    c = _fake_client(monkeypatch, db)
    for path in ("/api/llm-usage", f"/api/llm-usage?runs={RUN}"):
        sep = "&" if "?" in path else "?"
        assert c.get(path + sep + "scope=org").status_code == 200
        assert c.get(path + sep + "scope=workspace").status_code == 200
        assert c.get(path + sep + "scope=nope").status_code == 400
        assert c.get(path + sep + "scope=" + "x" * 40).status_code == 400
    assert c.get("/api/clients?scope=org").status_code in (200, 503)
