"""Compliance frameworks through the real app (scratch Postgres, never ccdb): off by default, an organization admin enables a framework,
scans, attests, exports; a viewer is refused; audit rows come first; scans and attestations are stored; not-assessed is never compliant;
a lower scope is refused. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import instance_settings as iset  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402


@pytest.fixture(params=["local", "shared"])
def world(request, monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    shared = request.param == "shared"
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared" if shared else "local")
    iset.set_snapshot({})
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_test_compliance") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        app = server.create_app(dsn)
        a, v = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(u.name, r, True) for u, r in ((a, Role.ADMIN), (v, Role.VIEWER))], complete=False)
            conn.commit()
        client = remote_client(app) if shared else local_client(app)
        yield SimpleNamespace(app=app, dsn=dsn, client=client, a=auth(a.token), viewer=auth(v.token), shared=shared, psycopg=psycopg)
    iset.set_snapshot({})


def rows(w, sql, args=()):
    with w.psycopg.connect(w.dsn) as c:
        return c.execute(sql, args).fetchall()


def audit(w, action):
    return [json.loads(r[0] or "{}") for r in rows(w, "SELECT detail FROM cc_audit_log WHERE action = %s ORDER BY 1", (action,))]


def scope(w):
    return {"scope_kind": "org" if w.shared else "system", "scope_id": "org_default" if w.shared else ""}


def test_off_by_default(world):
    w = world
    r = w.client.get("/api/compliance/frameworks", headers=w.a)
    assert r.status_code == 404 and r.json()["error"] == "compliance_frameworks_off"
    r = w.client.post("/api/compliance/scan", json={"framework": "gdpr", **scope(w)}, headers=w.a)
    assert r.status_code == 404


def test_viewer_is_refused_and_admin_lists(world, monkeypatch):
    w = world
    monkeypatch.setenv("CC_COMPLIANCE_FRAMEWORKS", "on")
    assert w.client.get("/api/compliance/frameworks", headers=w.viewer).status_code == 403
    assert w.client.post("/api/compliance/frameworks", json={"framework": "gdpr", "enabled": True, **scope(w)}, headers=w.viewer).status_code == 403
    r = w.client.get("/api/compliance/frameworks", headers=w.a)
    assert r.status_code == 200
    body = r.json()
    by = {f["id"]: f for f in body["frameworks"]}
    assert set(by) == {"gdpr", "soc2", "hipaa", "iso27001", "eu_ai_act", "pci_dss", "ccpa"}
    assert by["gdpr"]["status"] == "available" and by["gdpr"]["enabled"] is False
    assert by["pci_dss"]["status"] == "coming" and by["pci_dss"]["controls"] == 0
    assert "not a certification" in body["disclaimer"]
    assert body["scopes"], "the admin may pick at least one scope"


def test_enable_scan_attest_report(world, monkeypatch):
    w = world
    monkeypatch.setenv("CC_COMPLIANCE_FRAMEWORKS", "on")
    sc = scope(w)
    # a scan before enabling is refused
    assert w.client.post("/api/compliance/scan", json={"framework": "gdpr", **sc}, headers=w.a).status_code == 409
    # a coming framework cannot be enabled
    r = w.client.post("/api/compliance/frameworks", json={"framework": "pci_dss", "enabled": True, **sc}, headers=w.a)
    assert r.status_code == 409 and r.json()["error"] == "framework_coming_soon"
    r = w.client.post("/api/compliance/frameworks", json={"framework": "gdpr", "enabled": True, **sc}, headers=w.a)
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert audit(w, "compliance.enable")[0]["framework"] == "gdpr"
    # scan
    r = w.client.post("/api/compliance/scan", json={"framework": "gdpr", **sc}, headers=w.a)
    assert r.status_code == 200, r.text
    scan = r.json()
    assert scan["framework"] == "gdpr" and scan["scan_id"].startswith("cs_") and "not a certification" in scan["disclaimer"]
    status = {c["id"]: c["status"] for c in scan["controls"]}
    assert status["gdpr.art30.records"] == "not_assessed", "a manual control with no attestation is never compliant"
    assert status["gdpr.art15-17.rights"] == "compliant"
    assert scan["counts"]["not_assessed"] >= 4
    assert scan["evidence_snapshot"]["dsr.available"] is True
    assert isinstance(scan["scanned_at"], int)
    assert audit(w, "compliance.scan")
    assert rows(w, "SELECT count(*) FROM cc_compliance_scans")[0][0] == 1
    before = scan["readiness_pct"]
    # attest a manual control; the audit row is written, the next scan counts it
    r = w.client.post("/api/compliance/attest", json={"framework": "gdpr", "control_id": "gdpr.art30.records", "note": "ROPA kept in the wiki", **sc}, headers=w.a)
    assert r.status_code == 201, r.text
    assert audit(w, "compliance.attest")[0]["control"] == "gdpr.art30.records"
    time.sleep(1.1)  # scan times are whole seconds: two scans in one second have no order
    scan2 = w.client.post("/api/compliance/scan", json={"framework": "gdpr", **sc}, headers=w.a).json()
    assert {c["id"]: c["status"] for c in scan2["controls"]}["gdpr.art30.records"] == "attested"
    assert scan2["readiness_pct"] >= before
    # invalid attestations are refused with the core's reason
    bad = lambda **kw: w.client.post("/api/compliance/attest", json={"framework": "gdpr", "control_id": "gdpr.art30.records", "note": "n", **sc, **kw}, headers=w.a)  # noqa: E731
    assert bad(note="").status_code == 422
    assert bad(control_id="gdpr.art5-1f.confidentiality").json()["error"] == "not_attestable"
    assert bad(expires_at="2001-01-01").json()["error"] == "expiry_in_past"
    assert bad(expires_at="garbage").status_code == 422
    assert bad(control_id="nope.nope").json()["error"] == "unknown_control"
    # history and the report
    h = w.client.get("/api/compliance/scan", params={"framework": "gdpr", **sc}, headers=w.a).json()
    assert len(h["history"]) == 2 and h["latest"]["scan_id"] == scan2["scan_id"] and len(h["attestations"]) == 1
    csv = w.client.get("/api/compliance/report", params={"framework": "gdpr", "format": "csv", **sc}, headers=w.a)
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv") and "not a certification" in csv.text
    pr = w.client.get("/api/compliance/report", params={"framework": "gdpr", "format": "html", **sc}, headers=w.a)
    assert pr.status_code == 200 and "<table>" in pr.text and "default-src 'none'" in pr.headers["content-security-policy"]
    assert w.client.get("/api/compliance/report", params={"framework": "soc2", **sc}, headers=w.a).status_code == 404, "no scan yet"
    # disable
    assert w.client.post("/api/compliance/frameworks", json={"framework": "gdpr", "enabled": False, **sc}, headers=w.a).status_code == 200
    assert audit(w, "compliance.disable")
    assert w.client.post("/api/compliance/scan", json={"framework": "gdpr", **sc}, headers=w.a).status_code == 409


def test_unknown_and_malformed_input(world, monkeypatch):
    w = world
    monkeypatch.setenv("CC_COMPLIANCE_FRAMEWORKS", "on")
    sc = scope(w)
    assert w.client.post("/api/compliance/scan", json={"framework": "nope", **sc}, headers=w.a).status_code == 404
    assert w.client.post("/api/compliance/scan", json={"framework": "gdpr", "extra": 1, **sc}, headers=w.a).status_code == 400
    assert w.client.post("/api/compliance/frameworks", json={"framework": "gdpr", "enabled": "yes", **sc}, headers=w.a).status_code == 422
    assert w.client.post("/api/compliance/scan", json={"framework": "gdpr", "scope_kind": "planet", "scope_id": "x"}, headers=w.a).status_code == 422


def test_a_change_is_not_applied_when_the_audit_row_cannot_be_written(world, monkeypatch):
    w = world
    monkeypatch.setenv("CC_COMPLIANCE_FRAMEWORKS", "on")
    sc = scope(w)

    def boom(self, *a, **k):
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(server._DashboardDB, "log_audit", boom)
    r = w.client.post("/api/compliance/frameworks", json={"framework": "gdpr", "enabled": True, **sc}, headers=w.a)
    assert r.status_code == 503 and "audit" in r.json()["error"]
    assert rows(w, "SELECT count(*) FROM cc_compliance_frameworks")[0][0] == 0


# ---- agentic security posture: a criteria check beside, not inside, the frameworks ----
def test_posture_is_always_on_and_not_a_framework(world, monkeypatch):
    w = world
    monkeypatch.delenv("CC_COMPLIANCE_FRAMEWORKS", raising=False)
    assert w.client.get("/api/posture/agentic", headers=w.viewer).status_code == 403
    r = w.client.get("/api/posture/agentic", headers=w.a)
    assert r.status_code == 200
    body = r.json()
    assert body["title"] == "Agentic security posture" and "OWASP Top 10 for Agentic Applications 2026" in body["source_note"]
    assert len(body["risks"]) == 10 and len(body["criteria"]) == 13
    assert all(c["status"] != "met" or c["evidence_key"] for c in body["criteria"]), "nothing is met without evidence"
    by_risk = {r["id"]: r["status"] for r in body["risks"]}
    assert by_risk["ASI05"] != "covered" and by_risk["ASI06"] == "gap" and by_risk["ASI09"] == "gap", "manual criteria are unattested"
    assert "owasp" not in json.dumps([f["id"] for f in cc_frameworks(w)])


def cc_frameworks(w):
    monkeypatch_env = __import__("os").environ
    monkeypatch_env["CC_COMPLIANCE_FRAMEWORKS"] = "on"
    try:
        return w.client.get("/api/compliance/frameworks", headers=w.a).json()["frameworks"]
    finally:
        monkeypatch_env.pop("CC_COMPLIANCE_FRAMEWORKS", None)


def test_posture_attest_audits_first_and_moves_the_criterion(world):
    w = world
    sc = scope(w)
    bad = w.client.post("/api/posture/agentic/attest", json={"control_id": "agentic.spend.two_levels", "note": "x", **sc}, headers=w.a)
    assert bad.status_code == 409 and bad.json()["error"] == "not_attestable"
    assert w.client.post("/api/posture/agentic/attest", json={"control_id": "agentic.code.sandboxed", "note": "x", **sc}, headers=w.viewer).status_code == 403
    assert w.client.post("/api/posture/agentic/attest", json={"control_id": "agentic.code.sandboxed", "note": "", **sc}, headers=w.a).status_code == 422
    r = w.client.post("/api/posture/agentic/attest", json={"control_id": "agentic.code.sandboxed", "note": "runs in a locked container", **sc}, headers=w.a)
    assert r.status_code == 201
    assert audit(w, "posture.attest")[0]["control"] == "agentic.code.sandboxed"
    got = {c["id"]: c for c in w.client.get("/api/posture/agentic", headers=w.a).json()["criteria"]}
    assert got["agentic.code.sandboxed"]["status"] == "attested" and got["agentic.code.sandboxed"]["attestation"]["note"] == "runs in a locked container"


def test_legacy_owasp_attestations_still_count(world):
    w = world
    with w.psycopg.connect(w.dsn) as c:
        from context_compiler import compliance_store as cs
        cs.add_attestation(c, cs.new_attestation_id(), "owasp_agentic_2026", ("org", "org_default", "org_default", None) if w.shared else ("system", "", "", None),
                           "owasp.asi06", "attested", "validated", "ana", 1, None)
        c.commit()
    got = {c["id"]: c for c in w.client.get("/api/posture/agentic", headers=w.a).json()["criteria"]}
    assert got["agentic.memory.write_validation"]["status"] == "attested"
