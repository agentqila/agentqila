"""Breakpoints through the live proxy request path (fake upstream, scratch Postgres): conditions saved the way the
dashboard saves them are loaded by the proxy's BreakpointLoader, a request fires them, the content-free
cc_breakpoint_events row is written and the dashboard's Debugger endpoint lists it. No breakpoints = today's bytes."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.trace import TraceWriter
from proxy_session import Sink, Upstream, load_proxy, start

pytestmark = requires_postgres
MARKER = "bpmarker7431"
BODY = {"model": "claude-opus-5-5", "max_tokens": 64, "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": f"please look at {MARKER} " + "lorem ipsum " * 30}]}
HDR = {"x-claude-code-session-id": str(uuid.uuid4())}


@pytest.fixture(scope="module")
def proxy():
    return load_proxy("cc_proxy_breakpoints_test")


@pytest.fixture
def world(proxy, monkeypatch):
    from context_compiler.metrics.postgres import PostgresSink, SCHEMA_SQL
    import psycopg
    with scratch_dsn("cc_bp") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.commit()
        pg = PostgresSink(dsn)
        # the proxy's own interceptor (its breakpoint manager wired at import), writing rows to the scratch database
        monkeypatch.setattr(proxy.cc, "_sink", pg)
        s = start(proxy, monkeypatch, TraceWriter(Sink()), cc=proxy.cc)
        proxy.breakpoints.set_conditions([])
        yield proxy, s, dsn, pg
        proxy.breakpoints.set_conditions([])
        s.close()
        pg.close() if hasattr(pg, "close") else None


def _rows(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT trigger_type, trigger_detail, mode, action_taken, resolution, agent_id "
                         "FROM cc_breakpoint_events").fetchall()


def _wait_rows(pg, dsn, n, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        rows = _rows(dsn)
        if len(rows) >= n:
            return rows
        time.sleep(0.1)
    return _rows(dsn)


def _dashboard_save(dsn, conditions):
    """The dashboard's POST /api/breakpoints/configure against the same database."""
    from fastapi.testclient import TestClient
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    app = server.create_app(dsn)
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return app, c, c.post("/api/breakpoints/configure", json={"conditions": conditions})


def test_the_proxy_has_a_manager_wired_to_its_interceptor(proxy):
    assert proxy.cc._breakpoint_manager is proxy.breakpoints
    assert proxy.breakpoints.list_conditions() == []
    assert 0 < proxy.breakpoints._timeout <= 60  # a dev pause is capped


def test_no_breakpoints_leaves_bytes_and_events_alone(world):
    proxy, s, dsn, pg = world
    assert s.post(BODY, headers=HDR)[0] == 200
    baseline = Upstream.bodies[-1]
    proxy.cc._breakpoint_manager, saved = None, proxy.cc._breakpoint_manager  # today's behaviour: no manager at all
    try:
        assert s.post(BODY, headers=HDR)[0] == 200
    finally:
        proxy.cc._breakpoint_manager = saved
    assert Upstream.bodies[-1] == baseline
    time.sleep(0.5)
    assert _rows(dsn) == []


def test_a_configured_prod_breakpoint_fires_is_stored_content_free_and_listed(world):
    from context_compiler.breakpoint_store import BreakpointLoader
    proxy, s, dsn, pg = world
    app, client, r = _dashboard_save(dsn, [{"name": "watch-all", "trigger": "always", "mode": "prod", "action": "log"}])
    assert r.status_code == 200, r.text
    loader = BreakpointLoader(proxy.breakpoints, pg._pool.connection)
    assert loader.refresh_once() and [c.name for c in proxy.breakpoints.list_conditions()] == ["watch-all"]
    assert s.post(BODY, headers=HDR)[0] == 200
    rows = _wait_rows(pg, dsn, 1)
    assert rows and rows[0][0] == "always" and rows[0][2] == "prod" and rows[0][3] == "log"
    assert MARKER not in json.dumps(rows, default=str)  # content-free
    listed = client.get("/api/breakpoints/events").json()
    assert any(e["condition"] == "watch-all" and e["mode"] == "prod" for e in listed)


def test_a_dev_pause_never_holds_a_request_past_its_cap(world):
    proxy, s, dsn, pg = world
    from context_compiler.breakpoint_store import make_manager
    from context_compiler.breakpoints import BreakpointCondition
    mgr = make_manager(0.3)
    mgr.add_condition(BreakpointCondition(name="pause-all", trigger="always", mode="dev", action="pause"))
    proxy.cc._breakpoint_manager, saved = mgr, proxy.cc._breakpoint_manager
    try:
        t0 = time.monotonic()
        assert s.post(BODY, headers=HDR)[0] == 200
        assert time.monotonic() - t0 < 10
    finally:
        proxy.cc._breakpoint_manager = saved
    rows = _wait_rows(pg, dsn, 1)
    assert rows[0][3] == "pause" and rows[0][4] == "resume"
    assert make_manager(9999)._timeout == 60.0


def test_an_unreachable_store_keeps_the_last_conditions_and_fails_open(proxy, caplog):
    from context_compiler.breakpoint_store import BreakpointLoader, make_manager
    from context_compiler.breakpoints import BreakpointCondition
    mgr = make_manager()
    mgr.add_condition(BreakpointCondition(name="keep", trigger="always", mode="prod", action="log"))

    def broken():
        raise ConnectionError("down")
    loader = BreakpointLoader(mgr, broken)
    with caplog.at_level("WARNING"):
        assert loader.refresh_once() is False and loader.refresh_once() is False
    assert [c.name for c in mgr.list_conditions()] == ["keep"]
    assert sum("fail open" in m for m in caplog.messages) == 1  # logged once per error type
    assert BreakpointLoader(make_manager(), broken).refresh_once() is False


def test_bad_conditions_are_refused_and_nothing_is_stored():
    from context_compiler.breakpoint_store import parse_conditions
    for bad in ([{"name": "x", "trigger": "nope"}], [{"name": "x", "evil": 1}], "x", [{"name": ""}],
                [{"name": "a"}, {"name": "a"}], [{"name": "x", "mode": "staging"}]):
        assert parse_conditions(bad)[1]
