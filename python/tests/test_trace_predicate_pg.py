"""trace_hierarchy_predicate matches `packet_id = <ref>::uuid` (index) instead of `packet_id::text = <ref>` (full scan): same
rows, and a non-uuid trace_ref in a non-empty cc_eval_scores never raises (scratch Postgres)."""
from __future__ import annotations

import uuid

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_scope

pytestmark = requires_postgres
OLD = ("EXISTS (SELECT 1 FROM cc_telemetry hierarchy_trace WHERE hierarchy_trace.packet_id::text = {e} "
       "AND hierarchy_trace.run_id IS NOT NULL AND {p})")
INS_SCORE = ("INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, judge_model, judge_provider, rubric_id, "
             "rubric_version, dataset_id, dataset_version, cost_usd, trace_ref) VALUES ('ws_a', %s, %s, 'm', 1, 'j', 'p', 'r', 1, 'd', '1', 0, %s)")
INS_PACKET = ("INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms, "
              "run_id, source_name, source_type) VALUES (%s,'a',1,1,1,1,1,%s,'s','t')")


def test_new_predicate_selects_the_same_scores_as_the_old_one_and_never_raises_on_non_uuid_refs():
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_tracepred") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)
        c.execute(runs.RUN_TABLES_SQL)
        catalog_store.ensure_schema(c)
        c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a','org_t','A'), ('ws_b','org_t','B') ON CONFLICT DO NOTHING")
        refs = {}
        for key, ws in (("a", "ws_a"), ("b", "ws_b"), ("none", None)):
            rid, pid = str(uuid.uuid4()), str(uuid.uuid4())
            c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex')", (rid,))
            if ws:
                c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (rid, ws))
            c.execute(INS_PACKET, (pid, rid))
            refs[key] = pid
        refs["no_run"] = str(uuid.uuid4())
        c.execute(INS_PACKET, (refs["no_run"], None))
        refs["unknown"] = str(uuid.uuid4())
        refs["not_uuid"] = "prod-trace-17"
        refs["upper"] = refs["a"].upper()
        refs["empty"] = ""
        for i, (k, ref) in enumerate(refs.items()):
            c.execute(INS_SCORE, (f"prod-{k}", f"i{i}", ref))
        c.execute(INS_SCORE, ("prod-null", "n", None))
        assert c.execute("SELECT COUNT(*) FROM cc_eval_scores").fetchone()[0] == len(refs) + 1  # a non-empty table
        seen = set()
        for h in ({"workspace": "ws_a", "namespaces": ["ns_unassigned"]}, {"workspace": "ws_b", "namespaces": ["ns_unassigned"]},
                  {"workspace": "ws_default", "namespaces": ["ns_unassigned"]}, {"workspace": "ws_a", "namespaces": []}):
            new_p, new_a = eval_scope.trace_hierarchy_predicate("e.trace_ref", h)
            run_p, run_a = eval_scope.run_hierarchy_predicate("hierarchy_trace.run_id", h)
            old_p = OLD.format(e="e.trace_ref", p=run_p)
            q = "SELECT run_id FROM cc_eval_scores e WHERE e.trace_ref IS NOT NULL AND "
            new = sorted(r[0] for r in c.execute(q + new_p, new_a).fetchall())
            old = sorted(r[0] for r in c.execute(q + old_p, run_a).fetchall())
            assert new == old
            seen.add(tuple(new))
            # the bound-parameter form (promote's access check) agrees with the row form for every ref
            for k, ref in refs.items():
                bp, ba = eval_scope.trace_hierarchy_predicate("%s", h)
                assert c.execute("SELECT " + bp, [ref, ref, *ba]).fetchone()[0] == (f"prod-{k}" in new)
        assert len(seen) >= 2 and any(seen)  # the scopes select different scores, so the test is not vacuous
