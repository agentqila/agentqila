"""The live stream (GET /api/events) keyed by workspace (C3 R3 Task 10): members of A receive only A's events, an
unattributed event (no run, an unknown run, a run with no workspace) goes only to org-wide subscribers, a subagent's
events follow its root run's workspace, a member removed from A stops receiving A's events at the next delivery, an
access that cannot be resolved receives nothing, and local mode (or an unscoped subscriber) receives every event.

The stream is read straight off the ASGI app (the test client buffers a whole response, an event stream never ends)."""
from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, STREAM  # noqa: E402
from _dash import make_user  # noqa: E402

REMOTE = {"client": ("203.0.113.7", 50000), "server": ("dash.example", 8741)}


def _scope(method: str, path: str, token: str) -> dict:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", **REMOTE,
            "headers": [(b"host", b"dash.example:8741"), (b"authorization", f"Bearer {token}".encode()),
                        (b"content-type", b"application/json")]}


class Stream:
    """One open GET /api/events, read as the server sends it."""

    def __init__(self, app, token: str):
        self.app, self.token, self.out, self._gone = app, token, asyncio.Queue(), asyncio.Event()
        self.status = None
        self.task = None

    async def open(self) -> "Stream":
        async def receive():
            await self._gone.wait()
            return {"type": "http.disconnect"}

        self.task = asyncio.create_task(self.app(_scope("GET", "/api/events", self.token), receive, self.out.put))
        start = await asyncio.wait_for(self.out.get(), 10)
        self.status = start["status"]
        return self

    async def events(self, wait: float = 0.4) -> list:
        """Every event delivered until `wait` seconds of silence, batches flattened."""
        got: list = []
        while True:
            try:
                msg = await asyncio.wait_for(self.out.get(), wait)
            except asyncio.TimeoutError:
                return got
            body = msg.get("body", b"").decode()
            for chunk in body.split("\n\n"):
                if chunk.startswith("data: "):
                    data = json.loads(chunk[6:])
                    got.extend(data["events"] if data.get("type") == "batch" else [data])

    async def close(self) -> None:
        self._gone.set()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def _push(app, token: str, payload) -> int:
    sent = [{"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}]
    out: list = []

    async def receive():
        return sent.pop(0) if sent else {"type": "http.disconnect"}

    async def send(m):
        out.append(m)

    await app(_scope("POST", "/api/push", token), receive, send)
    return out[0]["status"]


def _ids(events: list) -> list:
    return sorted(e["id"] for e in events)


@pytest.fixture
def w(monkeypatch):
    """ws_a (alice, a2) and ws_b (bob); out is in neither; admin is the org admin. Runs: ra in ws_a (with a subagent
    child), rb in ws_b, rn attributed to no workspace."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_live") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"alice": Role.VIEWER, "a2": Role.VIEWER, "bob": Role.VIEWER, "out": Role.VIEWER, "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws_a = wstore.create_workspace(conn, "Alpha", "", [], None, [users["alice"].name, users["a2"].name], [],
                                           False, "setup")
            ws_b = wstore.create_workspace(conn, "Beta", "", [], None, [users["bob"].name], [], False, "setup")
            runs = {k: str(uuid.uuid4()) for k in ("ra", "rb", "rn", "child")}
            for k in ("ra", "rb", "rn"):
                conn.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s, %s)", (runs[k], k))
            conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title) VALUES (%s, %s, 'child')",
                         (runs["child"], runs["ra"]))
            for k, ws in (("ra", ws_a), ("rb", ws_b)):
                wstore.attribute_run(conn, {"run_id": runs[k], "workspace": ws, "principal": "setup"})
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws_a=ws_a, ws_b=ws_b, runs=runs)


def _ev(i: str, **kw) -> dict:
    return {"id": i, "type": "span_start", **kw}


def _run(coro):
    return asyncio.run(coro)


def test_the_stream_route_has_its_own_class():
    assert ROUTE_SCOPES[("GET", "/api/events")] == STREAM


@requires_postgres
def test_members_receive_only_their_workspace_and_unattributed_goes_to_org_wide_only(w):
    r = w.runs

    async def go():
        s = {n: await Stream(w.app, w.users[n].token).open() for n in ("alice", "a2", "bob", "out", "admin")}
        assert {x.status for x in s.values()} == {200}
        batch = [_ev("a", workspace_id=w.ws_a), _ev("b", workspace_id=w.ws_b), _ev("none"),
                 _ev("run-a", run_id=r["ra"]), _ev("run-b", run_id=r["rb"]), _ev("sub-a", run_id=r["child"]),
                 _ev("unknown-run", run_id=str(uuid.uuid4())), _ev("run-no-ws", run_id=r["rn"]),
                 _ev("bad-ws", workspace_id="nope")]
        assert await _push(w.app, w.users["admin"].token, batch) == 200
        got = {n: _ids(await x.events()) for n, x in s.items()}
        for x in s.values():
            await x.close()
        return got

    got = _run(go())
    assert got["alice"] == got["a2"] == ["a", "run-a", "sub-a"]  # the subagent follows its root run's workspace
    assert got["bob"] == ["b", "run-b"]
    assert got["out"] == []
    # the org admin works in both workspaces and, org-wide over the default org, also sees the unattributed ones;
    # a malformed workspace matches nobody
    assert got["admin"] == sorted(["a", "b", "none", "run-a", "run-b", "sub-a", "unknown-run", "run-no-ws"])


@requires_postgres
def test_a_single_event_is_routed_the_same_way(w):
    async def go():
        s = {n: await Stream(w.app, w.users[n].token).open() for n in ("alice", "bob", "admin")}
        await _push(w.app, w.users["admin"].token, _ev("one", workspace_id=w.ws_a))
        await _push(w.app, w.users["admin"].token, _ev("loose"))
        got = {n: _ids(await x.events()) for n, x in s.items()}
        for x in s.values():
            await x.close()
        return got

    assert _run(go()) == {"alice": ["one"], "bob": [], "admin": ["loose", "one"]}


@requires_postgres
def test_a_member_removed_from_a_stops_receiving_a_at_the_next_delivery(w):
    import psycopg

    async def go():
        al, a2 = await Stream(w.app, w.users["alice"].token).open(), await Stream(w.app, w.users["a2"].token).open()
        await _push(w.app, w.users["admin"].token, _ev("before", workspace_id=w.ws_a))
        before = (_ids(await al.events()), _ids(await a2.events()))
        with psycopg.connect(w.dsn) as conn:
            assert wstore.remove_member(conn, w.ws_a, w.users["alice"].name, "setup")
            conn.commit()
        await _push(w.app, w.users["admin"].token, _ev("after", workspace_id=w.ws_a))
        after = (_ids(await al.events()), _ids(await a2.events()))
        with psycopg.connect(w.dsn) as conn:  # added back: the next delivery reaches her again
            wstore.set_member(conn, w.ws_a, w.users["alice"].name, "user", "setup")
            conn.commit()
        await _push(w.app, w.users["admin"].token, _ev("again", workspace_id=w.ws_a))
        again = _ids(await al.events())
        await al.close()
        await a2.close()
        return before, after, again

    before, after, again = _run(go())
    assert before == (["before"], ["before"])
    assert after == ([], ["after"])
    assert again == ["again"]


@requires_postgres
def test_access_that_cannot_be_resolved_receives_nothing(w):
    import psycopg

    def broken(principal):
        raise RuntimeError("catalog unreadable")

    async def go():
        al = await Stream(w.app, w.users["alice"].token).open()
        await _push(w.app, w.users["admin"].token, _ev("ok", workspace_id=w.ws_a))
        first = _ids(await al.events())
        w.app.state.sse_manager.resolve = broken
        with psycopg.connect(w.dsn) as conn:  # any hierarchy change moves the version: re-resolve, and fail
            wstore.set_member(conn, w.ws_b, w.users["out"].name, "user", "setup")
            conn.commit()
        await _push(w.app, w.users["admin"].token, _ev("blind", workspace_id=w.ws_a))
        await _push(w.app, w.users["admin"].token, _ev("blind2"))
        second = _ids(await al.events())
        await al.close()
        return first, second

    assert _run(go()) == (["ok"], [])


def test_a_scoped_subscriber_with_no_access_gets_nothing_and_unscoped_ones_get_every_event_unchanged():
    mgr = server.SSEManager()
    mgr.version_of = lambda: 1  # the hierarchy has not moved since the subscribers were resolved

    async def go():
        every = mgr.subscribe()
        mine = mgr.subscribe(scoped=True, access={"workspaces": ["ws_a"], "org_wide": False, "version": 1})
        none = mgr.subscribe(scoped=True, access={"workspaces": [], "org_wide": False, "version": 1})
        await mgr.broadcast({"type": "batch", "events": [_ev("a"), _ev("b")]}, ["ws_a", None])
        await mgr.broadcast(_ev("c"), "ws_zzz")
        return ([every.get_nowait() for _ in range(2)], [mine.get_nowait()],
                [mine.empty(), none.empty()])

    (b1, c1), (b2,), empties = _run(go())
    assert b1["events"] == [_ev("a"), _ev("b")] and c1 == _ev("c")
    assert b2 == {"type": "batch", "events": [_ev("a")]} and empties == [True, True]
