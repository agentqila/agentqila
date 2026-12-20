"""Per-workspace settings routes (protection, readiness, stuck-alert settings) through the REAL access guard in
shared mode: real principals, workspaces, namespaces and bindings on a scratch Postgres (the tenants fixture).
No header, a typo id and another organization's workspace are refused 403 and write nothing."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres
from test_shared_mode_tenants_http import _req, t  # noqa: F401  (the real-tenants fixture)

pytestmark = requires_postgres

NULLS = {"privacy_mode": None, "content_storage": None, "debug_logs": None}
ROUTES = (("/api/settings/protection", {**NULLS, "privacy_mode": "sealed"}), ("/api/settings/readiness", {}),
          ("/api/alerts/stuck/settings", {}))


def _rows(t):
    import psycopg
    with psycopg.connect(t.dsn) as c:
        out = {}
        for table, col in (("cc_privacy_settings", "scope"), ("cc_readiness_settings", "workspace_id"),
                           ("cc_stuck_settings", "workspace_id"), ("cc_workspace_settings", "workspace_id")):
            try:
                out[table] = sorted(r[0] for r in c.execute(f"SELECT {col} FROM {table}").fetchall())
            except Exception:
                c.rollback()
                out[table] = []
        out["audit"] = c.execute("SELECT COUNT(*) FROM cc_audit_log WHERE action LIKE '%%settings_change'").fetchone()[0]
        return out


@pytest.mark.parametrize("path,body", ROUTES)
def test_no_header_is_refused_and_nothing_is_written(t, path, body):
    before = _rows(t)
    for blank in (None, "", "   "):
        extra = {"X-CC-Workspace": blank} if blank is not None else None
        g = _req(t, "admin", "GET", path, extra=extra)
        p = _req(t, "admin", "PUT", path, body=body, extra=extra)
        assert (g.status_code, g.json().get("error")) == (403, "workspace_required"), (path, blank, g.text)
        assert (p.status_code, p.json().get("error")) == (403, "workspace_required"), (path, blank, p.text)
    assert _rows(t) == before


@pytest.mark.parametrize("path,body", ROUTES)
def test_typo_and_other_org_workspace_get_the_same_refusal(t, path, body):
    before = _rows(t)
    for ws in ("ws_typo", t.wid["C"]):
        for method in ("GET", "PUT"):
            r = _req(t, "admin", method, path, body=body if method == "PUT" else None, ws=ws)
            assert r.status_code == 403 and r.json().get("error") == "workspace_not_in_scope", (path, ws, r.text)
    assert _rows(t) == before


@pytest.mark.parametrize("path,body", ROUTES)
def test_org_admin_writes_an_explicit_workspace_of_the_org(t, path, body):
    r = _req(t, "admin", "PUT", path, body=body, ws=t.wid["A"])
    assert r.status_code == 200, r.text
    assert _req(t, "admin", "GET", path, ws=t.wid["A"]).status_code == 200


def test_can_edit_matches_the_put(t):
    g = _req(t, "admin", "GET", "/api/settings/protection", ws=t.wid["A"]).json()
    assert g["can_edit"] is True and g["workspace_id"] == t.wid["A"]
    v = _req(t, "a_view", "GET", "/api/settings/protection", ws=t.wid["A"])
    assert v.status_code == 200 and v.json()["can_edit"] is False
    assert _req(t, "a_view", "PUT", "/api/settings/protection", body=NULLS, ws=t.wid["A"]).status_code == 403
    assert _req(t, "a_adm", "GET", "/api/settings/protection", ws=t.wid["B"]).status_code in (403, 404)
