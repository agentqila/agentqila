"""Usage-pull admin routes through the real app (local mode, scratch Postgres, stub provider): the gallery presets and the coming
list, Test connection through draft-test, Pull now, the run history, the Reconciliation listing (`source`), and the access gate.
Never ccdb, never a real provider or key."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres
from test_integrations_api_pg import world  # noqa: F401  (the fixture)
from test_usage_pull_pg import KEY, Provider, cost, usage
from _dash import local_client

pytestmark = requires_postgres


def test_gallery_pull_group_test_connection_pull_now_history_and_reconciliation(world, monkeypatch):  # noqa: F811
    app, admin, viewer, _, dsn = world
    prov = Provider()
    prov.script = {Provider.USAGE: [(200, {}, usage(["2026-11-21"], 50))], Provider.COST: [(200, {}, cost(["2026-11-21"], "300"))]}
    monkeypatch.setenv("E7_ADMIN_KEY", KEY)
    c = local_client(app)
    # the gallery: two presets under the pull purpose, three coming connectors with reasons, facts and permission wording from Rust
    s = c.get("/api/connectors/schema", headers=admin).json()
    pull = {p["id"]: p for p in s["presets"] if p["purpose"] == "pull"}
    assert set(pull) == {"openai_usage_pull", "anthropic_usage_pull"}
    a = pull["anthropic_usage_pull"]
    assert a["secret_refs"] == ["admin_key"] and a["pull"]["hosts"] == ["api.anthropic.com"] and "read-only" in a["pull"]["key_advice"]
    assert len(s["coming"]) == 3 and all(x["reason"] for x in s["coming"])
    # Test connection (draft-test) against the stub: nothing saved, only the class comes back
    body = {"preset": "anthropic_usage_pull", "values": {"admin_key": "env:E7_ADMIN_KEY", "base_url": prov.url}}
    d = c.post("/api/connectors/draft-test", json=body, headers=admin).json()
    assert d["ok"] is True and d["result"]["ok"] is True and d["egress"] == {"ok": True, "checked": True}
    assert d["secrets"] == [{"name": "admin_key", "label": "Admin API key", "reference": "env:E7_ADMIN_KEY", "set": True}]
    assert KEY not in json.dumps(d)
    # a host that is not the provider's is refused with the other values untouched
    bad = c.post("/api/connectors/draft-test", json={**body, "values": {**body["values"], "base_url": "https://evil.example.com"}}, headers=admin).json()
    assert bad["ok"] is False and any(e["code"] == "host_not_allowed" for e in bad["errors"])
    # save from the preset (off by default), then Pull now
    out = c.post("/api/connectors/from-preset", json={**body, "name": "anthropic pull"}, headers=admin)
    assert out.status_code == 200, out.text
    cid = out.json()["connector"]["connector_id"]
    assert out.json()["connector"]["enabled"] is False
    r = c.post(f"/api/connectors/{cid}/pull-now", json={}, headers=admin)
    assert r.status_code == 200 and r.json()["result"]["outcome"] == "ok", r.text
    runs = c.get(f"/api/connectors/{cid}/pull-runs", headers=admin).json()["runs"]
    assert len(runs) == 1 and runs[0]["outcome"] == "ok" and runs[0]["trigger_kind"] == "manual" and runs[0]["day_rows"] == 1
    # Reconciliation lists the pulled import with its source and compares it
    imps = c.get("/api/account/reconcile/imports", headers=admin).json()["imports"]
    assert [(i["source"], i["provider"], i["connector_id"]) for i in imps] == [("pulled", "anthropic", cid)]
    rep = c.get(f"/api/account/reconcile/imports/{imps[0]['import_id']}", headers=admin)
    assert rep.status_code == 200 and rep.json()["import"]["source"] == "pulled"
    # the audit rows carry ids and names only
    import psycopg
    with psycopg.connect(dsn) as conn:
        acts = [a for (a,) in conn.execute("SELECT action FROM cc_audit_log WHERE action IN ('connector.pull', 'connector.create')").fetchall()]
        assert sorted(acts) == ["connector.create", "connector.pull"] or "connector.pull" in acts
        assert KEY not in json.dumps(conn.execute("SELECT detail FROM cc_audit_log").fetchall(), default=str)
    # only administrators, and only for a usage-pull connector
    assert c.post(f"/api/connectors/{cid}/pull-now", json={}, headers=viewer).status_code == 403
    assert c.get(f"/api/connectors/{cid}/pull-runs", headers=viewer).status_code == 403
    other = c.post("/api/connectors", json={"kind": "alert_slack", "name": "s", "scope": "org", "config": {"webhook_url": "env:E7_ADMIN_KEY"}}, headers=admin).json()["connector"]["connector_id"]
    assert c.post(f"/api/connectors/{other}/pull-now", json={}, headers=admin).status_code == 404
    assert c.get("/api/connectors/nope/pull-runs", headers=admin).status_code == 404
    prov.srv.shutdown()
    prov.srv.server_close()
