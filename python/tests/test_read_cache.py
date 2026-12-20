"""C2: the dashboard ReadCache. The key and freshness rules are the Rust core's; here: key building and bypass (tenant
isolation), single flight, stale-while-revalidate, errors never cached as success, invalidation, the size bound, and
the audit of the four routes that had no filter in their key."""
from __future__ import annotations

import threading
import time

import pytest

pytest.importorskip("fastapi")
from context_compiler.dashboard import read_cache as rc  # noqa: E402
from context_compiler.dashboard import scope as scope_mod  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def parts(route="/api/overview", **kw):
    base = {"route": route, "query": [["window", "7d"]], "mode": "local", "scope": "all", "workspace": "ws_default",
            "org": "org_default", "permission": "read"}
    base.update(kw)
    return base


def test_a_fresh_entry_is_served_and_expires():
    clk = Clock()
    c = rc.ReadCache(clock=clk)
    n = []
    f = lambda: n.append(1) or len(n)  # noqa: E731
    assert c.get(parts(), 15, f) == 1
    assert c.get(parts(), 15, f) == 1
    clk.t += 16
    assert c.get(parts(), 15, f) == 2


def test_a_key_that_cannot_be_built_bypasses_the_cache():
    c = rc.ReadCache()
    n = []
    f = lambda: n.append(1) or len(n)  # noqa: E731
    assert c.get(None, 15, f) == 1
    assert c.get(None, 15, f) == 2
    for broken in ({"permission": None}, {"org": ""}, {"workspace": None}, {"scope": None}, {"route": "api/x"}):
        assert c.get(parts(**broken), 15, f) > 2 and len(c) == 0, broken
    assert c.stats["bypass"] >= 7


def test_two_workspaces_never_share_an_entry():
    c = rc.ReadCache()
    n = []
    f = lambda: n.append(1) or len(n)  # noqa: E731
    a = parts(mode="shared", scope="workspace", workspace="ws_a", run_set="aaa")
    b = parts(mode="shared", scope="workspace", workspace="ws_b", run_set="aaa")
    d = parts(mode="shared", scope="workspace", workspace="ws_a", run_set="bbb")
    assert [c.get(x, 15, f) for x in (a, b, d, a, b, d)] == [1, 2, 3, 1, 2, 3]
    assert c.get(parts(mode="shared", scope="workspace", workspace="ws_a"), 15, f) == 4  # no run set: bypass
    assert c.get(parts(mode="shared", scope="all"), 15, f) == 5  # scope all in shared mode: bypass


def test_shared_mode_parts_bypass_without_a_resolved_scope_and_for_a_member_on_an_org_route():
    q = {"days": 7}
    assert rc.parts_for("shared", "/api/safety", q, None, org_only=True, scope=None) is None
    member = {"all": False, "workspace": "ws_a", "org_wide": False}
    admin = {"all": False, "workspace": "ws_default", "org_wide": True}
    assert rc.parts_for("shared", "/api/safety", q, None, org_only=True, scope=member) is None
    assert rc.parts_for("shared", "/api/safety", q, None, org_only=True, scope=admin)["scope"] == "org"
    # a workspace read of an org-only route never takes a workspace-scoped key
    f = {"workspace": "ws_a", "namespaces": ["n1"], "org_wide": False}
    assert rc.parts_for("shared", "/api/safety", q, f, org_only=True, scope=member) is None
    p = rc.parts_for("shared", "/api/overview", q, f, scope=member)
    assert p["scope"] == "workspace" and p["run_set"] and p["workspace"] == "ws_a"
    g = dict(f, namespaces=["n2"])
    assert rc.parts_for("shared", "/api/overview", q, g, scope=member)["run_set"] != p["run_set"]
    assert rc.parts_for("local", "/api/overview", q, None, scope={"all": True})["scope"] == "all"
    assert rc.parts_for("local", "/api/overview", q, None, scope=member) is None
    assert rc.parts_for("shared", "/api/not-a-route", q, f, scope=member)["permission"] is None  # -> core bypasses
    c = rc.ReadCache()
    assert c.get(rc.parts_for("shared", "/api/not-a-route", q, f, scope=member), 15, lambda: 1) == 1 and len(c) == 0


def test_the_four_unfiltered_keys_are_admin_only_routes():
    """Audit: safety, lineage, compliance and data-handled had a cache key with no filter. Each is in the ORG scope
    class (shared mode: only an org-wide principal passes the guard), and is cached through org_only, which bypasses
    for anyone else."""
    for r in ("/api/safety", "/api/lineage", "/api/compliance", "/api/data-handled", "/api/trace/graph"):
        assert scope_mod.ROUTE_SCOPES[("GET", r)] == scope_mod.ORG, r
    import inspect
    from context_compiler.dashboard import server
    src = inspect.getsource(server)
    for route in ("/api/safety", "/api/lineage", "/api/compliance"):
        assert f'_rc("{route}", {{}}, 15,' in src and "org_only=True" in src
    assert src.count('_rc("/api/data-handled"') == 2


def test_concurrent_identical_requests_share_one_computation():
    c = rc.ReadCache()
    calls = []
    gate = threading.Event()

    def slow():
        calls.append(1)
        gate.wait(5)
        return {"v": 1}
    out = []
    ts = [threading.Thread(target=lambda: out.append(c.get(parts(), 15, slow))) for _ in range(8)]
    for t in ts:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and len(out) == 8 and all(o == {"v": 1} for o in out)
    assert c.stats["shared"] == 7


def test_a_failure_is_never_cached_as_success_and_by_default_not_at_all():
    clk = Clock()
    c = rc.ReadCache(clock=clk)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("db down")
    with pytest.raises(RuntimeError):
        c.get(parts(), 15, boom)
    with pytest.raises(RuntimeError):  # not remembered: the next call tries again
        c.get(parts(), 15, boom)
    assert len(calls) == 2
    assert c.get(parts(), 15, lambda: "ok") == "ok"  # success is cached as usual
    assert c.get(parts(), 15, boom) == "ok"


def test_an_opt_in_failure_memory_fails_fast_for_a_few_seconds_only():
    clk = Clock()
    c = rc.ReadCache(clock=clk)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("db down")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            c.get(parts(), 15, boom, fail_ttl_s=5)
    assert len(calls) == 1
    clk.t += 6
    with pytest.raises(RuntimeError):
        c.get(parts(), 15, boom, fail_ttl_s=5)
    assert len(calls) == 2


def test_a_failure_reaches_every_waiter_of_the_flight():
    c = rc.ReadCache()
    calls, gate, errs = [], threading.Event(), []

    def boom():
        calls.append(1)
        gate.wait(5)
        raise RuntimeError("x")

    def run():
        try:
            c.get(parts(), 15, boom)
        except RuntimeError as e:
            errs.append(e)
    ts = [threading.Thread(target=run) for _ in range(5)]
    for t in ts:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and len(errs) == 5


def test_the_last_good_value_is_served_while_the_read_fails_but_not_forever():
    clk = Clock()
    c = rc.ReadCache(clock=clk)
    assert c.get(parts(), 15, lambda: "good") == "good"
    clk.t += 20

    def boom():
        raise RuntimeError("x")
    assert c.get(parts(), 15, boom) == "good"  # failed refresh: last good (stale) is served
    clk.t += 700  # older than the stale cap: never served
    with pytest.raises(RuntimeError):
        c.get(parts(), 15, boom)


def test_stale_while_revalidate_serves_the_old_value_and_refreshes_in_the_background():
    clk = Clock()
    c = rc.ReadCache(clock=clk)
    state = {"v": 1}
    assert c.get(parts(), 15, lambda: state["v"], swr_s=30) == 1
    state["v"] = 2
    clk.t += 20  # stale, inside the swr window
    assert c.get(parts(), 15, lambda: state["v"], swr_s=30) == 1
    for _ in range(100):
        if c.get(parts(), 15, lambda: state["v"], swr_s=30) == 2:
            break
        time.sleep(0.02)
    assert c.get(parts(), 15, lambda: 99, swr_s=30) == 2
    clk.t += 100  # past ttl + swr: computed in line
    assert c.get(parts(), 15, lambda: 3, swr_s=30) == 3


def test_invalidate_drops_a_route_and_blocks_a_result_that_started_before_it():
    c = rc.ReadCache()
    c.get(parts("/api/overview"), 15, lambda: 1)
    c.get(parts("/api/series"), 15, lambda: 1)
    assert c.invalidate("/api/overview") == 1 and len(c) == 1
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)
        return "old"
    t = threading.Thread(target=lambda: c.get(parts("/api/runs-x"), 15, slow))
    t.start()
    started.wait(5)
    c.invalidate()  # a write happened while the read ran
    release.set()
    t.join(5)
    assert len(c) == 0  # the pre-write answer was not stored


def test_the_cache_is_bounded():
    c = rc.ReadCache(max_entries=5)
    for i in range(20):
        c.get(parts(query=[["i", str(i)]]), 15, lambda: i)
    assert len(c) == 5


def test_a_write_request_invalidates_through_the_middleware():
    import asyncio
    cache = rc.ReadCache()
    cache.get(parts(), 15, lambda: 1)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    mw = rc.InvalidateOnWrite(app, lambda: cache)

    async def call(method, path, status=200):
        async def a2(scope, receive, send):
            await send({"type": "http.response.start", "status": status, "headers": []})
        m = rc.InvalidateOnWrite(a2, lambda: cache)
        async def send(msg):
            pass
        await m({"type": "http", "method": method, "path": path}, None, send)
    asyncio.run(call("GET", "/api/rules"))
    asyncio.run(call("POST", "/api/push"))  # ingest changes no page
    asyncio.run(call("POST", "/api/rules", status=500))  # a failed write changed nothing
    assert len(cache) == 1
    asyncio.run(call("POST", "/api/rules"))
    assert len(cache) == 0
    assert mw is not None
