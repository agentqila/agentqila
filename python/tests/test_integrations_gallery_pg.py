"""Admin > Integrations gallery routes: status (always answers, says how to enable), draft-test (test before save, nothing stored),
dead-letter ids with discard and retry. Reuses the scratch-Postgres `world` fixture of the connector API tests (never ccdb)."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres
from test_integrations_api_pg import SECRET_URL, world  # noqa: F401  (the fixture)
from _dash import local_client

pytestmark = requires_postgres


def test_status_answers_with_the_flag_off_and_says_how(world, monkeypatch):  # noqa: F811
    app, admin, viewer, _, _ = world
    c = local_client(app)
    s = c.get("/api/connectors/status", headers=admin).json()
    assert s["enabled"] is True and s["flag"] == "CC_CONNECTORS" and s["reason"] == ""
    monkeypatch.setenv("CC_CONNECTORS", "off")
    s = c.get("/api/connectors/status", headers=admin).json()
    assert s["enabled"] is False and s["reason"] == "off_setting"
    assert c.get("/api/connectors/status", headers=viewer).status_code == 403


def test_draft_test_saves_nothing_sends_a_marker_and_reports_references_only(world, monkeypatch):  # noqa: F811
    app, admin, _, vendor, dsn = world
    monkeypatch.setenv("E5_DRAFT_HOOK", vendor.url)
    monkeypatch.delenv("E5_UNSET_HOOK", raising=False)
    c = local_client(app)
    r = c.post("/api/connectors/draft-test", json={"preset": "slack", "values": {"webhook_url": "env:E5_DRAFT_HOOK"}}, headers=admin)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["result"]["ok"] is True
    assert [(s["name"], s["reference"], s["set"]) for s in d["secrets"]] == [("webhook_url", "env:E5_DRAFT_HOOK", True)]
    assert len(vendor.got) == 1 and vendor.url not in r.text
    # a reference that is not set is reported as not set and the test fails (no call is made)
    d = c.post("/api/connectors/draft-test", json={"preset": "slack", "values": {"webhook_url": "env:E5_UNSET_HOOK"}}, headers=admin).json()
    assert d["secrets"][0]["set"] is False and d["result"]["ok"] is False and len(vendor.got) == 1
    # a pasted value is refused by Rust and never echoed; an unknown preset is refused
    d = c.post("/api/connectors/draft-test", json={"preset": "slack", "values": {"webhook_url": SECRET_URL}}, headers=admin).json()
    assert d["ok"] is False and "ZZZZSECRETZZZZ" not in json.dumps(d)
    assert c.post("/api/connectors/draft-test", json={"preset": "nope", "values": {}}, headers=admin).json()["ok"] is False
    import psycopg
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_integration_connectors").fetchone()[0] == 0
    # the schema carries the gallery facts Rust decided
    p = next(x for x in c.get("/api/connectors/schema", headers=admin).json()["presets"] if x["id"] == "slack")
    assert p["purpose"] == "alerts" and p["leaves"] == "alert_text" and p["secret_refs"] == ["webhook_url"] and p["fail_note"]


def test_dead_letters_list_with_ids_and_discard_one_or_all(world, monkeypatch):  # noqa: F811
    app, admin, _, vendor, dsn = world
    monkeypatch.setenv("E5_DL_HOOK", vendor.url)
    c = local_client(app)
    cid = c.post("/api/connectors", json={"kind": "alert_slack", "name": "dl", "scope": "org", "config": {"webhook_url": "env:E5_DL_HOOK"}}, headers=admin).json()["connector"]["connector_id"]
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_integration_state (connector_id, scope_kind, scope_id, org_id, dead_lettered) "
                     "SELECT connector_id, scope_kind, scope_id, org_id, 3 FROM cc_integration_connectors WHERE connector_id = %s "
                     "ON CONFLICT (connector_id) DO UPDATE SET dead_lettered = 3", (cid,))
        for n in range(3):
            conn.execute("INSERT INTO cc_integration_dead_letters (connector_id, scope_kind, scope_id, org_id, event_id, event_class, error_class, reason) "
                         "SELECT connector_id, scope_kind, scope_id, org_id, %s, 'alert', 'timeout', 'attempts_exhausted' FROM cc_integration_connectors WHERE connector_id = %s", (f"e{n}", cid))
        conn.commit()
    dl = c.get(f"/api/connectors/{cid}/dead-letters", headers=admin).json()["dead_letters"]
    assert len(dl) == 3 and all(isinstance(x["id"], int) and "payload" not in x for x in dl)
    assert c.delete(f"/api/connectors/{cid}/dead-letters?id={dl[0]['id']}", headers=admin).json() == {"discarded": 1}
    assert c.get(f"/api/connectors/{cid}", headers=admin).json()["connector"]["health"]["dead_lettered"] == 2
    r = c.post(f"/api/connectors/{cid}/dead-letters/retry", json={}, headers=admin)
    assert r.status_code == 200 and r.json()["result"]["ok"] is True
    assert c.delete(f"/api/connectors/{cid}/dead-letters", headers=admin).json() == {"discarded": 2}
    assert c.get(f"/api/connectors/{cid}/dead-letters", headers=admin).json() == {"dead_letters": []}
    assert c.delete("/api/connectors/nope/dead-letters", headers=admin).status_code == 404
    with psycopg.connect(dsn) as conn:
        acts = [a for (a,) in conn.execute("SELECT action FROM cc_audit_log WHERE action = 'connector.dead_letter'").fetchall()]
    assert len(acts) == 3
