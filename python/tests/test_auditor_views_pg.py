"""Auditor views (E1b follow-up): configuration history, would-deny and evaluation evidence, filtered to the caller's
delegated scope (Rust `delegated.audit.read`), content-free."""
import psycopg
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from test_delegated_routes_pg import d  # noqa: F401

pytestmark = requires_postgres


def _seed(d):
    c, h = d.w.c, d.h
    for ws in (d.w.ws, d.ws2):
        assert c.patch(f"/api/account/workspaces/{ws}", json={"description": "a"}, headers=h["admin"]).status_code == 200
    with psycopg.connect(d.w.dsn) as conn:
        conn.execute("INSERT INTO cc_audit_log (action, resource_id, actor, detail) VALUES "
                     "('protection_settings_change', %s, 'admin', 'secret detail'), "
                     "('protection_settings_change', %s, 'admin', 'secret detail')", (d.w.ws, d.ws2))
        if conn.execute("SELECT to_regclass('cc_application_use_minutes') IS NOT NULL").fetchone()[0]:
            for ws, app in ((d.w.ws, d.app1), (d.ws2, d.app2)):
                conn.execute("INSERT INTO cc_application_use_minutes (minute, workspace_id, application_id, tool, verdict, "
                             "reason, count) VALUES (date_trunc('minute', now()), %s, %s, 'shell', 'would_deny', 'not_listed', 3)",
                             (ws, app))
        conn.commit()


def test_org_auditor_sees_both_departments_department_auditor_only_its_own(d):  # noqa: F811
    _seed(d)
    c, h = d.w.c, d.h
    org = c.get("/api/audit/config-history?limit=500", headers=h["aud"])
    dep = c.get("/api/audit/config-history?limit=500", headers=h["audd"])
    assert org.status_code == 200 and dep.status_code == 200, (org.text, dep.text)
    org_ids = {r["resource_id"] for r in org.json()["rows"]}
    dep_ids = {r["resource_id"] for r in dep.json()["rows"]}
    assert {d.w.ws, d.ws2} <= org_ids
    assert d.w.ws in dep_ids and d.ws2 not in dep_ids
    assert all(set(r) == {"id", "at", "action", "resource_id", "actor"} for r in org.json()["rows"])  # no detail
    assert "secret detail" not in org.text

    wd_org = c.get("/api/audit/would-deny", headers=h["aud"]).json()["rows"]
    wd_dep = c.get("/api/audit/would-deny", headers=h["audd"]).json()["rows"]
    if wd_org:
        assert {r["workspace_id"] for r in wd_org} == {d.w.ws, d.ws2}
        assert {r["workspace_id"] for r in wd_dep} == {d.w.ws}
    ev = c.get("/api/audit/evaluation-evidence", headers=h["audd"])
    assert ev.status_code == 200 and set(ev.json()) == {"days", "available", "rows"}


def test_auditor_views_refuse_non_auditors(d):  # noqa: F811
    c, h = d.w.c, d.h
    for p in ("/api/audit/config-history", "/api/audit/would-deny", "/api/audit/evaluation-evidence"):
        assert c.get(p, headers=h["admin"]).status_code == 200, p
        assert c.get(p, headers=h["dep"]).status_code == 403, p
        assert c.get(p, headers=h["nobody"]).status_code == 403, p
