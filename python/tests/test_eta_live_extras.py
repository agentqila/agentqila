"""GET /api/eta/live rows carry what one Running now row needs beyond the estimate: the run's own tool in flight (name only,
validated), the model of its newest call (validated), its root run, and whether its parent is inside the caller's run set; in
shared mode a parent outside the run set is redacted from the response. Postgres tests run on a scratch database; the route
tests use the fake database of test_run_eta."""
from __future__ import annotations

import json
import uuid

import pytest

from context_compiler import run_eta
from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _db, dsn  # noqa: E402,F401
from test_running_runs_api import _span, _usage_secs  # noqa: E402
from test_stale_runs_api import _root  # noqa: E402
from test_workspace_scope import ws_world  # noqa: E402,F401
import test_run_eta as T  # noqa: E402

needs_core = pytest.mark.skipif(not run_eta.supported(), reason="the loaded _core has no run-ETA binding")


def _extras(db, ids, f=None):
    try:
        return db.query_eta_live_extras(ids, f)
    finally:
        db._pool.close()


@requires_postgres
def test_tool_model_root_and_visibility_in_local_mode(dsn):  # noqa: F811
    import psycopg
    with psycopg.connect(dsn) as conn:
        parent = _root(conn, title="TOPSECRET")
        child = _root(conn, parent=parent)
        grand = _root(conn, parent=child)
        idle = _root(conn)
        _usage_secs(conn, child, 30, model="old-model")
        _usage_secs(conn, child, 5, model="claude-opus-5-5")
        _span(conn, child, "tool", 1, name="Bash")
        _span(conn, child, "tool", 3, name="Read")                  # older open tool: the newest wins
        _span(conn, idle, "tool", 1, name="rm -rf / <script>")      # hostile name: not shown
        _usage_secs(conn, idle, 5, model="evil model <b>x</b>")     # hostile model name: not shown
        conn.commit()
    d = _extras(_db(dsn), [child, grand, idle])
    assert d["tools"] == {child: "Bash"} and d["models"] == {child: "claude-opus-5-5"}
    assert d["roots"] == {child: parent, grand: parent, idle: idle}, "the true root of a 3-level chain, not the direct parent"
    assert sorted(d["visible"]) == sorted([parent, idle])
    assert "script" not in json.dumps(d) and "TOPSECRET" not in json.dumps(d) and "evil" not in json.dumps(d)


@requires_postgres
def test_a_chain_with_a_missing_middle_parent_has_no_root(dsn):  # noqa: F811
    import psycopg
    with psycopg.connect(dsn) as conn:
        kid = _root(conn, parent=str(uuid.uuid4()))   # parent_run_id not in cc_runs (no FK)
        conn.commit()
    d = _extras(_db(dsn), [kid])
    assert d["roots"] == {} and d["visible"] == []


@requires_postgres
def test_no_ids_is_an_empty_answer_without_a_query(dsn):  # noqa: F811
    assert _extras(_db(dsn), []) == {"tools": {}, "models": {}, "roots": {}, "visible": []}


@requires_postgres
def test_workspace_isolation_hidden_root_and_foreign_runs(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    f = {"workspace": w.ws_fin, "namespaces": [w.fin_ns]}
    with psycopg.connect(w.dsn) as conn:
        mine = _root(conn, parent=w.fin[0])
        alien = _root(conn, parent=w.fin[0])
        foreign_kid = _root(conn, parent=w.sup[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')", (alien, w.ws_sup))
        _span(conn, alien, "tool", 1, name="ALIEN-TOOL")
        _usage_secs(conn, alien, 5, model="alien-model")
        _span(conn, mine, "tool", 1, name="Grep")
        _usage_secs(conn, mine, 5, model="my-model")
        conn.commit()
    d = _extras(_db(w.dsn), [mine, alien, foreign_kid], f)
    assert d["visible"] == [w.fin[0]], "a root outside the run set is not visible"
    assert d["roots"][foreign_kid] == w.sup[0]
    assert d["tools"] == {mine: "Grep"} and d["models"] == {mine: "my-model"}
    assert "ALIEN" not in json.dumps(d) and "alien-model" not in json.dumps(d)


@requires_postgres
def test_extras_timeout_answers_unavailable(dsn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "READ_TIMEOUT_MS", 200)
    db = _db(dsn)
    orig = db._pool.connection

    class Slow:
        def __init__(self, cm):
            self.cm = cm

        def __enter__(self):
            self.conn = self.cm.__enter__()
            real = self.conn.execute
            self.conn.execute = lambda sql, p=None: real("SELECT pg_sleep(3)") if "cc_spans" in str(sql) else real(sql, p)
            return self.conn

        def __exit__(self, *a):
            return self.cm.__exit__(*a)

    db._pool.connection = lambda: Slow(orig())
    try:
        d = db.query_eta_live_extras([str(uuid.uuid4())])
    finally:
        db._pool.close()
    assert d["available"] is False and d["timed_out"] is True and d["tools"] == {} and d["models"] == {} and d["roots"] == {}


class _ExtrasDB(T._DB):
    def __init__(self, extras=None, boom=False, **kw):
        super().__init__(**kw)
        self.extras, self.boom, self.asked = extras or {}, boom, []

    def query_eta_live_extras(self, ids, f=None):
        self.asked.append((list(ids), f))
        if self.boom:
            raise RuntimeError("down")
        return self.extras


def _shared(monkeypatch):
    """Shared mode for the route: a run-set filter is in force (the fake database never evaluates it)."""
    from context_compiler.dashboard import scope
    monkeypatch.setattr(scope, "workspace_filter", lambda: {"workspace": "w1", "namespaces": ["n"], "org_wide": False})


NOPE = {"available": False, "timed_out": True, "tools": {}, "models": {}, "roots": {}, "visible": []}


@needs_core
def test_local_mode_rows_carry_tool_model_root_and_visible_parent(monkeypatch):
    root, child, grand = T._id(), T._id(), T._id()
    live = [T._row(rid=root, origin="human", agent="", dur=200.0, last_ago=12.0),
            T._row(rid=child, parent=root, dur=60.0, last_ago=20.0),
            T._row(rid=grand, parent=child, dur=60.0, last_ago=30.0)]
    extras = {"tools": {child: "Bash"}, "models": {child: "m1", root: "m0"}, "roots": {child: root, grand: root, root: root},
              "visible": [root]}
    db = _ExtrasDB(extras=extras, hist=T._history(), live=live)
    d = T._client(monkeypatch, db).get("/api/eta/live").json()
    by = {r["run_id"]: r for r in d["runs"]}
    assert by[child]["tool_in_flight"] == "Bash" and by[child]["model"] == "m1" and by[child]["parent_visible"] is True
    assert by[child]["root_run_id"] == root and by[grand]["root_run_id"] == root and by[grand]["parent_run_id"] == child
    assert by[root]["tool_in_flight"] is None and by[root]["model"] == "m0"
    assert "parent_visible" not in by[root] and "root_run_id" not in by[root]
    assert by[child]["started_at"] > 0 and "requests" in by[child] and "cost_usd" in by[child]
    assert len(db.asked) == 1


@needs_core
def test_shared_mode_hidden_parent_id_never_reaches_the_response(monkeypatch):
    hidden_root, mid, kid, mine_root, mine_kid = T._id(), T._id(), T._id(), T._id(), T._id()
    live = [T._row(rid=kid, parent=mid, dur=60.0, last_ago=10.0),                # grandchild of a hidden root
            T._row(rid=mine_kid, parent=mine_root, dur=60.0, last_ago=11.0),
            T._row(rid=mine_root, origin="human", agent="", dur=100.0, last_ago=12.0)]
    extras = {"tools": {}, "models": {}, "roots": {kid: hidden_root, mine_kid: mine_root, mine_root: mine_root}, "visible": [mine_root]}
    db = _ExtrasDB(extras=extras, hist=T._history(), live=live)
    _shared(monkeypatch)
    r = T._client(monkeypatch, db).get("/api/eta/live")
    by = {x["run_id"]: x for x in r.json()["runs"]}
    assert hidden_root not in r.text and mid not in r.text, "no hidden id anywhere in the JSON"
    assert by[kid]["parent_visible"] is False and by[kid]["parent_run_id"] == "" and "root_run_id" not in by[kid]
    assert by[kid]["hidden_root"].startswith("h")
    assert by[mine_kid]["parent_visible"] is True and by[mine_kid]["parent_run_id"] == mine_root and by[mine_kid]["root_run_id"] == mine_root


@needs_core
def test_shared_mode_a_broken_chain_is_redacted(monkeypatch):
    mid, kid = T._id(), T._id()
    db = _ExtrasDB(extras={"tools": {}, "models": {}, "roots": {}, "visible": []}, hist=T._history(),
                   live=[T._row(rid=kid, parent=mid, dur=60.0, last_ago=10.0)])
    _shared(monkeypatch)
    r = T._client(monkeypatch, db).get("/api/eta/live")
    assert mid not in r.text and r.json()["runs"][0]["parent_visible"] is False


@needs_core
def test_shared_mode_failed_or_timed_out_extras_still_redact(monkeypatch):
    mid, kid = T._id(), T._id()
    live = [T._row(rid=kid, parent=mid, dur=60.0, last_ago=10.0)]
    for db in (_ExtrasDB(boom=True, hist=T._history(), live=live), _ExtrasDB(extras=NOPE, hist=T._history(), live=live)):
        _shared(monkeypatch)
        r = T._client(monkeypatch, db).get("/api/eta/live")
        row = r.json()["runs"][0]
        assert mid not in r.text, "visibility unknown: the parent id is redacted, never left in"
        assert row["parent_visible"] is False and row["parent_run_id"] == "" and "tool_in_flight" not in row and "model" not in row


@needs_core
def test_local_mode_failed_extras_keep_parents_visible(monkeypatch):
    mid, kid = T._id(), T._id()
    db = _ExtrasDB(boom=True, hist=T._history(), live=[T._row(rid=kid, parent=mid, dur=60.0, last_ago=10.0)])
    row = T._client(monkeypatch, db).get("/api/eta/live").json()["runs"][0]
    assert row["parent_run_id"] == mid and row["parent_visible"] is True and "tool_in_flight" not in row


@needs_core
def test_extras_failure_or_timeout_leaves_the_fields_out_not_empty(monkeypatch):
    live = [T._row(rid=T._id(), dur=100.0, last_ago=10.0)]
    for db in (_ExtrasDB(boom=True, hist=T._history(), live=live), _ExtrasDB(extras=NOPE, hist=T._history(), live=live)):
        r = T._client(monkeypatch, db).get("/api/eta/live")
        assert r.status_code == 200
        row = r.json()["runs"][0]
        assert row["state"] and "tool_in_flight" not in row and "model" not in row, "unknown stays unknown"


@needs_core
def test_a_database_without_the_extras_read_still_answers(monkeypatch):
    rid = T._id()
    db = T._DB(hist=T._history(), live=[T._row(rid=rid, dur=100.0, last_ago=10.0)])
    row = T._client(monkeypatch, db).get("/api/eta/live").json()["runs"][0]
    assert row["run_id"] == rid and "tool_in_flight" not in row


@needs_core
def test_extras_are_read_once_per_cache_window(monkeypatch):
    live = [T._row(rid=T._id(), dur=100.0, last_ago=10.0)]
    db = _ExtrasDB(extras={"tools": {}, "models": {}, "roots": {}, "visible": []}, hist=T._history(), live=live)
    c = T._client(monkeypatch, db)
    c.get("/api/eta/live")
    c.get("/api/eta/live")
    assert len(db.asked) == 1
