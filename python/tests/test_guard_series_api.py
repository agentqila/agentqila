"""GET /api/guard/series: the time series behind the Safety graphs (firings, tools, secrets, loops). Counts only. The pure
shaping runs everywhere; the SQL, the client filter and the workspace isolation run on a scratch Postgres database."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import guard_series as gs  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _client, _db, dsn  # noqa: E402,F401
from test_stale_runs_api import _root  # noqa: E402
from test_workspace_scope import _get, ws_world  # noqa: E402,F401

NOW = datetime(2026, 11, 8, 12, 30, tzinfo=timezone.utc)


def _win(range_id="24h"):
    return gs.window(range_id, NOW)


def _ts(win, ago_s):
    return int(win["now"].timestamp() - ago_s) // win["step"] * win["step"]


# -- pure shaping ------------------------------------------------------------------------------------------------------

def test_every_window_is_a_whole_number_of_buckets_and_at_most_thirty_points():
    for r, (w, step, _u) in gs.RANGES.items():
        assert w % step == 0
        out = gs.firings([], [], 0, {}, r, gs.window(r, NOW))
        assert 2 <= len(out["buckets"]) <= 31
    assert gs.RANGES["24h"][1] == 3600 and gs.RANGES["7d"][1] == 6 * 3600 and gs.RANGES["30d"][1] == 86400


def test_an_empty_window_has_every_bucket_at_zero_and_a_zero_total():
    out = gs.tools([], [], "7d", _win("7d"))
    assert out["total"] == 0 and out["previous_total"] == 0 and out["available"] is True
    assert all(sum(b["n"].values()) == 0 for b in out["buckets"]) and out["by_tool"] == []
    assert set(out["categories"]) == set(gs.TOOL_CATS) and "b" not in out["buckets"][0]


def test_firings_count_per_action_top_rules_with_share_and_the_window_before():
    w = _win()
    b = _ts(w, 600)
    rows = [(False, b, "warn", "builtin.loop", 3), (False, b, "block", "builtin.loop.block", 1),
            (False, b, "stop", "user.x", 2), (True, b, "warn", "builtin.loop", 4)]
    out = gs.firings(rows, [("claude_code", 6, 3, 3, 2)], 2, {"builtin.loop": "Loop warning"}, "24h", w)
    assert out["totals"] == {"warn": 3, "block": 1, "stop": 2} and out["total"] == 6 and out["previous_total"] == 4
    assert out["blocks"] == 3 and out["runs"] == 2
    top = {r["rule_id"]: r for r in out["top_rules"]}
    assert top["builtin.loop"]["name"] == "Loop warning" and top["builtin.loop"]["previous"] == 4
    assert top["user.x"]["share_pct"] == 33.3 and top["user.x"]["name"] == "user.x"
    assert out["by_client"][0]["client"] == "claude_code" and out["by_client"][0]["share_pct"] == 100.0
    assert sum(x["prev"] for x in out["buckets"]) == 4


def test_loops_count_only_runaway_stops_and_say_how_many_warnings_were_left_out():
    w = _win()
    b = _ts(w, 600)
    rows = [(False, b, "block", "builtin.loop.block", 2), (False, b, "block", "builtin.no_progress.block", 1),
            (False, b, "block", "builtin.session_usd.block", 4), (False, b, "block", "budget", 1),
            (False, b, "block", "builtin.session_turns.block", 1), (False, b, "block", "builtin.stopped", 5),
            (False, b, "stop", "user.rule", 1), (False, b, "block", "builtin.cache_loss_usd.block", 9),
            (False, b, "block", "user.rule", 7), (False, b, "warn", "builtin.loop", 6),
            (True, b, "block", "builtin.loop.block", 3), (True, b, "block", "user.rule", 8)]
    out = gs.loops(rows, "24h", w)
    assert out["totals"] == {"loop": 2, "no_progress": 1, "spend": 5, "turns": 1, "stopped": 6}
    assert out["total"] == 15 and out["previous_total"] == 3 and out["warned"] == 6
    assert gs.loop_category("builtin.cache_loss_usd.block", "block") is None
    assert gs.loop_category("user.rule", "block") is None and gs.loop_category("user.rule", "stop") == "stopped"


def test_secrets_and_tools_fold_unknown_kinds_and_outcomes():
    w = _win("30d")
    b = _ts(w, 3600)
    out = gs.secrets([(False, b, "secret", 2)], [(False, b, "email", 3), (False, b, "unspecified", 1),
                                                (False, b, "aadhaar", 1), (True, b, "ssn", 5)], "30d", w)
    assert out["totals"]["secret"] == 2 and out["totals"]["email"] == 3 and out["totals"]["other"] == 2
    assert out["previous_total"] == 5 and out["total"] == 7
    t = gs.tools([(False, b, "approved", 5), (False, b, "denied_rule", 2), (False, b, "weird", 1)],
                 [("Bash", 8, 5, 0, 2, 0, 1)], "30d", w)
    assert t["totals"]["other"] == 1 and t["refused"] == 2 and t["by_tool"][0]["refused"] == 2 and t["by_tool"][0]["by"]["denied_rule"] == 2 and t["by_tool"][0]["failed"] == 1


def test_the_unavailable_answer_has_nothing_to_draw():
    e = gs.empty("firings", "7d")
    assert e["buckets"] == [] and e["total"] == 0 and "available" not in e


# -- the SQL ------------------------------------------------------------------------------------------------------------

def _firing(conn, rid, rule, actions, ago_min, mode="enforce", request=None):
    conn.execute("INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, request_id, mode, actions) "
                 "VALUES (NOW() - make_interval(mins => %s), %s, %s, %s, %s, %s, %s::jsonb)",
                 (ago_min, rule, rid, rid, request or str(uuid.uuid4()), mode, json.dumps(actions)))


def _decision(conn, rid, outcome, tool, ago_min, client="claude_code"):
    conn.execute("INSERT INTO cc_tool_decisions (created_at, request_id, run_id, client, tool, outcome) "
                 "VALUES (NOW() - make_interval(mins => %s), %s, %s, %s, %s, %s)",
                 (ago_min, str(uuid.uuid4()), rid, client, tool, outcome))


def _telemetry(conn, rid, ago_min, secrets=0, pii=0, types=None):
    conn.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, input_tokens, output_tokens, compression_ratio, "
                 "quality_score, latency_ms, secrets_count, pii_count, pii_types, run_id) "
                 "VALUES (%s, 'a', NOW() - make_interval(mins => %s), 1, 1, 1, 1, 1, %s, %s, %s, %s)",
                 (str(uuid.uuid4()), ago_min, secrets, pii, types, rid))


DONE = {"outcome": "done"}


def _read(db, kind, range_id="24h", f=None):
    try:
        return db.query_guard_series(kind, range_id, f)
    finally:
        db._pool.close()


@requires_postgres
def test_firings_by_action_top_rules_clients_and_the_window_before(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _root(conn, client="claude_code")
        b = _root(conn, client="codex")
        _firing(conn, a, "builtin.session_usd", [{"action": "warn", **DONE}], 30)
        _firing(conn, a, "builtin.loop.block", [{"action": "block", **DONE}], 40)
        _firing(conn, b, "builtin.loop.block", [{"action": "stop_session", **DONE}, {"action": "warn", "outcome": "skipped: x"}], 50)
        _firing(conn, b, "builtin.session_usd", [{"action": "warn", "outcome": "shadow"}], 20, mode="shadow")  # shadow: not acted
        _firing(conn, b, "r.throttle", [{"action": "throttle", "outcome": "over: block"}], 25)
        _firing(conn, a, "builtin.session_usd", [{"action": "warn", **DONE}], 60 * 30)                         # the window before
        conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) VALUES (%s, %s, 'budget', 'block', 'SECRET message')", (b, b))
        conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) VALUES (%s, %s, 'session_usd', 'warn', 'legacy')", (a, a))
        conn.commit()
    d = _read(_db(dsn), "firings")
    assert d["kind"] == "firings" and d["available"] is True and d["unit"] == "hour" and d["step_s"] == 3600
    assert d["totals"] == {"warn": 1, "block": 3, "stop": 1} and d["total"] == 5 and d["previous_total"] == 1
    assert d["blocks"] == 4 and d["runs"] == 2
    top = {r["rule_id"]: r for r in d["top_rules"]}
    assert top["builtin.loop.block"]["count"] == 2 and top["builtin.loop.block"]["block"] == 2
    assert top["builtin.session_usd"]["previous"] == 1 and top["budget"]["name"] == "Budget"
    assert sum(sum(x["n"].values()) for x in d["buckets"]) == 5
    clients = {c["client"]: c for c in d["by_client"]}
    assert clients["codex"]["count"] == 3 and clients["claude_code"]["count"] == 2
    assert "SECRET" not in json.dumps(d) and "legacy" not in json.dumps(d)
    only = _read(_db(dsn), "firings", f={"clients": ["codex"]})
    assert only["total"] == 3 and [c["client"] for c in only["by_client"]] == ["codex"]
    loops = _read(_db(dsn), "loops")
    assert loops["totals"] == {"loop": 1, "no_progress": 0, "spend": 1, "turns": 0, "stopped": 1}   # r.throttle is no runaway rule


@requires_postgres
def test_loop_series_counts_stops_by_category(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _root(conn)
        _firing(conn, a, "builtin.loop.block", [{"action": "block", **DONE}], 30)
        _firing(conn, a, "builtin.no_progress.block", [{"action": "block", **DONE}], 31)
        _firing(conn, a, "builtin.stopped", [{"action": "block", **DONE}], 32)
        _firing(conn, a, "builtin.loop", [{"action": "warn", **DONE}], 33)
        _firing(conn, a, "my.rule", [{"action": "block", **DONE}], 34)
        conn.commit()
    d = _read(_db(dsn), "loops")
    assert d["totals"] == {"loop": 1, "no_progress": 1, "spend": 0, "turns": 0, "stopped": 1} and d["warned"] == 1


@requires_postgres
def test_tool_decisions_by_outcome_and_tool_with_the_client_filter(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _root(conn, client="claude_code")
        b = _root(conn, client="codex")
        for outcome, tool, rid in (("approved", "Bash", a), ("approved", "Bash", a), ("denied_rule", "Bash", a),
                                   ("rejected_user", "Edit", b), ("failed", "Read", b)):
            _decision(conn, rid, outcome, tool, 30)
        _decision(conn, a, "approved", "Bash", 60 * 30)
        conn.commit()
    d = _read(_db(dsn), "tools")
    assert d["totals"]["approved"] == 2 and d["totals"]["denied_rule"] == 1 and d["totals"]["failed"] == 1
    assert d["total"] == 5 and d["previous_total"] == 1 and d["refused"] == 2
    assert d["by_tool"][0]["tool"] in ("Bash", "Edit") and {t["tool"] for t in d["by_tool"]} == {"Bash", "Edit", "Read"}
    assert _read(_db(dsn), "tools", f={"clients": ["codex"]})["total"] == 2


@requires_postgres
def test_secret_and_personal_data_findings_are_counts_of_requests_by_kind(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _root(conn, client="claude_code")
        b = _root(conn, client="codex")
        _telemetry(conn, a, 30, secrets=2)
        _telemetry(conn, a, 31, pii=3, types=["email", "email", "ssn"])
        _telemetry(conn, b, 32, pii=1, types=None)
        _telemetry(conn, b, 33)                                  # nothing found: not a finding
        _telemetry(conn, a, 60 * 30, secrets=1)
        conn.commit()
    d = _read(_db(dsn), "secrets")
    assert d["totals"]["secret"] == 1 and d["totals"]["email"] == 1 and d["totals"]["ssn"] == 1
    assert d["totals"]["other"] == 1 and d["previous_total"] == 1          # the type-less finding is `other`, not lost
    assert _read(_db(dsn), "secrets", f={"clients": ["codex"]})["total"] == 1


@requires_postgres
def test_workspace_isolation_foreign_rows_are_excluded(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid, tag in ((w.fin[0], "f"), (w.sup[0], "s")):
            _firing(conn, rid, f"rule.{tag}", [{"action": "block", **DONE}], 10)
            _decision(conn, rid, "denied_hook", f"Tool{tag}", 10)
            _telemetry(conn, rid, 10, secrets=1)
        # a budget event with no run reaches a workspace only through its request's row
        req = str(uuid.uuid4())
        conn.execute("INSERT INTO cc_guard_events (request_id, kind, action) VALUES (%s, 'budget', 'warn')", (req,))
        conn.execute("INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) VALUES (%s, %s)", (req, w.ws_sup))
        conn.commit()
    for kind, (n_fin, n_sup) in {"firings": (1, 2), "tools": (1, 1), "secrets": (1, 1), "loops": (0, 0)}.items():
        fin = _get(w, "fin", f"/api/guard/series?kind={kind}&range=24h", w.ws_fin)
        sup = _get(w, "sup", f"/api/guard/series?kind={kind}&range=24h", w.ws_sup)
        assert fin.status_code == 200 and sup.status_code == 200, (kind, fin.text, sup.text)
        assert "rule.s" not in fin.text and "Tools" not in fin.text and "rule.f" not in sup.text and "Toolf" not in sup.text
        assert (fin.json()["total"], sup.json()["total"]) == (n_fin, n_sup), kind
    fin = _get(w, "fin", "/api/guard/series?kind=firings", w.ws_fin).json()
    sup = _get(w, "sup", "/api/guard/series?kind=firings", w.ws_sup).json()
    assert {r["rule_id"] for r in fin["top_rules"]} == {"rule.f"}
    assert {r["rule_id"] for r in sup["top_rules"]} == {"rule.s", "budget"}     # the run-less budget event, by its request
    assert _get(w, "sup", "/api/guard/series?kind=firings", w.ws_fin).json()["total"] == 0   # not a member of ws_fin: nothing


@requires_postgres
def test_a_read_that_hits_the_statement_timeout_answers_unavailable_not_an_error(dsn, monkeypatch):
    monkeypatch.setattr(server, "READ_TIMEOUT_MS", 200)
    monkeypatch.setattr(server._DashboardDB, "_runs_query", lambda self, conn, sql, params: conn.execute("SELECT pg_sleep(3)"))
    db = _db(dsn)
    try:
        d = db.query_guard_series("firings", "7d", None)
    finally:
        db._pool.close()
    assert d["available"] is False and d["timed_out"] is True and "stopped" in d["reason"]
    assert d["buckets"] == [] and d["total"] == 0


class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_guard_series(self, kind, range_id, f=None):
        self.calls.append((kind, range_id, f))
        return {"kind": kind, "range": range_id, "available": True, "buckets": [], "total": 0}


def test_route_validates_caches_per_kind_range_and_clients(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/guard/series").json()["kind"] == "firings" and db.calls[-1][1] == "7d"
    c.get("/api/guard/series")                                           # within 15 s: from the cache
    assert len(db.calls) == 1
    assert c.get("/api/guard/series?kind=tools&range=24h").json()["kind"] == "tools" and len(db.calls) == 2
    assert c.get("/api/guard/series?kind=tools&range=30d").status_code == 200 and len(db.calls) == 3
    assert c.get("/api/guard/series?kind=tools&range=30d&clients=codex").status_code == 200
    assert db.calls[-1] == ("tools", "30d", {"clients": ["codex"]}) and len(db.calls) == 4
    for bad in ("kind=nope", "range=1y", "clients=a%01b", "clients=" + "x" * 601):
        assert c.get("/api/guard/series?" + bad).status_code in (400, 422), bad
    assert c.get("/api/guard/series?clients=a%01b").status_code == 422
    assert len(db.calls) == 4


@requires_postgres
def test_top_tools_are_ranked_by_refusals_not_by_call_count(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _root(conn)
        for _ in range(10):
            _decision(conn, a, "approved", "Busy", 30)           # most calls, none refused
        for _ in range(2):
            _decision(conn, a, "denied_rule", "Refused", 30)     # fewer calls, all refused
        _decision(conn, a, "rejected_user", "Edit", 30)
        conn.commit()
    d = _read(_db(dsn), "tools")
    assert [t["tool"] for t in d["by_tool"]] == ["Refused", "Edit", "Busy"]
    assert [t["refused"] for t in d["by_tool"]] == [2, 1, 0]


def test_firings_answer_carries_the_loop_series_derived_from_the_same_rows():
    w = _win()
    b = _ts(w, 600)
    rows = [(False, b, "block", "builtin.loop.block", 2), (False, b, "warn", "builtin.loop", 1),
            (True, b, "block", "builtin.session_usd.block", 3), (False, b, "block", "my.rule", 5)]
    f = gs.firings(rows, [], 0, {}, "24h", w)
    assert f["loops"] == gs.loops(rows, "24h", w)
    assert f["loops"]["totals"]["loop"] == 2 and f["loops"]["previous_total"] == 3 and f["loops"]["warned"] == 1
