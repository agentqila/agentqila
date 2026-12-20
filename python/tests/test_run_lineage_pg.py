"""RUN_LINEAGE_SQL computes each source's PII types in the same pass as its other figures: the rows are identical to the
old correlated subplan (which re-scanned the run once per source group) on a seeded run (scratch Postgres)."""
from __future__ import annotations

import uuid

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

OLD_SQL = """SELECT source_type, source_name, SUM(input_tokens), SUM(output_tokens), COUNT(*),
       COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0), COUNT(*) FILTER (WHERE blocked),
       BOOL_OR(pii_redacted AND pii_count > 0), MAX(timestamp),
       (SELECT COALESCE(ARRAY_AGG(DISTINCT x), ARRAY[]::text[]) FROM cc_telemetry u, UNNEST(u.pii_types) AS x
         WHERE u.run_id = ANY(%(ids)s::uuid[]) AND u.source_type = t.source_type
           AND u.source_name IS NOT DISTINCT FROM t.source_name)
FROM cc_telemetry t WHERE run_id = ANY(%(ids)s::uuid[])
GROUP BY source_type, source_name ORDER BY MAX(timestamp) DESC LIMIT 200"""

TYPES = [None, [], ["email"], ["email", "phone"], ["phone", "iban", "email"], ["card"], ["a,b", "email"]]


def test_lineage_rows_are_identical_to_the_per_group_subplan_on_a_seeded_run():
    import psycopg
    from context_compiler import runs
    from context_compiler.dashboard.server import RUN_LINEAGE_SQL
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_lineage") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)
        c.execute(runs.RUN_TABLES_SQL)
        run, other = str(uuid.uuid4()), str(uuid.uuid4())
        n = 0
        for rid in (run, other):
            for st, sn in (("rag", "docs"), ("rag", None), ("tool_result", "grep"), ("user_message", None), ("rag", "wiki")):
                for i, types in enumerate(TYPES):
                    n += 1
                    c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms, "
                              "run_id, source_name, source_type, pii_types, pii_count, secrets_count, blocked, pii_redacted, timestamp) "
                              "VALUES (%s,'a',10,%s,1,1,1,%s,%s,%s,%s,%s,%s,%s,%s, NOW() - make_interval(secs => %s))",
                              (str(uuid.uuid4()), 5 + i, rid, sn, st, types, len(types or []), i % 2, i == 3, i % 3 == 0, n))
        for ids in ([run], [run, other]):
            old = c.execute(OLD_SQL, {"ids": ids}).fetchall()
            new = c.execute(RUN_LINEAGE_SQL, {"ids": ids}).fetchall()
            assert new == old and len(new) == 5
            assert any(r[10] for r in new) and any(r[10] == [] for r in new) is False  # every group here has types; none empty
        assert c.execute(RUN_LINEAGE_SQL, {"ids": [str(uuid.uuid4())]}).fetchall() == []
        # a group whose rows carry no PII types at all still answers an empty list, like the old query
        lone = str(uuid.uuid4())
        c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms, run_id, "
                  "source_name, source_type, pii_types) VALUES (%s,'a',1,1,1,1,1,%s,'x','rag',NULL)", (str(uuid.uuid4()), lone))
        assert c.execute(RUN_LINEAGE_SQL, {"ids": [lone]}).fetchall() == c.execute(OLD_SQL, {"ids": [lone]}).fetchall()
        assert c.execute(RUN_LINEAGE_SQL, {"ids": [lone]}).fetchall()[0][10] == []
