"""Execution trace: per-piece outcomes, aggregation, recorder, writer, graph."""
import json
import os
import threading
import time
from pathlib import Path

import pytest

from context_compiler.trace import (COMPONENT_IDS, TRACE_TABLE_DDL, TraceRecorder, TraceWriter, build_graph)
from context_compiler.trace_content import (CONTENT_COMPONENTS, MAX_PACKETS, ContentRecord, aggregate_content,
                                            item_outcomes, steps_for_packet)

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


def _r(**kw):
    base = {"input_tokens": 1000, "output_tokens": 1000, "tokens_before_extract": 1000, "content_type": "text",
            "effective_level": "O2", "extract_applied": "none", "tokens_saved_by_extract": 0, "extract_ms": 0.1,
            "extract_lines_before": 0, "extract_lines_after": 0, "select_applied": False,
            "select_skip": "not tool output", "tokens_saved_by_select": 0, "select_ms": 0.0,
            "tokens_saved_by_dict": 0, "tokens_saved_by_shorthand": 0, "dict_ms": 0.0, "shorthand_ms": 0.0,
            "compile_method": "scan_only", "tokens_saved_by_compile": 0, "compile_ms": 0.2,
            "never_grow_reverted": False, "pii_count": 0, "pii_redacted": False, "secrets_count": 0}
    base.update(kw)
    return base


def _rec(pid="p1", source="tool", name="Bash", **kw):
    fields = dict(packet_id=pid, source=source, name=name, r=_r(), skip_reason="",
                  protect_reason="tool output is never reworded" if source == "tool" else "",
                  dedup_action="passed", dedup_decision="first occurrence", tokens_before_dedup=0,
                  output_tokens=1000, blocked=False, guardrail_rule="")
    fields.update(kw)
    return ContentRecord(**fields)


def _collapsed(saved=800, before=412, after=9):
    return _r(content_type="log", extract_applied="log_collapse", tokens_saved_by_extract=saved,
              extract_lines_before=before, extract_lines_after=after)


def test_log_collapse_item_outcome():
    oc = item_outcomes(_rec(r=_collapsed()))
    assert oc["log_collapse"] == ("applied", "log collapse: 412 lines → 9", 1000, 200, 0.1)
    assert oc["json_toon"][:2] == ("skipped", "content type: log")
    assert oc["dictionary"][:2] == ("skipped", "tool output is never reworded")
    assert oc["compiler"][0] == "skipped"
    assert oc["dedup"][:2] == ("passed", "first occurrence")
    assert oc["secret_guard"][0] == "passed"
    assert set(oc) == set(CONTENT_COMPONENTS)


def test_never_grow_revert_reports_passes_as_passed():
    rec = _rec(source="rag", name="chunk",
               r=_r(tokens_saved_by_dict=50, compile_method="passthrough", never_grow_reverted=True))
    oc = item_outcomes(rec)
    assert oc["dictionary"][0] == "passed" and "reverted" in oc["dictionary"][1]
    assert oc["compiler"][:2] == ("passed", "never-grow guard: original kept")


def test_unprocessed_piece_is_skipped_everywhere():
    oc = item_outcomes(_rec(r=None, skip_reason="nested call"))
    for c in CONTENT_COMPONENTS:
        if c not in ("dedup", "secret_guard"):
            assert oc[c][:2] == ("skipped", "not processed: nested call"), c


def test_blocked_secret_outcome():
    oc = item_outcomes(_rec(blocked=True, guardrail_rule="secrets", r=_r(secrets_count=1)))
    assert oc["secret_guard"] == ("blocked", "blocked by guardrail 'secrets'", 0, 0, 0.0)


def test_aggregate_folds_a_large_request_into_one_row_per_component():
    recs = [_rec(pid=f"p{i}", r=_collapsed(saved=10, before=20, after=2)) for i in range(1000)]
    recs.append(_rec(pid="u1", source="llm_call", name="user_message", protect_reason="protected: user_message"))
    steps = aggregate_content(recs)
    assert [s["component"] for s in steps] == list(CONTENT_COMPONENTS)
    lc = next(s for s in steps if s["component"] == "log_collapse")
    assert lc["action"] == "applied"
    assert (lc["tokens_before"], lc["tokens_after"]) == (1_000_000, 990_000)
    assert lc["decision"].startswith("1000 of 1001 items")
    assert len(lc["detail"]["packets"]) == MAX_PACKETS
    assert lc["detail"]["truncated"] == 1000 - MAX_PACKETS
    assert lc["detail"]["groups"]["llm_call/user_message"]["action"] == "skipped"
    d = next(s for s in steps if s["component"] == "dictionary")
    assert d["action"] == "skipped" and "protected: user_message" in d["decision"]
    assert len(json.dumps(steps)) < 200_000


def test_compiler_row_says_how_many_items_came_from_the_cache():
    recs = [_rec(pid=f"p{i}", source="llm_call", name="assistant",
                 r=_r(compile_method="rust_O2", compile_ms=0.0, from_cache=True)) for i in range(7)]
    recs.append(_rec(pid="n1", source="llm_call", name="assistant", r=_r(compile_method="rust_O2", compile_ms=3.0)))
    c = next(s for s in aggregate_content(recs) if s["component"] == "compiler")
    assert c["detail"]["from_cache"] == 7
    assert c["decision"].endswith("; 7 from cache")
    assert c["duration_ms"] == 3.0
    c = next(s for s in aggregate_content(recs, (5, 12.0)) if s["component"] == "compiler")
    assert c["duration_ms"] == 15.0
    assert c["detail"]["prefetched"] == 5 and c["detail"]["prefetch_ms"] == 12.0
    assert "5 computed in parallel first" in c["decision"]
    recs.append(_rec(pid="g1", source="llm_call", name="assistant",
                     r=_r(compile_method="rust_O2", passes_gated=["textrank", "semantic"])))
    c = next(s for s in aggregate_content(recs) if s["component"] == "compiler")
    assert c["detail"]["passes_gated"] == {"textrank": 1, "semantic": 1}
    assert "skipped (expected gain too small): textrank ×1, semantic ×1" in c["decision"]


def test_steps_for_packet_picks_packet_then_group():
    recs = [_rec(pid="a", r=_collapsed(saved=500, before=100, after=3)), _rec(pid="b")]
    steps = aggregate_content(recs) + [
        {"component": "forward", "action": "passed", "decision": "HTTP 200", "tokens_before": 0,
         "tokens_after": 0, "detail": {}},
        {"component": "pii_vault", "action": "skipped", "decision": "vault off", "tokens_before": 0,
         "tokens_after": 0, "detail": {}},
    ]
    a = {s["component"]: s for s in steps_for_packet(steps, "a", "tool", "Bash")}
    b = {s["component"]: s for s in steps_for_packet(steps, "b", "tool", "Bash")}
    assert a["log_collapse"]["packet"]["action"] == "applied"
    assert a["log_collapse"]["packet"]["approximate"] is False
    assert b["log_collapse"]["packet"]["action"] == "passed"
    assert "packet" not in a["forward"]
    unknown = {s["component"]: s for s in steps_for_packet(steps, "zzz", "rag", "x")}
    assert unknown["log_collapse"]["packet"] is None
    # the request-level pii_vault row (no "items" in detail) is not a content row
    assert sum(1 for s in steps_for_packet(steps, "a", "tool", "Bash")
               if s["component"] == "pii_vault" and "packet" not in s) == 1


def test_rows_are_in_pipeline_order_redacted_and_priced():
    t = TraceRecorder(agent_id="claude-code", model="claude-opus-5-5")
    t.link(conversation_id="conv1", span_id="00000000-0000-0000-0000-0000000000aa")
    t.step("forward", "passed", "HTTP 200")
    t.step("provider_policy", "applied", "anthropic+claude_code",
           detail={"note": "key sk-ant-api03-" + "x" * 30})
    t.content.append(_rec(r=_collapsed(saved=800, before=10, after=2)))
    t.usage_row = {"model": "claude-opus-5-5", "input_tokens": 1000, "cache_read_tokens": 9000,
                   "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "output_tokens": 5}
    rows = t.rows()
    comps = [r["component"] for r in rows]
    assert comps[0] == "provider_policy" and comps[-1] == "forward"
    assert [COMPONENT_IDS.index(c) for c in comps] == sorted(COMPONENT_IDS.index(c) for c in comps)
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    assert all(r["request_id"] == t.request_id and r["conversation_id"] == "conv1" for r in rows)
    assert all(r["span_id"] == "00000000-0000-0000-0000-0000000000aa" for r in rows)
    assert "xxxxxxxxxx" not in json.dumps(rows) and "[REDACTED:anthropic]" in rows[0]["detail"]
    lc = next(r for r in rows if r["component"] == "log_collapse")
    # Per-step $ uses the request's blended input price (the compression_usd_saved price), not the list price.
    from context_compiler.trace import blended_input_price
    d = json.loads(lc["detail"])
    assert "usd_uncached" not in d
    assert d["usd_saved"] == round((lc["tokens_before"] - lc["tokens_after"]) * blended_input_price(t.usage_row), 6) > 0


def test_step_usd_needs_a_usage_row():
    t = TraceRecorder(agent_id="claude-code", model="claude-opus-5-5")
    t.content.append(_rec(r=_collapsed(saved=800, before=10, after=2)))
    lc = next(r for r in t.rows() if r["component"] == "log_collapse")
    assert "usd_saved" not in json.loads(lc["detail"])


def test_one_pii_vault_row_per_request():
    """Ruling F9: a recorder step and aggregated content outcomes merge into one pii_vault row."""
    t = TraceRecorder()
    t.step("pii_vault", "applied", "vault: 2 values tokenised")
    t.content.append(_rec())
    rows = t.rows()
    pii = [r for r in rows if r["component"] == "pii_vault"]
    assert len(pii) == 1
    assert pii[0]["action"] == "applied"
    assert "vault: 2 values tokenised" in pii[0]["decision"]
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))


def test_bad_steps_are_dropped_and_errors_keep_only_the_type():
    t = TraceRecorder()
    t.step("nope", "applied")
    t.step("forward", "exploded")
    t.error("forward", RuntimeError("postgresql://user:hunter2@db:5432/x"))
    rows = t.rows()
    assert len(rows) == 1 and rows[0]["action"] == "error"
    assert "hunter2" not in json.dumps(rows) and "RuntimeError" in rows[0]["decision"]


def test_garbage_content_becomes_error_rows_not_an_exception():
    t = TraceRecorder()
    t.content.append("garbage")
    rows = t.rows()
    assert rows and all(r["action"] == "error" for r in rows)


def test_disabled_recorder_records_nothing():
    t = TraceRecorder(enabled=False)
    t.step("forward", "passed", "HTTP 200")
    assert t.sink is None and t.rows() == []


def test_writer_drops_when_full_and_never_blocks():
    gate = threading.Event()

    class Slow:
        def __init__(self):
            self.n = 0

        def emit_trace_steps(self, rows):
            gate.wait(5)
            self.n += 1

    s = Slow()
    w = TraceWriter(s, maxsize=1)
    t0 = time.perf_counter()
    for _ in range(5):
        tr = TraceRecorder()
        tr.step("forward", "passed", "HTTP 200")
        w.submit(tr)
    assert time.perf_counter() - t0 < 0.5
    assert w.dropped >= 3
    gate.set()
    assert w.drain(5)
    assert s.n + w.dropped == 5


def test_writer_counts_failures():
    class Boom:
        def emit_trace_steps(self, rows):
            raise RuntimeError("down")

    w = TraceWriter(Boom())
    tr = TraceRecorder()
    tr.step("forward", "passed")
    w.submit(tr)
    assert w.drain(5) and w.failed == 1


def test_build_graph_marks_later_phases_inactive_and_rates():
    g = build_graph(
        [{"component": "log_collapse", "requests": 10, "fired": 4, "tokens_before": 5000,
          "tokens_after": 1000, "usd": 0.02}, {"component": "bogus", "requests": 1}],
        [{"component": "log_collapse", "action": "applied", "requests": 4}],
        10, "2026-10-10T00:00:00+00:00", [])
    ids = [n["id"] for n in g["nodes"]]
    assert ids == list(COMPONENT_IDS)
    n = {x["id"]: x for x in g["nodes"]}
    assert n["log_collapse"]["fire_rate"] == 0.4 and n["log_collapse"]["tokens_saved"] == 4000
    assert n["log_collapse"]["actions"] == {"applied": 4}
    assert all(x["active"] for x in g["nodes"])  # every stage is wired (auto cache included)
    assert n["forward"]["active"] and n["forward"]["requests"] == 0
    assert len(g["edges"]) == len(COMPONENT_IDS) - 1 and g["requests"] == 10


def test_build_graph_fired_excludes_passed_and_skipped():
    """Ruling F9: fired counts applied/warned/blocked/error only."""
    g = build_graph(
        [{"component": "dedup", "requests": 10, "fired": 10}],
        [{"component": "dedup", "action": "passed", "requests": 6},
         {"component": "dedup", "action": "skipped", "requests": 1},
         {"component": "dedup", "action": "applied", "requests": 2},
         {"component": "dedup", "action": "warned", "requests": 1}],
        10, "2026-10-10T00:00:00+00:00", [])
    n = {x["id"]: x for x in g["nodes"]}
    assert n["dedup"]["fired"] == 3 and n["dedup"]["fire_rate"] == 0.3


def test_schema_sql_contains_trace_ddl():
    from context_compiler.metrics import postgres
    schema = (Path(postgres.__file__).parent / "schema.sql").read_text(encoding="utf-8")
    assert TRACE_TABLE_DDL.strip() in schema
    assert "ALTER TABLE cc_telemetry ADD COLUMN IF NOT EXISTS request_id UUID" in schema
    assert "ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS request_id UUID" in schema
    # Ruling F13: guarded, not a bare ALTER that takes a lock on every start
    guard = "IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_telemetry' AND column_name='request_id')"
    assert guard in schema


@requires_postgres
def test_postgres_trace_round_trip():
    import psycopg
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.base import TelemetryPacket
    from context_compiler.metrics.postgres import PostgresSink

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)  # applies schema.sql
    try:
        t = TraceRecorder(agent_id="test-trace", model="claude-opus-5-5")
        t.step("forward", "passed", "HTTP 200")
        t.step("provider_policy", "applied", "anthropic+sdk")
        sink.emit_trace_steps(t.rows())
        sink.emit(TelemetryPacket(agent_id="test-trace", request_id=t.request_id))
        assert sink.flush(10.0)  # emit only queues; the writer thread inserts
        sink.emit_llm_usage({**usage_row("claude-opus-5-5", {"input_tokens": 5, "output_tokens": 1}),
                             "agent_id": "test-trace", "request_id": t.request_id})
        with psycopg.connect(POSTGRES_DSN) as conn:
            steps = conn.execute("SELECT seq, component, detail FROM cc_trace_steps WHERE request_id = %s "
                                 "ORDER BY seq", (t.request_id,)).fetchall()
            tel = conn.execute("SELECT count(*) FROM cc_telemetry WHERE request_id = %s",
                               (t.request_id,)).fetchone()[0]
            use = conn.execute("SELECT count(*) FROM cc_llm_usage WHERE request_id = %s",
                               (t.request_id,)).fetchone()[0]
        assert [(s[0], s[1]) for s in steps] == [(1, "provider_policy"), (2, "forward")]
        assert isinstance(steps[0][2], dict) and tel == 1 and use == 1
    finally:
        sink._pool.close()


# ── "ran" / "acted" / "off": one counting function for the graph boxes and the click-through ──
def _node(acts, decisions=(), row=None, cid="forward", total=100):
    g = build_graph([{"component": cid, **(row or {})}],
                    [{"component": cid, "action": a, "requests": n} for a, n in acts.items()],
                    total, "2026-10-10T00:00:00+00:00", [],
                    [{"component": cid, "action": a, "text": t, "requests": n} for a, t, n in decisions])
    return {x["id"]: x for x in g["nodes"]}[cid]


def test_stage_with_only_passed_steps_ran_but_did_not_act_and_is_not_off():
    n = _node({"passed": 95}, row={"ran": 95, "acted": 0, "errors": 0})
    assert (n["ran"], n["acted"], n["errors"], n["state"]) == (95, 0, 0, "ran")
    assert n["enable"] is None


def test_stage_with_only_skipped_steps_is_off_with_its_reason_and_switch():
    n = _node({"skipped": 100}, [("skipped", "prompt scoring off", 100)], cid="prompt_scoring")
    assert (n["ran"], n["acted"], n["state"]) == (0, 0, "off")
    assert n["skip_reasons"] == [{"text": "prompt scoring off", "requests": 100}]
    assert "prompt_scoring" in n["enable"] and "enabled" in n["enable"]


def test_off_stage_without_a_switch_has_no_enable_hint():
    assert _node({"skipped": 3}, cid="usage_record")["enable"] is None


def test_compression_stage_that_only_skips_ran_but_found_nothing_eligible():
    n = _node({"skipped": 100}, [("skipped", "protected: user ×#", 100)], cid="dictionary")
    assert (n["ran"], n["state"], n["enable"]) == (0, "nothing_eligible", None)
    assert n["skip_reasons"][0]["text"] == "protected: user ×#"


def test_errors_are_counted_apart_from_acted():
    n = _node({"passed": 90, "error": 6, "warned": 2}, row={"ran": 97, "acted": 2, "errors": 6})
    assert (n["ran"], n["acted"], n["errors"]) == (97, 2, 6)
    # without exact counts the per-action counts decide, and an error is still not acted
    n = _node({"passed": 90, "error": 6, "warned": 2})
    assert (n["ran"], n["acted"], n["errors"]) == (98, 2, 6)


def test_mixed_skipped_and_ran_is_not_off():
    n = _node({"skipped": 170, "passed": 1625}, row={"ran": 1625, "acted": 0, "errors": 0}, cid="tool_decisions", total=1821)
    assert (n["ran"], n["acted"], n["state"]) == (1625, 0, "ran")
    assert n["ran_rate"] == round(1625 / 1821, 4)


def test_top_decisions_are_five_by_count():
    decs = [("warned", f"d{i}", i + 1) for i in range(7)]
    n = _node({"warned": 7}, decs, cid="runaway_guard")
    assert [d["text"] for d in n["top_decisions"]] == ["d6", "d5", "d4", "d3", "d2"]


def test_auto_cache_is_active_and_carries_its_note_and_switch():
    n = _node({}, cid="auto_cache")
    assert n["state"] == "off" and n["active"] and "cache_control" in n["note"]  # writes nothing when off
    assert "advisory" in n["note"] and "apply" in n["note"]
    n = _node({"skipped": 5}, [("skipped", "policy off for anthropic+claude_code", 5)], cid="auto_cache")
    assert n["state"] == "off" and "policies" in n["enable"]


def test_dictionary_note_says_what_it_would_act_on():
    n = _node({"skipped": 9}, [("skipped", "protected: user", 9)], cid="dictionary")
    assert n["state"] == "nothing_eligible" and "tool output" in n["note"] and "by design" in n["note"]


def test_recording_stages_are_one_group_after_usage_record():
    from context_compiler.trace import COMPONENTS, RECORDING_COMPONENTS, STAGE_SWITCHES
    ids = list(COMPONENT_IDS)
    assert ids[ids.index("usage_record") + 1:] == [*RECORDING_COMPONENTS, "recording"]
    assert set(RECORDING_COMPONENTS) == {"cbe_eval", "content_store", "debug_log", "runs_db", "otel_export",
                                         "live_feed", "decision_summary"}
    assert all(c in STAGE_SWITCHES for c in RECORDING_COMPONENTS)
    assert {c[0]: c[2] for c in COMPONENTS}["rule_actions"] == "guard"
    assert ids.index("runaway_guard") < ids.index("rule_actions") < ids.index("auto_cache") < ids.index("forward")
    assert ids.index("provider_policy") < ids.index("run_tracker") < ids.index("tool_decisions")
    assert ids.index("response_scan") < ids.index("tool_calls") < ids.index("usage_record")


def test_graph_box_and_click_through_summary_come_from_the_same_query():
    """query_fired's summary and the graph node are both stage_summary() over the same three SQL statements."""
    from context_compiler.dashboard import server
    rows = {
        server.STAGE_STATS_SQL.format(where=""): [("tool_decisions", 100, 80, 0, 0, 0.0, 3, 1)],
        server.STAGE_ACTIONS_SQL.format(where=""): [("tool_decisions", "passed", 76), ("tool_decisions", "applied", 3),
                                                    ("tool_decisions", "error", 1), ("tool_decisions", "skipped", 20)],
        server.STAGE_DECISIONS_SQL.format(where=""): [("tool_decisions", "skipped", "no tool results", 20)],
    }
    by_sql = {server.STAGE_STATS_SQL: rows[server.STAGE_STATS_SQL.format(where="")],
              server.STAGE_ACTIONS_SQL: rows[server.STAGE_ACTIONS_SQL.format(where="")],
              server.STAGE_DECISIONS_SQL: rows[server.STAGE_DECISIONS_SQL.format(where="")]}

    class Conn:
        def execute(self, sql, p=None):
            class R:
                def __init__(s, r): s.r = r
                def fetchall(s): return s.r
                def fetchone(s): return s.r[0] if s.r else None
            # both the all-stages and the one-stage statement are the same template with {where} filled in
            for tmpl, hit in by_sql.items():
                head, tail = tmpl.split("{where}")
                if sql.startswith(head) and sql.endswith(tail):
                    return R(hit)
            return R([(100,)])  # the window request total

        def __enter__(s): return s
        def __exit__(s, *a): return False

    db = object.__new__(server._DashboardDB)
    db._pool = type("P", (), {"connection": lambda self: Conn()})()
    one = db.query_stage_summary("tool_decisions", "2026-10-10")
    stats = {"components": [server._stage_row(r) for r in rows[server.STAGE_STATS_SQL.format(where="")]],
             "actions": [{"component": c, "action": a, "requests": n} for c, a, n in rows[server.STAGE_ACTIONS_SQL.format(where="")]],
             "decisions": [server._decision_row(r) for r in rows[server.STAGE_DECISIONS_SQL.format(where="")]]}
    box = {x["id"]: x for x in build_graph(stats["components"], stats["actions"], 100, "s", [], stats["decisions"])["nodes"]}["tool_decisions"]
    for k in ("ran", "acted", "errors", "ran_rate", "acted_rate", "state", "top_decisions", "skip_reasons"):
        assert one[k] == box[k], k
    assert (one["ran"], one["acted"], one["errors"]) == (80, 3, 1)


def test_sub_stages_ride_in_their_host_row_and_the_graph_expands_them():
    from context_compiler.trace import substage_rows
    t = TraceRecorder()
    t.step("provider_policy", "applied", "anthropic+sdk")
    t.sub("run_tracker", "passed", 2, "turn 2: loop request")
    t.sub("runs_db", "queued", 3, "trace steps, 3 packet(s)")  # no recording row: dropped with its host
    t.sub("tool_calls", "bogus", 1, "x")  # unknown state: dropped
    rows = t.rows()
    assert [r["component"] for r in rows] == ["provider_policy"]
    assert json.loads(rows[0]["detail"])["stages"] == {"run_tracker": {"state": "passed", "count": 2,
                                                                       "note": "turn 2: loop request"}}
    subs = [("runs_db", "queued", 8, "trace steps, 3 packet(s)"), ("runs_db", "skipped", 2, "x"),
            ("debug_log", "written", 10, "4 entries (redacted)"), ("content_store", "error", 1, "gate failed"),
            ("run_tracker", "passed", 10, "turn 1: new turn"), ("nope", "queued", 1, "")]
    acts, decs = substage_rows(subs)
    assert {(a["component"], a["action"]): a["requests"] for a in acts}[("runs_db", "applied")] == 8
    g = build_graph([{"component": "forward", "requests": 10, "ran": 10}], [], 10, "2026-10-17T00:00:00+00:00", [],
                    [], subs)
    n = {x["id"]: x for x in g["nodes"]}
    assert (n["runs_db"]["ran"], n["runs_db"]["acted"], n["runs_db"]["state"]) == (8, 8, "ran")
    assert n["debug_log"]["acted"] == 10 and n["content_store"]["errors"] == 1
    assert n["run_tracker"]["ran"] == 10 and n["run_tracker"]["acted"] == 0
    assert any(d["text"] == "queued: trace steps, 3 packet(s)" for d in n["runs_db"]["top_decisions"])
    # off by config: no entries at all in a window with requests reads "off" with its switch
    assert n["otel_export"]["state"] == "off" and "otel" in n["otel_export"]["enable"]
    assert n["auto_cache"]["state"] == "off"


def test_rule_actions_ran_is_the_runaway_guards():
    g = build_graph([{"component": "runaway_guard", "requests": 10, "ran": 10, "acted": 1, "errors": 0},
                     {"component": "rule_actions", "requests": 2, "ran": 2, "acted": 2, "errors": 0}],
                    [{"component": "rule_actions", "action": "applied", "requests": 2}], 10,
                    "2026-10-17T00:00:00+00:00", [])
    n = {x["id"]: x for x in g["nodes"]}["rule_actions"]
    assert (n["ran"], n["acted"], n["state"]) == (10, 2, "ran")
    off = build_graph([{"component": "runaway_guard", "requests": 10, "ran": 0, "acted": 0, "errors": 0}],
                      [{"component": "runaway_guard", "action": "skipped", "requests": 10}], 10,
                      "2026-10-17T00:00:00+00:00", [])
    n = {x["id"]: x for x in off["nodes"]}["rule_actions"]
    assert n["state"] == "off" and "CC_PROXY_GUARD" in n["enable"]
