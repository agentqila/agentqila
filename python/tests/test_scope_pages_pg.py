"""The scoped Overview / FinSecOps / Budget / Compliance reads on a scratch Postgres database: _DashboardDB.
query_scope_summary, query_budget_scope and query_compliance_scope, in local mode and with a workspace run set
(shared mode). Every figure must equal what the existing code gives for the same run ids, and each run it lists must
carry its own part of the total."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store

pytestmark = requires_postgres

SONNET = "claude-sonnet-5-5"


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.dashboard.server import _DashboardDB
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_scopepg") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "b", "other", "nosess")}
            pk = {k: str(uuid.uuid4()) for k in ("pa", "pa_sub", "pb", "pother", "pnone")}
            spans = {k: str(uuid.uuid4()) for k in ("a", "other")}

            def run(key, parent, session, title, warned=0, blocked=0, errors=0):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, session_id, client, title, model, started_at,"
                          " ended_at, requests, warned, blocked, errors) VALUES (%s, %s, %s, 'claude-code', %s, 'm',"
                          " %s, %s, 2, %s, %s, %s)",
                          (ids[key], ids.get(parent), session, title, now - timedelta(hours=2), now - timedelta(hours=1),
                           warned, blocked, errors))
            run("a", None, "sess-1", "first", warned=2, errors=1)
            run("a_sub", "a", "", "sub", blocked=1)
            run("b", None, "sess-1", "second", warned=1)
            run("other", None, "sess-2", "elsewhere", blocked=5)
            run("nosess", None, "", "no session")

            def usage(key, n, inp=1000, out=500, cr=0):
                for i in range(n):
                    c.execute("INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,"
                              " cache_write_tokens, output_tokens, run_id, turn_seq, request_id)"
                              " VALUES (%s, 'agent', %s, %s, %s, 0, %s, %s, %s, %s)",
                              (now - timedelta(minutes=90 - i), SONNET, inp, cr, out, ids[key], i, str(uuid.uuid4())))
            usage("a", 2, cr=200)
            usage("a_sub", 1)
            usage("b", 1, inp=30000)
            usage("other", 4, inp=9000)
            c.execute("INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens, request_id)"
                      " VALUES (%s, 'agent', %s, 777, 1, %s)", (now, SONNET, str(uuid.uuid4())))  # unattributed

            for key, rk, n, kind, action in (("a", "a", 1, "loop", "warn"), ("a_sub", "a", 2, "spend", "block"),
                                             ("other", "other", 7, "loop", "block")):
                for _ in range(n):
                    c.execute("INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, usd)"
                              " VALUES (%s, %s, %s, %s, %s, 0.5)", (ids[key], ids[rk], str(uuid.uuid4()), kind, action))
            for key, outcome, n in (("a", "ok", 3), ("a", "denied", 1), ("b", "ok", 2), ("other", "ok", 9)):
                for _ in range(n):
                    c.execute("INSERT INTO cc_tool_decisions (request_id, run_id, outcome) VALUES (%s, %s, %s)",
                              (str(uuid.uuid4()), ids[key], outcome))

            for key, p, span, pii, sec, blocked, inp, outp, source in (
                    ("a", "pa", "a", 2, 0, False, 400, 100, "tool"), ("a_sub", "pa_sub", None, 1, 1, True, 200, 50, "user"),
                    ("b", "pb", None, 0, 0, False, 1000, 900, "tool"), ("other", "pother", "other", 5, 5, True, 5000, 10, "tool")):
                if span:
                    c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name, call_count)"
                              " VALUES (%s, 'ag', %s, %s, 'run', 'n', 1)", (spans[span], now, ids[key]))
                c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, span_id, input_tokens, output_tokens,"
                          " compression_ratio, quality_score, latency_ms, pii_count, secrets_count, blocked, source_type,"
                          " run_id) VALUES (%s, 'ag', %s, %s, %s, %s, 1.0, 0.8, 0, %s, %s, %s, %s, %s)",
                          (pk[p], now, spans.get(span), inp, outp, pii, sec, blocked, source, ids[key]))
            c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, input_tokens, output_tokens,"
                      " compression_ratio, quality_score, latency_ms, pii_count, source_type) VALUES"
                      " (%s, 'ag', %s, 1, 1, 1.0, 1.0, 0, 99, 'tool')", (pk["pnone"], now))  # a packet with no run id
            for p, prot, rest in (("pa", "tokenized", True), ("pa_sub", "redacted", False), ("pother", "tokenized", True),
                                  ("pnone", "redacted", False)):
                c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens,"
                          " compressed_tokens, source_type, source_name, protection, restorable)"
                          " VALUES (%s, 'o', 'c', 10, 5, 'tool', 'n', %s, %s)", (pk[p], prot, rest))
            for pid, action in ((pk["pa"], "restore_content"), (pk["pa"], "restore_content"),
                                (pk["pa_sub"], "restore_refused"), (pk["pother"], "restore_content")):
                c.execute("INSERT INTO cc_audit_log (action, resource_id, actor) VALUES (%s, %s, 'u')", (action, pid))
            c.commit()
        yield _DashboardDB(d), ids, d


def _scope(*runs, session=""):
    return {"runs": list(runs), "session": session}


def test_summary_of_a_run_equals_the_existing_spend_code_for_its_ids_and_each_run_carries_its_part(world):
    import psycopg
    from context_compiler import spend as sp
    db, ids, dsn = world
    out = db.query_scope_summary(_scope(ids["a"]))
    with psycopg.connect(dsn) as c:
        want = sp.spend(c, sp.FAMILY_PRE, "'all'", {"ids": [ids["a"], ids["a_sub"]]})["all"]
    assert out["spend"]["cost"] == pytest.approx(want["cost_usd"]) and out["spend"]["cost"] > 0
    assert out["spend"]["requests"] == 3 == want["requests"]
    assert out["spend"]["cache_savings"] == pytest.approx(want["cache_savings"])
    assert out["cache"]["misses"] == want["cache_misses"]
    assert out["cache"]["hit_rate"] == pytest.approx(200 * 2 / (1000 * 3 + 200 * 2))
    assert [r["run_id"] for r in out["runs"]] == [ids["a"]] and out["runs"][0]["subagents"] == 1
    assert out["runs"][0]["cost_usd"] == pytest.approx(out["spend"]["cost"], abs=1e-6)
    assert out["lifetime"] is True and out["run_count"] == 1 and out["family_count"] == 2


def test_summary_of_a_session_is_the_sum_of_its_runs_and_leaves_other_sessions_and_unattributed_out(world):
    db, ids, _ = world
    out = db.query_scope_summary(_scope(session="sess-1"))
    assert {r["run_id"] for r in out["runs"]} == {ids["a"], ids["b"]} and out["runs_total"] == 2
    assert sum(r["cost_usd"] for r in out["runs"]) == pytest.approx(out["spend"]["cost"], abs=1e-5)
    assert out["spend"]["requests"] == 4, "a(2) + a_sub(1) + b(1); the 4 rows of the other session and the unattributed row are out"
    assert [r["run_id"] for r in out["runs"]][0] == ids["b"], "costliest first (b has the large input)"
    assert out["safety"] == {"warned": 3, "blocked": 1, "errors": 1}
    assert out["guard"]["total"] == 3 and {(e["kind"], e["action"]): e["events"] for e in out["guard"]["by_kind"]} == {
        ("spend", "block"): 2, ("loop", "warn"): 1}
    assert out["decisions"]["total"] == 6 and {d["outcome"]: d["decisions"] for d in out["decisions"]["by_outcome"]} == {"ok": 5, "denied": 1}
    a = next(r for r in out["runs"] if r["run_id"] == ids["a"])
    assert (a["guard_events"], a["decisions"], a["warned"], a["blocked"], a["pii"], a["secrets"]) == (3, 4, 2, 1, 3, 1)
    assert out["telemetry"]["packets"] == 3 and out["telemetry"]["pii_detections"] == 3 and out["telemetry"]["blocked_packets"] == 1
    assert out["telemetry"]["avg_quality"] == pytest.approx(0.8)
    assert db.query_scope_summary(_scope(session="nope")) is None
    assert db.query_scope_summary(_scope(str(uuid.uuid4()))) is None


def test_summary_keeps_the_compression_part_of_the_compression_scope(world):
    db, ids, _ = world
    sc = db.query_compression_scope(_scope(session="sess-1"))
    out = db.query_scope_summary(_scope(session="sess-1"))
    assert out["compression"] == sc["compression"] and out["graph"] == sc["graph"] and out["sessions"] == sc["sessions"]


def test_budget_scope_slots_come_from_the_packets_of_the_runs_only(world):
    db, ids, _ = world
    out = db.query_budget_scope(_scope(ids["a"]))
    assert out["total_raw"] == 600 and out["total_compressed"] == 150 and out["total_savings"] == 450
    assert set(out["slots"]) == {"ag/tool", "ag/user"} and out["slots"]["ag/tool"]["count"] == 1
    assert {s["source_type"]: s["tokens"] for s in out["by_source"]} == {"tool": 100, "user": 50}
    assert [r["run_id"] for r in out["runs"]] == [ids["a"]] and out["runs"][0]["packets"] == 2
    assert [s["run_id"] for s in out["spans"]] == [ids["a"]]
    sess = db.query_budget_scope(_scope(session="sess-1"))
    assert sess["total_raw"] == 1600 and {r["run_id"] for r in sess["runs"]} == {ids["a"], ids["b"]}
    assert db.query_budget_scope(_scope(session="nope")) is None


def test_compliance_scope_counts_stored_rows_and_restores_by_packet_of_the_runs(world):
    db, ids, _ = world
    out = db.query_compliance_scope(_scope(ids["a"]))
    assert out["stored"] == 2 and out["by_protection"] == {"redacted": 1, "tokenized": 1, "legacy": 0}
    assert out["restorable"] == 1 and out["restores"] == 2 and out["restores_refused"] == 1
    assert out["pii_detections"] == 3 and out["secret_detections"] == 1 and out["packets_with_run"] == 2
    assert {p["run_id"] for p in out["proofs"]} == {ids["a"]} and len(out["proofs"]) == 2
    assert out["runs"][0]["run_id"] == ids["a"] and (out["runs"][0]["restores"], out["runs"][0]["refused"]) == (2, 1)
    assert "original_text" not in str(out) and "compressed_text" not in str(out), "content-free"
    sess = db.query_compliance_scope(_scope(session="sess-2"))
    assert sess["restores"] == 1 and sess["stored"] == 1, "the packet with no run id and the other runs' audit rows are out"
    assert db.query_compliance_scope(_scope(session="nope")) is None


def test_shared_mode_only_the_run_set_is_counted_and_a_non_member_gets_nothing(world):
    import psycopg
    db, ids, dsn = world
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        store.assign_runs(c, ns, [ids["a"], ids["b"]], "setup")
        c.commit()
    mine = {"workspace": "ws_default", "namespaces": [ns], "org_wide": False}
    nothing = {"workspace": "ws_default", "namespaces": [], "org_wide": False}
    for q in (db.query_scope_summary, db.query_budget_scope, db.query_compliance_scope):
        assert q(_scope(session="sess-2"), mine) is None, "a run outside the run set is not found"
        assert q(_scope(ids["other"]), mine) is None
        assert q(_scope(ids["a"]), nothing) is None, "a non-member sees nothing"
        assert q(_scope(ids["a"]), mine) is not None
    out = db.query_scope_summary(_scope(session="sess-1"), mine)
    assert out["spend"]["requests"] == 4 and out["runs_total"] == 2
    assert db.query_compliance_scope(_scope(ids["a"]), mine)["restores"] == 2


def test_scoped_guard_counts_read_the_alias_view_and_dollars_are_labelled_not_summed(world):
    """The scoped page reads the same view as the global Guard page (rule firings after the first firing, older
    cc_guard_events before it), and a row's usd is a predicted loss or a threshold, labelled per kind."""
    import json
    import psycopg
    db, ids, dsn = world
    now = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as c:
        for i in range(2):  # two enforced firings of the cache-loss rule on run a: predicted $4 each
            c.execute("""INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, request_id, trigger, mode,
                         actions, outcome) VALUES (%s, 'builtin.cache_loss_usd', %s, %s, %s, 'before_request', 'enforce',
                         %s, 'done')""",
                      (now, ids["a"], ids["a"], str(uuid.uuid4()), json.dumps([{"action": "warn", "outcome": "done", "usd": 4.0}])))
        c.commit()
    out = db.query_scope_summary(_scope(ids["a"]))
    kinds = {(e["kind"], e["action"]): e for e in out["guard"]["by_kind"]}
    # the first firing (now) hides the older guard events of the same run only from the cutoff on: the two events written
    # before it (created_at default now() = the same instant) stay, so total = the alias view's count
    assert kinds[("cache_loss_usd", "warn")]["events"] == 2
    assert kinds[("cache_loss_usd", "warn")]["usd_label"] == "predicted loss"
    assert all("usd_label" in e for e in out["guard"]["by_kind"])
    assert "usd" not in {k for k in out["guard"] if k != "by_kind"}  # no headline dollar total across kinds
