"""Workbench M2a: real-SQL workspace filter of the context diff (live Postgres from CC_TEST_POSTGRES_DSN)."""
import os
import uuid

import pytest

from context_compiler import context_units as cu
from context_compiler.trace import TraceRecorder

DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="CC_TEST_POSTGRES_DSN not set")


def test_cross_workspace_diff_is_no_data_in_real_sql():
    psycopg = pytest.importorskip("psycopg")
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(cu.CONTEXT_UNITS_DDL)
        conn.execute(cu.CONTEXT_UNITS_DDL)  # idempotent
        for rid, after in zip(ids, ("a long enough tool body", "")):
            t = TraceRecorder(request_id=rid)
            t.context_unit("m1.0", "tool", "Read", "toolu_0123456789", "a long enough tool body", after)
            assert cu.insert(conn, cu.build_row(t, bytes(32), workspace="wsA", referenced=["toolu_0123456789"]))
        try:
            assert cu.diff(conn, ids[0], ids[1], ["wsB"]) == cu.NO_DATA
            assert cu.diff(conn, ids[0], str(uuid.uuid4()), ["wsA"]) == cu.NO_DATA
            d = cu.diff(conn, ids[0], ids[1], ["wsA"])
            assert d["verdict"] == "suspected context problem"
            assert cu.diff(conn, ids[0], ids[1], None)["verdict"] == "suspected context problem"
        finally:
            conn.execute("DELETE FROM cc_context_manifest WHERE request_id = ANY(%s::uuid[])", (ids,))


def test_previous_comparison_stays_in_one_agent_conversation_and_workspace():
    import psycopg
    from _scratch_pg import scratch_dsn
    with scratch_dsn("cc_context_previous") as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(cu.CONTEXT_UNITS_DDL)
            agent, other_agent = str(uuid.uuid4()), str(uuid.uuid4())
            def add(at, workspace="ws_A", run=agent, conv="same-conversation"):
                trace = TraceRecorder(request_id=str(uuid.uuid4()))
                trace.started_at, trace.run_id, trace.conversation_id = at, run, conv
                trace.context_unit("m1", "tool", "Read", "tool_123456789", "a long enough recorded tool body", "same body after processing")
                row = cu.build_row(trace, bytes(32), workspace=workspace)
                cu.insert(conn, row)
                return trace.request_id
            add(100)
            previous = add(180)
            current = add(200)
            add(199, workspace="ws_B")
            add(199, run=other_agent)
            add(199, conv="another-conversation")
            add(220)
            assert cu.previous_diff(conn, current, ["ws_A"])["request_a"] == previous
            assert cu.previous_diff(conn, current, None)["request_a"] == previous
            assert cu.previous_diff(conn, current, ["ws_B"]) == cu.NO_DATA
            assert cu.previous_diff(conn, str(uuid.uuid4()), ["ws_A"]) == cu.NO_DATA
            add(180)  # equally recent candidates: do not invent ordering by UUID
            assert cu.previous_diff(conn, current, ["ws_A"]) == cu.NO_DATA
