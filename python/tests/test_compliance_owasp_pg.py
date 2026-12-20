"""OWASP Top 10 for Agentic Applications 2026: the evidence the collector reads from existing stores (scratch Postgres, never ccdb).
A read that fails leaves only its key out; no agents or no gateway rows leave the key out (nothing to assess), never a pass.
Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

from context_compiler import application_store  # noqa: E402
from context_compiler import catalog_store as cstore  # noqa: E402
from context_compiler import compliance_core as cc  # noqa: E402
from context_compiler import compliance_evidence as evidence  # noqa: E402
from context_compiler import department_store  # noqa: E402

OWASP_KEYS = ("tools.unregistered_policy", "identity.agents_with_owner_pct", "gateways.quarantined_count",
              "a2a.agents_without_credential", "budgets.configured_levels", "guard.injection_scan")


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_test_owasp") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            cstore.ensure_schema(c)
            c.execute(application_store.SCHEMA)
            department_store.ensure_schema(c)
            c.commit()
            yield c


def collect(c, **kw):
    return evidence.collect(c, org_id="org_default", env={}, **kw)


def asset(c, aid, kind):
    c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) VALUES (%s, 'ns_default', %s, %s)", (aid, kind, aid))


def test_empty_install_leaves_unassessable_keys_out(conn):
    e = collect(conn)
    assert e["tools.unregistered_policy"] == "allow", "the stored default"
    assert e["gateways.quarantined_count"] == 0 and e["budgets.configured_levels"] == 0
    assert "identity.agents_with_owner_pct" not in e and "a2a.agents_without_credential" not in e
    assert e["guard.injection_scan"] is True
    s = cc.posture_scan(e, [], 1)
    st = {c["id"]: c["status"] for c in s["criteria"]}
    assert st["agentic.tools.unregistered_withheld"] == "not_met" and st["agentic.identity.owner"] == "not_assessed"
    assert st["agentic.traffic.a2a_credential"] == "not_assessed" and st["agentic.code.sandboxed"] == "not_attested"
    assert {r["id"]: r["status"] for r in s["risks"]}["ASI07"] == "not_assessed"
    assert s["counts"]["risks_covered"] <= 3


def test_policy_owners_quarantine_credentials_and_budgets(conn):
    conn.execute("UPDATE cc_tool_policy SET unregistered_tools = 'withhold' WHERE org_id = 'org_default'")
    ws = conn.execute("SELECT workspace_id FROM cc_workspaces LIMIT 1").fetchone()
    if ws is None:
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_o', 'org_default', 'o')")
        ws = ("ws_o",)
    for name, owner in (("a", "ana"), ("b", ""), ("c", None), ("d", "bo")):
        conn.execute("INSERT INTO cc_agents (workspace_id, name, owner_principal_id) VALUES (%s, %s, %s)", (ws[0], name, owner))
    asset(conn, "as_m", "mcp_server")
    conn.execute("INSERT INTO cc_mcp_servers (server_id, asset_id, endpoint, status, created_by) VALUES ('s1', 'as_m', 'https://x.example', 'quarantined', 't')")
    asset(conn, "as_a", "agent")
    asset(conn, "as_b", "agent")
    for aid, cred in (("as_a", None), ("as_b", "env:K")):
        conn.execute("INSERT INTO cc_a2a_agents (agent_id, asset_id, card_url, credential_ref, status, created_by) VALUES (%s, %s, 'https://c.example', %s, 'pending', 't')", (aid + "g", aid, cred))
    conn.execute("INSERT INTO cc_workspace_budgets (workspace_id, limit_usd) VALUES (%s, 10)", (ws[0],))
    conn.execute("INSERT INTO cc_namespace_budgets (namespace_id, monthly_usd, updated_by) VALUES ('ns_default', 5, 't')")
    conn.commit()
    e = collect(conn)
    assert e["tools.unregistered_policy"] == "withhold"
    assert e["identity.agents_with_owner_pct"] == 50
    assert e["gateways.quarantined_count"] == 1
    assert e["a2a.agents_without_credential"] == 1
    assert e["budgets.configured_levels"] == 2
    assert collect(conn, workspace_id=ws[0])["identity.agents_with_owner_pct"] == 50
    st = {c["id"]: c["status"] for c in cc.posture_scan(e, [], 1)["criteria"]}
    assert st["agentic.tools.unregistered_withheld"] == "met" and st["agentic.identity.owner"] == "partly_met"
    assert st["agentic.supply.no_quarantine"] == "not_met" and st["agentic.traffic.a2a_credential"] == "not_met"
    assert st["agentic.spend.two_levels"] == "met"


def test_a_failed_read_leaves_only_its_key_out(conn):
    conn.execute("DROP TABLE cc_namespace_budgets CASCADE")
    conn.execute("DROP TABLE cc_a2a_agents CASCADE")
    conn.commit()
    e = collect(conn)
    assert "budgets.configured_levels" not in e and "a2a.agents_without_credential" not in e and "gateways.quarantined_count" not in e
    assert e["tools.unregistered_policy"] == "allow", "the next read still works"
    assert "audit.rows_30d" in e
