"""Flight recorder through native projection and real disposable SQL, without provider calls."""
import json
import uuid
from types import SimpleNamespace

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import flight_store as flight

pytestmark = requires_postgres


def test_exact_tool_links_metadata_canaries_caps_and_foreign_run(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    run = str(uuid.uuid4())
    traces = [SimpleNamespace(enabled=True, request_id=str(uuid.uuid4()), identity={"workspace":"ws_test"}) for _ in range(2)]
    for trace in traces:
        flight.note_request(trace, {"messages":[{"role":"user","content":"PRIVATE PROMPT CANARY"}]}, "openai_chat", run, "shared")
    flight.note_tool(traces[0], "PRIVATE_CALL_CANARY", "proposal", run, "shared")
    flight.note_tool(traces[1], "PRIVATE_CALL_CANARY", "result", run, "shared")
    assert "PRIVATE" not in json.dumps([t.flight_events for t in traces])
    with scratch_dsn("cc_flight") as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(SCHEMA_SQL)
            for trace in traces:
                flight.write(conn, trace.flight_events)
                flight.write(conn, trace.flight_events)  # retry is idempotent
            result = flight.read(conn, [run])
            assert len(result["requests"]) == 2
            chain = result["tool_chains"][0]
            assert [r["event"]["evidence"] for r in chain["observations"]] == ["proxy_observed", "client_reported"]
            assert "PRIVATE" not in json.dumps(result)
            assert flight.read(conn, [str(uuid.uuid4())])["requests"] == []
            assert not flight.read(conn, [run], workspace="foreign")["tool_chains"]
            assert conn.execute("SELECT count(*) FROM cc_flight_events").fetchone()[0] == 4
    for _ in range(300):
        flight.note_tool(traces[0], "PRIVATE_CALL_CANARY", "proposal", run, "shared")
    assert len(traces[0].flight_events) <= flight.MAX_EVENTS
    assert traces[0].flight_dropped > 0
