"""Capability governance G1 (plan 2026-11-08-capability-governance.md): the thin wrapper over the Rust rollout-mode
decision, and the caller-environment / asset-status migration on a scratch Postgres database (never ccdb)."""
from __future__ import annotations

import inspect

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, governance as gov


def test_default_modes_per_install():
    assert gov.resolve_mode("local", "") == ("legacy", None)
    assert gov.resolve_mode("shared", "") == ("observe", None)
    assert gov.resolve_mode("shared", "bogus") == ("enforce", "unknown_value_treated_as_enforce")


def test_legacy_no_change_observe_records_enforce_refuses_legacy_allowed():
    assert gov.decide("legacy", "legacy_allowed", None, [None]) == {"allowed": True, "reason": None, "would_deny": None}
    assert gov.decide("observe", "legacy_allowed", "*", ["dev"]) == {
        "allowed": True, "reason": None, "would_deny": "legacy_not_approved"}
    assert gov.decide("enforce", "legacy_allowed", "*", ["dev"])["reason"] == "legacy_not_approved"


def test_unknown_env_caller_vs_prod_asset_and_mixed_chain():
    assert gov.decide("enforce", "approved", "prod", [None])["reason"] == "environment_unknown"
    assert gov.decide("enforce", "approved", "prod", ["prod", "dev"])["reason"] == "environment_mixed_chain"
    assert gov.decide("enforce", "approved", "prod", ["prod"])["allowed"] is True


def test_environment_never_taken_from_a_request():
    # Q3: only store rows feed the caller environment; no header/body parameter exists
    assert list(inspect.signature(gov.caller_environment).parameters) == ["credential_env", "principal_env"]
    assert gov.caller_environment("dev", "prod") == "dev"
    assert gov.caller_environment(None, None) is None


@requires_postgres
def test_migration_backfills_legacy_allowed_and_null_environments():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_gov") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) "
                  "VALUES ('asset_00000000000000a1', 'ns_default', 'tool', 'old_tool')")
        c.commit()
        assert store.apply_governance_migration(c) is True
        c.commit()
        assert store.apply_governance_migration(c) is False
        c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) "
                  "VALUES ('asset_00000000000000a2', 'ns_default', 'tool', 'new_tool')")
        rows = c.execute("SELECT name, governance_status, environment FROM cc_assets ORDER BY name").fetchall()
        assert rows == [("new_tool", "pending", None), ("old_tool", "legacy_allowed", None)]
        for t in ("cc_principals", "cc_workspace_tokens"):
            assert c.execute("SELECT is_nullable FROM information_schema.columns WHERE table_name = %s "
                             "AND column_name = 'environment'", (t,)).fetchone() == ("YES",)
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE cc_assets SET environment = 'production'")
        c.rollback()


# --- G1 wiring: the gates over a snapshot carrying governance facts ------------------------------------------------

from context_compiler import catalog  # noqa: E402

NODES = [{"id": "org_default", "parent": None, "name": "Acme"}, {"id": "cat_ops", "parent": "org_default", "name": "Ops"},
         {"id": "ns_tools", "parent": "cat_ops", "name": "Tools"}]
WS = [{"id": "ws_ops", "name": "Ops", "status": "active"}]
BIND = [{"workspace": "ws_ops", "catalog": "cat_ops", "access": "read_write"}]
REG = [{"asset_id": "asset_search", "kind": "tool", "name": "search", "namespace": "ns_tools"}]
ASSETS = [{"id": "asset_search", "namespace": "ns_tools"}]
ALICE = catalog.principal2("alice", "operator", "user", [], [{"scope": "ns_tools", "privilege": "read", "via": None}],
                           [{"workspace": "ws_ops", "ws_role": "user", "via": None}])


def _snap(table=None):
    return catalog.snapshot("shared", NODES, 1, WS, BIND, REG, "allow", assets=ASSETS, governance=table)


def _table(mode, status="legacy_allowed", env="*"):
    return {"mode": mode, "assets": [{"id": "asset_search", "status": status, "environment": env}],
            "principals": {"alice": "prod"}, "credentials": {"tok_dev": "dev"}}


def _filter(snap, credential=None):
    g = catalog.tool_gate(snap, [ALICE], "ws_ops", "anthropic_messages", credential=credential)
    return g.filter_request({"tools": [{"name": "search"}]})


def test_gate_without_table_is_unchanged_and_has_no_observed():
    out = _filter(_snap())
    assert out["ok"] is True and out["report"]["withheld"] == [] and "observed" not in out
    assert gov.check(_snap(), ["asset_search"], ["alice"]) ["on"] is False


def test_gate_enforce_withholds_and_observe_reports():
    out = _filter(_snap(_table("enforce")))
    assert [(w["key"], w["reason"]) for w in out["report"]["withheld"]] == [("search", "legacy_not_approved")]
    out = _filter(_snap(_table("observe")))
    assert out["report"]["withheld"] == []
    assert [(w["key"], w["reason"]) for w in out["observed"]] == [("search", "legacy_not_approved")]


def test_gate_credential_environment_wins():
    snap = _snap(_table("enforce", "approved", "prod"))
    assert _filter(snap)["report"]["withheld"] == []
    assert _filter(snap, "tok_dev")["report"]["withheld"][0]["reason"] == "environment_mismatch"


def test_agent_check_follows_the_mode():
    assert gov.check(_snap(_table("enforce")), ["asset_search"], ["alice"])["reason"] == "legacy_not_approved"
    o = gov.check(_snap(_table("observe")), ["asset_search"], ["alice"])
    assert (o["on"], o["allowed"], o["would_deny"]) == (True, True, "legacy_not_approved")


def test_legacy_mode_builds_no_table(monkeypatch):
    monkeypatch.setenv("CC_GOVERNANCE_MODE", "legacy")
    assert gov.snapshot_table(object(), "shared") is None  # no query is sent in legacy


@requires_postgres
def test_table_absent_before_migration_and_would_deny_rows_after():
    import uuid as _uuid
    import psycopg
    from context_compiler import tool_access_store as tas
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_gov") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.commit()
        assert store.read_governance(c, "observe") is None  # proxy path before the migration: no governance
        store.apply_governance_migration(c)
        c.execute("UPDATE cc_principals SET environment = 'prod' WHERE principal_id = (SELECT min(principal_id) "
                  "FROM cc_principals)")
        c.commit()
        t = store.read_governance(c, "observe")
        assert t["mode"] == "observe" and isinstance(t["assets"], list) and isinstance(t["credentials"], dict)
        row = {"request_id": str(_uuid.uuid4()), "workspace_id": "ws_default", "chain": [], "phase": "request",
               "tool": "search", "outcome": "would_deny", "reason": "legacy_not_approved", "policy_version": 1}
        assert tas.insert_decisions(c, [row]) == 1
        c.commit()


# --- review round: loud mode, bounded observe rows, bad labels --------------------------------------------------

import logging  # noqa: E402


def test_unknown_mode_is_enforce_but_loud(monkeypatch, caplog):
    monkeypatch.setenv("CC_GOVERNANCE_MODE", "obsrve")
    gov._reset_status()
    with caplog.at_level(logging.WARNING, logger="context_compiler.governance"):
        assert gov.snapshot_table(_NoMigration(), "shared") is None
        gov.snapshot_table(_NoMigration(), "shared")
    st = gov.status()
    assert st["mode"] == "enforce" and st["warning"] == "unknown_value_treated_as_enforce"
    assert st["migrated"] is False
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("unknown_value_treated_as_enforce" in m for m in msgs) == 1  # once
    assert sum("not migrated" in m for m in msgs) == 1


class _NoMigration:
    def execute(self, *a, **k):
        return self

    def fetchone(self):
        return (0,)


def test_would_deny_rows_are_deduplicated_per_minute():
    from context_compiler import tool_access
    t = [1000.0]
    ta = tool_access.ToolAccess(None, None, mode="local", clock=lambda: t[0])

    class Tr:
        request_id = "00000000-0000-0000-0000-000000000001"
        run_id = None
    row = {"workspace_id": "ws", "tool": "search", "reason": "unregistered", "outcome": "would_deny",
           "policy_version": 3, "phase": "request"}
    traces = [Tr() for _ in range(500)]
    kept = sum(ta.record(tr, [dict(row)]) for tr in traces)
    assert kept == 1
    assert ta.status()["would_deny"] == {"kept": 1, "dropped": 499}
    assert ta.record(Tr(), [dict(row, outcome="withheld")]) == 1  # other outcomes are never deduplicated
    t[0] += 60
    assert ta.record(Tr(), [dict(row)]) == 1  # a new minute records again
    assert ta.record(Tr(), [dict(row, reason="legacy_not_approved")]) == 1


def test_observe_snapshot_survives_a_bad_label():
    t = _table("observe")
    t["principals"]["bob"] = "qa"
    out = _filter(_snap(t))
    assert out["ok"] is True and out["report"]["withheld"] == []
    try:
        _snap(dict(t, mode="enforce"))
        raise AssertionError("enforce must refuse")
    except catalog.CatalogError as e:
        assert e.code == "invalid_governance_environment"
