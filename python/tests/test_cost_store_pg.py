"""The R2 slice 4 store on a scratch Postgres database (never ccdb): the additive `-- R2 slice 4` DDL, budgets and
the cost setting (validated, audited), the per-replica spend ledger, budget event counts, and the cost queries that
price cc_llm_usage through cc_rules::spend, attributed by the root run's workspace."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, cost_store as cs, spend as sp, workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True)]
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
SLICE4_TABLES = ("cc_workspace_budgets", "cc_cost_settings", "cc_budget_ledger", "cc_budget_events",
                 "cc_guard_event_workspaces")
#: Tables of the later `-- C3 v3 scopes` block, which `ensure_schema` also creates after the slice-4 block.
V3_TABLES = ("cc_projects", "cc_project_members", "cc_project_bindings", "cc_run_projects")
R3_TABLES = ("cc_idp_settings", "cc_group_mappings", "cc_org_role_mappings", "cc_scim_tokens", "cc_service_credentials",
             "cc_device_codes", "cc_break_glass", "cc_idp_user_attrs", "cc_sso_accounts")
R3_TABLES += ("cc_connectors", "cc_connector_nodes", "cc_node_labels", "cc_connector_unmatched", "cc_connector_runs",
              "cc_mcp_servers", "cc_mcp_snapshots", "cc_mcp_sessions")
R3_TABLES += ("cc_gateways", "cc_gateway_workspace_keys", "cc_gateway_keys", "cc_request_gateways",
              "cc_gateway_costs", "cc_gateway_reconciliations")
R3_TABLES += ("cc_checkpoint_conversations", "cc_checkpoint_pins", "cc_checkpoint_seen")
R3_TABLES += ("cc_workspace_runtime", "cc_runtime_hosts", "cc_budget_leases", "cc_runtime_charges",
              "cc_runtime_batches", "cc_runtime_meta")
R3_TABLES += ("cc_counter_windows", "cc_counter_gauges", "cc_single_use", "cc_dataplane_replica_state",
              "cc_workspace_quotas")
R3_TABLES += ("cc_a2a_agents", "cc_a2a_cards", "cc_a2a_tasks", "cc_a2a_contexts", "cc_a2a_tickets",
              "cc_a2a_push_configs")
R3_TABLES += ("cc_response_chain",)
#: Tables added by the later SAML, workload-identity and customer-key branches: each is a `CREATE TABLE IF NOT EXISTS`
#: in `CATALOG_SCHEMA_SQL` after the slice-4 marker, none alters an older table.
R3_TABLES += ("cc_saml_settings", "cc_sso_policy", "cc_workload_mappings", "cc_org_keys")
#: The one deliberate change to an existing table (catalog_store.PHASE_MIGRATION_SQL): the decision phase CHECK,
#: compared by its new definition below instead.
MIGRATED = ("cc_tool_access_decisions_phase_check",)


def _before_slice4() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 4", 1)[0]


def _slice4_sql() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 4", 1)[1].split("-- C3 v3 scopes", 1)[0]


def _columns(c) -> list:
    return c.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default
                        FROM information_schema.columns WHERE table_schema = current_schema()
                        ORDER BY table_name, ordinal_position""").fetchall()


def _constraints(c) -> list:
    return c.execute("""SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint
                        WHERE connamespace = current_schema()::regnamespace ORDER BY 1, 2""").fetchall()


@pytest.fixture
def dsn():
    with scratch_dsn("cc_cost") as d:
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        yield c


def _workspace(c, name: str) -> str:
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice")
    c.commit()
    return wid


# --- schema --------------------------------------------------------------------------------------------------------

def test_the_slice4_block_has_no_alter_and_applying_twice_changes_nothing(conn):
    assert "-- R2 slice 4" in store.CATALOG_SCHEMA_SQL
    block = _slice4_sql()
    assert not re.search(r"\bALTER\b", block, re.IGNORECASE)
    assert not re.search(r"\b(DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for stmt in (s.strip() for s in block.split(";") if s.strip()):
        assert (stmt.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
                or (stmt.startswith("INSERT") and stmt.endswith("DO NOTHING"))), stmt
    cols, cons = _columns(conn), _constraints(conn)
    seeded = conn.execute("SELECT * FROM cc_cost_settings").fetchall()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert _columns(conn) == cols and _constraints(conn) == cons
    assert conn.execute("SELECT * FROM cc_cost_settings").fetchall() == seeded
    names = {r[0] for r in cols}
    assert set(SLICE4_TABLES) <= names


def test_existing_tables_are_not_altered(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.execute(_before_slice4())
        # The R2 step also seeds the default department, whose tables ensure_schema creates (department_store) before it
        # runs; they belong to the "existing" side of this comparison, as they do on a real upgrade.
        from context_compiler import department_store
        c.execute(department_store.SCHEMA)
        # likewise the access plan's workspace-role set (the R2 step writes `operator` members); a later migration, not slice 4
        # (cc_group_mappings does not exist yet in this old state, so the migration is applied to the members table alone)
        c.execute("""ALTER TABLE cc_workspace_members DROP CONSTRAINT cc_workspace_members_ws_role_check;
                     ALTER TABLE cc_workspace_members ADD CONSTRAINT cc_workspace_members_ws_role_check
                         CHECK (ws_role IN ('admin', 'operator', 'viewer', 'user'));
                     ALTER TABLE cc_workspace_members ALTER COLUMN ws_role SET DEFAULT 'operator'""")
        store.apply_r2_migration(c, USERS)
        c.commit()
        before, cons_before = _columns(c), _constraints(c)
        store.ensure_schema(c)
        c.commit()
        after = _columns(c)
        # Compare only the tables that existed before slice 4: every table a later block creates (named in the lists
        # above or not) is new by definition, so a newly added feature table does not need a line here.
        old_tables = {r[0] for r in before}
        # the accountable-owner column (owners_o1) is a later additive migration on cc_principals and cc_agents
        later = {("cc_principals", "owner_principal_id"), ("cc_agents", "owner_principal_id")}
        assert [r for r in after if r[0] in old_tables and (r[0], r[1]) not in later] == before
        cons_after = _constraints(c)
        assert ([r for r in cons_after if r[0] in old_tables and r[1] not in MIGRATED]
                == [r for r in cons_before if r[1] not in MIGRATED])
        # the migrated CHECK keeps the old phases and adds the gateway's
        (phase,) = [r[2] for r in cons_after if r[1] == "cc_tool_access_decisions_phase_check"]
        assert all(f"'{p}'" in phase for p in ("request", "reply", "mcp_list", "mcp_call", "a2a_card", "a2a_call")), phase


def test_cost_settings_seeded_open(conn):
    s = cs.get_settings(conn)
    assert s["cost_rules_fail"] == "open" and s["updated_by"] == "system"
    assert cs.read_book(conn, ["2026-10"])["fail"] == "open"
    assert cs.put_settings(conn, "closed", "alice") is True
    assert cs.put_settings(conn, "closed", "alice") is False
    conn.commit()
    assert cs.get_settings(conn)["cost_rules_fail"] == "closed"
    assert cs.read_book(conn, [])["fail"] == "closed"
    with pytest.raises(cs.CostWriteError, match="^invalid_cost_rules_fail$"):
        cs.put_settings(conn, "ajar", "alice")


def test_r1_schema_budgets_unchanged(conn):
    conn.execute("INSERT INTO cc_namespace_budgets (namespace_id, monthly_usd, updated_by) VALUES "
                 "('ns_default', 123.5, 'alice')")
    conn.commit()
    cols = [r for r in _columns(conn) if r[0] == "cc_namespace_budgets"]
    store.ensure_schema(conn)
    wid = _workspace(conn, "Finance")
    cs.put_budget(conn, wid, "500", 80, "block", "alice")
    conn.commit()
    assert [r for r in _columns(conn) if r[0] == "cc_namespace_budgets"] == cols
    assert conn.execute("SELECT namespace_id, monthly_usd, updated_by FROM cc_namespace_budgets").fetchall() == [
        ("ns_default", 123.5, "alice")]


# --- budgets ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value, stored", [("500", "500.00"), ("0.01", "0.01"), (50, "50.00"), (12.5, "12.50"),
                                           ("10000000", "10000000.00"), (Decimal("7.10"), "7.10")])
def test_limit_usd_accepts(value, stored):
    assert cs.limit_usd(value) == stored


@pytest.mark.parametrize("value", ["0", "0.00", "-5", "10000000.01", "1.001", "1e3", "abc", "", " ", None, True,
                                   float("nan"), float("inf"), "１２", [5]])
def test_limit_usd_refuses(value):
    with pytest.raises(cs.CostWriteError, match="^invalid_limit$"):
        cs.limit_usd(value)


def test_budget_validation(conn):
    wid = _workspace(conn, "Finance")
    b = cs.put_budget(conn, wid, "50", actor="alice")
    assert {k: b[k] for k in ("workspace_id", "name", "limit_usd", "warn_pct", "enforce", "period", "updated_by")} == {
        "workspace_id": wid, "name": "Finance", "limit_usd": "50.00", "warn_pct": 80, "enforce": "warn",
        "period": "month", "updated_by": "alice"}
    b = cs.put_budget(conn, wid, "75.5", 100, "block", "alice")
    assert (b["limit_usd"], b["warn_pct"], b["enforce"]) == ("75.50", 100, "block")
    for pct in (0, 101, "80", None, True, 80.0):
        with pytest.raises(cs.CostWriteError, match="^invalid_warn_pct$"):
            cs.put_budget(conn, wid, "50", pct, "warn", "alice")
    for enforce in ("stop", "", None, "BLOCK"):
        with pytest.raises(cs.CostWriteError, match="^invalid_enforce$"):
            cs.put_budget(conn, wid, "50", 80, enforce, "alice")
    with pytest.raises(cs.CostWriteError, match="^invalid_limit$"):
        cs.put_budget(conn, wid, "0", 80, "warn", "alice")
    for missing in ("ws_nope", "", None, "x" * 49):
        with pytest.raises(cs.CostWriteError, match="^workspace_not_found$"):
            cs.put_budget(conn, missing, "50", 80, "warn", "alice")
    conn.commit()
    other = _workspace(conn, "Archive me")
    cs.put_budget(conn, other, "10", actor="alice")
    ws.update_workspace(conn, other, "alice", status="archived")
    conn.commit()
    with pytest.raises(cs.CostWriteError, match="^workspace_archived$"):
        cs.put_budget(conn, other, "20", 80, "warn", "alice")
    conn.rollback()
    listed = cs.list_budgets(conn)
    assert [(b["workspace_id"], b["limit_usd"], b["status"]) for b in listed] == [
        (other, "10.00", "archived"), (wid, "75.50", "active")]
    assert cs.delete_budget(conn, wid, "alice") is True
    assert cs.delete_budget(conn, wid, "alice") is False
    assert cs.delete_budget(conn, None, "alice") is False
    assert cs.get_budget(conn, wid) is None


def test_audit_rows_written(conn):
    wid = _workspace(conn, "Finance")
    n0 = conn.execute("SELECT COUNT(*) FROM cc_audit_log").fetchone()[0]
    cs.put_budget(conn, wid, "50", 80, "warn", "alice")
    cs.put_budget(conn, wid, "60", 90, "block", "bob")
    cs.delete_budget(conn, wid, "alice")
    cs.put_settings(conn, "closed", "alice")
    conn.commit()
    rows = conn.execute("""SELECT action, resource_id, detail, actor FROM cc_audit_log ORDER BY id""").fetchall()[n0:]
    assert [(a, r, who) for a, r, _, who in rows] == [
        ("budget.set", wid, "alice"), ("budget.set", wid, "bob"), ("budget.delete", wid, "alice"),
        ("cost_settings.set", "org_default", "alice")]
    details = [json.loads(d) for _, _, d, _ in rows]
    assert details[0] == {"old": None, "new": {"limit_usd": "50.00", "warn_pct": 80, "enforce": "warn"}}
    assert details[1] == {"old": {"limit_usd": "50.00", "warn_pct": 80, "enforce": "warn"},
                          "new": {"limit_usd": "60.00", "warn_pct": 90, "enforce": "block"}}
    assert details[2] == {"old": {"limit_usd": "60.00", "warn_pct": 90, "enforce": "block"}, "new": None}
    assert details[3] == {"old": {"cost_rules_fail": "open"}, "new": {"cost_rules_fail": "closed"}}
    # A refused write leaves no audit row.
    with pytest.raises(cs.CostWriteError):
        cs.put_budget(conn, wid, "-1", 80, "warn", "alice")
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM cc_audit_log").fetchone()[0] == n0 + 4


def test_a_write_without_an_audit_table_is_refused(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        with pytest.raises(cs.CostWriteError, match="^audit_unavailable$"):
            cs.put_budget(c, "ws_default", "50", 80, "warn", "alice")
        c.rollback()
        assert c.execute("SELECT COUNT(*) FROM cc_workspace_budgets").fetchone()[0] == 0


# --- ledger, book, events ---------------------------------------------------------------------------------------------

def test_flush_adds_per_replica_row(conn):
    d = [{"workspace": "ws_a", "period": "2026-10", "micros": 1500, "requests": 2}]
    assert cs.flush(conn, "rep1", d) == 1
    assert cs.flush(conn, "rep1", d) == 1
    assert cs.flush(conn, "rep2", [{"workspace": "ws_a", "period": "2026-10", "micros": 7, "requests": 1}]) == 1
    skipped = [{"workspace": "ws_a", "period": "2026-13", "micros": 1, "requests": 1},
               {"workspace": "", "period": "2026-10", "micros": 1, "requests": 1},
               {"workspace": "ws_a", "period": "2026-10", "micros": -1, "requests": 1},
               {"workspace": "ws_a", "period": "2026-10", "micros": 1.5, "requests": 1},
               {"workspace": "ws_a", "period": "2026-10", "micros": 0, "requests": 0}, "junk", None]
    assert cs.flush(conn, "rep1", skipped) == 0
    conn.commit()
    rows = conn.execute("""SELECT workspace_id, period, replica_id, usd_micros, requests FROM cc_budget_ledger
                           ORDER BY replica_id""").fetchall()
    assert rows == [("ws_a", "2026-10", "rep1", 3000, 4), ("ws_a", "2026-10", "rep2", 7, 1)]
    assert cs.ledger_totals(conn, "2026-10") == {"ws_a": {"micros": 3007, "requests": 5, "replicas": 2}}
    assert cs.ledger_totals(conn, "nope") == {}
    for bad in ("", None, "r" * 49):
        with pytest.raises(cs.CostWriteError, match="^invalid_replica$"):
            cs.flush(conn, bad, d)


def test_a_failed_flush_adds_nothing(conn):
    """Atomic: one bad entry (bigint overflow) aborts the whole flush, so the caller's restore_deltas cannot
    double count the entries that went in before it."""
    import psycopg
    cs.flush(conn, "rep1", [{"workspace": "ws_a", "period": "2026-10", "micros": 5, "requests": 1}])
    conn.commit()
    with pytest.raises(psycopg.errors.NumericValueOutOfRange):
        cs.flush(conn, "rep1", [{"workspace": "ws_a", "period": "2026-10", "micros": 9, "requests": 1},
                                {"workspace": "ws_b", "period": "2026-10", "micros": 2 ** 63, "requests": 1}])
    conn.rollback()
    assert cs.ledger_totals(conn, "2026-10") == {"ws_a": {"micros": 5, "requests": 1, "replicas": 1}}


def test_read_book_sums_replicas_for_the_period(conn):
    a, b = _workspace(conn, "Finance"), _workspace(conn, "Support")
    cs.put_budget(conn, a, "500", 80, "block", "alice")
    cs.put_budget(conn, b, "50.25", 90, "warn", "alice")
    cs.flush(conn, "rep1", [{"workspace": a, "period": "2026-10", "micros": 100, "requests": 1},
                            {"workspace": a, "period": "2026-09", "micros": 999, "requests": 1},
                            {"workspace": b, "period": "2026-10", "micros": 5, "requests": 1}])
    cs.flush(conn, "rep2", [{"workspace": a, "period": "2026-10", "micros": 23, "requests": 1}])
    conn.commit()
    book = cs.read_book(conn, ["2026-10", "bad", None])
    assert book["fail"] == "open"
    assert book["names"] == {a: "Finance", b: "Support"}  # what a refusal quotes
    assert sorted(book["budgets"], key=lambda x: x["workspace"]) == sorted([
        {"workspace": a, "limit_usd": "500.00", "warn_pct": 80, "enforce": "block"},
        {"workspace": b, "limit_usd": "50.25", "warn_pct": 90, "enforce": "warn"}], key=lambda x: x["workspace"])
    assert sorted(book["totals"], key=lambda t: t["workspace"]) == sorted([
        {"workspace": a, "period": "2026-10", "micros": 123}, {"workspace": b, "period": "2026-10", "micros": 5}],
        key=lambda t: t["workspace"])
    both = cs.read_book(conn, ["2026-10", "2026-09"])
    assert {(t["workspace"], t["period"]): t["micros"] for t in both["totals"]} == {
        (a, "2026-10"): 123, (a, "2026-09"): 999, (b, "2026-10"): 5}
    assert cs.read_book(conn, [])["totals"] == []


def test_events_upsert_and_count(conn):
    now = int(datetime.now(timezone.utc).timestamp())
    m = now // 60 * 60
    assert cs.upsert_events(conn, {(now, "ws_a", "warned"): 2, (now + 1, "ws_a", "warned"): 3,
                                   (now, "ws_a", "blocked"): 1, (now, "ws_b", "nope"): 4,
                                   (now, "ws_b", "unknown"): 0, ("x", "ws_b"): 1}) == 3
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM cc_budget_events WHERE minute = to_timestamp(%s)",
                        (m,)).fetchone()[0] == 2
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    assert cs.outcome_counts(conn, since) == {"ws_a": {"warned": 5, "blocked": 1}}


def test_retention_lists_the_slice4_tables():
    from context_compiler.metrics.postgres import RETENTION_MIN_DAYS, RETENTION_TABLES
    assert ("cc_budget_ledger", "updated_at") in RETENTION_TABLES
    assert ("cc_budget_events", "minute") in RETENTION_TABLES
    assert RETENTION_MIN_DAYS["cc_budget_ledger"] == 400


def test_purge_keeps_the_ledger_400_days(conn):
    from context_compiler.metrics.postgres import purge_old_rows
    cs.flush(conn, "rep1", [{"workspace": "ws_a", "period": "2025-01", "micros": 1, "requests": 1},
                            {"workspace": "ws_a", "period": "2024-01", "micros": 1, "requests": 1}])
    conn.execute("UPDATE cc_budget_ledger SET updated_at = NOW() - interval '100 days' WHERE period = '2025-01'")
    conn.execute("UPDATE cc_budget_ledger SET updated_at = NOW() - interval '500 days' WHERE period = '2024-01'")
    cs.upsert_events(conn, {(int((datetime.now(timezone.utc) - timedelta(days=40)).timestamp()), "ws_a",
                             "warned"): 1})
    conn.commit()
    out = purge_old_rows(conn, 30)
    assert out["cc_budget_ledger"] == 1 and out["cc_budget_events"] == 1
    assert [r[0] for r in conn.execute("SELECT period FROM cc_budget_ledger").fetchall()] == ["2025-01"]


# --- cost queries ----------------------------------------------------------------------------------------------------

def _seed_usage(c):
    """Finance: a root run (attributed, principal alice) with a subagent; Support: a root run (attributed to bob);
    a root run with no cc_run_workspaces row (ws_default); unattributed rows (no run) and a row whose run is
    unknown; old rows before the window; an unpriced model. Returns (workspace ids, since)."""
    fin, sup = _workspace(c, "Finance"), _workspace(c, "Support")
    now = datetime.now(timezone.utc)
    r_fin, r_kid, r_sup, r_def = (str(uuid.uuid4()) for _ in range(4))
    for rid, parent, tid in ((r_fin, None, ""), (r_kid, r_fin, "toolu_1"), (r_sup, None, ""), (r_def, None, "")):
        c.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at, ended_at,
                     requests, compression_usd_saved) VALUES (%s, %s, %s, 't', %s, %s, %s, 1, %s)""",
                  (rid, parent, tid, OPUS, now - timedelta(days=3), now - timedelta(minutes=5),
                   {r_fin: 0.25, r_kid: 0.5, r_sup: 0.125, r_def: 1.0}[rid]))
    ws.attribute_run(c, {"run_id": r_fin, "workspace": fin, "principal": "alice"})
    ws.attribute_run(c, {"run_id": r_sup, "workspace": sup, "principal": "bob"})
    rows = []  # (created_at, run, model, inp, cr, cw, out, turn)
    for i in range(12):
        rows.append((now - timedelta(hours=5, minutes=-i), r_fin, OPUS, 10, 40_000 if i else 0, 900, 200, i + 1))
    for i in range(6):
        rows.append((now - timedelta(hours=4, minutes=-i), r_kid, SONNET, 20, 10_000, 300, 100, i + 1))
    for i in range(5):
        rows.append((now - timedelta(days=2, minutes=-i), r_sup, SONNET, 50, 0, 2000, 70, i + 1))
    rows.append((now - timedelta(hours=1), r_sup, "mystery-model-9", 10, 0, 0, 10, 6))  # unpriced
    for i in range(3):
        rows.append((now - timedelta(hours=2, minutes=-i), r_def, OPUS, 5, 0, 500, 40, i + 1))
    for i in range(4):
        rows.append((now - timedelta(hours=3, minutes=-i), None, OPUS, 100, 0, 1000, 30, None))
    rows.append((now - timedelta(hours=3), str(uuid.uuid4()), OPUS, 7, 0, 0, 7, 1))  # run not in cc_runs
    for i in range(3):  # before the window (since = 3 days ago)
        rows.append((now - timedelta(days=10, minutes=-i), r_fin, OPUS, 1000, 0, 0, 1000, 100 + i))
    with c.cursor() as cur:
        cur.executemany("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                           cache_write_tokens, output_tokens, run_id, turn_seq, request_id)
                           VALUES (%s, 'agent', %s, %s, %s, %s, %s, %s, %s, %s)""",
                        [(t, m, a, b, d, o, run, turn, str(uuid.uuid4())) for t, run, m, a, b, d, o, turn in rows])
    c.commit()
    return {"fin": fin, "sup": sup, "r_fin": r_fin, "r_kid": r_kid, "r_sup": r_sup, "r_def": r_def}, \
        now - timedelta(days=3)


def _family_spend(c, run_ids, since) -> dict:
    """The Overview's computation for a set of run ids (rows of those runs created since `since`)."""
    pre = ("u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
           "AND w.run_id IS NOT NULL) AND u.run_id = ANY(%(ids)s::uuid[])")
    return sp.spend(c, pre, "'x'", {"since": since, "ids": run_ids}, post=sp.WINDOW_POST).get("x") or sp.empty()


def test_workspace_spend_attributes_by_root_run_and_defaults_to_ws_default(conn):
    w, since = _seed_usage(conn)
    out = cs.workspace_spend(conn, since)
    assert set(out) == {w["fin"], w["sup"], "ws_default", ""}
    assert out[w["fin"]]["requests"] == 18          # root + its subagent, old rows outside the window
    assert out[w["sup"]]["requests"] == 6 and out[w["sup"]]["unpriced_requests"] == 1
    assert out["ws_default"]["requests"] == 3
    assert out[""]["requests"] == 5                 # no run, or an unknown run
    only = cs.workspace_spend(conn, since, w["fin"])
    assert set(only) == {w["fin"]} and only[w["fin"]] == out[w["fin"]]
    assert cs.workspace_spend(conn, since, "ws_nobody") == {}
    # Rows plus unattributed equal the org total of the window.
    org = sp.spend(conn, sp.WINDOW_PRE, "'all'", {"since": since}, post=sp.WINDOW_POST)["all"]
    total = sp.merge(out.values())
    assert total["requests"] == org["requests"]
    assert round(total["cost_usd"], 9) == round(org["cost_usd"], 9)
    assert round(total["cache_savings"], 9) == round(org["cache_savings"], 9)


def test_workspace_spend_equals_spend_price_of_its_rows(conn):
    w, since = _seed_usage(conn)
    out = cs.workspace_spend(conn, since)
    for wid, runs in ((w["fin"], [w["r_fin"], w["r_kid"]]), (w["sup"], [w["r_sup"]]), ("ws_default", [w["r_def"]])):
        fam = _family_spend(conn, runs, since)
        assert out[wid]["cost_usd"] == pytest.approx(fam["cost_usd"], abs=1e-9)
        assert out[wid]["cost_without_cache"] == pytest.approx(fam["cost_without_cache"], abs=1e-9)
        assert out[wid]["cache_misses"] == fam["cache_misses"] and out[wid]["requests"] == fam["requests"]
    assert out[w["fin"]]["cost_usd"] > 0 and out[w["fin"]]["cache_savings"] > 0


def test_principal_model_and_daily_breakdowns(conn):
    w, since = _seed_usage(conn)
    whole = cs.workspace_spend(conn, since)
    pr = cs.principal_spend(conn, since, w["fin"])
    assert set(pr) == {"alice"} and pr["alice"]["requests"] == 18
    assert set(cs.principal_spend(conn, since, "ws_default")) == {""}
    md = cs.model_spend(conn, since, w["fin"])
    assert {m: s["requests"] for m, s in md.items()} == {OPUS: 12, SONNET: 6}
    assert sum(s["cost_usd"] for s in md.values()) == pytest.approx(whole[w["fin"]]["cost_usd"], abs=1e-9)
    daily = cs.daily_spend(conn, since)
    assert set(daily) == set(whole)
    for wid, days in daily.items():
        assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in days)
        assert sum(s["requests"] for s in days.values()) == whole[wid]["requests"]
        assert sum(s["cost_usd"] for s in days.values()) == pytest.approx(whole[wid]["cost_usd"], abs=1e-9)
    assert set(cs.daily_spend(conn, since, w["sup"])) == {w["sup"]}


def test_compression_savings_by_root_workspace(conn):
    w, since = _seed_usage(conn)
    assert cs.compression_savings(conn, since) == {w["fin"]: 0.75, w["sup"]: 0.125, "ws_default": 1.0}
    assert cs.compression_savings(conn, since, w["fin"]) == {w["fin"]: 0.75}
    assert cs.compression_savings(conn, datetime.now(timezone.utc)) == {}
