"""What my agents use: the Python side (facts with grouped SQL, the core call, the two catalog routes) with a fake DB.

The rules themselves (status, thresholds, health, findings, effective policy) are Rust tests in
crates/cc-catalog/src/usage_registry.rs. The installed native extension may predate that function, so the core call is
replaced here by a stand-in that checks the request it receives; the real function is exercised by the Rust tests and by
the PG reconciliation test at the bottom (needs CC_TEST_POSTGRES_DSN).
"""
from __future__ import annotations

import json
import os
from contextlib import nullcontext

import pytest

from context_compiler import usage_registry as ur

NOW = 2_000_000_000


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    """Answers each SQL the module sends by a marker in it; records (marker, params)."""

    def __init__(self, **rows):
        self.rows, self.seen = {"role": [("owner", None)], **rows}, []  # `role`: the login role, for rls.unscoped

    def execute(self, sql, params=None):
        for key, marker in (("migrations", "cc_schema_migrations"), ("first", "tool = ANY"), ("cost", "FROM cc_llm_usage"),
                            ("tools", "GROUP BY tool"), ("agents", "FROM cc_run_agents"), ("assets", "FROM cc_assets"),
                            ("identities", "FROM cc_agents a"), ("role", "SELECT current_user"), ("scope", "set_config")):
            if marker in sql:
                self.seen.append((key, params))
                return Cur(self.rows.get(key, []))
        raise AssertionError("unexpected SQL: " + sql[:80])

    def rollback(self):
        pass


def test_observed_facts_groups_tools_prices_cost_and_dates_new_names_from_all_time(monkeypatch):
    monkeypatch.setattr("context_compiler.llm_usage.priced_cost",
                        lambda model, i, o, cr, cw, c1: {"cost": 0.5} if model == "m1" else None)
    conn = FakeConn(
        tools=[("Bash", NOW - 100, NOW - 10, 5), ("mcp__gh__x", NOW - 9 * 86400, NOW - 50, 3), ("Edit", NOW - 3 * 86400, NOW - 5, 2)],
        first=[("Edit", NOW - 90 * 86400)],  # Edit looked new (first call 3 days ago in the window) but is old
        cost=[("Bash", "m1", 10.0, 5.0, 0.0, 0.0, 0.0), ("Bash", "unpriced", 1.0, 1.0, 0.0, 0.0, 0.0)],
        agents=[("planner", NOW - 200, NOW - 20, 7, 1.25)])
    out = {(r["kind"], r["name"]): r for r in ur.observed_facts(conn, NOW)}
    assert out[("tool", "Bash")]["calls"] == 5 and out[("tool", "Bash")]["cost_usd"] == 0.5
    assert out[("tool", "mcp__gh__x")]["cost_usd"] is None  # no priced part: unknown, not zero
    assert out[("tool", "Edit")]["first_seen_s"] == NOW - 90 * 86400
    assert out[("agent", "planner")] == {"kind": "agent", "name": "planner", "first_seen_s": NOW - 200,
                                         "last_seen_s": NOW - 20, "calls": 7, "cost_usd": 1.25}
    first_params = [p for k, p in conn.seen if k == "first"][0]
    assert sorted(first_params["names"]) == ["Bash", "Edit"]  # only the names first seen within the last week are re-dated
    assert [p["since"] for k, p in conn.seen if k == "tools"] == [NOW - 30 * 86400]


def test_observed_facts_applies_the_run_set_to_every_query():
    conn = FakeConn()
    ur.observed_facts(conn, NOW, {"workspaces": ["ws_a"], "namespaces": []})
    assert {k for k, _ in conn.seen} == {"tools", "cost", "agents"}
    assert all("scope_workspaces" in p for _, p in conn.seen)


def test_registered_facts_reads_governance_only_when_migrated_and_skips_proxy_made_identities():
    migrated = FakeConn(migrations=[(2,)], assets=[("asset_1", "tool", "Bash", "approved", "low", "ana")],
                        identities=[("planner", "ana")])
    out = ur.registered_facts(migrated, ["ns_default"], True)
    assert out[0] == {"kind": "tool", "name": "Bash", "asset_id": "asset_1", "governance_known": True, "owner_known": True,
                      "approval": "approved", "risk_class": "low", "owner": "ana"}
    assert out[1] == {"kind": "agent", "name": "planner", "owner": "ana", "governance_known": False}
    plain = FakeConn(migrations=[(1,)], assets=[("asset_1", "tool", "Bash")])
    out = ur.registered_facts(plain, ["ns_default"], False)
    assert out == [{"kind": "tool", "name": "Bash", "asset_id": "asset_1", "governance_known": False, "owner_known": False}]
    assert not any(k == "identities" for k, _ in plain.seen)
    assert ur.registered_facts(FakeConn(migrations=[(2,)]), [], False) == []  # no readable schema: no assets query


def test_assess_needs_the_core_function_and_passes_the_clock(monkeypatch):
    from context_compiler import _core
    monkeypatch.delattr(_core, "catalog_usage_registry", raising=False)
    with pytest.raises(RuntimeError, match="core_too_old"):
        ur.assess([], [], NOW)
    got = []
    monkeypatch.setattr(_core, "catalog_usage_registry", lambda req: got.append(json.loads(req)) or '{"ok": true, "rows": []}',
                        raising=False)
    assert ur.assess([{"kind": "tool"}], [{"kind": "agent"}], NOW)["rows"] == []
    assert got[0] == {"now_s": NOW, "observed": [{"kind": "tool"}], "registered": [{"kind": "agent"}]}
    monkeypatch.setattr(_core, "catalog_usage_registry", lambda req: '{"ok": false, "error": "too_large"}', raising=False)
    with pytest.raises(RuntimeError, match="too_large"):
        ur.assess([], [], NOW)


def test_policy_facts_reads_the_last_edit_of_each_field():
    conn = FakeConn(migrations=[(2,)])
    real = conn.execute

    def execute(sql, params=None):
        if "FROM cc_assets" in sql:
            return Cur([("approved", "prod", "high", "listed", "ana")])
        if "cc_asset_governance_events" in sql:
            return Cur([("owner", "root", NOW)])
        return real(sql, params)

    conn.execute = execute
    f = ur.policy_facts(conn, "asset_1", {"privilege": "read", "source": "org_default", "capped": False})
    assert f["governance"] == {"status": "approved", "environment": "prod", "risk_class": "high", "visibility": "listed",
                               "owner": "ana"}
    assert f["edits"] == {"owner": {"actor": "root", "at_s": NOW}}
    assert f["access"]["privilege"] == "read"
    assert "governance" not in ur.policy_facts(FakeConn(migrations=[(1,)]), "asset_1", None)  # not migrated: said so, not guessed
    assert f["locks"] == [] and f["exceptions"] == []  # no policy tables behind the fake: no locks, never an error


def test_registered_facts_adds_the_schema_only_when_asked_for_the_roll_up():
    conn = FakeConn(migrations=[(2,)], assets=[("asset_1", "tool", "Bash", "approved", "low", "ana", "ns_a")])
    out = ur.registered_facts(conn, ["ns_a"], False, with_namespace=True)
    assert out[0]["namespace_id"] == "ns_a" and out[0]["owner"] == "ana"
    plain = FakeConn(migrations=[(1,)], assets=[("asset_1", "tool", "Bash", "ns_a")])
    assert ur.registered_facts(plain, ["ns_a"], False, with_namespace=True)[0]["namespace_id"] == "ns_a"
    without = FakeConn(migrations=[(2,)], assets=[("a", "tool", "B", "approved", "low", "x")])
    assert "namespace_id" not in ur.registered_facts(without, ["ns_a"], False)[0]


def test_attributed_only_is_sent_to_the_core_only_for_a_node_below_the_organization(monkeypatch):
    from context_compiler import _core
    got = []
    monkeypatch.setattr(_core, "catalog_usage_registry",
                        lambda req: got.append(json.loads(req)) or '{"ok": true, "rows": [], "tiles": []}', raising=False)
    ur.assess([], [], NOW)
    ur.assess([], [], NOW, attributed_only=True)
    ur.catalog_health([], [], NOW, True, attributed_only=True)
    ur.catalog_health([], [], NOW, True)
    assert ["attributed_only" in g for g in got] == [False, True, True, False]


# ---- the routes ----

class FakeDB:
    def __init__(self, conn):
        self.conn = conn
        self._pool = self

    def connection(self, timeout=None):
        return nullcontext(self.conn)


def _app(monkeypatch, conn):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from context_compiler import catalog, catalog_api, catalog_store as store
    nodes = [{"id": "org_default", "parent": None, "name": "Org"}, {"id": "cat_default", "parent": "org_default", "name": "C"},
             {"id": "ns_default", "parent": "cat_default", "name": "Default"}]
    snap = catalog.snapshot("local", nodes, 1)
    monkeypatch.setattr(store.SnapshotCache, "get", lambda self, c: snap)
    monkeypatch.setattr(store, "grants_for", lambda c, sub: [])
    monkeypatch.setattr(catalog_api, "_principal_dict", lambda: {"sub": "tester", "role": "admin"})
    app = FastAPI()
    app.state.install_mode = "local"
    catalog_api.register_routes(app, lambda: FakeDB(conn))
    return TestClient(app, raise_server_exceptions=False)


CORE_ANSWER = {"ok": True, "rows": [{"kind": "tool", "name": "Bash", "status": "shadow", "tags": ["shadow"], "calls": 4},
                                    {"kind": "agent", "name": "planner", "status": "unused", "tags": ["unused"], "calls": 0}],
               "health": {"shadow_count": 1}, "findings": [], "filter_counts": {"all": 2}, "constants": {"unused_days": 30, "new_days": 7}}


def test_registry_route_returns_rows_health_and_the_register_target_in_local_mode(monkeypatch):
    from context_compiler import _core
    asked = []
    monkeypatch.setattr(_core, "catalog_usage_registry", lambda req: asked.append(json.loads(req)) or json.dumps(CORE_ANSWER),
                        raising=False)
    conn = FakeConn(migrations=[(2,)], tools=[("Bash", NOW - 5, NOW - 1, 4)], assets=[])
    c = _app(monkeypatch, conn)
    body = c.get("/api/catalog/registry").json()
    assert [r["name"] for r in body["rows"]] == ["Bash", "planner"]
    assert body["health"] == {"shadow_count": 1}
    assert body["traffic"] == "shown" and body["register_namespace"] == "ns_default" and body["window_days"] == 30
    assert body["filters"] == list(ur.FILTERS)
    assert asked[0]["observed"][0]["name"] == "Bash"
    only = c.get("/api/catalog/registry?kind=agent").json()
    assert [r["name"] for r in only["rows"]] == ["planner"]
    assert c.get("/api/catalog/registry?kind=dataset").status_code == 400


def test_health_route_asks_the_core_for_the_strip_and_passes_whether_traffic_is_shown(monkeypatch):
    from context_compiler import _core
    asked = []
    answer = {"ok": True, "tiles": [{"key": "owned", "recorded": True}], "registered": 1, "filter_counts": {}, "traffic": "recorded",
              "window_days": 30}
    monkeypatch.setattr(_core, "catalog_usage_registry", lambda req: asked.append(json.loads(req)) or json.dumps(answer), raising=False)
    c = _app(monkeypatch, FakeConn(migrations=[(2,)], tools=[("Bash", NOW - 5, NOW - 1, 4)], assets=[]))
    body = c.get("/api/catalog/health").json()
    assert body["tiles"][0]["key"] == "owned" and body["mode"] == "local"
    assert asked[0]["op"] == "catalog_health" and asked[0]["traffic_shown"] is True and asked[0]["observed"][0]["name"] == "Bash"


def test_health_wrapper_refuses_an_old_core(monkeypatch):
    from context_compiler import _core
    monkeypatch.setattr(_core, "catalog_usage_registry", lambda req: '{"ok": true, "rows": []}', raising=False)
    with pytest.raises(RuntimeError):
        ur.catalog_health([], [], 1)


def test_effective_policy_route_is_a_404_for_an_unknown_asset_and_rejects_a_bad_id(monkeypatch):
    c = _app(monkeypatch, FakeConn(migrations=[(2,)]))
    assert c.get("/api/catalog/assets/not-an-id/effective-policy").status_code == 400
    from context_compiler import catalog_store as store
    monkeypatch.setattr(store, "asset_get", lambda conn, a: None)
    assert c.get("/api/catalog/assets/asset_0123456789abcdef/effective-policy").status_code == 404


# ---- reconciliation with the Tools page (needs a throwaway Postgres) ----

requires_postgres = pytest.mark.skipif(not os.environ.get("CC_TEST_POSTGRES_DSN"), reason="CC_TEST_POSTGRES_DSN not set")


@requires_postgres
def test_registry_calls_per_tool_equal_the_tools_page_for_the_same_window():
    """The registry's calls per tool name (folding mcp__ tools onto servers aside) equal the sum over outcomes of
    `/api/tool-decisions/summary` `by_tool` for the same window, on a real schema."""
    import time
    import uuid
    from datetime import datetime, timedelta, timezone
    from _scratch_pg import scratch_dsn
    import psycopg
    from context_compiler import tool_decisions_store as td
    with scratch_dsn("cc_reg") as dsn, psycopg.connect(dsn) as conn:
        conn.execute(td.TOOL_DECISIONS_DDL)
        now = int(time.time())
        rows = [("Bash", "approved", 1), ("Bash", "rejected_user", 2), ("Read", "approved", 5), ("Bash", "approved", 40)]
        for tool, outcome, days in rows:
            conn.execute(td.INSERT_SQL, td.insert_params({"request_id": str(uuid.uuid4()), "tool": tool, "outcome": outcome,
                                                         "created_at": now - days * 86400}))
        since = datetime.fromtimestamp(now - 30 * 86400, timezone.utc) - timedelta(seconds=1)
        page = {}
        for t in td.summary(conn, since)["by_tool"]:
            page[t["tool"]] = page.get(t["tool"], 0) + t["n"]
        mine = {r["name"]: r["calls"] for r in ur.observed_facts(conn, now) if r["kind"] == "tool"}
        assert mine == page == {"Bash": 3, "Read": 5}
