"""Rule-firing analytics (GET /api/rules/analytics) on a scratch Postgres database: every count, share, change and
run list comes from the SQL in _DashboardDB.rule_firing_analytics."""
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
    with scratch_dsn("cc_fa") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            c.commit()
        yield d


def _seed(c, now):
    cat = store.create_catalog(c, "Finance", "setup")
    ns = store.create_namespace(c, cat, "Payroll", "setup")
    a, b, d = (str(uuid.uuid4()) for _ in range(3))
    for rid, client, model in ((a, "claude-code", "m1"), (b, "codex", "m2"), (d, "claude-code", "m1")):
        c.execute("INSERT INTO cc_runs (run_id, title, client, model, requests, turns, input_tokens, output_tokens,"
                  " cost_usd) VALUES (%s, 'r', %s, %s, 1, 1, 10, 5, 0.1)", (rid, client, model))
    store.assign_runs(c, ns, [a, b], "setup")   # d stays unassigned

    def fire(rule, run, mode, actions, minutes=1, trigger="before_request"):
        c.execute("INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, mode, trigger, actions)"
                  " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                  (now - timedelta(minutes=minutes), rule, run, run, mode, trigger, json.dumps(actions)))
    fire("builtin.loop", a, "enforce", [{"action": "block", "outcome": "done"}])
    fire("builtin.loop", a, "enforce", [{"action": "warn", "outcome": "done"}], minutes=5)
    fire("builtin.loop", b, "enforce", [{"action": "warn", "outcome": "done"}, {"action": "notify", "outcome": "done"}])
    fire("custom.pii", b, "shadow", [{"action": "redact", "outcome": "shadow"}], trigger="after_response")
    fire("custom.pii", d, "shadow", [{"action": "redact", "outcome": "shadow"}], trigger="after_response")
    fire("custom.nort", None, "enforce", [])                                   # no run: an overall total
    fire("builtin.loop", a, "enforce", [{"action": "warn", "outcome": "done"}], minutes=60 * 24 * 10)  # previous 7d
    fire("builtin.loop", a, "enforce", [{"action": "warn", "outcome": "done"}], minutes=60 * 24 * 12)
    fire("builtin.loop", a, "enforce", [{"action": "warn", "outcome": "done"}], minutes=60 * 24 * 40)  # before both
    c.commit()
    return ns, a, b, d


def test_analytics_answers_every_question_with_run_ids(dsn):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    now = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as c:
        ns, a, b, d = _seed(c, now)
    out = _DashboardDB(dsn).rule_firing_analytics("7d", now=now)
    assert out["total"]["count"] == 6 and out["total"]["enforce"] == 4 and out["total"]["shadow"] == 2
    assert out["total"]["previous"] == 2 and out["total"]["unlinked"] == 1
    assert out["total"]["run_ids"] == sorted([a, b, d]) and out["total"]["runs"] == 3
    top = {r["rule_id"]: r for r in out["top_rules"]}
    assert [r["rule_id"] for r in out["top_rules"]][0] == "builtin.loop"
    loop = top["builtin.loop"]
    assert (loop["count"], loop["previous"], loop["change_pct"], loop["share_pct"]) == (3, 2, 50.0, 50.0)
    assert loop["run_ids"] == sorted([a, b]) and loop["enforce"] == 3 and loop["shadow"] == 0
    assert top["custom.nort"]["run_ids"] == [] and top["custom.nort"]["unlinked"] == 1
    assert top["custom.nort"]["change_pct"] is None
    assert [r["rule_id"] for r in out["shadow_only_rules"]] == ["custom.pii"]
    assert out["shadow_only_rules"][0]["run_ids"] == sorted([b, d])
    actions = {r["key"]: r for r in out["by_action"]}
    assert actions["warn"]["count"] == 2 and actions["block"]["run_ids"] == [a]
    assert actions["redact"]["count"] == 2 and actions["(none recorded)"]["unlinked"] == 1
    modes = {r["key"]: r for r in out["by_mode"]}
    assert modes["enforce"]["count"] == 4 and modes["shadow"]["share_pct"] == 33.3
    assert {r["key"] for r in out["by_trigger"]} == {"before_request", "after_response"}
    clients = {r["key"]: r for r in out["by_client"]}
    assert clients["claude-code"]["run_ids"] == sorted([a, d]) and clients["codex"]["run_ids"] == [b]
    assert clients["(no run)"]["unlinked"] == 1 and clients["(no run)"]["run_ids"] == []
    assert {r["key"] for r in out["by_model"]} == {"m1", "m2", "(no run)"}
    spaces = {r["key"]: r for r in out["by_namespace"]}
    assert spaces[ns]["run_ids"] == sorted([a, b]) and spaces["ns_unassigned"]["run_ids"] == [d]
    assert len(out["series"]) in (7, 8) and sum(p["count"] for p in out["series"]) == 6
    assert [(r["run_id"], r["count"]) for r in out["top_runs"]] == sorted([(a, 2), (b, 2), (d, 1)], key=lambda x: (-x[1], x[0]))
    assert out["by_tool"]["recorded"] is False and out["false_positive"]["recorded"] is False
    assert "builtin.loop" not in out["never_fired_rules"] and out["never_fired_rules"], out["never_fired_rules"]
    # a rule's own strip, 24h buckets by hour, 30d reaching the older firing
    one = _DashboardDB(dsn).rule_firing_analytics("24h", rule="builtin.loop", now=now)
    assert one["unit"] == "hour" and one["total"]["count"] == 3 and one["never_fired_rules"] == []
    assert len(one["series"]) in (24, 25)
    assert _DashboardDB(dsn).rule_firing_analytics("30d", now=now)["total"]["count"] == 8


def test_analytics_in_a_workspace_keeps_its_runs_only(dsn):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    now = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as c:
        ns, a, b, d = _seed(c, now)
    db = _DashboardDB(dsn)
    mine = db.rule_firing_analytics("7d", runs_filter={"workspace": "ws_default", "namespaces": [ns]}, now=now)
    assert mine["total"]["count"] == 4 and mine["total"]["run_ids"] == sorted([a, b]) and mine["total"]["unlinked"] == 0
    assert {r["key"] for r in mine["by_client"]} == {"claude-code", "codex"}
    other = db.rule_firing_analytics("7d", runs_filter={"workspace": "ws_other", "namespaces": [ns]}, now=now)
    assert other["total"]["count"] == 0 and other["top_rules"] == [] and other["total"]["run_ids"] == []
    none = db.rule_firing_analytics("7d", runs_filter={"namespaces": []}, now=now)
    assert none["total"]["count"] == 0
