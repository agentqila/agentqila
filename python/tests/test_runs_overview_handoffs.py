"""Overview, fired and run-handoffs endpoints; handoff <-> trace notes."""
from __future__ import annotations

import os
import shutil
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.runs import handoff_notes  # noqa: E402
from context_compiler.trace import COMPONENT_IDS  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
FIX = Path(__file__).resolve().parents[2] / "crates/cc-handoff/tests/fixtures/session"
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SESSION = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
W_REQ, R_REQ = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002"
UTC = timezone.utc


def _t(sec):
    return datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC) + timedelta(seconds=sec)


def test_handoff_notes_match_reader_and_writer_requests():
    handoffs = [{"writer": "main", "reader": "a1", "file": "/repo/brief.md",
                 "write_time": "2026-01-01T00:00:02.000Z", "read_time": "2026-01-01T00:00:11.000Z"},
                {"writer": "a1", "reader": "b1", "file": "/repo/report.md",
                 "write_time": "2026-01-01T00:00:13.000Z", "read_time": "2026-01-01T00:00:21.000Z"},
                {"writer": "main", "reader": "a1", "file": "/repo/late.md",
                 "write_time": "2026-01-01T00:00:02.000Z", "read_time": "2026-01-01T02:00:00.000Z"}]
    requests = [{"request_id": W_REQ, "run_id": RUN, "turn_seq": 2, "created_at": _t(2.5)},
                {"request_id": "x", "run_id": RUN, "turn_seq": 1, "created_at": _t(-300)},
                {"request_id": R_REQ, "run_id": CHILD, "turn_seq": 2, "created_at": _t(12.5)}]
    notes = handoff_notes(handoffs, {"main": RUN, "a1": CHILD}, requests, {"main": "main"})
    assert len(notes) == 1
    n = notes[0]
    assert (n["reader_request_id"], n["writer_request_id"], n["file"], n["writer_turn"]) == \
           (R_REQ, W_REQ, "/repo/brief.md", 2)
    assert n["text"] == "read brief.md, written by main in turn 2"
    assert handoff_notes([{"writer": "main"}, None, "x", {"writer": ["main"], "reader": {}}],
                         {"main": RUN}, requests) == []


class FakeDB:
    def __init__(self, session_id=SESSION, parent=None):
        self.session_id, self.parent, self.cwd = session_id, parent, []
        self.fired_args = None
        self.overview_calls = []
        self.path_split_calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the alert job with it (never started in local mode)
        raise RuntimeError("no database")

    def query_run_handoff_info(self, run_id):
        if run_id != RUN:
            return None
        run = {"run_id": RUN, "parent_run_id": self.parent, "session_id": self.session_id, "cwd": "", "title": "t",
               "tool_use_id": "", "requests": 3, "cost_usd": 1.0, "cache_misses": 0, "warned": 0, "blocked": 0,
               "errors": 0, "started_at": None, "ended_at": None}
        child = {**run, "run_id": CHILD, "parent_run_id": RUN, "tool_use_id": "toolu_A", "cost_usd": 0.4}
        return {"run": run, "children": [child], "requests": [
            {"request_id": W_REQ, "run_id": RUN, "turn_seq": 1, "created_at": _t(2.5)},
            {"request_id": R_REQ, "run_id": CHILD, "turn_seq": 1, "created_at": _t(12.5)}]}

    def set_run_cwd(self, run_id, cwd):
        self.cwd.append((run_id, cwd))

    def query_overview(self, since):
        self.overview_calls.append(since)
        return {"since": since.isoformat(), "top_runs": [], "graph": {"nodes": []}}

    def query_path_split(self, since, f=None):
        self.path_split_calls.append(since)
        return {"paths": []}

    def query_fired(self, component, actions, since, limit=200):
        self.fired_args = (component, actions)
        self.fired_limit = limit
        return {"requests": [], "runs": [], "unattributed": 0, "truncated": False}


def _client(monkeypatch, db, root=None):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    if root is not None:
        monkeypatch.setattr(server, "_claude_projects_root", lambda: root)
    monkeypatch.setattr(server, "_HANDOFF_CACHE", {})
    c = TestClient(server.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


@pytest.fixture
def projects(tmp_path):
    root = tmp_path / "projects"
    proj = root / "c--repo"
    proj.mkdir(parents=True)
    shutil.copy(FIX / "s1.jsonl", proj / f"{SESSION}.jsonl")
    shutil.copytree(FIX / "s1", proj / SESSION)
    return root


def test_run_handoffs_join_transcript_agents_to_child_runs(monkeypatch, projects):
    db = FakeDB()
    d = _client(monkeypatch, db, projects).get(f"/api/runs/{RUN}/handoffs").json()
    assert d["transcript"] is True and d["report"]["report"]["handoffs"]
    assert d["agent_runs"]["main"]["run_id"] == RUN and d["agent_runs"]["a1"]["run_id"] == CHILD
    assert "b1" not in d["agent_runs"]
    (note,) = d["notes"]
    assert (note["reader_request_id"], note["writer_request_id"], note["file"]) == (R_REQ, W_REQ, "/repo/brief.md")
    assert db.cwd == [(RUN, "/repo")]



class ChildDB(FakeDB):
    """FakeDB that also knows CHILD as a run of its own (a subagent of RUN)."""

    def query_run_handoff_info(self, run_id):
        fam = FakeDB.query_run_handoff_info(self, RUN)
        if run_id == RUN:
            return fam
        if run_id == CHILD:
            return {"run": fam["children"][0], "children": [], "requests": fam["requests"][1:]}
        return None


def test_child_run_handoffs_show_the_session_of_its_parent(monkeypatch, projects):
    d = _client(monkeypatch, ChildDB(), projects).get(f"/api/runs/{CHILD}/handoffs").json()
    assert d["transcript"] is True and d["report"]["report"]["handoffs"]
    assert d["run_id"] == CHILD and d["session_run_id"] == RUN
    assert d["agent_runs"]["a1"]["run_id"] == CHILD
    (note,) = d["notes"]
    assert note["reader_request_id"] == R_REQ


def test_child_run_handoffs_without_parent_transcript_keep_the_reason(monkeypatch, projects):
    d = _client(monkeypatch, ChildDB(session_id=""), projects).get(f"/api/runs/{CHILD}/handoffs").json()
    assert d["transcript"] is False and "subagent run" in d["reason"] and d["run_id"] == CHILD
    assert "session_run_id" not in d

def test_run_handoffs_without_transcript_explains_why(monkeypatch, projects):
    for db, phrase in ((FakeDB(session_id=""), "no Claude Code session id"),
                       (FakeDB(session_id=str(uuid.uuid4())), "transcript not found"),
                       (FakeDB(parent=CHILD), "subagent run")):
        r = _client(monkeypatch, db, projects).get(f"/api/runs/{RUN}/handoffs")
        assert r.status_code == 200
        d = r.json()
        assert d["transcript"] is False and phrase in d["reason"] and d["notes"] == []
        assert [a["run_id"] for a in d["proxy_agents"]] == [RUN, CHILD]
    c = _client(monkeypatch, FakeDB(), projects)
    assert c.get(f"/api/runs/{CHILD}/handoffs").status_code == 404
    assert c.get("/api/runs/nope/handoffs").status_code == 400


def test_fired_validates_and_defaults_to_fired_actions(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/trace/fired?component=log_collapse").status_code == 200
    assert db.fired_args == ("log_collapse", ["applied", "warned", "blocked", "error"])
    c.get("/api/trace/fired?component=forward&action=warned")
    assert db.fired_args == ("forward", ["warned"])
    for q in ("component=bogus", "component=forward&action=nope", "component=forward&since=nope", ""):
        assert c.get(f"/api/trace/fired?{q}").status_code in (400, 422)


def test_overview_and_errors(monkeypatch):
    assert _client(monkeypatch, FakeDB()).get("/api/overview").status_code == 200
    assert _client(monkeypatch, FakeDB()).get("/api/overview?since=nope").status_code == 400
    assert _client(monkeypatch, None).get("/api/overview").status_code == 503
    db = FakeDB()
    db.query_overview = lambda since: (_ for _ in ()).throw(RuntimeError("postgresql://" "u:hunter2@h"))
    r = _client(monkeypatch, db).get("/api/overview?since=2026-01-01T00:00:00Z")
    assert r.status_code == 503 and "hunter2" not in r.text


# ── Controller rulings and Task 6 carry-overs ────────────────────────────────

def test_fired_limit_is_clamped_and_errors_are_fixed(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/trace/fired?component=forward&limit=5").status_code == 200 and db.fired_limit == 5
    for q in ("limit=0", "limit=1001", "limit=x"):
        assert c.get(f"/api/trace/fired?component=forward&{q}").status_code == 422
    db.query_fired = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("postgresql://" "u:hunter2@h"))
    r = c.get("/api/trace/fired?component=forward")
    assert r.status_code == 503 and "hunter2" not in r.text
    assert _client(monkeypatch, None).get("/api/trace/fired?component=forward").status_code == 503


def test_overview_cache_is_keyed_by_window(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    for _ in range(3):  # the default window, asked repeatedly: one query
        assert c.get("/api/overview").status_code == 200
    assert len(db.overview_calls) == 1
    since = (datetime.now(UTC) - timedelta(hours=24, seconds=30)).isoformat()
    c.get("/api/overview", params={"since": since})  # same 24 h window, a little later
    assert len(db.overview_calls) == 1
    week = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    c.get("/api/overview", params={"since": week})
    assert len(db.overview_calls) == 2


def test_ttl_cache_drops_expired_entries(monkeypatch):
    from context_compiler.dashboard import server
    clock = [1000.0]
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])
    db = FakeDB()
    c = _client(monkeypatch, db)
    cache = c.app.state.ttl_cache
    # /api/overview is cached by the core read cache (app.state.read_cache) since C2; the TTL cache that drops expired
    # entries on each store still serves the sibling reads, e.g. /api/path-split, so the drop rule is checked there.
    for days in range(1, 6):
        c.get("/api/path-split", params={"since": (datetime.now(UTC) - timedelta(days=days)).isoformat()})
    assert len([k for k in cache if k.startswith("path-split:")]) == 5
    clock[0] += 3600
    c.get("/api/path-split")  # stores a fresh entry and drops the five expired ones
    assert len(cache) == 1 and len(db.path_split_calls) == 6


def test_run_handoffs_unexpected_error_is_a_fixed_503(monkeypatch, projects):
    from context_compiler.dashboard import server

    def boom(info, db):
        raise RuntimeError("postgresql://" "u:hunter2@h")

    monkeypatch.setattr(server, "_run_handoffs_payload", boom)
    r = _client(monkeypatch, FakeDB(), projects).get(f"/api/runs/{RUN}/handoffs")
    assert r.status_code == 503 and "hunter2" not in r.text
    db = FakeDB()
    db.query_run_handoff_info = lambda rid: (_ for _ in ()).throw(RuntimeError("postgresql://" "u:hunter2@h"))
    r = _client(monkeypatch, db, projects).get(f"/api/runs/{RUN}/handoffs")
    assert r.status_code == 503 and "hunter2" not in r.text


def test_run_handoffs_read_only_never_stores_cwd(monkeypatch, projects):
    db = FakeDB()
    db.read_only = True
    d = _client(monkeypatch, db, projects).get(f"/api/runs/{RUN}/handoffs").json()
    assert d["transcript"] is True and db.cwd == []


def test_read_only_dashboard_skips_reaper_and_drift_writes(monkeypatch):
    from context_compiler.dashboard import server
    calls = []
    db = FakeDB()
    db.read_only = True
    db.reap_stale_spans = lambda *a, **k: calls.append("reap") or 0
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    app = server.create_app("")
    names = [getattr(h, "__name__", "") for h in app.router.on_startup]
    assert calls == []
    assert "_periodic_span_reaper" not in names and "_periodic_quality_drift_check" not in names
    db.read_only = False
    app = server.create_app("")
    names = [getattr(h, "__name__", "") for h in app.router.on_startup]
    assert calls == ["reap"] and "_periodic_span_reaper" in names


class _Conn:
    def __init__(self, results):
        self.results, self.sql = list(results), []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, q, params=None):
        self.sql.append((q, params))
        self._cur = self.results.pop(0) if self.results else []
        return self

    def fetchone(self):
        return self._cur[0] if self._cur else None

    def fetchall(self):
        return self._cur

    def commit(self):
        pass

    def rollback(self):
        pass


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        return self.conn


def _bare_db(results):
    from context_compiler.dashboard.server import _DashboardDB
    db = object.__new__(_DashboardDB)
    db.read_only = False
    db._pool = _Pool(_Conn(results))
    return db


def test_run_for_span_only_returns_runs_with_a_row():
    db = _bare_db([[]])
    assert db.run_for_span(str(uuid.uuid4())) is None
    q = db._pool.conn.sql[0][0]
    assert "LEFT JOIN cc_runs r" not in q and "JOIN cc_runs r" in q
    assert "COALESCE(p.run_id, r.run_id)" in q


def test_overview_spend_uses_the_same_since_window(monkeypatch):
    monkeypatch.setenv("CC_ROLLUP", "0")  # the hourly rollup reads its own statements; this test scripts the raw-row path
    since = datetime.now(UTC) - timedelta(minutes=90)
    db = _bare_db([[(1, 0, 3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)], [(0, 0, 0)]])  # cc_runs counts, request counts (all, errors, untied)
    seen = {}
    db.query_llm_usage = lambda hours=24, span_id=None, since=None: seen.update(hours=hours, since=since) or {
        "totals": {"cost": 2.0, "requests": 3}}
    db.query_trace_graph = lambda s, **k: {"components": [], "actions": [], "requests": 0}
    db.query_runs = lambda *a: []
    o = db.query_overview(since)
    assert seen["since"] == since and o["spend"]["cost"] == 2.0 and o["runs"]["count"] == 1
    # every statement that reads the window binds the one `since` (the facts read's SET LOCAL timeout has no window)
    assert all(p == {"since": since} for q, p in db._pool.conn.sql if not q.startswith("SET LOCAL"))


def test_llm_usage_scope_with_since():
    from context_compiler.dashboard.server import _DashboardDB
    since = datetime.now(UTC)
    scope, where, params = _DashboardDB._llm_usage_scope(24, None, since)
    assert scope == "" and "%(since)s" in where and params["since"] == since


def test_set_run_cwd_only_fills_empty_cwd():
    db = _bare_db([])
    db.set_run_cwd(RUN, "/repo")
    q, params = db._pool.conn.sql[0]
    assert "cwd = ''" in q and params == ("/repo", RUN)
    db = _bare_db([])
    db.read_only = True
    db.set_run_cwd(RUN, "/repo")
    assert db._pool.conn.sql == []


@requires_postgres
def test_overview_and_fired_against_postgres():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    root = str(uuid.uuid4())
    try:
        now = time.time()
        sink.emit_run({"run_id": root, "parent_run_id": None, "tool_use_id": "", "session_id": "", "client": "x",
                       "provider": "y", "title": "overview test", "model": "", "started_at": now - 5,
                       "ended_at": now, "requests": 1, "turns": 1, "input_tokens": 0, "cache_read_tokens": 0,
                       "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "output_tokens": 0,
                       "cost_usd": 1e6, "cache_misses": 0, "miss_cost_usd": 0.0, "warned": 1, "blocked": 0,
                       "errors": 0})
        t = TraceRecorder(agent_id="test-overview")
        t.link(run=RunContext(root, None, "", "", 1, True, True, ""))
        t.step("forward", "warned", "upstream HTTP 529")
        sink.emit_trace_steps(t.rows())
        assert sink.flush(10.0)
        # top runs are ordered by the cost recomputed from cc_llm_usage (not the stored write-time cost_usd), so the
        # run needs a usage row that outweighs every other run in the shared test database
        import psycopg
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as pc:
            for _ in range(10):  # input_tokens is a 32-bit column: ten rows of two billion tokens
                pc.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id,"
                           " request_id, created_at) VALUES ('ag', 'claude-sonnet-5-5', %s, 10, %s, %s, now())",
                           (2_000_000_000, root, str(uuid.uuid4())))
        db = _DashboardDB(POSTGRES_DSN)
        since = datetime.now(UTC) - timedelta(minutes=10)
        o = db.query_overview(since)
        assert o["top_runs"][0]["run_id"] == root and o["safety"]["warned"] >= 1
        assert len(o["graph"]["nodes"]) == len(COMPONENT_IDS)
        f = db.query_fired("forward", ["warned"], since)
        node = next(n for n in o["graph"]["nodes"] if n["id"] == "forward")
        for k in ("ran", "acted", "errors", "state", "top_decisions"):
            assert f["summary"][k] == node[k], k  # the click-through and the graph box are one query
        assert node["acted"] >= 1 and node["ran"] >= 1
        mine = next(r for r in f["requests"] if r["request_id"] == t.request_id)
        assert mine["root_run_id"] == root and any(r["run_id"] == root for r in f["runs"])
        info = db.query_run_handoff_info(root)
        assert info["run"]["run_id"] == root and any(q["request_id"] == t.request_id for q in info["requests"])
    finally:
        sink.close()


@requires_postgres
def test_run_for_span_ignores_spans_whose_run_has_no_row():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    span = str(uuid.uuid4())
    try:
        sink.emit_span({"span_id": span, "agent_id": "t", "environment": "dev", "start_time": time.time(),
                        "is_start": True, "name": "run", "kind": "run", "conversation_id": "c",
                        "run_id": str(uuid.uuid4())})
        assert sink.flush(10.0)
        assert _DashboardDB(POSTGRES_DSN).run_for_span(span) is None
    finally:
        sink.close()


# ── Review fix round 1 ────────────────────────────────────────────────────────

def test_overview_and_fired_clamp_since_to_30_days(monkeypatch):
    db = FakeDB()
    seen = {}
    db.query_fired = lambda component, actions, since, limit=200: seen.update(fired=since) or {
        "requests": [], "runs": [], "unattributed": 0, "truncated": False}
    c = _client(monkeypatch, db)
    floor = datetime.now(UTC) - timedelta(days=30, minutes=1)
    assert c.get("/api/overview?since=1970-01-01T00:00:00Z").status_code == 200
    assert db.overview_calls[-1] >= floor
    r = c.get("/api/trace/fired?component=forward&since=1970-01-01T00:00:00Z")
    assert r.status_code == 200 and seen["fired"] >= floor
    assert datetime.fromisoformat(r.json()["since"]) >= floor
    recent = datetime.now(UTC) - timedelta(hours=2)
    c.get("/api/trace/fired", params={"component": "forward", "since": recent.isoformat()})
    assert seen["fired"] == recent  # inside the window: unchanged


def test_handoff_notes_writer_tie_gives_no_note():
    h = [{"writer": "main", "reader": "a1", "file": "/repo/brief.md",
          "write_time": "2026-01-01T00:00:10.000Z", "read_time": "2026-01-01T00:00:20.000Z"}]
    reqs = [{"request_id": "w1", "run_id": RUN, "turn_seq": 1, "created_at": _t(8)},
            {"request_id": "w2", "run_id": RUN, "turn_seq": 2, "created_at": _t(12)},
            {"request_id": "r1", "run_id": CHILD, "turn_seq": 1, "created_at": _t(21)}]
    assert handoff_notes(h, {"main": RUN, "a1": CHILD}, reqs) == []
    reqs[1]["created_at"] = _t(13)
    assert [n["writer_request_id"] for n in handoff_notes(h, {"main": RUN, "a1": CHILD}, reqs)] == ["w1"]


def test_find_transcript_skips_unreadable_folder_and_is_sorted(monkeypatch, tmp_path):
    from context_compiler.dashboard import server
    root = tmp_path / "projects"
    for name in ("b-proj", "a-proj"):
        (root / name).mkdir(parents=True)
        (root / name / f"{SESSION}.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(server, "_claude_projects_root", lambda: root)
    assert server._find_transcript(SESSION).parent.name == "a-proj"
    real_is_file = Path.is_file

    def is_file(self):
        if self.parent.name == "a-proj":
            raise PermissionError("denied")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert server._find_transcript(SESSION).parent.name == "b-proj"


def test_subagents_dir_must_stay_under_the_projects_root(monkeypatch, tmp_path):
    from context_compiler.dashboard import server
    root, outside = tmp_path / "projects", tmp_path / "outside"
    (root / "p").mkdir(parents=True)
    (outside / "subagents").mkdir(parents=True)
    (outside / "subagents" / "agent-x.meta.json").write_text('{"toolUseId": "toolu_X"}', encoding="utf-8")
    t = root / "p" / f"{SESSION}.jsonl"
    t.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(server, "_claude_projects_root", lambda: root)
    real_resolve = Path.resolve

    def resolve(self, strict=False):  # the session folder is a link that leads outside the root
        if self.name == "subagents" and self.parent.name == SESSION:
            return real_resolve(outside / "subagents")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert server._subagents_dir(t) is None and server._subagent_tool_ids(t) == {}
    monkeypatch.setattr(Path, "resolve", real_resolve)
    (root / "p" / SESSION / "subagents").mkdir(parents=True)
    (root / "p" / SESSION / "subagents" / "agent-y.meta.json").write_text('{"toolUseId": "toolu_Y"}',
                                                                         encoding="utf-8")
    assert server._subagent_tool_ids(t) == {"y": "toolu_Y"}


def test_run_handoffs_reports_truncated_steps(monkeypatch, projects):
    db = FakeDB()
    base = db.query_run_handoff_info
    db.query_run_handoff_info = lambda rid: {**base(rid), "truncated": True} if rid == RUN else None
    assert _client(monkeypatch, db, projects).get(f"/api/runs/{RUN}/handoffs").json()["truncated"] is True
    assert _client(monkeypatch, FakeDB(), projects).get(f"/api/runs/{RUN}/handoffs").json()["truncated"] is False


def test_query_run_handoff_info_sets_truncated_at_the_cap(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "HANDOFF_STEPS_LIMIT", 2)
    fam = [(RUN, None, "", SESSION, "c", "p", "t", "", "", None, None) + (0,) * 18 + ("", "")]
    step = ("aaaaaaaa-0000-4000-8000-00000000000a", RUN, 1, _t(1))
    db = _bare_db([fam, [step, step]])
    assert db.query_run_handoff_info(RUN)["truncated"] is True
    db = _bare_db([fam, [step]])
    assert db.query_run_handoff_info(RUN)["truncated"] is False


def test_ttl_cache_is_locked(monkeypatch):
    import threading
    db = FakeDB()
    c = _client(monkeypatch, db)
    errs = []

    def hit(i):
        try:
            c.get("/api/overview", params={"since": (datetime.now(UTC) - timedelta(days=1 + i % 7)).isoformat()})
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=hit, args=(i,)) for i in range(16)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errs == [] and len(c.app.state.ttl_cache) <= 7


def test_handoff_notes_list_the_newest_read_first():
    reqs = [{"request_id": "w1", "run_id": RUN, "turn_seq": 1, "created_at": _t(2.5)},
            {"request_id": "w2", "run_id": RUN, "turn_seq": 2, "created_at": _t(302.5)},
            {"request_id": "x1", "run_id": CHILD, "turn_seq": 1, "created_at": _t(12.5)},
            {"request_id": "x2", "run_id": CHILD, "turn_seq": 2, "created_at": _t(312.5)}]
    h = [{"writer": "main", "reader": "a1", "file": "/a.md", "write_time": "2026-01-01T00:00:02.000Z",
          "read_time": "2026-01-01T00:00:11.000Z"},
         {"writer": "main", "reader": "a1", "file": "/b.md", "write_time": "2026-01-01T00:05:02.000Z",
          "read_time": "2026-01-01T00:05:11.000Z"}]
    notes = handoff_notes(h, {"main": RUN, "a1": CHILD}, reqs)
    assert [n["file"] for n in notes] == ["/b.md", "/a.md"]


def test_ttl_cache_single_flight_and_key_isolation(monkeypatch):
    """Concurrent misses on one key compute once; another key (another workspace) never sees it; errors are not stored."""
    import threading
    c = _client(monkeypatch, FakeDB())
    cached = c.app.state.cached
    calls, gate = [], threading.Event()

    def slow():
        calls.append(1)
        gate.wait(5)
        return {"ws": "a"}

    out = []
    ts = [threading.Thread(target=lambda: out.append(cached("t:ws_a", 60, slow))) for _ in range(5)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and out == [{"ws": "a"}] * 5
    assert cached("t:ws_b", 60, lambda: {"ws": "b"}) == {"ws": "b"}

    def boom():
        raise RuntimeError("db down")
    with pytest.raises(RuntimeError):
        cached("t:err", 60, boom)
    assert cached("t:err", 60, lambda: "ok") == "ok"
