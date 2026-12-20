"""Workbench M2a: context units recording and the context diff (thin wrapper over cc_manifest::context_units)."""
import json
from pathlib import Path

import pytest

from context_compiler import context_units as cu
from context_compiler.trace import TraceRecorder, TraceWriter

SECRET = bytes(range(32))
BODY = "def login(user): return check(user.password)  # long file body"


def _units(trace):
    trace.context_unit("system", "system", "system_prompt", None, "you are a coding agent", "you are a coding agent")
    trace.context_unit("m1.0", "tool", "Read", "toolu_01", BODY, "")
    return trace


def test_schema_block_is_in_schema_sql_and_idempotent():
    sql = (Path(cu.__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    assert cu.CONTEXT_UNITS_DDL.strip() in sql
    assert "CREATE TABLE IF NOT EXISTS cc_context_manifest" in cu.CONTEXT_UNITS_DDL
    import re
    assert not re.search(r"\bDROP\s+(TABLE|COLUMN|INDEX|CONSTRAINT)\b", cu.CONTEXT_UNITS_DDL.upper())


def test_build_is_metadata_only_and_keyed():
    t = _units(TraceRecorder())
    row = cu.build_row(t, SECRET, workspace="ws", referenced=["toolu_01"])
    blob = json.dumps(row, default=str)
    for leak in ("coding agent", "login", "toolu_01", "Read"):
        assert leak not in blob
    assert row["keyed"] is True
    assert [u["action"] for u in row["units"]] == ["kept", "removed"]


def test_no_secret_records_tokens_but_no_fingerprints():
    row = cu.build_row(_units(TraceRecorder()), None, workspace="ws", referenced=["toolu_01"])
    assert row["keyed"] is False
    assert all(u["fp_before"] is None for u in row["units"])
    assert row["referenced"] == []


def test_no_units_no_row():
    assert cu.build_row(TraceRecorder(), SECRET) is None


class _MissingTable(Exception):
    sqlstate = "42P01"


class _Conn:
    def __init__(self, fail=None, rows=None):
        self.fail, self.rows, self.sql = fail, rows or {}, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if self.fail:
            raise self.fail
        return self

    def fetchall(self):
        return self.rows.get(self.sql[-1].split()[0], [])


def test_insert_tolerates_a_missing_table():
    row = cu.build_row(_units(TraceRecorder()), SECRET)
    assert cu.insert(_Conn(fail=_MissingTable()), row) is False
    with pytest.raises(RuntimeError):
        cu.insert(_Conn(fail=RuntimeError("other")), row)


def test_diff_of_two_rows_has_outcomes_and_no_data_wording():
    a_t = TraceRecorder()
    a_t.context_unit("m1.0", "tool", "Read", "toolu_01", BODY, BODY)
    a = cu.build_row(a_t, SECRET, workspace="ws")
    a["response_ok"] = True
    b = cu.build_row(_units(TraceRecorder()), SECRET, workspace="ws", referenced=["toolu_01"])
    b["response_ok"] = None
    d = cu.diff_rows(a, b)
    assert d["verdict"] == "suspected context problem"
    assert d["outcome_a"] == "delivered" and d["outcome_b"] == "no data"
    assert any("not exact replay" in n for n in d["notes"])


def test_writer_inserts_the_row_through_the_sink_pool():
    got = []

    class _Pool:
        def connection(self):
            class _C:
                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    return False

                def transaction(s):
                    return self.connection()

                def execute(s, sql, params=None):
                    got.append((sql, params))
            return _C()

    class _Sink:
        _pool = _Pool()

        def emit_trace_steps(self, rows):
            pass

    w = TraceWriter(_Sink())
    t = _units(TraceRecorder())
    t.context_secret = SECRET
    t.response_ok = True
    w.submit(t)
    assert w.drain()
    inserts = [p for s, p in got if "cc_context_manifest" in s]
    assert len(inserts) == 1 and inserts[0]["response_ok"] is True
    assert "login" not in json.dumps(inserts[0], default=str)


def test_an_unchanged_slot_holds_its_text_once():
    t = TraceRecorder()
    t.context_unit("m0", "llm_call", "user_message", None, BODY, BODY)
    assert t.context_units[0]["after"] is None
    assert cu.build_row(t, SECRET)["units"][0]["action"] == "kept"


def test_slots_past_the_count_or_byte_cap_are_dropped_and_the_row_says_truncated():
    t = TraceRecorder()
    for i in range(cu.MAX_UNITS + 5):
        t.context_unit(f"m{i}", "llm_call", "user_message", None, "x" * 10, "x" * 10)
    assert len(t.context_units) == cu.MAX_UNITS and t.context_truncated
    row = cu.build_row(t, SECRET)
    assert row["truncated"] is True and len(row["units"]) == cu.MAX_UNITS
    big = TraceRecorder()
    big.context_unit("m0", "tool", "Read", None, "y" * cu.MAX_TEXT_BYTES, "z")
    big.context_unit("m1", "tool", "Read", None, "y" * 100, "z")
    assert len(big.context_units) == 1 and big.context_truncated


def test_response_ok_is_unknown_until_the_proxy_sets_it():
    assert TraceRecorder().response_ok is None


def test_rows_carry_the_key_id():
    row = cu.build_row(_units(TraceRecorder()), SECRET)
    assert len(row["key_id"]) == 8
    assert cu.build_row(_units(TraceRecorder()), None)["key_id"] is None


def test_writer_survives_a_database_outage_and_drops_the_texts():
    class _Down:
        def connection(self):
            raise ConnectionError("db down")

    class _Sink:
        _pool = _Down()

        def emit_trace_steps(self, rows):
            pass

    w = TraceWriter(_Sink())
    t = _units(TraceRecorder())
    w.submit(t)
    assert w.drain()
    assert w.failed >= 1 and t.context_units == []


def test_the_byte_cap_counts_utf8_bytes_not_characters():
    t = TraceRecorder()
    t.context_unit("m0", "llm_call", "user_message", None, "é" * (cu.MAX_TEXT_BYTES // 2 + 1), "x")
    assert t.context_units == [] and t.context_truncated and t.context_dropped == 1
    row_t = TraceRecorder()
    row_t.context_unit("m0", "llm_call", "user_message", None, BODY, BODY)
    row_t.context_dropped = 2
    assert cu.build_row(row_t, SECRET)["dropped"] == 2


def test_turn_reference_input_holds_only_ids():
    msgs = [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_0123456789", "name": "Read",
                                               "input": {"path": "p" * 100000}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_0123456789",
                                          "content": "r" * 2_000_000}]}]
    slim = cu.turn_ref_input(msgs)
    assert len(json.dumps(slim)) < 1000
    assert json.loads(cu._core().context_units_turn_refs(json.dumps(slim))) == ["toolu_0123456789"]


def test_openai_reference_projection_preserves_parallel_results_without_text():
    body = {"messages": [{"role": "assistant", "tool_calls": [{"id": f"call_{i}_12345", "function": {"arguments": "private arguments"}} for i in range(3)]}]
            + [{"role": "tool", "tool_call_id": f"call_{i}_12345", "content": "private result"} for i in range(3)]}
    slim = cu.turn_ref_input(body)
    assert "private" not in json.dumps(slim)
    assert json.loads(cu._core().context_units_turn_refs(json.dumps(slim))) == [f"call_{i}_12345" for i in range(3)]
    response = {"input": [{"type": "function_call_output", "call_id": "call_responses_123", "output": "private"}]}
    assert "private" not in json.dumps(cu.turn_ref_input(response))
    assert json.loads(cu._core().context_units_turn_refs(json.dumps(cu.turn_ref_input(response)))) == ["call_responses_123"]


def test_trace_receipts_are_consumed_once_and_keep_cache_provenance():
    from types import SimpleNamespace
    trace = TraceRecorder()
    receipt = {"pass": "whitespace_norm", "before_tokens": 10, "after_tokens": 8,
               "changed_nodes": 1, "removed_nodes": 0}
    trace.content.append(SimpleNamespace(source="llm_call", name="user_message",
        r={"pass_receipts": [receipt], "from_cache": True, "never_grow_reverted": True}))
    trace.context_unit("m0", "llm_call", "user_message", None, BODY, BODY)
    trace.context_unit("m1", "llm_call", "user_message", None, BODY, BODY)
    row = cu.build_row(trace, SECRET)
    assert row["units"][0]["compiler_receipts"] == {"origin": "process_cache", "reverted": True, "passes": [receipt]}
    assert row["units"][1]["compiler_receipts"] is None
    assert BODY not in json.dumps(row)


def test_request_correlation_and_tool_identity_are_native_and_scoped():
    import uuid
    request, next_request, run, other_run = (str(uuid.uuid4()) for _ in range(4))
    def identify(req=request, workspace="ws_a", agent=run, key=SECRET):
        return json.loads(cu._core().context_correlation(req, workspace, "private_tool_call_123", key, agent))
    first = identify()
    assert first["correlation_id"] == request and first["tool_call_ref"]
    assert first["tool_call_ref"] == identify(req=next_request)["tool_call_ref"]
    assert first["tool_call_ref"] != identify(workspace="ws_b")["tool_call_ref"]
    assert first["tool_call_ref"] != identify(agent=other_run)["tool_call_ref"]
    assert identify(key=None)["tool_call_ref"] is None
    assert identify(req="opaque-legacy-id")["correlation_id"] is None
    assert "private" not in json.dumps(first)
