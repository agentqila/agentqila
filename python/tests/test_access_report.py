"""Effective-access export and role-change history (access plan, phase E): the CSV guard against formula injection,
the row cap, the JSON/CSV shapes and the history reader (fake connection, no Postgres)."""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import access_report as rep  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402

T0 = dt.datetime(2026, 11, 18, 9, tzinfo=dt.timezone.utc)
PEOPLE = [("ann", "Ann", "active"), ("evil", '=HYPERLINK("http://x","y")', "active"), ("old", "+Old", "disabled")]
NODES = {"ann": [("org", "org_default", "operator", "manual"), ("workspace", "ws_1", "admin", "group:Eng"),
                 ("namespace", "ns_1", "-read", "custom:@Role")],
         "evil": [("org", "org_default", "viewer", "manual")], "old": []}


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return list(self.rows)


class Conn:
    def __init__(self, audit=()):
        self.audit, self.sql = audit, []

    def rollback(self):
        pass

    def execute(self, sql, params=()):
        self.sql.append((" ".join(sql.split()), params))
        return Cur(self.audit)


@pytest.fixture()
def env(monkeypatch):
    audit_rows: list = []

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn(audit_rows)

    monkeypatch.setattr(rep, "people", lambda c: list(PEOPLE))
    monkeypatch.setattr(rep, "accounts_of", lambda a, c: {"ann": {"role": "operator", "sso": False, "last_login": 1795000000.0}})
    monkeypatch.setattr(rep, "node_rows", lambda c, u, o, acc, mode="shared": [
        {"principal": u, "node_kind": k, "node_id": n, "node_name": n.upper(), "parent": "", "role": r, "source": s,
         "capped": s.startswith("group"), "granted_on": None} for k, n, r, s in NODES[u]] or None)
    monkeypatch.setattr(rep, "credential_counts", lambda c, u: {"service_principal": 1, "workspace_token": 2, "device_login": 0, "api_key": 3})
    audit: list = []

    async def note(actor, action, resource, request, detail=""):
        audit.append((action, detail))

    app = FastAPI()
    app.state.install_mode = "shared"
    rep.register_routes(app, lambda: SimpleNamespace(_pool=Pool()), note)
    return TestClient(app), audit_rows, audit


def test_csv_cell_prefixes_everything_a_spreadsheet_would_run():
    for bad in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"):
        assert rep.csv_cell(bad) == "'" + bad
    assert rep.csv_cell("plain") == "plain" and rep.csv_cell(None) == "" and rep.csv_cell(3) == "3"
    assert rep.csv_cell(True) == "true" and rep.csv_cell("a=b") == "a=b"
    assert rep.csv_line(["=x", 'say "hi", ok']) == "'=x,\"say \"\"hi\"\", ok\"\r\n"


def test_csv_export_streams_one_row_per_person_and_node_with_the_guard(env):
    c, _audit_rows, audit = env
    r = c.get("/api/account/access-report?format=csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"] and r.headers["cache-control"] == "no-store"
    lines = r.text.strip().split("\r\n")
    assert lines[0] == ",".join(rep.CSV_COLUMNS)
    body = list(csv.reader(lines[1:]))
    assert len(body) == 4  # ann x3, evil x1, old none (no access)
    col = {n: i for i, n in enumerate(rep.CSV_COLUMNS)}
    ws = next(b for b in body if b[col["node_id"]] == "ws_1")
    assert (ws[col["person"]], ws[col["role"]], ws[col["source"]], ws[col["capped"]]) == ("ann", "admin", "group:Eng", "true")
    assert ws[col["service_principals"]] == "1" and ws[col["workspace_tokens"]] == "2" and ws[col["api_keys"]] == "3"
    assert ws[col["last_sign_in"]].startswith("2026-")
    ns = next(b for b in body if b[col["node_id"]] == "ns_1")
    assert ns[col["role"]] == "'-read", "a role that starts with a minus is neutralised"
    ev = next(b for b in body if b[col["person"]] == "evil")
    assert ev[col["name"]].startswith("'=HYPERLINK"), "a display name that is a formula is neutralised"
    assert not any(cell.startswith(rep.FORMULA_START) for row in body for cell in row)
    assert audit == [("access_report_export", "format=csv")]


def test_json_export_and_the_row_cap(env, monkeypatch):
    c, *_ = env
    j = c.get("/api/account/access-report").json()
    assert set(j) == {"rows", "count", "limit", "truncated"} and j["count"] == 4 and j["truncated"] is False
    assert set(j["rows"][0]) == set(rep.CSV_COLUMNS) and j["limit"] == rep.ROW_LIMIT == 20000
    monkeypatch.setattr(rep, "ROW_LIMIT", 2)
    j = c.get("/api/account/access-report?format=json").json()
    assert j["count"] == 2 and j["truncated"] is True
    t = c.get("/api/account/access-report?format=csv").text.strip().split("\r\n")
    assert len(t) == 1 + 2 + 1 and t[-1].startswith("# truncated"), t
    assert c.get("/api/account/access-report?format=xml").status_code == 400


def test_both_routes_404_in_local_mode_and_gate_is_org_admin():
    app = FastAPI()
    app.state.install_mode = "local"
    rep.register_routes(app, lambda: None)
    c = TestClient(app)
    assert c.get("/api/account/access-report").status_code == 404 and c.get("/api/account/access-history").status_code == 404
    for route in rep.ROUTES:
        assert access.ROUTE_PERMISSIONS[route] == "users" and scope.ROUTE_SCOPES[route] == scope.ACCOUNT


def test_a_core_failure_is_a_503_not_an_empty_report(env, monkeypatch):
    c, *_ = env

    def boom(*a, **k):
        raise RuntimeError("core down")
    monkeypatch.setattr(rep, "node_rows", boom)
    assert c.get("/api/account/access-report").status_code == 503


# --- history ----------------------------------------------------------------------------------------------------------

def _row(i, action, resource, actor, detail, minutes=0):
    return (i, T0 + dt.timedelta(minutes=minutes), action, resource, actor, detail)


AUDIT = [
    _row(9, "instance_setting_change", "CC_SECRET_THING", "root", json.dumps({"name": "CC_SECRET_THING", "value": "s3cr3t-value"})),
    _row(8, "user_password_reset", "ann", "root", ""),
    _row(7, "ws_member_set", "ws_1", "root", "principal=ann ws_role=admin password=hunter2 acked=1 pending=0"),
    _row(6, "role_assignment_change", "crole_a", "root", "op=assign principal=ann node=namespace:ns_1"),
    _row(5, "user_update", "ann", "root", "role=viewer active=True"),
    _row(4, "delegation_grant", "dlg_1", "dana", json.dumps({"principal": "bo", "role": "department_admin", "scope": "department:dep_a", "actor_role": "admin"})),
    _row(3, "ws_ownership_transfer", "ws_1", "root", "to=bo demote=ann"),
    _row(2, "workspace_delete", "ws_9", "root", "name=Old"),
]


def test_history_rows_carry_who_what_where_and_never_a_secret(env):
    c, audit_rows, _ = env
    audit_rows.extend(AUDIT)
    j = c.get("/api/account/access-history").json()
    assert set(j) == {"rows", "limit", "truncated"} and len(j["rows"]) == len(AUDIT) and j["truncated"] is False
    by = {r["id"]: r for r in j["rows"]}
    assert set(by[8]) == {"id", "when", "actor", "action", "stage", "subject", "node", "before", "after", "detail"}
    assert by[8]["subject"] == "ann" and by[8]["action"] == "user_password_reset" and by[8]["stage"] == "requested"
    assert by[7]["subject"] == "ann" and by[7]["node"] == "ws_1" and by[7]["stage"] == "done"
    assert by[7]["detail"] == {"principal": "ann", "ws_role": "admin"}
    assert by[6]["node"] == "namespace:ns_1" and by[4]["subject"] == "bo" and by[4]["node"] == "department:dep_a"
    assert by[3]["subject"] == "bo" and by[2]["node"] == "ws_9"
    blob = json.dumps(j)
    assert "s3cr3t-value" not in blob and "hunter2" not in blob and "password=" not in blob
    assert by[9]["detail"] == {"name": "CC_SECRET_THING"}


def test_history_filters_and_limit(env):
    c, audit_rows, _ = env
    audit_rows.extend(AUDIT)
    assert {r["id"] for r in c.get("/api/account/access-history?principal=bo").json()["rows"]} == {4, 3}
    assert {r["id"] for r in c.get("/api/account/access-history?node=ws_1").json()["rows"]} == {7, 3}
    assert [r["id"] for r in c.get("/api/account/access-history?node=ns_1").json()["rows"]] == [6]
    j = c.get("/api/account/access-history?limit=3").json()
    assert len(j["rows"]) == 3 and j["truncated"] is True
    assert c.get("/api/account/access-history?since=nonsense").status_code == 400
    assert c.get("/api/account/access-history?principal=a b").status_code == 400
    assert c.get("/api/account/access-history?since=2026-11-01").status_code == 200


def test_history_query_is_org_scoped_and_reads_only_access_actions():
    conn = Conn()
    rep.history(conn, orgs=["org_a"], since=T0, limit=10)
    sql, params = conn.sql[0]
    assert "org_id = ANY(%s)" in sql and "timestamp >= %s" in sql and "action = ANY(%s)" in sql
    assert params[0] == list(rep.HISTORY_ACTIONS) and params[1] == ["org_a"]
    assert {"user_password_reset", "ws_member_set", "delegation_grant", "custom_role_change", "role_assignment_change",
            "instance_setting_change", "workspace_delete", "ws_ownership_transfer"} <= set(rep.HISTORY_ACTIONS)
