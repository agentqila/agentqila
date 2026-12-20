"""Run guard totals against a scratch Postgres: a builtin.cache_loss_usd warning whose request's usage_record step
resolved as cache_hit still counts but adds no dollars; cache_missed and unresolved ones keep theirs; other rules
are untouched; a request id that is not a uuid never breaks the guarded cast. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def test_resolved_cache_hits_add_no_dollars_to_the_group_totals():
    import psycopg
    from context_compiler.guard_store import ALIAS_RUN_ROOT_GROUPS_SQL
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn() as dsn:
        PostgresSink(dsn, pool_size=1).close()  # the full schema
        root = str(uuid.uuid4())
        hit, missed, old, other = (str(uuid.uuid4()) for _ in range(4))
        t0 = datetime.now(timezone.utc) - timedelta(minutes=5)
        firings = [("builtin.cache_loss_usd", hit, 1.5), ("builtin.cache_loss_usd", missed, 2.0),
                   ("builtin.cache_loss_usd", old, 3.0), ("builtin.cache_loss_usd", "not-a-uuid", 4.0),
                   ("builtin.session_usd", other, 7.0)]
        with psycopg.connect(dsn) as conn:
            for i, (rule, rid, usd) in enumerate(firings):
                conn.execute("""INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, request_id,
                                trigger, mode, actions, outcome) VALUES (%s, %s, %s, %s, %s, 'before_request',
                                'enforce', %s, 'done')""",
                             (t0 + timedelta(seconds=i), rule, root, root, rid,
                              json.dumps([{"action": "warn", "outcome": "done", "usd": usd}])))
            for i, (rid, res) in enumerate([(hit, "cache_hit"), (missed, "cache_missed")]):
                conn.execute("""INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id,
                                detail) VALUES (%s, %s, 1, 'usage_record', 'applied', %s, %s)""",
                             (t0 + timedelta(seconds=i), rid, root,
                              json.dumps({"cache_resolution": {"request_id": rid, "resolution": res}})))
            # a cache_hit step on the non-cache rule's request must not touch it
            conn.execute("""INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, detail)
                            VALUES (%s, %s, 1, 'usage_record', 'applied', %s, %s)""",
                         (t0, other, root, json.dumps({"cache_resolution": {"resolution": "cache_hit"}})))
            conn.commit()
            rows = conn.execute(ALIAS_RUN_ROOT_GROUPS_SQL, {"root": root, "firings_since": t0 - timedelta(hours=1)}).fetchall()
    groups = {(r[0], r[2]): (r[3], float(r[4])) for r in rows}
    # 4 cache-loss warnings all count; the cache_hit one's $1.50 is left out
    assert groups[("builtin.cache_loss_usd", "warn")] == (4, 2.0 + 3.0 + 4.0)
    assert groups[("builtin.session_usd", "warn")] == (1, 7.0)
