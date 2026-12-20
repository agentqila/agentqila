"""Workspace scope (R2 slice 1, Task 8) on a scratch Postgres database (never ccdb): the Runs list, the 12 run routes,
Overview and Guard read X-CC-Workspace (default ws_default) and show only the workspace's runs; a foreign run reads as
missing; a non-member gets an empty list; parts with no run key are named in `org_only`; local mode is unchanged."""
from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard import scope as scope_mod  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, RUN, WORKSPACE  # noqa: E402
from _dash import AlertJobsStub, auth, make_user, remote_client  # noqa: E402

RUN_PATHS = sorted(p for (m, p), cls in ROUTE_SCOPES.items() if cls == RUN)
#: Response keys that describe the request, not data.
OVERVIEW_META = {"since", "hours", "org_only", "workspace", "definitions"}  # definitions: the shared metric definitions, static text
#: Overview parts filtered to the workspace's runs.
OVERVIEW_FILTERED = {"spend", "cache", "runs", "safety", "compression", "top_runs",
                     "evaluation", "observability",  # _overview_eval_obs reads with the workspace run-family filter
                     "origin_coverage"}  # query_origin_coverage(start, f): only the workspace's run families


def _run(conn, parent=None, cost=1.0):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title, cost_usd) VALUES (%s, %s, %s, %s)",
                 (rid, parent, f"synthetic {rid[:8]}", cost))
    return rid


def _attribute(conn, ws, run_ids):
    for r in run_ids:
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (r, ws))


@pytest.fixture
def ws_world(monkeypatch):
    """Finance (Payroll) and Support (Tier 1); ws_fin bound to Finance, ws_sup bound to Support, ws_default bound to
    every catalog (the migration). Runs: 3 in ws_fin, 2 in ws_sup, 2 in ws_default assigned to Payroll (so the
    namespace alone would not tell them apart) and a subagent of a ws_fin run. fin: member of ws_fin with content on
    Finance; sup: member of ws_sup with read on Support; finadm: admin of ws_fin; admin: org admin."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_wsscope") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin_cat = store.create_catalog(conn, "Finance", "setup")
            sup_cat = store.create_catalog(conn, "Support", "setup")
            fin_ns = store.create_namespace(conn, fin_cat, "Payroll", "setup")
            sup_ns = store.create_namespace(conn, sup_cat, "Tier 1", "setup")
            fin_runs = [_run(conn) for _ in range(3)]
            sup_runs = [_run(conn) for _ in range(2)]
            default_runs = [_run(conn) for _ in range(2)]
            child = _run(conn, parent=fin_runs[0])
            store.assign_runs(conn, fin_ns, fin_runs + default_runs, "setup")
            store.assign_runs(conn, sup_ns, sup_runs, "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)  # runs the R2 migration: ws_default bound to every catalog above
        users = {name: make_user(app, role) for name, role in
                 (("fin", Role.OPERATOR), ("sup", Role.VIEWER), ("finadm", Role.VIEWER), ("admin", Role.ADMIN))}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(u.name, r, True) for u, r in
                                       ((users["fin"], "operator"), (users["sup"], "viewer"),
                                        (users["finadm"], "viewer"), (users["admin"], "admin"))], complete=False)
            ws_fin = wstore.create_workspace(conn, "Finance WS", "", [{"catalog": fin_cat, "access": "read_write"}],
                                             fin_ns, [users["fin"].name], [users["finadm"].name], False, "setup")
            ws_sup = wstore.create_workspace(conn, "Support WS", "", [{"catalog": sup_cat, "access": "read_write"}],
                                             sup_ns, [users["sup"].name], [], False, "setup")
            store.set_grant(conn, users["fin"].name, fin_cat, "content", "setup")
            store.set_grant(conn, users["finadm"].name, fin_cat, "read", "setup")
            store.set_grant(conn, users["sup"].name, sup_cat, "read", "setup")
            _attribute(conn, ws_fin, fin_runs)
            _attribute(conn, ws_sup, sup_runs)
            # usage: one row on a ws_fin run, one on a ws_sup run, one unattributed
            for rid in (fin_runs[1], sup_runs[0], None):
                conn.execute("INSERT INTO cc_llm_usage (run_id, model, input_tokens, output_tokens) "
                             "VALUES (%s, 'claude-sonnet-4-5', 100, 10)", (rid,))
            # guard events: one per workspace
            for rid, msg in ((fin_runs[0], "fin warn"), (sup_runs[0], "sup warn"), (default_runs[0], "default warn")):
                conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) "
                             "VALUES (%s, %s, 'session_usd', 'warn', %s)", (rid, rid, msg))
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws_fin=ws_fin, ws_sup=ws_sup, fin_ns=fin_ns,
                              sup_ns=sup_ns, fin_cat=fin_cat, sup_cat=sup_cat, fin=fin_runs, sup=sup_runs,
                              default=default_runs, child=child)


def _get(w, who, path, ws=None, **headers):
    h = {**auth(w.users[who].token), **headers}
    if ws is not None:
        h["X-CC-Workspace"] = ws
    return remote_client(w.app).get(path, headers=h)


def _listed(w, who, ws=None, **headers):
    r = _get(w, who, "/api/runs", ws, **headers)
    assert r.status_code == 200, r.text
    return {x["run_id"] for x in r.json()["runs"]}


@requires_postgres
def test_a_member_lists_only_runs_of_the_workspace(ws_world):
    w = ws_world
    assert _listed(w, "fin", w.ws_fin) == set(w.fin)  # not the ws_default runs assigned to the same schema
    assert _listed(w, "sup", w.ws_sup) == set(w.sup)
    assert _listed(w, "finadm", w.ws_fin) == set(w.fin)
    assert _listed(w, "admin", w.ws_fin) == set(w.fin)
    assert _listed(w, "admin", w.ws_sup) == set(w.sup)
    assert _listed(w, "admin") == set(w.default)  # no header: ws_default
    assert _listed(w, "admin", "ws_default") == set(w.default)
    # X-CC-Scope narrows within the workspace; a catalog not bound to it shows nothing
    assert _listed(w, "admin", w.ws_fin, **{"X-CC-Scope": w.fin_ns}) == set(w.fin)
    assert _listed(w, "admin", w.ws_fin, **{"X-CC-Scope": w.sup_cat}) == set()


@requires_postgres
def test_a_non_member_gets_an_empty_list_not_an_error(ws_world):
    w = ws_world
    assert _listed(w, "sup", w.ws_fin) == set()
    assert _listed(w, "fin", w.ws_sup) == set()
    assert _listed(w, "fin") == set()  # fin is not a member of ws_default
    for bogus in ("ws_0000000000000000", "not a workspace!", "x" * 300):
        assert _listed(w, "fin", bogus) == set()
        assert _listed(w, "admin", bogus) == set()


@requires_postgres
def test_a_foreign_run_reads_as_missing_on_every_run_route(ws_world):
    w = ws_world
    # Every RUN-class route, listed (not counted) so a newly added run route fails here with a clear diff. Each is
    # RUN-class, and the loop below proves a foreign run reads as 404 on every one: the guarantee is kept, not loosened.
    # /tool-graph, /lineage and /eta were registered before the old count of 12 was updated; /time-use is Task 5's;
    # /delegation and /plan (agent-planning Task 4) read the run's family like /agents, so they are RUN-class too.
    assert RUN_PATHS == sorted("/api/runs/{run_id}" + t for t in (
        "", "/requests", "/context", "/quality", "/timeline", "/warnings", "/warnings/{component}", "/health",
        "/time-use", "/agents", "/tool-graph", "/advisor", "/guard", "/handoffs", "/lineage", "/eta",
        "/delegation", "/plan", "/tool-calls/{span_id}",
        # run interventions (GET + POST share a path, so it is listed twice), run controls, the execution tree and the
        # flight recorder were registered later; each is RUN-class and the loop below proves a foreign run reads as 404.
        "/controls", "/execution", "/flight-recorder", "/interventions", "/interventions",
        # the evaluation trace viewer (E7): spans and score evidence of one run, RUN-class like the rest
        "/trace-view",
        # the six node signals of the run timeline: numbers only, RUN-class
        "/signals", "/actions"))
    cases = [("fin", w.ws_fin, w.sup[0]),      # another workspace's run
             ("fin", w.ws_sup, w.sup[0]),      # a workspace fin is not a member of
             ("fin", w.ws_fin, w.default[0]),  # same schema, but the run is in ws_default
             ("admin", w.ws_sup, w.fin[0])]    # even an org admin: the run is not in the request's workspace
    for who, ws, rid in cases:
        for path in RUN_PATHS:
            span = str(uuid.uuid4())  # one fixed span id per iteration, so both URLs differ only in the run id
            url = path.replace("{run_id}", rid).replace("{component}", "guard").replace("{span_id}", span)
            r = _get(w, who, url, ws)
            missing = _get(w, who, path.replace("{run_id}", str(uuid.uuid4())).replace("{component}", "guard").replace("{span_id}", span), ws)
            assert r.status_code == 404 and r.json() == {"error": "run not found"}, (who, path, r.status_code, r.text)
            assert missing.status_code == 404 and missing.content == r.content, (who, path)
    assert _get(w, "fin", f"/api/runs/{w.fin[0]}", w.ws_fin).status_code == 200
    assert _get(w, "fin", f"/api/runs/{w.child}", w.ws_fin).status_code == 200  # follows its root's workspace
    assert _get(w, "admin", f"/api/runs/{w.default[0]}").status_code == 200


@requires_postgres
def test_overview_tiles_are_filtered_or_listed_org_only(ws_world):
    w = ws_world
    r = _get(w, "fin", "/api/overview", w.ws_fin)
    assert r.status_code == 200, r.text
    d = r.json()
    org_only = set(d["org_only"])
    assert org_only and not (org_only & OVERVIEW_FILTERED)
    assert set(d) - OVERVIEW_META <= OVERVIEW_FILTERED, "every key is filtered or listed org_only"
    assert not (org_only & set(d)), "org-only parts are left out for a non-org-admin"
    assert d["runs"]["count"] == 3 and d["runs"]["subagents"] + d["runs"]["side_calls"] == 1
    assert {x["run_id"] for x in d["top_runs"]} == set(w.fin)
    assert d["spend"]["requests"] == 1 and "unattributed_usd" not in d["spend"]
    a = _get(w, "admin", "/api/overview", w.ws_fin).json()
    assert set(a["org_only"]) == org_only and org_only <= set(a), "org admins get them, still listed"
    assert set(a) - OVERVIEW_META <= OVERVIEW_FILTERED | org_only
    assert a["runs"]["count"] == 3 and a["spend"]["requests"] == 1
    s = _get(w, "sup", "/api/overview", w.ws_sup).json()
    assert s["runs"]["count"] == 2 and {x["run_id"] for x in s["top_runs"]} == set(w.sup)
    # a non-member sees zeros, not another workspace's numbers (and the cache keys keep them apart)
    n = _get(w, "sup", "/api/overview", w.ws_fin).json()
    assert n["runs"]["count"] == 0 and n["top_runs"] == [] and n["spend"]["requests"] == 0


@requires_postgres
def test_guard_events_and_summary_are_filtered(ws_world):
    w = ws_world
    ev = _get(w, "fin", "/api/guard/events", w.ws_fin).json()["events"]
    assert [e["message"] for e in ev] == ["fin warn"]
    assert _get(w, "fin", f"/api/guard/events?run={w.sup[0]}", w.ws_fin).json()["events"] == []
    assert [e["message"] for e in _get(w, "sup", "/api/guard/events", w.ws_sup).json()["events"]] == ["sup warn"]
    assert [e["message"] for e in _get(w, "admin", "/api/guard/events").json()["events"]] == ["default warn"]
    assert _get(w, "sup", "/api/guard/events", w.ws_fin).json()["events"] == []
    s = _get(w, "fin", "/api/guard/summary", w.ws_fin).json()
    assert (s["warnings"], s["blocks"]) == (1, 0)
    assert (lambda x: (x["warnings"], x["blocks"]))(_get(w, "sup", "/api/guard/summary", w.ws_fin).json()) == (0, 0)


@requires_postgres
def test_a_runless_budget_event_shows_in_its_workspace_guard_view(ws_world):
    """An OpenAI-path budget event has no run: the proxy's sink records its request's workspace
    (cc_guard_event_workspaces), so that workspace's Guard view shows it, and no other's; a rule firing that predates
    it does not hide it (budget events are never firings)."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_rule_firings (created_at, rule_id, mode) "
                     "VALUES (NOW() - interval '1 hour', 'builtin.session_usd', 'shadow')")
        conn.commit()
    sink = PostgresSink(w.dsn)
    try:
        for ws, msg in ((w.ws_fin, "fin budget"), (w.ws_sup, "sup budget")):
            sink.emit_guard_event({"run_id": None, "root_run_id": None, "request_id": str(uuid.uuid4()),
                                   "kind": "budget", "action": "block", "message": msg, "usd": 10.0,
                                   "workspace": ws})
        sink.emit_guard_event({"run_id": None, "root_run_id": None, "request_id": str(uuid.uuid4()),
                               "kind": "budget", "action": "warn", "message": "no workspace", "usd": 1.0})
        assert sink.flush(10.0) and sink.failed == 0
    finally:
        sink.close()
    ev = _get(w, "fin", "/api/guard/events", w.ws_fin).json()["events"]
    assert [e["message"] for e in ev] == ["fin budget"]  # "fin warn" is newer than the first firing: hidden
    assert ev[0]["kind"] == "budget" and ev[0]["run_id"] is None
    assert [e["message"] for e in _get(w, "sup", "/api/guard/events", w.ws_sup).json()["events"]] == [
        "sup budget"]
    assert _get(w, "sup", "/api/guard/events", w.ws_fin).json()["events"] == []  # not a member
    assert "fin budget" not in [e["message"] for e in _get(w, "admin", "/api/guard/events").json()["events"]]
    s = _get(w, "fin", "/api/guard/summary", w.ws_fin).json()
    assert (s["warnings"], s["blocks"]) == (0, 1)
    # a selection that shows nothing in the workspace shows no workspace event either
    assert _get(w, "admin", "/api/guard/events", w.ws_fin, **{"X-CC-Scope": w.sup_cat}).json()["events"] == []


@requires_postgres
def test_workspace_classes_member_manage_and_account(ws_world):
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        snap = store.SnapshotCache("shared").get(conn)
        who = {k: scope_mod.principal_of(conn, {"sub": w.users[k].name, "role": r})[1]
               for k, r in (("fin", "operator"), ("sup", "viewer"), ("finadm", "viewer"), ("admin", "admin"))}
    p = {k: {"sub": w.users[k].name, "role": who[k]["role"]} for k in who}

    def check(cls, k, ws):
        out = scope_mod.check_workspace_class(snap, who[k], p[k], cls, ws)
        return None if out is None else (out.status_code, out.body)

    nf = (404, b'{"error":"workspace_not_found"}')
    assert check(scope_mod.WS_MEMBER, "fin", w.ws_fin) is None
    assert check(scope_mod.WS_MEMBER, "sup", w.ws_fin) == nf
    assert check(scope_mod.WS_MEMBER, "fin", "ws_0000000000000000") == nf
    assert check(scope_mod.WS_MEMBER, "fin", "bad id!") == nf
    assert check(scope_mod.WS_MEMBER, "admin", w.ws_sup) is None
    assert check(scope_mod.WS_MANAGE, "finadm", w.ws_fin) is None
    assert check(scope_mod.WS_MANAGE, "admin", w.ws_fin) is None
    assert check(scope_mod.WS_MANAGE, "fin", w.ws_fin) == (403, b'{"error":"ws_admin_required"}')
    assert check(scope_mod.WS_MANAGE, "sup", w.ws_fin) == nf
    assert check(scope_mod.ACCOUNT, "admin", None) is None
    for k in ("fin", "finadm", "sup"):
        assert check(scope_mod.ACCOUNT, k, None) == (403, b'{"error":"account_only"}')


@requires_postgres
def test_catalog_reads_inside_a_workspace_are_limited_to_bound_catalogs(ws_world):
    w = ws_world
    ids = {n["id"] for n in _get(w, "admin", "/api/catalog/tree", w.ws_fin).json()["nodes"]}
    assert w.fin_cat in ids and w.fin_ns in ids and w.sup_cat not in ids and w.sup_ns not in ids
    assert {w.fin_cat, w.sup_cat} <= {n["id"] for n in _get(w, "admin", "/api/catalog/tree").json()["nodes"]}
    assert _get(w, "admin", f"/api/catalog/nodes/{w.sup_ns}", w.ws_fin).status_code == 404
    assert _get(w, "fin", f"/api/catalog/nodes/{w.fin_ns}", w.ws_fin).json()["readable"] is True
    assert w.fin_ns not in {n["id"] for n in _get(w, "sup", "/api/catalog/tree", w.ws_fin).json()["nodes"]}


def test_token_permission_is_held_by_every_account_role():
    for role in (r for r in Role.ALL if r != Role.CUSTODIAN):  # the custodian role holds the custody actions only
        assert Role.has_permission(role, "token"), role
    assert not Role.has_permission(Role.PUSHER, "token")


def test_the_three_data_routes_are_workspace_scoped():
    for path in ("/api/overview", "/api/guard/events", "/api/guard/summary"):
        assert ROUTE_SCOPES[("GET", path)] == WORKSPACE


class _Conn:
    def __init__(self, seen):
        self.seen = seen

    def execute(self, sql, params=None):
        self.seen.append(sql)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)


class _Pool:
    def __init__(self, seen):
        self.seen = seen

    @contextlib.contextmanager
    def connection(self):
        yield _Conn(self.seen)


def test_local_mode_runs_sql_is_byte_identical():
    seen: list = []
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool(seen)
    db.query_runs("2026-01-01", 100, "recent", "", "")
    assert seen[0] == server.RUN_LIST_SQL.format(order=server.RUN_SORTS["recent"])
    seen.clear()
    db.query_runs("2026-01-01", 100, "recent", "", "", namespaces=["ns_a"], workspace="ws_x")
    assert store.RUN_WORKSPACE_FILTER in seen[0] and store.RUN_SCOPE_FILTER in seen[0]


def test_local_mode_passes_every_class_and_refuses_other_workspaces(monkeypatch):
    class FakeDB(AlertJobsStub):
        read_only = False
        _pool = _Pool([])
        calls: list = []

        def query_runs(self, since, limit, sort, client, origin=""):  # no `namespaces`: local mode never passes it
            FakeDB.calls.append((limit, sort))
            return []

        def guard_counts(self, ids):
            return {}

        def guard_events(self, run=None, limit=100):  # no `runs_filter` in local mode
            return []

    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app("", bind_host="127.0.0.1")
    assert app.state.install_mode == "local"
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    h = auth(viewer.token)
    assert c.get("/api/runs", headers=h).status_code == 200
    assert c.get("/api/runs", headers={**h, "X-CC-Workspace": "ws_default"}).status_code == 200
    assert FakeDB.calls == [(100, "recent"), (100, "recent")]
    assert c.get("/api/guard/events", headers=h).json() == {"events": []}
    r = c.get("/api/runs", headers={**h, "X-CC-Workspace": "ws_other"})
    assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}
    r = c.get(f"/api/runs/{uuid.uuid4()}", headers={**h, "X-CC-Workspace": "ws_other"})
    assert r.status_code == 404 and r.json() == {"error": "run not found"}


# ── Spend endpoints follow the caller's run set (Task 5c, Decision 24: least privilege) ──

SPEND_ROUTES = ("/api/llm-usage", "/api/llm-usage/calls", "/api/llm-usage/cache-health", "/api/ask-first")
HAIKU = "claude-haiku-4-5"


def _spend_seed(w):
    """On top of ws_world (one sonnet row on fin[1], one on sup[0], one with no run): a span on fin[1] with 3 sonnet
    calls and 1 untimed haiku call; a span on sup[0] with 2 sonnet calls; 25 timed haiku calls on sup[0] (the only
    measured haiku speed sample); one ask-first event per workspace. fin = 5 calls, sup = 28, no run = 1."""
    import psycopg
    fin_span, sup_span = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        for span, rid in ((fin_span, w.fin[1]), (sup_span, w.sup[0])):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata)
                            VALUES (%s, 'h-test', NOW() - INTERVAL '1 hour', NOW(), %s, 'run', 'main', '{}'::jsonb)""",
                         (span, rid))
        ins = ("INSERT INTO cc_llm_usage (created_at, run_id, span_id, model, input_tokens, output_tokens, request_id, "
               "turn_seq, output_timing_basis, thinking_ms, answer_ms, tool_request_ms, thinking_tokens, text_tokens, "
               "tool_tokens, output_split_basis) VALUES (NOW() - make_interval(mins => %s), %s, %s, %s, 100, 100, %s, "
               "%s, %s, %s, %s, %s, 50, 50, 0, %s)")
        for k in range(3):
            conn.execute(ins, (30 - k, w.fin[1], fin_span, "claude-sonnet-4-5", str(uuid.uuid4()), k + 1,
                               None, None, None, None, "none"))
        conn.execute(ins, (20, w.fin[1], fin_span, HAIKU, str(uuid.uuid4()), 4, None, None, None, None, "estimated"))
        for k in range(2):
            conn.execute(ins, (30 - k, w.sup[0], sup_span, "claude-sonnet-4-5", str(uuid.uuid4()), k + 1,
                               None, None, None, None, "none"))
        for k in range(25):  # sup's timed calls: 100 tokens in 1 s
            conn.execute(ins, (40 + k, w.sup[0], None, HAIKU, str(uuid.uuid4()), 10 + k,
                               "measured", 100, 900, 0, "measured"))
        for span, rid in ((fin_span, w.fin[1]), (sup_span, w.sup[0])):
            conn.execute("INSERT INTO cc_ask_first_events (span_id, run_id, mode, action) VALUES (%s, %s, 'on', 'passed')",
                         (span, rid))
        conn.commit()
    return fin_span, sup_span


def _usage(w, who, ws, q="hours=24"):
    r = _get(w, who, "/api/llm-usage?" + q, ws)
    assert r.status_code == 200, r.text
    return r.json()


def _speed(d, model=HAIKU):
    return next((m.get("speed_basis"), m.get("speed_samples")) for m in d["models"] if m["model"] == model)


def test_spend_routes_are_workspace_scoped():
    # Decision 24: the spend reads count the caller's workspace run set in shared mode (least privilege)
    for path in SPEND_ROUTES:
        assert ROUTE_SCOPES[("GET", path)] == WORKSPACE, path


@requires_postgres
def test_spend_totals_follow_the_workspace_run_set(ws_world):
    w = ws_world
    _spend_seed(w)
    fin, sup = _usage(w, "fin", w.ws_fin), _usage(w, "sup", w.ws_sup)  # the same URL, two principals: no shared cache
    assert fin["totals"]["requests"] == 5 and sup["totals"]["requests"] == 28
    assert {m["model"] for m in fin["models"]} == {"claude-sonnet-4-5", HAIKU}
    assert _usage(w, "sup", w.ws_fin)["totals"]["requests"] == 0  # a non-member: nothing, not the cached fin answer
    assert _usage(w, "fin", w.ws_fin)["totals"]["requests"] == 5
    db = server._DashboardDB(w.dsn)
    try:  # local mode (no filter): every row, the no-run call included; the workspaces + the no-run call make it up
        org = db.query_llm_usage(24)
        assert org["totals"]["requests"] == fin["totals"]["requests"] + sup["totals"]["requests"] + 1
        assert org["totals"]["cost"] == pytest.approx(fin["totals"]["cost"] + sup["totals"]["cost"]
                                                       + db.query_llm_usage(24)["split"]["unattributed"]["cost_usd"])
        assert "unattributed" not in fin["split"]  # calls with no run belong to no workspace
        # the speed sample: fin's haiku has no timed calls of its own, so sup's 25 are not used
        assert _speed(fin) == ("default", 0) and _speed(sup) == ("measured_median", 25)
        assert _speed(org) == ("measured_median", 25)
    finally:
        db._pool.close()


@requires_postgres
def test_spend_span_reads_and_calls_hide_a_foreign_run(ws_world):
    w = ws_world
    fin_span, sup_span = _spend_seed(w)
    assert _usage(w, "fin", w.ws_fin, f"span_id={sup_span}")["totals"]["requests"] == 0
    assert _usage(w, "fin", w.ws_fin, f"span_id={fin_span}")["totals"]["requests"] == 4
    r = _get(w, "fin", f"/api/llm-usage/calls?span_id={sup_span}", w.ws_fin)
    assert r.status_code == 200 and r.json()["calls"] == []
    calls = _get(w, "fin", f"/api/llm-usage/calls?span_id={fin_span}", w.ws_fin).json()["calls"]
    assert len(calls) == 4
    haiku = [c for c in calls if c["model"] == HAIKU]
    if haiku and "output_timing" in haiku[0]:
        assert haiku[0]["output_timing"]["speed_basis"] == "default"  # not sup's measured speed
    assert len(_get(w, "sup", f"/api/llm-usage/calls?span_id={sup_span}", w.ws_sup).json()["calls"]) == 2
    db = server._DashboardDB(w.dsn)
    try:  # local mode unchanged
        local = [c for c in db.query_llm_calls(fin_span)["calls"] if c["model"] == HAIKU]
        if local and "output_timing" in local[0]:
            assert local[0]["output_timing"]["speed_basis"] == "measured_median"
    finally:
        db._pool.close()


@requires_postgres
def test_cache_health_and_ask_first_follow_the_workspace_run_set(ws_world):
    w = ws_world
    fin_span, sup_span = _spend_seed(w)
    calls = lambda d: sum(c["calls"] for c in d["conversations"])  # noqa: E731
    fin = _get(w, "fin", "/api/llm-usage/cache-health", w.ws_fin).json()
    sup = _get(w, "sup", "/api/llm-usage/cache-health", w.ws_sup).json()
    assert calls(fin) == 5 and calls(sup) == 28
    assert calls(_get(w, "sup", "/api/llm-usage/cache-health", w.ws_fin).json()) == 0
    a = _get(w, "fin", "/api/ask-first", w.ws_fin).json()
    assert [e["span_id"] for e in a["events"]] == [fin_span] and a["events"][0]["run_llm_calls"] == 4
    assert [e["span_id"] for e in _get(w, "sup", "/api/ask-first", w.ws_sup).json()["events"]] == [sup_span]
    assert _get(w, "sup", "/api/ask-first", w.ws_fin).json()["events"] == []
    db = server._DashboardDB(w.dsn)
    try:  # local mode: every row
        assert calls(db.query_cache_health(24)) == 34 and len(db.query_ask_first(24)["events"]) == 2
    finally:
        db._pool.close()


def _orphan_and_unknown(w):
    """An orphan call (a run id with no cc_runs row) in the window, next to ws_world's no-run call."""
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_llm_usage (run_id, model, input_tokens, output_tokens) "
                     "VALUES (%s, 'claude-sonnet-4-5', 100, 10)", (str(uuid.uuid4()),))
        conn.commit()


@requires_postgres
def test_org_admin_default_is_the_selected_workspace_and_scope_org_is_explicit(ws_world):
    w = ws_world
    fin_span, sup_span = _spend_seed(w)
    _orphan_and_unknown(w)
    assert _usage(w, "admin", w.ws_fin)["totals"]["requests"] == 5  # the default: the selected workspace only
    assert _usage(w, "admin", w.ws_sup)["totals"]["requests"] == 28
    org = _usage(w, "admin", w.ws_fin, "hours=24&scope=org")
    assert org["totals"]["requests"] == 35 and "unattributed" in org["split"]  # 5 + 28 + no run + orphan
    assert _speed(org) == ("measured_median", 25)  # the org view's speed sample is org-wide
    assert _usage(w, "admin", w.ws_fin, "hours=24&scope=workspace")["totals"]["requests"] == 5
    assert len(_get(w, "admin", f"/api/llm-usage/calls?span_id={sup_span}&scope=org", w.ws_fin).json()["calls"]) == 2
    hc = _get(w, "admin", "/api/llm-usage/cache-health?scope=org", w.ws_fin).json()
    assert sum(c["calls"] for c in hc["conversations"]) == 35
    assert len(_get(w, "admin", "/api/ask-first?scope=org", w.ws_fin).json()["events"]) == 2
    for path in ("/api/llm-usage?scope=org", f"/api/llm-usage/calls?span_id={fin_span}&scope=org",
                 "/api/llm-usage/cache-health?scope=org", "/api/ask-first?scope=org"):
        r = _get(w, "fin", path, w.ws_fin)
        assert r.status_code == 403 and r.json()["error"] == "org_wide_view", path
        assert _get(w, "admin", path.replace("scope=org", "scope=everything"), w.ws_fin).status_code == 400


@requires_postgres
def test_orphan_and_unknown_client_rows_stay_out_of_the_workspace_view(ws_world):
    w = ws_world
    import psycopg
    _spend_seed(w)
    _orphan_and_unknown(w)
    with psycopg.connect(w.dsn) as conn:  # the runs get a named client: only the no-run and orphan rows are unknown
        conn.execute("UPDATE cc_runs SET client = 'claude_code'")
        conn.commit()
    assert _usage(w, "fin", w.ws_fin)["totals"]["requests"] == 5  # the orphan and the no-run call are not fin's
    assert _usage(w, "fin", w.ws_fin, "hours=24&clients=(unknown)")["totals"]["requests"] == 0
    assert _usage(w, "admin", w.ws_fin, "hours=24&clients=(unknown)")["totals"]["requests"] == 0
    assert _usage(w, "admin", w.ws_fin, "hours=24&clients=(unknown)&scope=org")["totals"]["requests"] == 2


@requires_postgres
def test_spend_cache_never_shared_by_workspaces_with_the_same_namespaces(ws_world):
    import psycopg
    w = ws_world
    _spend_seed(w)
    with psycopg.connect(w.dsn) as conn:  # a second workspace on the same catalog and namespace, with no runs
        twin = wstore.create_workspace(conn, "Finance twin", "", [{"catalog": w.fin_cat, "access": "read_write"}],
                                       w.fin_ns, [w.users["fin"].name], [], False, "setup")
        conn.commit()
    assert _usage(w, "admin", w.ws_fin)["totals"]["requests"] == 5
    assert _usage(w, "admin", twin)["totals"]["requests"] == 0  # same URL, same namespaces: only the workspace differs
    assert _usage(w, "fin", twin)["totals"]["requests"] == 0
    assert _usage(w, "fin", w.ws_fin)["totals"]["requests"] == 5


def _chips_match(w, who, ws, extra=""):
    import urllib.parse
    r = _get(w, who, "/api/clients?hours=24" + extra, ws)
    assert r.status_code == 200, r.text
    chips = r.json()
    for chip in chips:
        name = chip["client"] or "(unknown)"
        req = _usage(w, who, ws, "hours=24&clients=" + urllib.parse.quote(name) + extra)["totals"]["requests"]
        assert chip["calls"] == req, (who, ws, extra, chip, req)
    return {c["client"]: c["calls"] for c in chips}


@requires_postgres
def test_shared_mode_chip_counts_equal_the_filtered_requests(ws_world):
    import psycopg
    w = ws_world
    _spend_seed(w)
    _orphan_and_unknown(w)  # plus ws_world's no-run call
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_runs SET client = 'codex' WHERE run_id = %s", (w.fin[1],))
        conn.execute("UPDATE cc_runs SET client = 'claude_code' WHERE run_id = ANY(%s::uuid[])", (w.sup,))
        conn.commit()
    fin = _chips_match(w, "fin", w.ws_fin)
    assert fin.get("codex") == 5 and not fin.get("")  # no-run and orphan calls belong to no workspace
    sup = _chips_match(w, "sup", w.ws_sup)
    assert sup.get("claude_code") == 28 and not sup.get("")
    org = _chips_match(w, "admin", w.ws_fin, "&scope=org")
    assert org.get("") == 2 and org.get("codex") == 5 and org.get("claude_code") == 28
    assert _get(w, "fin", "/api/clients?hours=24&scope=org", w.ws_fin).status_code == 403


@requires_postgres
def test_scope_org_with_a_run_stays_inside_the_selected_workspace(ws_world):
    w = ws_world
    _spend_seed(w)
    assert _get(w, "admin", f"/api/llm-usage?run={w.sup[0]}&scope=org", w.ws_fin).status_code == 404
    assert _usage(w, "admin", w.ws_fin, f"run={w.fin[1]}&scope=org")["totals"]["requests"] == 5
    r = _get(w, "admin", "/api/llm-usage?scope=" + "o" * 17, w.ws_fin)
    assert r.status_code == 400, r.text
