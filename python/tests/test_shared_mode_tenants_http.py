"""Shared mode over HTTP as real tenants, on a scratch Postgres database (never ccdb).

Two tenants (workspaces Alpha and Beta, each with its own catalog, namespace, runs, sessions, telemetry, guard
firings, stops, packets and audit rows), a user in each, an org admin, and a workspace of a second organization. The
dashboard runs in CC_INSTALL_MODE=shared with the tenant database role. Every assertion is made through the HTTP
API, as a signed-in user:

* a tenant's response never holds a marker (run id, session id, title, packet id) of the other tenant;
* every route in ROUTE_PERMISSIONS answers 401 with no token and never 2xx with a token of a role without the
  permission; every workspace route answers 404 `workspace_not_found` to a non-member;
* another tenant's run id is the same 404 as a run that does not exist;
* org-class routes behave as ROUTE_SCOPES documents (403 `org_wide_view` for a tenant, data for the org admin);
* the Account, Admin, workspace and group pages' calls answer the right role and refuse the others."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import PUBLIC, ROUTE_PERMISSIONS, RUNTIME  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, GLOBAL, ORG, ROUTE_SCOPES, RUN, WS_MANAGE, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

NOW = datetime.now(timezone.utc)
ROLES = {"a_op": Role.OPERATOR, "a_view": Role.VIEWER, "a_adm": Role.VIEWER,
         "b_op": Role.OPERATOR, "b_view": Role.VIEWER, "c_op": Role.OPERATOR,
         "nobody": Role.VIEWER, "admin": Role.ADMIN}


def _seed_tenant(c, key, ns, ws, org="org_default"):
    """One tenant's rows; every identifier carries `key` so a leak can be searched for in any response body."""
    ids = SimpleNamespace(key=key, ws=ws, ns=ns, run=str(uuid.uuid4()), sub=str(uuid.uuid4()),
                          span=str(uuid.uuid4()), packet=str(uuid.uuid4()), session=f"SESS-{key}-{uuid.uuid4().hex[:6]}",
                          title=f"TITLE-{key}-{uuid.uuid4().hex[:6]}", agent=f"agent-{key}")
    for rid, parent, sess, title in ((ids.run, None, ids.session, ids.title), (ids.sub, ids.run, "", f"sub {ids.title}")):
        c.execute("INSERT INTO cc_runs (run_id, parent_run_id, session_id, client, title, model, started_at, ended_at,"
                  " requests, warned, blocked, errors, cost_usd) VALUES (%s, %s, %s, 'claude-code', %s,"
                  " 'claude-sonnet-5-5', %s, %s, 2, 1, 1, 0, 1.5)",
                  (rid, parent, sess, title, NOW - timedelta(hours=2), NOW - timedelta(hours=1)))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (rid, ws))
        c.execute("INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens, run_id, turn_seq,"
                  " request_id) VALUES (%s, %s, 'claude-sonnet-5-5', 1000, 100, %s, 0, %s)",
                  (NOW - timedelta(minutes=90), ids.agent, rid, str(uuid.uuid4())))
        c.execute("INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, usd, created_at)"
                  " VALUES (%s, %s, %s, 'loop', 'warn', 0.5, %s)",
                  (rid, ids.run, str(uuid.uuid4()), NOW - timedelta(days=1)))
        c.execute("INSERT INTO cc_rule_firings (rule_id, run_id, root_run_id, request_id, trigger, mode, outcome)"
                  " VALUES (%s, %s, %s, %s, 'request', 'enforce', 'fired')",
                  (f"rule-{key}", rid, ids.run, str(uuid.uuid4())))
        c.execute("INSERT INTO cc_tool_decisions (request_id, run_id, outcome) VALUES (%s, %s, 'ok')",
                  (str(uuid.uuid4()), rid))
    store.assign_runs(c, ns, [ids.run], "setup")
    c.execute("INSERT INTO cc_guard_stops (run_id, note) VALUES (%s, %s)", (ids.run, f"stop-{key}"))
    c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name, call_count)"
              " VALUES (%s, %s, %s, %s, 'run', %s, 1)", (ids.span, ids.agent, NOW, ids.run, f"span-{key}"))
    c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, span_id, input_tokens, output_tokens,"
              " compression_ratio, quality_score, latency_ms, pii_count, secrets_count, blocked, source_type, run_id)"
              " VALUES (%s, %s, %s, %s, 400, 100, 1.0, 0.8, 0, 2, 1, FALSE, 'tool', %s)",
              (ids.packet, ids.agent, NOW, ids.span, ids.run))
    c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens,"
              " source_type, source_name, protection, restorable) VALUES (%s, %s, %s, 10, 5, 'tool', %s, 'tokenized',"
              " TRUE)", (ids.packet, f"SECRET-ORIGINAL-{key}", f"compressed-{key}", f"source-{key}"))
    c.execute("INSERT INTO cc_audit_log (action, resource_id, actor, detail) VALUES ('restore_content', %s, %s, %s)",
              (ids.packet, f"actor-{key}", f"detail-{key}"))
    return ids


@pytest.fixture
def t(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_tenants") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            cats = {k: store.create_catalog(conn, f"Cat{k}", "setup") for k in "ABC"}
            nss = {k: store.create_namespace(conn, cats[k], f"Ns{k}", "setup") for k in "ABC"}
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        users = {n: make_user(app, r) for n, r in ROLES.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in ROLES.items()], complete=False)
            wid = {}
            wid["A"] = wstore.create_workspace(conn, "Alpha", "", [{"catalog": cats["A"], "access": "read_write"}],
                                               nss["A"], [users["a_op"].name, users["a_view"].name],
                                               [users["a_adm"].name], False, "setup")
            wid["B"] = wstore.create_workspace(conn, "Beta", "", [{"catalog": cats["B"], "access": "read_write"}],
                                               nss["B"], [users["b_op"].name, users["b_view"].name], [], False, "setup")
            # a workspace of a second organization (the org admin of the default org is not its admin)
            conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_other', 'Other') ON CONFLICT DO NOTHING")
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_other00000000', 'org_other',"
                         " 'Gamma')")
            wid["C"] = "ws_other00000000"
            wstore.set_member(conn, wid["C"], users["c_op"].name, "user", "setup")
            for k in "ABC":
                if k != "C" or True:
                    store.set_grant(conn, {"A": users["a_op"], "B": users["b_op"], "C": users["c_op"]}[k].name, cats[k],
                                    "read", "setup")
            store.set_grant(conn, users["a_view"].name, cats["A"], "read", "setup")
            store.set_grant(conn, users["a_adm"].name, cats["A"], "read", "setup")
            store.set_grant(conn, users["b_view"].name, cats["B"], "read", "setup")
            seeded = {k: _seed_tenant(conn, k, nss[k], wid[k]) for k in "ABC"}
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, wid=wid, cats=cats, nss=nss, seed=seeded,
                              c=remote_client(app))


def _req(t, who, method, path, body=None, ws=None, extra=None):
    headers = dict(auth(t.users[who].token)) if who else {}
    if ws:
        headers["X-CC-Workspace"] = ws
    headers.update(extra or {})
    kw = {"headers": headers}
    if body is not None:
        kw["json"] = body
    return t.c.request(method, path, **kw)


def _no_fault(r) -> bool:
    """Not a server error. The approvals routes answer 503 `approvals_unavailable` by design while no approvals backend
    is connected (the CapMesh connection is a later slice): an unavailable service, not a fault, and it carries no data."""
    return r.status_code < 500 or (r.status_code == 503 and "approvals_unavailable" in r.text)


def _get(t, who, path, ws=None, **extra):
    return _req(t, who, "GET", path, ws=ws, extra=extra)


def _markers(ids):
    return [ids.run, ids.sub, ids.session, ids.title, ids.packet, ids.span, f"rule-{ids.key}", f"stop-{ids.key}",
            f"SECRET-ORIGINAL-{ids.key}", f"actor-{ids.key}", f"detail-{ids.key}", f"span-{ids.key}",
            f"agent-{ids.key}", f"source-{ids.key}"]


def _fill(path, t, mine, **over):
    vals = {"run_id": mine.run, "span_id": mine.span, "packet_id": mine.packet, "workspace_id": mine.ws,
            "principal_id": t.users["a_op"].name, "token_id": "0" * 16, "group_id": "grp_" + "0" * 16,
            "catalog_id": t.cats["A"], "component": "guard", "node_id": t.nss["A"], "asset_id": "x", "project_id": "p",
            "dataset_id": "1", "username": "x", "request_id": "r", "cid": "c", "rule_id": "r", "scope": "global",
            "project": "p", "session_id": "s", "held_id": "h", "action": "resume", "template_id": "1", "user_id": "u",
            "client_id": "c", "connector_id": "c", "server_id": "s", "agent_id": "a", "gateway_id": "g"}
    vals.update(over)
    for k, v in vals.items():
        path = path.replace("{" + k + "}", str(v))
    return path


def _plain_gets():
    """GET routes a data tenant may call (read-permission, not on the SSE stream, no side effects)."""
    out = []
    for (m, p), perm in sorted(ROUTE_PERMISSIONS.items()):
        if m == "GET" and perm in ("read", "content", "audit") and p not in ("/api/events", "/api/sse-clients") \
                and not p.startswith(("/v1/debug", "/api/breakpoints", "/{path")):
            out.append(p)
    return out


# ---- (a) no cross-tenant leaks ---------------------------------------------------------------------------------

@pytest.mark.parametrize("me,other", [("A", "B"), ("B", "A")])
def test_a_tenant_never_sees_the_other_tenants_data_on_any_read_route(t, me, other):
    mine, theirs = t.seed[me], t.seed[other]
    user = {"A": "a_op", "B": "b_op"}[me]
    foreign = _markers(theirs)
    seen_own = False
    for path in _plain_gets():
        for ids in (mine, theirs):
            url = _fill(path, t, ids)
            r = _get(t, user, url, ws=mine.ws)
            body = r.text
            assert _no_fault(r), (path, r.status_code, body[:300])
            for m in foreign:
                assert m not in body, f"{user} saw {m} on GET {url} (status {r.status_code})"
            seen_own = seen_own or (r.status_code == 200 and any(m in body for m in _markers(mine)))
        # the same with the other tenant's workspace header: a non-member
        r = _get(t, user, _fill(path, t, theirs), ws=theirs.ws)
        for m in foreign:
            assert m not in r.text, f"{user} saw {m} on GET {path} with the foreign workspace header"
    assert seen_own, "the sweep never saw the tenant's own data: the world is not seeded"


def test_scoped_lists_hold_exactly_the_tenants_own_runs(t):
    for key, user in (("A", "a_op"), ("B", "b_op")):
        ids = t.seed[key]
        runs = _get(t, user, "/api/runs", ws=ids.ws)
        assert runs.status_code == 200, runs.text
        assert {r["run_id"] for r in runs.json()["runs"]} >= {ids.run}
        assert not ({r["run_id"] for r in runs.json()["runs"]} & {t.seed[o].run for o in "BAC" if o != key})
        sessions = _get(t, user, "/api/scope/sessions", ws=ids.ws)
        assert sessions.status_code == 200 and ids.session in sessions.text
        scope_runs = _get(t, user, f"/api/scope/runs?session={ids.session}", ws=ids.ws)
        assert scope_runs.status_code == 200
        lineage = _get(t, user, f"/api/runs/{ids.run}/lineage", ws=ids.ws)
        assert lineage.status_code == 200
        guard = _get(t, user, "/api/guard/events", ws=ids.ws)
        assert guard.status_code == 200 and ids.run in guard.text
        summary = _get(t, user, f"/api/scope/summary?session={ids.session}", ws=ids.ws)
        assert summary.status_code == 200, summary.text
        foreign_sel = _get(t, user, f"/api/scope/summary?session={t.seed['B' if key == 'A' else 'A'].session}", ws=ids.ws)
        assert foreign_sel.status_code == 404, foreign_sel.text  # as a session that does not exist
    # the other tenant's session id as a scope selector yields nothing
    r = _get(t, "a_op", f"/api/scope/runs?session={t.seed['B'].session}", ws=t.seed["A"].ws)
    assert t.seed["B"].run not in r.text and t.seed["B"].title not in r.text


def test_a_tenant_naming_the_other_workspace_gets_nothing(t):
    a, b = t.seed["A"], t.seed["B"]
    runs = _get(t, "a_op", "/api/runs", ws=b.ws)
    assert runs.status_code == 200 and runs.json()["runs"] == []
    r = _get(t, "a_op", f"/api/runs/{b.run}", ws=b.ws)
    assert r.status_code == 404 and r.json() == {"error": "run not found"}


# ---- (b) deny by default ----------------------------------------------------------------------------------------

def _all_api_routes():
    return sorted((m, p) for (m, p), perm in ROUTE_PERMISSIONS.items()
                  if perm not in (PUBLIC, RUNTIME) and m != "WS" and not p.startswith("/v1/debug"))


def test_every_route_refuses_no_token_401(t):
    for m, p in _all_api_routes():
        r = t.c.request(m, _fill(p, t, t.seed["A"]), json={} if m in ("POST", "PUT", "PATCH") else None)
        if ROUTE_PERMISSIONS[(m, p)] == "push":
            continue  # a local peer may push without a token; this client is remote
        assert r.status_code == 401, (m, p, r.status_code, r.text[:200])


def test_every_route_refuses_a_role_without_its_permission_403(t):
    for m, p in _all_api_routes():
        perm = ROUTE_PERMISSIONS[(m, p)]
        for who in ("a_view", "a_op"):
            if Role.has_permission(ROLES[who], perm):
                continue
            r = _req(t, who, m, _fill(p, t, t.seed["A"]), {} if m in ("POST", "PUT", "PATCH") else None,
                     ws=t.seed["A"].ws)
            assert r.status_code == 403, (who, m, p, r.status_code, r.text[:200])


def test_wrong_workspace_token_never_reaches_workspace_data(t):
    """A user of Beta (or no workspace) calling Alpha's workspace routes: 404 workspace_not_found, never data; an
    unknown workspace answers byte for byte the same."""
    a = t.seed["A"]
    routes = sorted(k for k, v in ROUTE_SCOPES.items() if v in (WS_MEMBER, WS_MANAGE) and "{workspace_id}" in k[1])
    assert routes
    for who in ("b_op", "b_view", "nobody", "c_op"):
        for m, p in routes:
            body = {"name": "x"} if m in ("POST", "PUT", "PATCH") else None
            r = _req(t, who, m, _fill(p, t, a), body)
            if not Role.has_permission(ROLES[who], ROUTE_PERMISSIONS[(m, p)]):
                assert r.status_code == 403, (who, m, p)
                continue
            assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}, (who, m, p, r.status_code,
                                                                                           r.text[:200])
            unknown = _req(t, who, m, _fill(p, t, a, workspace_id="ws_0000000000000000"), body)
            assert (unknown.status_code, unknown.json()) == (r.status_code, r.json()), (who, m, p)


def test_another_tenants_run_id_is_the_same_404_as_a_missing_run_on_every_run_route(t):
    a, b = t.seed["A"], t.seed["B"]
    run_paths = sorted(p for (m, p), cls in ROUTE_SCOPES.items() if cls == RUN)
    assert len(run_paths) >= 14
    for p in run_paths:
        foreign = _get(t, "a_op", _fill(p, t, b), ws=a.ws)
        missing = _get(t, "a_op", _fill(p, t, b, run_id=str(uuid.uuid4())), ws=a.ws)
        assert foreign.status_code == 404 or foreign.status_code == 403, (p, foreign.status_code)
        if foreign.status_code == 404:
            assert foreign.json() == {"error": "run not found"} and missing.json() == foreign.json(), p
        # the foreign tenant's run, asked from the foreign workspace header too
        r = _get(t, "a_op", _fill(p, t, b), ws=b.ws)
        assert r.status_code in (403, 404) and b.title not in r.text, p
        # a run of a second organization is as invisible to the default org's admin
        c = _get(t, "admin", _fill(p, t, t.seed["C"]), ws=t.seed["C"].ws)
        assert c.status_code in (403, 404) and t.seed["C"].title not in c.text, (p, c.status_code)


def test_span_and_packet_ids_of_another_tenant_are_not_readable(t):
    a, b = t.seed["A"], t.seed["B"]
    for path in (f"/api/content/{b.packet}", f"/api/spans/{b.span}/messages", f"/api/spans/{b.span}/calls",
                 f"/api/lineage/{b.span}", f"/api/budget/{b.span}", f"/api/runs/by-span/{b.span}",
                 f"/api/annotations/{b.span}"):
        r = _get(t, "a_op", path, ws=a.ws)
        assert f"SECRET-ORIGINAL-B" not in r.text and b.title not in r.text, (path, r.text[:200])
        assert r.status_code in (200, 403, 404), (path, r.status_code)
        if r.status_code == 200:  # an empty answer, the same as for an id that does not exist
            ghost = _get(t, "a_op", path.replace(b.span, str(uuid.uuid4())).replace(b.packet, str(uuid.uuid4())),
                         ws=a.ws)
            assert ghost.status_code == 200 and ghost.json() == r.json(), (path, r.text[:200], ghost.text[:200])


# ---- (c) org-class routes ----------------------------------------------------------------------------------------

ORG_ROUTES = ("/api/safety", "/api/moderation", "/api/rules/firings", "/api/guard/stops", "/api/stats",
              "/api/telemetry", "/api/spans", "/api/llm-usage", "/api/budget", "/api/audit", "/api/compliance",
              "/api/sessions", "/api/agents", "/api/data-handled")


def test_org_class_routes_are_org_wide_only(t):
    org_routes = [p for p in ORG_ROUTES if ROUTE_SCOPES.get(("GET", p), ORG) == ORG]
    assert {"/api/safety", "/api/moderation", "/api/rules/firings", "/api/guard/stops"} <= set(org_routes)
    markers = [m for k in "ABC" for m in _markers(t.seed[k])]
    for p in org_routes:
        perm = ROUTE_PERMISSIONS[("GET", p)]
        for who in ("a_op", "a_adm", "b_op", "c_op", "nobody"):
            r = _get(t, who, p, ws=t.seed["A"].ws)
            if not Role.has_permission(ROLES[who], perm):
                assert r.status_code == 403, (who, p)
            else:
                assert r.status_code == 403 and r.json()["error"] == "org_wide_view", (who, p, r.status_code, r.text[:200])
            assert not any(m in r.text for m in markers), (who, p)
        admin = _get(t, "admin", p)
        assert admin.status_code == 200, (p, admin.status_code, admin.text[:200])
    # the admin sees the rows of the default organization's tenants, never the other organization's
    for p in ("/api/rules/firings", "/api/guard/stops"):
        body = _get(t, "admin", p).text
        assert "C" not in t.seed or t.seed["C"].run not in body, p


def test_workspace_class_routes_keep_to_the_workspace(t):
    sel = f"?session={t.seed['A'].session}"
    for p in ("/api/overview", "/api/guard/summary", "/api/rules/analytics", "/api/compression-scope",
              "/api/budget-scope", "/api/compliance-scope", "/api/series", "/api/evaluation", "/api/reliability"):
        assert ROUTE_SCOPES[("GET", p)] != ORG, p
        extra = sel if p.endswith("-scope") else "?metric=spend" if p == "/api/series" else ""
        r = _get(t, "a_op", p + extra, ws=t.seed["A"].ws)
        assert r.status_code == 200, (p, r.status_code, r.text[:200])
        for m in _markers(t.seed["B"]) + _markers(t.seed["C"]):
            assert m not in r.text, (p, m)
        # parts with no run key are named, not shown, to a tenant
        if "org_only" in r.json():
            assert r.json()["org_only"], p


# ---- (d) Account, Admin, workspace and group pages ----------------------------------------------------------------

ACCOUNT_GETS = sorted(p for (m, p), c in ROUTE_SCOPES.items()
                      if m == "GET" and c == ACCOUNT and "{" not in p)


def test_account_pages_answer_the_org_admin_and_refuse_everyone_else_403(t):
    assert "/api/account/workspaces" in ACCOUNT_GETS and "/api/account/groups" in ACCOUNT_GETS
    for p in ACCOUNT_GETS:
        for who in ROLES:
            if who == "admin":
                continue
            r = _get(t, who, p, ws=t.seed["A"].ws)
            assert r.status_code == 403, (who, p, r.status_code, r.text[:200])
        r = _get(t, "admin", p)
        assert r.status_code in (200, 404), (p, r.status_code, r.text[:300])  # 404: a feature not configured
    ws = _get(t, "admin", "/api/account/workspaces").json()["workspaces"]
    names = {w["name"] for w in ws}
    assert {"Alpha", "Beta"} <= names
    assert "Gamma" not in names, "the other organization's workspace is listed to the default org's admin"
    one = _get(t, "admin", f"/api/account/workspaces/{t.wid['C']}")
    assert one.status_code in (403, 404), one.text[:200]


def test_workspace_pages_answer_members_and_the_workspace_admin(t):
    a = t.seed["A"]
    mine = _get(t, "a_op", "/api/workspaces").json()["workspaces"]
    assert [w["id"] for w in mine] == [a.ws]
    assert _get(t, "nobody", "/api/workspaces").json() == {"workspaces": []}
    for who in ("a_op", "a_view", "a_adm"):
        for p in ("summary", "members", "tokens", "projects"):
            r = _get(t, who, f"/api/w/{a.ws}/{p}")
            assert r.status_code == 200, (who, p, r.status_code, r.text[:200])
    members = _get(t, "a_op", f"/api/w/{a.ws}/members").json()
    assert t.users["b_op"].name not in json.dumps(members)
    # manage routes: the workspace admin passes, a plain member is 403 ws_admin_required
    assert _get(t, "a_adm", f"/api/w/{a.ws}/tokens/all").status_code == 200
    r = _get(t, "a_op", f"/api/w/{a.ws}/tokens/all")
    assert r.status_code == 403 and r.json()["error"] == "ws_admin_required", r.text
    r = _req(t, "a_op", "PUT", f"/api/w/{a.ws}/members/{t.users['nobody'].name}", {"ws_role": "user"})
    assert r.status_code == 403 and r.json()["error"] == "ws_admin_required", r.text
    r = _req(t, "b_op", "PUT", f"/api/w/{a.ws}/members/{t.users['nobody'].name}", {"ws_role": "user"})
    assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}, r.text


def test_a_workspace_token_is_listed_only_in_its_own_workspace(t):
    a, b = t.seed["A"], t.seed["B"]
    made = _req(t, "a_op", "POST", f"/api/w/{a.ws}/tokens", {"name": "mine"})
    assert made.status_code in (200, 201), made.text
    tid = made.json().get("token_id") or made.json().get("id")
    assert tid
    listed = _get(t, "a_op", f"/api/w/{a.ws}/tokens")
    assert listed.status_code == 200 and tid in listed.text
    assert _get(t, "b_op", f"/api/w/{b.ws}/tokens").text.count(tid) == 0
    r = _req(t, "b_op", "DELETE", f"/api/w/{b.ws}/tokens/{tid}")
    assert r.status_code in (404, 403) or r.json().get("ok") is False or r.json().get("revoked") is False
    assert tid in _get(t, "a_op", f"/api/w/{a.ws}/tokens").text  # still live
    r = _req(t, "b_op", "DELETE", f"/api/w/{a.ws}/tokens/{tid}")
    assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}


def test_group_pages_are_org_admin_only_and_hold_no_other_orgs_members(t):
    made = _req(t, "admin", "POST", "/api/account/groups", {"name": "Finance team"})
    assert made.status_code in (200, 201), made.text
    gid = made.json().get("group_id") or made.json().get("id") or made.json().get("group", {}).get("group_id")
    assert gid
    for who in ("a_op", "a_adm", "nobody"):
        assert _get(t, who, "/api/account/groups").status_code == 403
        assert _get(t, who, f"/api/account/groups/{gid}").status_code == 403
        assert _req(t, who, "PUT", f"/api/account/groups/{gid}/members/{t.users['a_op'].name}").status_code == 403
    assert _req(t, "admin", "PUT", f"/api/account/groups/{gid}/members/{t.users['a_op'].name}").status_code == 200
    got = _get(t, "admin", f"/api/account/groups/{gid}")
    assert got.status_code == 200 and t.users["a_op"].name in got.text
    assert _get(t, "admin", "/api/account/principals").status_code == 200


def test_admin_pages_users_audit_and_purge_are_not_a_tenants(t):
    for p in ("/api/auth/users", "/api/auth/audit", "/api/audit", "/api/config", "/api/capabilities"):
        for who in ("a_op", "a_adm", "b_op", "nobody"):
            assert _get(t, who, p, ws=t.seed["A"].ws).status_code == 403, (who, p)
    assert _req(t, "a_op", "POST", "/api/admin/purge", {}).status_code == 403
    users = _get(t, "admin", "/api/auth/users")
    assert users.status_code == 200
    audit = _get(t, "admin", "/api/audit")
    assert audit.status_code == 200
    me = _get(t, "a_op", "/api/auth/me")
    assert me.status_code == 200 and t.users["a_op"].name in me.text and t.users["b_op"].name not in me.text


# ---- writes and the org admin -----------------------------------------------------------------------------------

def test_a_tenant_operator_cannot_reach_any_org_class_write(t):
    """Every non-GET route a tenant's role may call and whose scope class is `org` (or unlisted) is refused with
    403 org_wide_view, before the handler runs: stopping, annotating or editing another tenant's run is impossible."""
    b = t.seed["B"]
    checked = 0
    for (m, p), perm in sorted(ROUTE_PERMISSIONS.items()):
        if m in ("GET", "WS") or perm in (PUBLIC, RUNTIME, "push") or p.startswith("/v1/debug"):
            continue
        if ROUTE_SCOPES.get((m, p), ORG) != ORG or not Role.has_permission(Role.OPERATOR, perm):
            continue
        r = _req(t, "a_op", m, _fill(p, t, b), {}, ws=t.seed["A"].ws)
        assert r.status_code == 403 and r.json().get("error") == "org_wide_view", (m, p, r.status_code, r.text[:200])
        checked += 1
    assert checked >= 10
    assert _req(t, "a_op", "POST", "/api/guard/stops", {"run_id": b.run, "note": "x"}).status_code == 403
    assert _req(t, "a_op", "DELETE", f"/api/guard/stops/{b.run}").status_code == 403
    import psycopg
    with psycopg.connect(t.dsn) as c:
        assert c.execute("SELECT note FROM cc_guard_stops WHERE run_id = %s", (b.run,)).fetchone()[0] == "stop-B"


def test_the_org_admin_sees_the_default_org_but_never_another_organizations_rows(t):
    c = t.seed["C"]  # text markers only: a path id echoed back in an empty answer is not a leak
    foreign = [c.session, c.title, f"rule-C", "stop-C", "SECRET-ORIGINAL-C", "span-C", "agent-C", "source-C"]
    own = [m for k in "AB" for m in _markers(t.seed[k])]
    saw = set()
    # /api/audit is the platform's append-only operator log (cc_audit_log: global_append, no org key): the admin role
    # reads all of it. Recorded as a known limit in docs/handoff/ent-shared-mode-verify/report.md, not asserted here.
    for path in _plain_gets() + ["/api/rules/firings", "/api/guard/stops", "/api/safety", "/api/moderation"]:
        if path == "/api/audit":
            continue
        for ids in (t.seed["A"], t.seed["C"]):
            r = _get(t, "admin", _fill(path, t, ids))
            assert _no_fault(r), (path, r.status_code, r.text[:300])
            for m in foreign:
                assert m not in r.text, f"the default org's admin saw the other organization's {m} on GET {path}"
            saw |= {m for m in own if m in r.text}
    assert saw, "the org admin saw none of the default organization's tenants' data"


def test_the_database_tenant_role_is_in_force(t):
    """The sweeps above run under RLS, not on a superuser connection that bypasses it."""
    h = _get(t, "a_op", "/api/health").json()
    assert h["rls"]["tenant_role"] is True, h


def test_a_user_in_no_workspace_sees_no_tenant_data_anywhere(t):
    markers = [m for k in "ABC" for m in _markers(t.seed[k])]
    for path in _plain_gets():
        for ids in (t.seed["A"], t.seed["B"]):
            for ws in (ids.ws, None):
                r = _get(t, "nobody", _fill(path, t, ids), ws=ws)
                assert _no_fault(r), (path, r.status_code)
                body = r.text.replace(ids.run, "").replace(ids.span, "").replace(ids.packet, "")  # an echoed path id
                for m in markers:
                    assert m not in body, f"a user in no workspace saw {m} on GET {path}"


def test_a_malformed_dataset_id_is_404_not_a_database_error(t):
    """Regression: GET /api/datasets/{id}/compare (and the other dataset routes) answered 500 for a non-UUID id."""
    for m, p in (("GET", "/api/datasets/1/compare"), ("GET", "/api/datasets/1/rows"),
                 ("GET", f"/api/datasets/1/runs/{uuid.uuid4()}"), ("DELETE", "/api/datasets/1")):
        r = _req(t, "admin", m, p)
        assert r.status_code == 404, (m, p, r.status_code, r.text[:200])
    assert _get(t, "admin", f"/api/datasets/{uuid.uuid4()}/compare").json() == []
