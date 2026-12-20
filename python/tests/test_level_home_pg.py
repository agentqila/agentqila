"""The SQL behind the level home (C3 R1) on a scratch Postgres database: catalog_store.guard_rollup (home.warnings)
and _DashboardDB.query_data_handled (Data handled strip, with its previous-window offset). test_level_home_api.py
covers the same code against canned rows; these run the statements."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store

pytestmark = requires_postgres


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_home") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            c.commit()
        yield d


def test_guard_rollup_counts_firings_and_old_events_for_the_namespace_runs(dsn):
    import psycopg
    now = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        other = store.create_namespace(c, cat, "Other", "setup")
        a, b, out = (str(uuid.uuid4()) for _ in range(3))
        for rid in (a, b, out):
            c.execute("INSERT INTO cc_runs (run_id, title, model, requests, turns, input_tokens, output_tokens,"
                      " cost_usd) VALUES (%s, 'r', 'm', 1, 1, 10, 5, 0.1)", (rid,))
        store.assign_runs(c, ns, [a, b], "setup")
        store.assign_runs(c, other, [out], "setup")
        # an enforced block firing on run a, a warn firing on run b, a shadow firing (not counted), one on a run of
        # another namespace, and one older than the window
        def firing(run, rule, mode, actions, age_days=0):
            c.execute("INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, mode, actions) "
                      "VALUES (%s, %s, %s, %s, %s, %s)",
                      (now - timedelta(days=age_days, minutes=1), rule, run, run, mode, json.dumps(actions)))
        firing(a, "builtin.loop", "enforce", [{"action": "block", "outcome": "done"}])
        firing(b, "builtin.loop", "enforce", [{"action": "warn", "outcome": "done"}])
        firing(a, "builtin.loop", "shadow", [{"action": "block", "outcome": "done"}])
        firing(out, "builtin.loop", "enforce", [{"action": "block", "outcome": "done"}])
        firing(a, "builtin.loop", "enforce", [{"action": "block", "outcome": "done"}], age_days=20)
        # an old-style event from before the first firing, and a budget event (always read from the old table)
        c.execute("INSERT INTO cc_guard_events (created_at, run_id, root_run_id, kind, action) VALUES (%s, %s, %s,"
                  " 'budget', 'warn')", (now - timedelta(minutes=2), b, b))
        c.commit()
        got = store.guard_rollup(c, [ns], None, 7)
        assert got["blocks"] == 1 and got["warnings"] == 2, got
        assert got["runs"] == 2 and got["run_ids"] == sorted([a, b])
        loop_kind = next(m["kind"] for m in got["by_rule"] if m["action"] == "block")
        rows = {(m["kind"], m["action"]): m for m in got["by_rule"]}
        assert rows[(loop_kind, "block")]["run_ids"] == [a] and rows[("budget", "warn")]["run_ids"] == [b]
        # the other namespace sees only its own run; a 30-day window reaches the old firing too
        assert store.guard_rollup(c, [other], None, 7)["blocks"] == 1
        assert store.guard_rollup(c, [ns], None, 30)["blocks"] == 2
        # the workspace filter: runs with no workspace row are in ws_default, so another workspace sees none
        assert store.guard_rollup(c, [ns], "ws_default", 7)["runs"] == 2
        assert store.guard_rollup(c, [ns], "ws_other", 7) == {"days": 7, "warnings": 0, "blocks": 0, "runs": 0,
                                                              "run_ids": [], "by_rule": []}


def test_query_data_handled_counts_the_window_and_the_window_before_it(dsn):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    now = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as c:
        def tele(age_days, pii=0, redacted=False, secrets=0, blocked=False):
            c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, input_tokens, output_tokens,"
                      " compression_ratio, quality_score, latency_ms, pii_count, pii_redacted, secrets_count, blocked)"
                      " VALUES (%s, 'a', %s, 1, 1, 1, 1, 1, %s, %s, %s, %s)",
                      (str(uuid.uuid4()), now - timedelta(days=age_days), pii, redacted, secrets, blocked))
        tele(1, pii=2, redacted=True)
        tele(2, pii=1, blocked=True)
        tele(3, pii=1)
        tele(3, secrets=4, blocked=True)
        tele(4)
        tele(9, pii=3, redacted=True)   # the 7 days before
        tele(10, secrets=1)
        for age, prot, restorable in ((1, "redacted", False), (2, "tokenized", True), (2, "tokenized", False),
                                      (9, "redacted", False)):
            c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens,"
                      " compressed_tokens, source_type, protection, restorable, created_at)"
                      " VALUES (%s, '', '', 1, 1, 'llm_call', %s, %s, %s)",
                      (str(uuid.uuid4()), prot, restorable, now - timedelta(days=age)))
        c.execute("INSERT INTO cc_pii_vault (conversation_id, token, encrypted_value) VALUES ('c', 't', 'x')")
        for age in (1, 2, 9):
            c.execute("INSERT INTO cc_audit_log (timestamp, action) VALUES (%s, 'restore_content')",
                      (now - timedelta(days=age),))
        c.execute("INSERT INTO cc_audit_log (timestamp, action) VALUES (%s, 'login')", (now,))
        c.commit()
    db = _DashboardDB(dsn)
    d = db.query_data_handled(7)
    assert d["requests"] == 5
    assert d["personal_data"] == {"requests": 3, "detections": 4, "redacted": 1, "blocked": 1, "passed": 1}
    assert d["secret"] == {"requests": 1, "detections": 4, "blocked": 1}
    assert d["stored"] == {"redacted": 1, "tokenized": 2, "restorable": 1}
    assert d["vault_tokens"] == 1 and d["restored"] == 2
    p = db.query_data_handled(7, offset=7)
    assert p["requests"] == 2 and p["personal_data"]["requests"] == 1 and p["secret"]["requests"] == 1
    assert p["stored"]["redacted"] == 1 and p["restored"] == 1
