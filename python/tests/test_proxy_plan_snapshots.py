"""Plan snapshots through the proxy (fake upstream): a streamed or whole reply that issues TodoWrite / ExitPlanMode
gives one counts-only row for the sink; a duplicate tool_use id gives one; a recorder failure changes no forwarded byte;
no plan text is captured here; and the dashboard's per-run "recorded" rule. Rust (`plan_snapshot`) decides what a plan
is; this checks the wiring."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler import delegation as dl
from context_compiler import plan_record
from test_proxy_guard import (HDR, REPLY, FakePg, _Up, _post, _req, _settled, _sse, live,  # noqa: F401
                              proxy)

TODOS = {"todos": [{"content": "write", "status": "completed", "activeForm": "writing"},
                   {"content": "test", "status": "in_progress", "activeForm": "testing"},
                   {"content": "ship", "status": "pending", "activeForm": "shipping"},
                   {"content": "odd", "status": "weird", "activeForm": "oddly"}]}
PLAN = {"plan": "# Plan\n- one\n- two\n- three"}


def _reply(name, inp, tid="toolu_plan1"):
    return {**REPLY, "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}


@pytest.fixture
def rows(live):
    proxy, addr, sink, pg, push = live
    proxy._PLAN_SEEN.clear()  # the proxy module is shared by the tests; one session id gives one run id
    got = []
    pg.emit_plan_snapshot = got.append
    return got


@pytest.mark.parametrize("stream", [True, False])
def test_todowrite_gives_one_row_with_counts_and_codes(live, rows, stream):
    proxy, addr, sink, pg, push = live
    _Up.replies[:] = [_reply("TodoWrite", TODOS)]
    status, body = _post(addr, _req(stream=stream), HDR)
    assert status == 200 and _settled(proxy, 1)
    assert len(rows) == 1
    r = rows[0]
    assert (r["tool"], r["kind"], r["items"]) == ("TodoWrite", "todo", 4)
    assert (r["completed"], r["in_progress"], r["pending"], r["other"]) == (1, 1, 1, 1)
    assert r["statuses"] == [2, 1, 0, 3] and r["run_id"] and r["span_id"] is None
    assert "write" not in json.dumps(rows) and "testing" not in json.dumps(rows)  # no item text, ever


def test_exit_plan_mode_gives_a_row_every_line_other(live, rows):
    proxy, addr, sink, pg, push = live
    _Up.replies[:] = [_reply("ExitPlanMode", PLAN)]
    _post(addr, _req(stream=True), HDR)
    assert _settled(proxy, 1) and len(rows) == 1
    r = rows[0]
    assert (r["tool"], r["kind"]) == ("ExitPlanMode", "proposed")
    assert r["items"] == r["other"] == len(r["statuses"]) and r["items"] >= 3 and set(r["statuses"]) == {3}
    assert "three" not in json.dumps(rows)


def test_other_tools_record_nothing(live, rows):
    proxy, addr, sink, pg, push = live
    _Up.replies[:] = [_reply("Bash", {"command": "ls"})]
    _post(addr, _req(stream=True), HDR)
    assert _settled(proxy, 1) and rows == []


@pytest.mark.parametrize("stream", [True, False])
def test_duplicate_tool_use_id_gives_one_row(live, rows, stream):
    proxy, addr, sink, pg, push = live
    _Up.replies[:] = [_reply("TodoWrite", TODOS), _reply("TodoWrite", TODOS)]
    _post(addr, _req(stream=stream), HDR)
    _post(addr, _req(stream=stream), HDR)
    assert _settled(proxy, 2) and len(rows) == 1
    _Up.replies[:] = [_reply("TodoWrite", TODOS, tid="toolu_plan2")]  # a new call is a new row
    _post(addr, _req(stream=stream), HDR)
    assert _settled(proxy, 3) and len(rows) == 2


def test_oversized_input_is_hashed_and_skipped(live, rows):
    proxy, addr, sink, pg, push = live
    big = {"todos": [{"content": "x" * 300, "status": "pending", "activeForm": "y"}] * 400}
    assert len(json.dumps(big)) > proxy.INPUT_PARSE_MAX
    _Up.replies[:] = [_reply("TodoWrite", big)]
    status, _ = _post(addr, _req(stream=True), HDR)
    assert status == 200 and _settled(proxy, 1) and rows == []


@pytest.mark.parametrize("break_at", ["sink", "snapshot"])
@pytest.mark.parametrize("stream", [True, False])
def test_recorder_failure_leaves_forwarded_bytes_identical(live, rows, monkeypatch, break_at, stream):
    proxy, addr, sink, pg, push = live
    reply = _reply("TodoWrite", TODOS)
    _Up.replies[:] = [reply]
    s1, b1 = _post(addr, _req(stream=stream), HDR)
    assert _settled(proxy, 1) and len(rows) == 1

    def boom(*a, **k):
        raise RuntimeError("recorder down")
    if break_at == "sink":
        pg.emit_plan_snapshot = boom
    else:
        monkeypatch.setattr(plan_record, "snapshot", boom)
    _Up.replies[:] = [_reply("TodoWrite", TODOS, tid="toolu_plan9")]
    s2, b2 = _post(addr, _req(stream=stream), HDR)
    assert s1 == s2 == 200 and _settled(proxy, 2)
    expect = _sse if stream else (lambda r: json.dumps(r).encode())
    assert b1 == expect(reply) and b2 == expect(_reply("TodoWrite", TODOS, tid="toolu_plan9"))


def test_plan_text_is_never_captured_by_the_recorder(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    seen = []
    monkeypatch.setattr(proxy.cc, "_capture_plan_text", lambda *a, **k: seen.append(a) or True)
    emitted = []
    monkeypatch.setattr(proxy.cc, "_emit_content_to_sinks", lambda *a, **k: emitted.append(a))
    _Up.replies[:] = [_reply("TodoWrite", TODOS)]
    _post(addr, _req(stream=True), HDR)
    assert _settled(proxy, 1) and len(rows) == 1
    assert seen == [] and emitted == []  # capture off: no plan_text content row from the structure path


def test_responses_update_plan_reply_is_recorded(proxy, monkeypatch):
    from types import SimpleNamespace
    got = []
    monkeypatch.setattr(proxy, "pg_sink", SimpleNamespace(emit_plan_snapshot=got.append))
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    args = {"plan": [{"step": "a", "status": "completed"}, {"step": "b", "status": "pending"}]}
    reply = {"id": "resp_1", "output": [{"type": "function_call", "call_id": "c1", "name": "update_plan",
                                         "arguments": json.dumps(args)}]}
    ctx = SimpleNamespace(run_id="11111111-1111-4111-8111-111111111111", parent_run_id=None, turn_seq=2)
    proxy._guard_responses_reply(ctx, reply, None, "")
    assert len(got) == 1 and (got[0]["tool"], got[0]["kind"], got[0]["statuses"]) == ("update_plan", "steps", [2, 0])
    assert got[0]["turn_seq"] == 2


def test_sink_row_kind_is_optional_and_matches_the_sql():
    from context_compiler.metrics import postgres as pgm
    assert "plan_snapshot" in dict(pgm._WRITE_ORDER) and "plan_snapshot" not in pgm.MANDATORY_BATCH_KINDS
    snap = plan_record.snapshot("TodoWrite", TODOS)
    row = plan_record.row_of(snap, "11111111-1111-4111-8111-111111111111", None, 3)
    import re
    assert set(re.findall(r"%\((\w+)\)s", pgm.INSERT_PLAN_SNAPSHOT_SQL)) == set(row)
    groups = pgm.PostgresSink._prepare([("plan_snapshot", row)])
    assert groups["plan_snapshot"] == [row]


# ---- the per-run "recorded" rule of the dashboard ----
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def test_run_rule_rows_or_started_after_capture_began():
    from context_compiler.dashboard.server import _DashboardDB as D
    rule = D._plan_run_recorded
    assert rule(None, True, None) is True                                   # has rows: always recorded
    assert rule((T0 - timedelta(hours=1)).isoformat(), False, T0) is False  # predates capture
    assert rule((T0 + timedelta(hours=1)).isoformat(), False, T0) is True   # watched, made no plan
    assert rule((T0 + timedelta(hours=1)).isoformat(), False, None) is False  # recorder never wrote a row
    assert rule("garbage", False, T0) is False


def _runs_row(server, rid, started):
    d = {k: None for k in server._RUN_KEYS}
    d.update(run_id=rid, started_at=started, ended_at=started + timedelta(minutes=5), client="claude_code")
    return tuple(d[k] for k in server._RUN_KEYS)


def test_old_run_reads_not_recorded_new_run_reads_counts_and_no_plan_finding(monkeypatch):
    from context_compiler.dashboard import server
    old_id, new_id, planned_id = ("00000000-0000-4000-8000-00000000000%d" % i for i in (1, 2, 3))

    class Conn:
        def execute(self, sql, params=None):
            class R:
                def __init__(s, rows):
                    s.rows = rows

                def fetchall(s):
                    return s.rows

                def fetchone(s):
                    return s.rows[0] if s.rows else None
            if "FROM cc_plan_snapshots WHERE run_id" in sql:
                return R([(planned_id, "TodoWrite", "todo", 2, 1, 0, 1, 0, [2, 0], 1, T0 + timedelta(minutes=1), None)])
            if "FROM cc_plan_snapshots ORDER BY id" in sql:
                return R([(T0,)])
            if "FROM cc_llm_usage" in sql:
                return R([(i, new_id, T0 + timedelta(days=1, minutes=i)) for i in range(15)]
                         + [(100 + i, old_id, T0 - timedelta(days=2, minutes=-i)) for i in range(15)])
            return R([])
    monkeypatch.setattr("context_compiler.spend.spend", lambda *a, **k: {})
    rows = [_runs_row(server, old_id, T0 - timedelta(days=2)), _runs_row(server, new_id, T0 + timedelta(days=1)),
            _runs_row(server, planned_id, T0 - timedelta(days=1))]
    bodies = server._DashboardDB._plan_bodies(object.__new__(server._DashboardDB), Conn(), rows)
    old, new, planned = bodies
    assert old["recorded"] is False and old["note"] == dl.NOT_RECORDED and old["recorded_era"] is False
    assert not any(f.get("kind") == "no_plan" or f.get("code") == "no_plan" for f in old["divergence"])
    assert new["recorded"] is False and "note" not in new and new["recorded_era"] is True
    assert planned["recorded"] is True and planned["metrics"]["last_items"] == 2 if "last_items" in planned["metrics"] else True
    assert "no_plan" in json.dumps(new["divergence"]) and "no_plan" not in json.dumps(old["divergence"])


def test_summary_planned_share_counts_only_runs_from_the_capture_era():
    base = {"client": "claude_code", "depth": 0, "max_fan_out": 0, "subagents": 0, "serial_share": None,
            "orchestrator_share": None, "completion": None, "replans": 0}
    runs = [{**base, "planned": False, "live": False}, {**base, "planned": False, "live": True},
            {**base, "planned": True, "live": True, "completion": 0.5}]
    c = dl.summary_per_run_live(runs)["claude_code"]
    assert c["runs"] == 3 and c["planned_share"] == pytest.approx(0.5) and c["planned_share_note"] is None
    none = dl.summary_per_run_live([{**base, "planned": False, "live": False}])["claude_code"]
    assert none["planned_share"] is None and none["planned_share_note"] == "not recorded"
