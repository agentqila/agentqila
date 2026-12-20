"""Compliance scanner, the Python half without a database: the Rust bridge, the evidence collector's honesty (an unreadable source
is left out, never a pass), the CLI, and the route tables staying in step. The Rust rules themselves are tested in crates/cc-compliance."""
from __future__ import annotations

import io
import json

from context_compiler import compliance_api, compliance_cli, compliance_core as cc, compliance_evidence as ev
from context_compiler.dashboard import access, scope


def test_the_bridge_lists_shipped_and_coming_frameworks():
    fw = {f["id"]: f for f in cc.frameworks()["frameworks"]}
    assert [i for i, f in fw.items() if f["status"] == "available"] == ["gdpr", "soc2", "hipaa", "iso27001", "eu_ai_act"]
    assert fw["pci_dss"]["status"] == "coming" and fw["ccpa"]["status"] == "coming"
    assert "not a certification" in cc.frameworks()["disclaimer"]


def test_evidence_without_a_database_leaves_database_facts_out():
    e = ev.collect(None, shared=False, env={})
    for k in ("privacy.mode", "keys.health", "audit.rows_30d", "access.sso_configured", "access.reviews_closed_90d"):
        assert k not in e, k
    assert e["egress.strict"] is False and e["moderation.enabled"] is True
    assert e["dsr.available"] is True and e["guard.secret_scan"] is True
    scan = cc.scan("gdpr", e, [], 1)
    st = {c["id"]: c["status"] for c in scan["controls"]}
    assert st["gdpr.art5-1f.confidentiality"] == "not_assessed", "no evidence is never compliant"
    assert st["gdpr.art44.transfers"] == "not_compliant"


def test_evidence_env_switches():
    e = ev.collect(None, shared=False, env={"CC_EGRESS_STRICT": "1", "CC_MODERATION": "0", "CC_ANOMALY": "on"})
    assert e["egress.strict"] is True and e["moderation.enabled"] is False
    assert ev.collect(None, shared=True, env={})["access.token_enforcement"] == "require_token"


def test_cli_list_and_scan():
    out = io.StringIO()
    assert compliance_cli.compliance_cli("list", out=out) == 0
    assert "gdpr" in out.getvalue() and "coming" in out.getvalue() and "not a certification" in out.getvalue()
    out = io.StringIO()
    assert compliance_cli.compliance_cli("list", as_json=True, out=out) == 0 and len(json.loads(out.getvalue())["frameworks"]) == 7
    out = io.StringIO()
    assert compliance_cli.compliance_cli("scan", "soc2", dsn=" ", out=out) in (0, 1)
    assert "readiness" in out.getvalue() and "not assessed" in out.getvalue()
    out = io.StringIO()
    assert compliance_cli.compliance_cli("report", "gdpr", fmt="csv", dsn=" ", out=out) == 0
    assert out.getvalue().startswith("framework,control,reference") and "not a certification" in out.getvalue()
    for bad in ("nope", "pci_dss"):
        assert compliance_cli.compliance_cli("scan", bad, out=io.StringIO()) == 2


def test_routes_are_in_both_route_tables():
    for route in compliance_api.ROUTES:
        assert route in access.ROUTE_PERMISSIONS, route
        assert route in scope.ROUTE_SCOPES, route


def test_expiry_parsing():
    assert compliance_api.parse_expiry(None) is None and compliance_api.parse_expiry("") is None
    assert compliance_api.parse_expiry("2030-01-01") == 1893456000
    try:
        compliance_api.parse_expiry("later")
    except ValueError:
        pass
    else:
        raise AssertionError("a bad date must raise")
