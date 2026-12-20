"""Account › Cost and workspace budget API (R2 slice 4, Task 8; spec 7.1, 7.2, 8) on a scratch Postgres database
(never ccdb), in shared mode: every route is in both tables; account routes are org-admin only; the workspace budget
route is 404 to non-members; a workspace's figure equals the Rust-priced sum of its usage rows and its Overview's
spend; rows plus unattributed equal the org total; savings are separate and equal their sources; budget status is
budget.rs'; writes validate and are audited once (by cost_store)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import budgets  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import cost_store as cs  # noqa: E402
from context_compiler import spend as sp  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
COST_ROUTES = {
    ("GET", "/api/account/cost"): ("config", ACCOUNT),
    ("GET", "/api/account/cost/{workspace_id}"): ("config", ACCOUNT),
    ("GET", "/api/account/budgets"): ("config", ACCOUNT),
    ("PUT", "/api/account/budgets/{workspace_id}"): ("config", ACCOUNT),
    ("DELETE", "/api/account/budgets/{workspace_id}"): ("config", ACCOUNT),
    ("GET", "/api/account/cost-settings"): ("config", ACCOUNT),
    ("PUT", "/api/account/cost-settings"): ("config", ACCOUNT),
    ("GET", "/api/w/{workspace_id}/budget"): ("read", WS_MEMBER),
    # gateway reconciliation (gateway_api) lives under /api/account/cost too
    ("GET", "/api/account/cost/reconciliation"): ("config", ACCOUNT),
    ("GET", "/api/account/cost/reconciliation/{gateway_id}"): ("config", ACCOUNT),
}


def _seed(conn, ws_ns: dict, users) -> dict:
    """Usage in each workspace's own namespace (a root run, Finance's with a subagent), a run with no workspace row
    (ws_default), unattributed rows (no run, unknown run), an unpriced model, rows before the 7-day window. Rows sit
    within the last hour so they fall in the current period too."""
    now = datetime.now(timezone.utc)
    runs = {}
    for key, (wid, ns) in ws_ns.items():
        rid = str(uuid.uuid4())
        runs[key] = [rid]
        conn.execute("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests,
                        compression_usd_saved) VALUES (%s, 't', %s, %s, %s, 1, %s)""",
                     (rid, OPUS, now - timedelta(hours=2), now - timedelta(minutes=2),
                      {"fin": 0.25, "sup": 0.125, "res": 0.5}[key]))
        wstore.attribute_run(conn, {"run_id": rid, "workspace": wid, "principal": users[key]})
        store.assign_runs(conn, ns, [rid], "setup")
    kid = str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at, ended_at,
                    requests, compression_usd_saved) VALUES (%s, %s, 'toolu_1', 't', %s, %s, %s, 1, 0.5)""",
                 (kid, runs["fin"][0], SONNET, now - timedelta(hours=1), now - timedelta(minutes=3)))
    runs["fin"].append(kid)
    dflt = str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests, compression_usd_saved)
                    VALUES (%s, 't', %s, %s, %s, 1, 1.0)""", (dflt, OPUS, now - timedelta(hours=1), now))
    rows = []  # (created_at, run, model, inp, cr, cw, out, turn)
    for i in range(10):
        rows.append((now - timedelta(minutes=50 - i), runs["fin"][0], OPUS, 10, 30_000 if i else 0, 800, 150, i + 1))
    for i in range(4):
        rows.append((now - timedelta(minutes=40 - i), kid, SONNET, 20, 9_000, 300, 90, i + 1))
    for i in range(5):
        rows.append((now - timedelta(minutes=30 - i), runs["sup"][0], SONNET, 50, 0, 2000, 70, i + 1))
    rows.append((now - timedelta(minutes=20), runs["sup"][0], "mystery-model-9", 10, 0, 0, 10, 6))  # unpriced
    for i in range(3):
        rows.append((now - timedelta(minutes=25 - i), runs["res"][0], OPUS, 40, 5_000, 600, 60, i + 1))
    for i in range(2):
        rows.append((now - timedelta(minutes=15 - i), dflt, OPUS, 5, 0, 500, 40, i + 1))
    for i in range(3):
        rows.append((now - timedelta(minutes=10 - i), None, OPUS, 100, 0, 1000, 30, None))
    rows.append((now - timedelta(minutes=5), str(uuid.uuid4()), OPUS, 7, 0, 0, 7, 1))  # run not in cc_runs
    for i in range(2):  # before the 7-day window
        rows.append((now - timedelta(days=10, minutes=-i), runs["fin"][0], OPUS, 1000, 0, 0, 1000, 100 + i))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                           cache_write_tokens, output_tokens, run_id, turn_seq, request_id)
                           VALUES (%s, 'agent', %s, %s, %s, %s, %s, %s, %s, %s)""",
                        [(t, m, a, b, d, o, run, turn, str(uuid.uuid4())) for t, run, m, a, b, d, o, turn in rows])
    return {"runs": runs, "default": dflt}


@pytest.fixture
def w(monkeypatch):
    """Finance, Support and Research workspaces, each bound to its own catalog (one namespace each) and holding its
    runs in that namespace. alice is a member of Finance, bob of Support, out of none; admin is an org admin."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_costapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            cats = {}
            for key, name in (("fin", "Finance"), ("sup", "Support"), ("res", "Research")):
                cid = store.create_catalog(conn, name, "setup")
                cats[key] = (cid, store.create_namespace(conn, cid, name + " runs", "setup"))
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"alice": Role.VIEWER, "bob": Role.VIEWER, "carol": Role.VIEWER, "out": Role.VIEWER,
                 "ops": Role.OPERATOR, "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws, ws_ns = {}, {}
            for key, member, name in (("fin", "alice", "Finance"), ("sup", "bob", "Support"),
                                      ("res", "carol", "Research")):
                cid, ns = cats[key]
                ws[key] = wstore.create_workspace(conn, name, "", [{"catalog": cid, "access": "read_write"}], None,
                                                  [users[member].name], [], False, "setup")
                ws_ns[key] = (ws[key], ns)
            seeded = _seed(conn, ws_ns, {"fin": users["alice"].name, "sup": users["bob"].name,
                                         "res": users["carol"].name})
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, ns={k: v[1] for k, v in ws_ns.items()},
                              runs=seeded["runs"], default_run=seeded["default"], c=remote_client(app))


def _call(w, who, method, path, body=None, headers=None):
    kw = {"headers": {**auth(w.users[who].token), **(headers or {})}}
    if body is not None:
        kw["json"] = body
    return w.c.request(method, path, **kw)


def _fill(path, w, **ids):
    for k, v in {"workspace_id": w.ws["fin"], **ids}.items():
        path = path.replace("{" + k + "}", v)
    return path


def _sql(w, q, args=(), commit=False):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        rows = cur.fetchall() if cur.description else []
        if commit:
            conn.commit()
        return rows


def _micros(usd) -> int:
    return int(round(float(usd) * 1_000_000))


def _family_spend(w, run_ids, since) -> dict:
    """The Rust-priced sum of a set of runs' usage rows created since `since`."""
    import psycopg
    pre = ("u.run_id IN (SELECT x.run_id FROM cc_llm_usage x WHERE x.created_at >= %(since)s "
           "AND x.run_id IS NOT NULL) AND u.run_id = ANY(%(ids)s::uuid[])")
    with psycopg.connect(w.dsn) as conn:
        return sp.spend(conn, pre, "'x'", {"since": since, "ids": run_ids}, post=sp.WINDOW_POST).get("x") or sp.empty()


def test_micros_is_the_exact_rounding_of_the_dollar_figure():
    """float -> micro-dollars is the float's exact value rounded half to even (Python's round(x, 6)), so a row's
    spend_micros always equals its spend_usd; `x * 1e6` rounds the product first and lands one micro off."""
    import math
    import random
    from context_compiler.cost_api import _usd, micros
    assert micros(586.1481695) == 586148169 == round(_usd(586.1481695) * 1e6)
    assert micros(0) == micros(None) == 0 and micros(12.5) == 12_500_000
    rng = random.Random(4)
    for _ in range(20_000):
        x = (rng.randrange(10 ** 10) + 0.5) / 1e6  # near the half-micro points
        assert micros(x) == round(_usd(x) * 1e6), x
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            micros(bad)


def _rows(body) -> dict:
    return {r["workspace_id"]: r for r in body["workspaces"]}


# --- tables and access -----------------------------------------------------------------------------------------------

def test_every_new_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    # the same rule test_workspace_api_pg.py uses to leave these routes to this file, so none escapes both tests
    def ours(path):
        return path.startswith(("/api/w/", "/api/account/")) and any(x in path for x in ("/cost", "/budget"))
    cost = {k for k in served if ours(k[1])}
    assert cost == set(COST_ROUTES)
    assert {k for k in ROUTE_SCOPES if ours(k[1])} == set(COST_ROUTES)
    assert {k for k in ROUTE_PERMISSIONS if ours(k[1])} == set(COST_ROUTES)
    for k, (perm, cls) in COST_ROUTES.items():
        assert ROUTE_PERMISSIONS[k] == perm and ROUTE_SCOPES[k] == cls, k


def test_account_cost_routes_refuse_non_admins_403(w):
    account = [k for k, (_, cls) in COST_ROUTES.items() if cls == ACCOUNT]
    for who in ("alice", "bob", "out", "ops"):  # members, a non-member and an operator (not an org admin)
        for method, path in account:
            body = {"limit_usd": "5"} if method == "PUT" and "budgets" in path else (
                {"cost_rules_fail": "closed"} if method == "PUT" else None)
            r = _call(w, who, method, _fill(path, w), body)
            assert r.status_code == 403, (who, method, path, r.text)
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspace_budgets")[0][0] == 0
    assert _sql(w, "SELECT cost_rules_fail FROM cc_cost_settings")[0][0] == "open"
    assert _call(w, "admin", "GET", "/api/account/cost").status_code == 200


def test_ws_budget_answers_404_to_non_members(w):
    path = "/api/w/{workspace_id}/budget"
    r = _call(w, "out", "GET", _fill(path, w))
    assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}
    r2 = _call(w, "bob", "GET", _fill(path, w))  # a member of another workspace
    assert (r2.status_code, r2.json()) == (r.status_code, r.json())
    r3 = _call(w, "alice", "GET", _fill(path, w, workspace_id="ws_0000000000000000"))
    assert (r3.status_code, r3.json()) == (r.status_code, r.json())
    ok = _call(w, "alice", "GET", _fill(path, w))
    assert ok.status_code == 200 and ok.json()["workspace_id"] == w.ws["fin"]


def test_a_foreign_workspace_id_is_404_like_a_missing_one(w):
    missing = "ws_0000000000000000"
    for method, path, body in (("GET", "/api/account/cost/{workspace_id}", None),
                               ("PUT", "/api/account/budgets/{workspace_id}", {"limit_usd": "5"})):
        r = _call(w, "admin", method, _fill(path, w, workspace_id=missing), body)
        assert (r.status_code, r.json()) == (404, {"error": "workspace_not_found"}), (method, path)
        bad = _call(w, "admin", method, _fill(path, w, workspace_id="not-a-ws"), body)
        assert (bad.status_code, bad.json()) == (404, {"error": "workspace_not_found"})
    r = _call(w, "admin", "DELETE", _fill("/api/account/budgets/{workspace_id}", w, workspace_id=missing))
    assert r.status_code == 404


def test_window_is_validated(w):
    r = _call(w, "admin", "GET", "/api/account/cost?window=1y")
    assert r.status_code == 400 and "1y" not in r.text
    for window in ("period", "7d", "30d", "90d"):
        assert _call(w, "admin", "GET", f"/api/account/cost?window={window}").json()["window"] == window


# --- one truth for money ---------------------------------------------------------------------------------------------

def test_workspace_totals_equal_priced_usage_and_the_overview(w):
    body = _call(w, "admin", "GET", "/api/account/cost?window=7d").json()
    since = datetime.fromisoformat(body["since"])
    rows = _rows(body)
    for key in ("fin", "sup", "res"):
        wid = w.ws[key]
        fam = _family_spend(w, w.runs[key], since)
        row = rows[wid]
        assert row["spend_micros"] == _micros(fam["cost_usd"]) and row["requests"] == fam["requests"], key
        assert row["cache_savings_usd"] == round(fam["cache_savings"], 6)
        # The workspace Overview for the same window (its runs sit in its own namespace).
        r = w.c.get("/api/overview", params={"since": body["since"]},
                    headers={**auth(w.users["admin"].token), "x-cc-workspace": wid})
        assert r.status_code == 200, r.text
        spend = r.json()["spend"]
        assert _micros(spend["cost"]) == row["spend_micros"], key
        assert spend["requests"] == row["requests"] and spend["unpriced_requests"] == row["unpriced_requests"]
        assert _micros(spend["cache_savings"]) == _micros(row["cache_savings_usd"])
    assert rows[w.ws["fin"]]["requests"] == 14  # root + subagent; rows before the window not counted
    assert rows[w.ws["sup"]]["unpriced_requests"] == 1
    # 0 rows counted in a foreign workspace: Finance's runs appear nowhere else
    assert sum(rows[w.ws[k]]["requests"] for k in ("sup", "res")) == 6 + 3


def test_a_relayed_row_counts_in_no_window_total_and_overview_equals_cost(w):
    """C3 R3 G15: the inner proxy of a AQ -> gateway -> AQ relay records usage that the outer request already
    charged; every window total (Account › Cost, the workspace Overview, the org Overview) leaves it out."""
    import psycopg
    rid = str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                        cache_write_tokens, output_tokens, run_id, turn_seq, request_id)
                        VALUES (NOW() - interval '1 minute', 'agent', %s, 10, 0, 800, 150, %s, 50, %s)""",
                     (OPUS, w.runs["fin"][0], rid))
        conn.execute("""INSERT INTO cc_request_gateways (request_id, gateway_id, direction, relay_of)
                        VALUES (%s, 'gw_0123456789abcdef', 'inbound', %s)""", (rid, str(uuid.uuid4())))
        conn.commit()
    body = _call(w, "admin", "GET", "/api/account/cost?window=7d").json()
    row = _rows(body)[w.ws["fin"]]
    assert row["requests"] == 14  # the relay row is not counted
    r = w.c.get("/api/overview", params={"since": body["since"]},
                headers={**auth(w.users["admin"].token), "x-cc-workspace": w.ws["fin"]})
    spend = r.json()["spend"]
    assert spend["requests"] == row["requests"] and _micros(spend["cost"]) == row["spend_micros"]
    with psycopg.connect(w.dsn) as conn:  # the org window (Overview's window query)
        org = sp.spend(conn, sp.WINDOW_PRE, "'all'", {"since": datetime.fromisoformat(body["since"])},
                       post=sp.WINDOW_POST)["all"]
    assert org["requests"] == body["totals"]["requests"] == 29


def test_rows_plus_unattributed_equal_the_org_total(w):
    import psycopg
    for window in ("7d", "period"):
        body = _call(w, "admin", "GET", f"/api/account/cost?window={window}").json()
        since = datetime.fromisoformat(body["since"])
        with psycopg.connect(w.dsn) as conn:
            org = sp.spend(conn, sp.WINDOW_PRE, "'all'", {"since": since}, post=sp.WINDOW_POST)["all"]
        rows = body["workspaces"] + [body["unattributed"]]
        assert sum(r["requests"] for r in rows) == org["requests"] == body["totals"]["requests"]
        assert abs(sum(r["spend_micros"] for r in rows) - _micros(org["cost_usd"])) <= len(rows)  # per-row rounding
        assert body["totals"]["spend_micros"] == _micros(org["cost_usd"])
        assert body["unattributed"]["requests"] == 4  # no run (3) and an unknown run (1)
        assert _rows(body)["ws_default"]["requests"] == 2
        for r in rows:  # a daily series per row that sums to it
            assert sum(d["requests"] for d in r["daily"]) == r["requests"]
            assert abs(sum(_micros(d["spend_usd"]) for d in r["daily"]) - r["spend_micros"]) <= len(r["daily"])


def test_cost_shape_matches_the_page(w):
    _call(w, "admin", "PUT", f"/api/account/budgets/{w.ws['fin']}", {"limit_usd": "1000", "enforce": "block"})
    body = _call(w, "admin", "GET", "/api/account/cost").json()
    assert {"window", "workspaces", "unattributed", "totals", "period"} <= set(body)
    fin = _rows(body)[w.ws["fin"]]
    assert {"workspace_id", "name", "spend_usd", "requests", "cache_savings_usd", "compression_savings_usd",
            "forecast_micros", "unpriced_requests", "warned", "blocked", "budget", "daily"} <= set(fin)
    assert fin["name"] == "Finance" and fin["budget"]["limit_usd"] == "1000.00"
    assert fin["budget"]["enforce"] == "block"
    assert {"action", "reason", "pct", "spent_micros", "limit_micros", "forecast_micros", "enforce",
            "resets_at_s"} <= set(fin["budget"]["status"])
    assert _rows(body)[w.ws["sup"]]["budget"] is None
    assert all(set(d) == {"day", "spend_usd", "requests", "cache_savings_usd"} for d in fin["daily"])


def test_budget_status_and_forecast_are_budget_rs(w, monkeypatch):
    _call(w, "admin", "PUT", f"/api/account/budgets/{w.ws['fin']}", {"limit_usd": "0.01", "enforce": "block"})
    body = _call(w, "admin", "GET", "/api/account/cost").json()
    fin = _rows(body)[w.ws["fin"]]
    spent = fin["period_spend_micros"]
    assert spent > 10_000  # over the $0.01 limit
    st = fin["budget"]["status"]
    assert st["spent_micros"] == spent and st["limit_micros"] == 10_000
    assert (st["action"], st["reason"]) == ("block", "budget_exhausted")
    # the same answer the binding gives directly; the forecast is forecast_of's
    direct = budgets.status_of({"workspace": w.ws["fin"], "limit_usd": "0.01", "warn_pct": 80, "enforce": "block"},
                               spent, st["resets_at_s"] - 1, "open")
    assert (direct["action"], direct["reason"], direct["limit_micros"]) == (st["action"], st["reason"], 10_000)
    # a blocked workspace cannot grow: budget.rs forecasts its period spend, and the org total counts it so
    assert fin["forecast_micros"] == st["forecast_micros"] == spent
    # the org forecast is the server's: the sum of budget.rs' forecasts over every workspace row
    t = body["totals"]
    assert t["forecast_micros"] == sum(r["forecast_micros"] for r in body["workspaces"]) > 0
    assert t["forecast_usd"] == round(t["forecast_micros"] / 1_000_000, 6)
    seen = []
    real = budgets.status_of
    monkeypatch.setattr(budgets, "status_of", lambda *a, **k: seen.append(a[1]) or real(*a, **k))
    _call(w, "admin", "GET", "/api/account/budgets")
    assert seen == [spent]
    member = _call(w, "alice", "GET", f"/api/w/{w.ws['fin']}/budget").json()
    assert member["spent_micros"] == spent and member["limit_micros"] == 10_000 and member["enforce"] == "block"
    assert member["status"]["reason"] == "budget_exhausted"


def test_savings_are_separate_and_match_their_sources(w):
    import psycopg
    body = _call(w, "admin", "GET", "/api/account/cost?window=7d").json()
    since = datetime.fromisoformat(body["since"])
    rows = _rows(body)
    with psycopg.connect(w.dsn) as conn:
        comp = cs.compression_savings(conn, since)
    assert rows[w.ws["fin"]]["compression_savings_usd"] == 0.75  # root 0.25 + subagent 0.5
    assert rows[w.ws["sup"]]["compression_savings_usd"] == 0.125
    assert rows["ws_default"]["compression_savings_usd"] == 1.0
    for wid, usd in comp.items():
        assert rows[wid]["compression_savings_usd"] == round(usd, 6)
    for key in ("fin", "sup", "res"):
        fam = _family_spend(w, w.runs[key], since)
        r = rows[w.ws[key]]
        assert r["cache_savings_usd"] == round(fam["cost_without_cache"] - fam["cost_usd"], 6)
        assert r["spend_usd"] == round(fam["cost_usd"], 6)  # neither saving is added into spend
    assert rows[w.ws["fin"]]["cache_savings_usd"] > 0
    assert body["unattributed"]["compression_savings_usd"] == 0


def test_workspace_detail_breakdowns(w):
    body = _call(w, "admin", "GET", f"/api/account/cost/{w.ws['fin']}?window=7d").json()
    org = _rows(_call(w, "admin", "GET", "/api/account/cost?window=7d").json())[w.ws["fin"]]
    assert body["spend_micros"] == org["spend_micros"] and body["requests"] == 14
    assert [p["principal_id"] for p in body["principals"]] == [w.users["alice"].name]
    assert {m["model"]: m["requests"] for m in body["models"]} == {OPUS: 10, SONNET: 4}
    assert abs(sum(m["spend_micros"] for m in body["models"]) - body["spend_micros"]) <= 2
    assert sum(d["requests"] for d in body["daily"]) == 14
    assert body["compression_savings_usd"] == 0.75 and body["budget"] is None


def test_reconciliation_reports_ledger_vs_usage(w):
    import psycopg
    body = _call(w, "admin", "GET", f"/api/account/cost/{w.ws['fin']}").json()
    rec = body["reconciliation"]
    usage = body["period_spend_micros"]
    assert rec == {"period": body["period"], "ledger_usd": 0.0, "ledger_micros": 0, "ledger_requests": 0,
                   "replicas": 0, "usage_usd": round(usage / 1e6, 6), "usage_micros": usage, "diff_pct": -100.0}
    with psycopg.connect(w.dsn) as conn:  # two replicas, together 1% over usage
        half = usage // 2
        cs.flush(conn, "r1", [{"workspace": w.ws["fin"], "period": body["period"], "micros": half, "requests": 7}])
        cs.flush(conn, "r2", [{"workspace": w.ws["fin"], "period": body["period"],
                               "micros": usage - half + usage // 100, "requests": 7}])
        conn.commit()
    rec = _call(w, "admin", "GET", f"/api/account/cost/{w.ws['fin']}").json()["reconciliation"]
    assert rec["ledger_micros"] == usage + usage // 100 and rec["replicas"] == 2 and rec["ledger_requests"] == 14
    assert rec["diff_pct"] == pytest.approx(100 * (usage // 100) / usage, abs=1e-3)


def test_outcome_counts_show_warned_and_blocked(w):
    import psycopg, time
    with psycopg.connect(w.dsn) as conn:
        cs.upsert_events(conn, {(int(time.time()), w.ws["sup"], "blocked"): 37,
                                (int(time.time()), w.ws["sup"], "warned"): 2})
        conn.commit()
    sup = _rows(_call(w, "admin", "GET", "/api/account/cost?window=7d").json())[w.ws["sup"]]
    assert (sup["warned"], sup["blocked"]) == (2, 37)


# --- writes ----------------------------------------------------------------------------------------------------------

def _audits(w, action):
    return _sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,))


def test_put_budget_validates_and_audits(w):
    wid = w.ws["fin"]
    for body in ({"limit_usd": "0"}, {"limit_usd": "1.001"}, {"limit_usd": "5", "warn_pct": 0},
                 {"limit_usd": "5", "enforce": "stop"}, {"warn_pct": 80}, {"limit_usd": "5", "extra": 1},
                 {"limit_usd": "abc<script>"}, {"limit_usd": -5}, {"limit_usd": "-5"}, {"limit_usd": 1e308},
                 {"limit_usd": 10_000_000.01}, {"limit_usd": "10000000.01"}, {"limit_usd": 10 ** 30},
                 {"limit_usd": 1e-07}, {"limit_usd": 0.1 + 0.2}, {"limit_usd": True}, {"limit_usd": None},
                 {"limit_usd": ["5"]}, {"limit_usd": "5", "warn_pct": 80.0}, {"limit_usd": "5", "warn_pct": True}):
        r = _call(w, "admin", "PUT", f"/api/account/budgets/{wid}", body)
        assert r.status_code == 400, (body, r.text)
        assert "<script>" not in r.text
    for raw in (b'{"limit_usd": NaN}', b'{"limit_usd": Infinity}', b'{"limit_usd": -Infinity}'):
        r = w.c.put(f"/api/account/budgets/{wid}", content=raw,
                    headers={**auth(w.users["admin"].token), "content-type": "application/json"})
        assert (r.status_code, r.json()) == (400, {"error": "invalid_limit"}), raw
    assert _sql(w, "SELECT COUNT(*) FROM cc_workspace_budgets")[0][0] == 0 and _audits(w, "budget.set") == []
    r = _call(w, "admin", "PUT", f"/api/account/budgets/{wid}", {"limit_usd": "500", "warn_pct": 75,
                                                                  "enforce": "block"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["limit_usd"] == "500.00" and out["warn_pct"] == 75 and out["enforce"] == "block"
    assert out["applies_within_s"] == 2 and out["updated_by"] == w.users["admin"].name
    audits = _audits(w, "budget.set")
    assert len(audits) == 1  # once: by cost_store, not a second row from the route
    actor, resource, detail = audits[0]
    assert actor == w.users["admin"].name and resource == wid
    assert json.loads(detail) == {"old": None, "new": {"limit_usd": "500.00", "warn_pct": 75, "enforce": "block"}}
    listed = _call(w, "admin", "GET", "/api/account/budgets").json()
    assert [b["workspace_id"] for b in listed["budgets"]] == [wid]
    row = listed["budgets"][0]
    assert row["budget_status"]["enforce"] == "block" and row["budget_status"]["reason"] == "within"
    assert row["workspace_status"] == "active" and "status" not in row  # neither state hides the other
    r = _call(w, "admin", "DELETE", f"/api/account/budgets/{wid}")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert len(_audits(w, "budget.delete")) == 1
    assert _call(w, "admin", "DELETE", f"/api/account/budgets/{wid}").status_code == 404
    assert len(_audits(w, "budget.delete")) == 1


def test_archived_workspace_409(w):
    import psycopg
    wid = w.ws["res"]
    assert _call(w, "admin", "PUT", f"/api/account/budgets/{wid}", {"limit_usd": "5"}).status_code == 200
    with psycopg.connect(w.dsn) as conn:
        wstore.update_workspace(conn, wid, "setup", status="archived")
        conn.commit()
    r = _call(w, "admin", "PUT", f"/api/account/budgets/{wid}", {"limit_usd": "6"})
    assert (r.status_code, r.json()) == (409, {"error": "workspace_archived"})
    listed = {b["workspace_id"]: b for b in _call(w, "admin", "GET", "/api/account/budgets").json()["budgets"]}
    assert listed[wid]["workspace_status"] == "archived"  # the archived badge survives the budget's status
    assert listed[wid]["limit_usd"] == "5.00" and listed[wid]["budget_status"]["workspace"] == wid
    row = _rows(_call(w, "admin", "GET", "/api/account/cost?window=7d").json())[wid]  # keeps its history
    assert row["status"] == "archived" and row["requests"] == 3


def test_cost_settings_read_write_and_audit(w):
    assert _call(w, "admin", "GET", "/api/account/cost-settings").json()["cost_rules_fail"] == "open"
    for body in ({"cost_rules_fail": "ajar"}, {}, {"cost_rules_fail": "closed", "x": 1}):
        assert _call(w, "admin", "PUT", "/api/account/cost-settings", body).status_code == 400
    r = _call(w, "admin", "PUT", "/api/account/cost-settings", {"cost_rules_fail": "closed"})
    assert r.status_code == 200 and r.json()["cost_rules_fail"] == "closed" and r.json()["changed"] is True
    assert r.json()["applies_within_s"] == 2
    assert _call(w, "admin", "PUT", "/api/account/cost-settings", {"cost_rules_fail": "closed"}).json()["changed"] \
        is False
    assert len(_audits(w, "cost_settings.set")) == 1
    assert _call(w, "admin", "GET", "/api/account/cost").json()["cost_rules_fail"] == "closed"


def test_member_budget_without_a_budget(w):
    r = _call(w, "bob", "GET", f"/api/w/{w.ws['sup']}/budget")
    assert r.status_code == 200
    b = r.json()
    assert b["limit_usd"] is None and b["enforce"] is None and b["status"]["reason"] == "no_budget"
    assert b["requests"] == 6 and b["unpriced_requests"] == 1 and b["compression_savings_usd"] == 0.125
    assert b["resets_at_s"] > datetime.now(timezone.utc).timestamp()
