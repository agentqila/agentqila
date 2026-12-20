"""PgTraceReader and the sampler on stored packets (needs CC_TEST_POSTGRES_DSN; scratch database). Packets belong to the
workspace their run is attributed to (`cc_run_workspaces`); the reader carries its own workspace predicate."""
from __future__ import annotations

import contextlib
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er
from context_compiler import eval_traces as et

pytestmark = requires_postgres

RUN_A, RUN_B, RUN_C = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())  # A, B in ws_a; C in ws_b
LIMITS = {"codex": {"store_content": True}, "claude_code": {"store_content": True}}


@contextlib.contextmanager
def world():
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_evtr") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A'), ('ws_b', 'org_t', 'B') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex'), (%s, 'claude_code'), (%s, 'codex')", (RUN_A, RUN_B, RUN_C))
            c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s,'ws_a'), (%s,'ws_a'), (%s,'ws_b')", (RUN_A, RUN_B, RUN_C))

        @contextlib.contextmanager
        def conn():
            with psycopg.connect(dsn, autocommit=True) as c:
                yield c
        yield conn


def packet(c, run, name, text, source="llm_call", protection="redacted", agent="agent-a"):
    pid = str(uuid.uuid4())
    c.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score,
                 latency_ms, source_type, source_name, run_id) VALUES (%s,%s,1,1,1,1,1,%s,%s,%s)""", (pid, agent, source, name, run))
    c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, "
              "protection) VALUES (%s,%s,%s,1,1,%s,%s)", (pid, text, text, source, protection))
    return pid


def test_a_trace_is_the_answer_with_the_user_message_before_it_and_rag_context():
    with world() as conn:
        with conn() as c:
            packet(c, RUN_A, "user_message", "old question")
            packet(c, RUN_A, "assistant_response", "old answer")
            packet(c, RUN_A, "doc", "retrieved passage", source="rag")
            packet(c, RUN_A, "user_message", "new question")
            ans = packet(c, RUN_A, "assistant_response", "new answer")
            packet(c, RUN_B, "user_message", "other run question")
        r = et.PgTraceReader(conn, "ws_a")
        t = r.read(ans)
        assert (t.input, t.output, t.client, t.agent, t.protection) == ("new question", "new answer", "codex", "agent-a", "redacted")
        assert t.context == ("retrieved passage",) and t.workspace_id == "ws_a" and t.readable
        assert r.read(str(uuid.uuid4())) is None
        cands = r.candidates()
        assert len(cands) == 2 and {c_.client for c_ in cands} == {"codex"}, "answers only, with the run client"


def test_sealed_and_encrypted_packets_are_not_readable():
    with world() as conn:
        with conn() as c:
            packet(c, RUN_A, "user_message", "q")
            sealed = packet(c, RUN_A, "assistant_response", "[SEALED chars=5]", protection="sealed")
            enc = packet(c, RUN_A, "assistant_response", "ccenc1:xxxx", protection="encrypted")
        r = et.PgTraceReader(conn, "ws_a")
        assert not r.read(sealed).readable and not r.read(enc).readable


def test_two_workspaces_read_only_their_own_traces_through_a_system_connection():
    with world() as conn:
        with conn() as c:
            packet(c, RUN_A, "user_message", "a question")
            a_ans = packet(c, RUN_A, "assistant_response", "a answer")
            packet(c, RUN_C, "user_message", "b question")
            b_ans = packet(c, RUN_C, "assistant_response", "b answer", agent="agent-b")
        ra, rb = et.PgTraceReader(conn, "ws_a"), et.PgTraceReader(conn, "ws_b")  # a plain (unscoped) connection for both
        assert ra.read(a_ans).output == "a answer" and rb.read(b_ans).output == "b answer"
        assert ra.read(b_ans) is None and rb.read(a_ans) is None, "a reader never returns another workspace trace"
        assert [t.ref for t in ra.candidates()] == [a_ans] and [t.ref for t in rb.candidates()] == [b_ans]
        assert et.PgTraceReader(conn, "ws_nobody").candidates() == []


def test_a_run_without_an_attribution_row_is_in_ws_default_and_a_packet_without_a_run_is_skipped_and_counted():
    with world() as conn:
        with conn() as c:
            orphan_run = str(uuid.uuid4())
            c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex')", (orphan_run,))  # no cc_run_workspaces row
            packet(c, orphan_run, "user_message", "q")
            default_ans = packet(c, orphan_run, "assistant_response", "default answer")
            no_run = str(uuid.uuid4())
            c.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms,
                         source_type, source_name, run_id) VALUES (%s,'agent-a',1,1,1,1,1,'llm_call','assistant_response',NULL)""", (no_run,))
            c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, protection)"
                      " VALUES (%s,'orphan','orphan',1,1,'llm_call','redacted')", (no_run,))
        d = et.PgTraceReader(conn, "default")  # the local install workspace name is ws_default in the attribution
        assert d.read(default_ans).output == "default answer" and [t.ref for t in d.candidates()] == [default_ans]
        assert d.skipped_no_run == 1 and d.read(no_run) is None
        assert et.PgTraceReader(conn, "ws_a").read(default_ans) is None
        store = er.PgStore(conn, workspace_id="default")
        res = et.sample_and_judge(d, store, judge=ej.StubRubricJudge(), workspace_id="default", day="2026-11-08", rate=1.0, client_limits=LIMITS)
        assert res["skipped_no_run"] == 1 and res["judged"] == 1


def test_promote_refuses_another_workspaces_trace():
    from context_compiler import eval_datasets as ed
    with world() as conn:
        with conn() as c:
            packet(c, RUN_A, "user_message", "a question")
            a_ans = packet(c, RUN_A, "assistant_response", "a answer")
        ds = ed.from_items("support", [{"item_id": "seed", "input": "q"}])
        viewer = {"actor": "bob", "permissions": {"content"}}
        with pytest.raises(et.PromoteRefused) as e:
            et.promote(et.PgTraceReader(conn, "ws_b"), a_ans, ds, viewer)
        assert e.value.code == "trace_not_found"
        assert et.promote(et.PgTraceReader(conn, "ws_a"), a_ans, ds, viewer)["item_id"].startswith("trace-")


def test_sampling_stored_packets_writes_production_scores_with_their_columns_and_never_judges_twice():
    with world() as conn:
        with conn() as c:
            er.ensure_schema(c)
            for i in range(6):
                packet(c, RUN_A if i % 2 == 0 else RUN_B, "user_message", f"question {i}")
                packet(c, RUN_A if i % 2 == 0 else RUN_B, "assistant_response", f"answer {i}", agent=f"agent-{i % 2}")
            packet(c, RUN_C, "assistant_response", "someone else answer")
        reader, store = et.PgTraceReader(conn, "ws_a"), er.PgStore(conn, workspace_id="ws_a")
        res = et.sample_and_judge(reader, store, judge=ej.StubRubricJudge(), workspace_id="ws_a", day="2026-11-08", rate=1.0, client_limits=LIMITS)
        assert res["selected"] == 6 and res["judged"] == 6 and res["run_id"].startswith("prod-2026-11-08-")
        with conn() as c:
            rows = c.execute("SELECT trace_ref, client, agent, metric, workspace_id FROM cc_eval_scores").fetchall()
            assert len(rows) == 6 and {r[1] for r in rows} == {"codex", "claude_code"} and {r[2] for r in rows} == {"agent-0", "agent-1"}
            assert all(r[3] == "answer_relevancy" and r[4] == "ws_a" and r[0] for r in rows)
            assert c.execute("SELECT count(*) FROM cc_eval_items").fetchone()[0] == 0, "production prompts are not copied"
            assert c.execute("SELECT count(*) FROM cc_eval_outputs").fetchone()[0] == 0
        again = et.sample_and_judge(reader, store, judge=ej.StubRubricJudge(), workspace_id="ws_a", day="2026-11-08", rate=1.0, client_limits=LIMITS)
        assert again["selected"] == 0 and len(store.production_today("2026-11-08")) == 6
        assert er.PgStore(conn, workspace_id="ws_b").production_today("2026-11-08") == []
