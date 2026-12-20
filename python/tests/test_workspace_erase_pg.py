"""Erasing one workspace's activity (python -m context_compiler.cli db erase-workspace): on a scratch database seeded
with rows for three workspaces in every tenant table, the dry run deletes nothing, the real run removes workspace A's
activity rows and none of B's or C's, keeps A's configuration (workspace, members, tokens) and the ledger unless asked,
and writes one audit row. Never ccdb."""
from __future__ import annotations

import pytest

import psycopg
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import cli, workspace_erase
from test_rls_inventory_pg import TAGS, _seed, apply_all_schemas

pytestmark = requires_postgres

KEPT_CONFIG = ("cc_workspaces", "cc_workspace_members", "cc_workspace_tokens", "cc_workspace_bindings",
               "cc_workspace_quotas", "cc_workspace_budgets")


@pytest.fixture
def seeded():
    with scratch_dsn("cc_erase") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        yield dsn, _seed(c)


def _counts(dsn, tables):
    with psycopg.connect(dsn) as c:
        return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}


def test_dry_run_changes_nothing_and_the_real_run_erases_only_that_workspace(seeded):
    dsn, seed = seeded
    tables = sorted(seed)
    before = _counts(dsn, tables)
    assert cli.db_erase_workspace(dsn, "ws_ta", yes=False, out=lambda *_: None) == 0
    assert _counts(dsn, tables) == before  # a dry run rolls back

    with psycopg.connect(dsn) as c:
        out = workspace_erase.erase_workspace_data(c, "ws_ta")
    after = _counts(dsn, tables)
    erased = {t for t, n in out.items() if n}
    assert {"cc_runs", "cc_spans", "cc_telemetry", "cc_content", "cc_llm_usage", "cc_pii_vault"} <= erased
    for t in erased:
        assert after[t] == before[t] - out[t], t
        assert out[t] >= 1
    # B and C untouched: every erased table still has rows for them, and the ledger and configuration of A stay
    with psycopg.connect(dsn) as c:
        for t in ("cc_runs", "cc_telemetry", "cc_pii_vault"):
            assert after[t] >= len(TAGS) - 1, t
        assert c.execute("SELECT count(*) FROM cc_workspaces WHERE workspace_id = 'ws_ta'").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM cc_run_workspaces WHERE workspace_id = 'ws_ta'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM cc_run_workspaces WHERE workspace_id <> 'ws_ta'").fetchone()[0] >= 2
        assert c.execute("SELECT count(*) FROM cc_budget_ledger WHERE workspace_id = 'ws_ta'").fetchone()[0] >= 1
        audit = c.execute("SELECT action, resource_id FROM cc_audit_log WHERE action = 'workspace_data_erased'"
                          ).fetchall()
    assert audit == [("workspace_data_erased", "ws_ta")]
    for t in KEPT_CONFIG:
        assert after[t] == before[t], t
    assert "cc_budget_ledger" not in erased


def test_the_ledger_goes_only_when_asked_and_an_unknown_workspace_is_refused(seeded):
    dsn, _ = seeded
    with psycopg.connect(dsn) as c:
        ledger_before = c.execute("SELECT count(*) FROM cc_budget_ledger WHERE workspace_id = 'ws_ta'").fetchone()[0]
        out = workspace_erase.erase_workspace_data(c, "ws_ta", include_ledger=True)
        assert out["cc_budget_ledger"] == ledger_before >= 1
        assert c.execute("SELECT count(*) FROM cc_budget_ledger WHERE workspace_id = 'ws_ta'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM cc_budget_ledger WHERE workspace_id = 'ws_tb'").fetchone()[0] >= 1
        with pytest.raises(ValueError):
            workspace_erase.erase_workspace_data(c, "ws_nope")
        with pytest.raises(ValueError):
            workspace_erase.erase_workspace_data(c, " ")
    assert cli.db_erase_workspace(dsn, "ws_nope", yes=True, out=lambda *_: None) == 2


def test_erase_covers_readiness_rows_and_per_workspace_settings(seeded):
    dsn, seed = seeded
    tables = ("cc_readiness", "cc_readiness_settings", "cc_stuck_settings", "cc_workspace_settings", "cc_privacy_audit")
    with psycopg.connect(dsn) as c:
        def n(t, ws_op):
            return c.execute(f"SELECT count(*) FROM {t} WHERE workspace_id {ws_op} 'ws_ta'").fetchone()[0]
        before = {t: (n(t, "="), n(t, "<>")) for t in tables}
        assert all(a >= 1 and b >= 1 for a, b in before.values()), before  # seeded for A and the others
        out = workspace_erase.erase_workspace_data(c, "ws_ta")
        for t in tables:
            assert out.get(t, 0) >= 1 and n(t, "=") == 0 and n(t, "<>") == before[t][1], t


def test_erase_removes_a_saved_telemetry_schema_profile_and_its_audit(seeded):
    from context_compiler import telemetry_rules as tr
    dsn, _ = seeded
    p = {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": "standard",
         "fields": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}}}
    with psycopg.connect(dsn) as c:
        for ws in ("ws_erase_a", "ws_erase_b"):
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s) "
                      "ON CONFLICT DO NOTHING", (ws, ws))
            assert tr.save(c, ws, p, "alice") == []
        c.commit()
        out = workspace_erase.erase_workspace_data(c, "ws_erase_a")
        assert out["cc_workspace_settings"] == 1 and out["cc_privacy_audit"] == 1
        assert tr.load(c, "ws_erase_a") is None and tr.load(c, "ws_erase_b") == p
        assert c.execute("SELECT count(*) FROM cc_privacy_audit WHERE workspace_id = 'ws_erase_b'").fetchone()[0] == 1
