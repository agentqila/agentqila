"""C3 R3 scale-out Task 4 (SO10): the runtime control-plane rate limiter over `cc_scale::window` (scope `rt_route`).
Without a pool it counts locally exactly as the Python limiter did (same limits, same Retry-After); `hit_host` keeps
the embedded SDK's rule (the per-credential ceiling first, at most 64 hosts per credential, so rotating host ids only
limits that credential); with a pool two limiters on one database share their counts through the shared tick, so
the 61st call of a 60-per-minute class is refused across the two within the 2 s bound. Postgres tests run on a
scratch database (never ccdb)."""
from __future__ import annotations

import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import runtime_api


# --- local (no pool): today's behaviour --------------------------------------------------------------------------------

def test_local_windows_match_the_python_limiter():
    clock = [120.0]
    lim = runtime_api.RateLimiter({"policy": 2}, clock=lambda: clock[0])
    assert [lim.hit("policy", "t1") for _ in range(2)] == [None, None]
    assert lim.hit("policy", "t1") == 60 and lim.hit("policy", "t2") is None  # per key
    clock[0] = 150.5
    assert lim.hit("policy", "t1") == 29  # floor of the time to the window end
    clock[0] = 179.9
    assert lim.hit("policy", "t1") == 1  # at least 1
    clock[0] = 180.0
    assert lim.hit("policy", "t1") is None  # the next window
    assert lim.hit("unknown_class", "t1") == 60  # a class without a limit refuses (limit 0), as before
    assert lim.status()["mode"] == "local" and lim.sync is None


def test_limits_stay_adjustable_and_keys_are_digests():
    lim = runtime_api.RateLimiter()
    assert lim.limits == runtime_api.RATE_LIMITS
    lim.limits["epoch"] = 1
    assert lim.hit("epoch", "10.0.0.1") is None and lim.hit("epoch", "10.0.0.1") is not None
    import json
    keys = [d["key"] for d in json.loads(lim._book.take_deltas())]
    assert keys and all(k.startswith("epoch:") and "10.0.0.1" not in k and len(k) == len("epoch:") + 32 for k in keys)


def test_hit_host_checks_the_credential_ceiling_first_and_caps_hosts():
    clock = [600.0]
    lim = runtime_api.RateLimiter({"epoch": 2, "epoch_credential": 5}, clock=lambda: clock[0])
    assert [lim.hit_host("epoch", "cred", "h1") for _ in range(3)] == [None, None, 60]  # per host
    assert lim.hit_host("epoch", "cred", "h2") is None  # another host of the credential
    assert lim.hit_host("epoch", "cred", "h3") is None
    # the ceiling: 5 counted for the credential (h1's refusal counted there too), the 6th refuses on any host
    assert lim.hit_host("epoch", "cred", "h4") == 60
    assert lim.hit_host("epoch", "other", "h1") is None  # another credential is not limited
    clock[0] = 660.0
    lim2 = runtime_api.RateLimiter({"epoch": 1, "epoch_credential": 10_000}, clock=lambda: clock[0])
    # a credential rotating host ids keeps at most MAX_HOSTS windows: the book never fills, other credentials pass
    for i in range(500):
        lim2.hit_host("epoch", "rotating", f"h{i}")
    assert lim2.status()["keys"] <= runtime_api.RateLimiter.MAX_HOSTS + 1
    assert lim2.hit_host("epoch", "fresh", "h0") is None


# --- shared through the tick ---------------------------------------------------------------------------------------

@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_rtrate") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            c.commit()
        yield d


def _wait(pred, timeout):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return time.monotonic() - t0
        time.sleep(0.02)
    return None


@requires_postgres
def test_two_limiters_refuse_the_61st_call_across_instances_within_2_s(dsn):
    from psycopg_pool import ConnectionPool
    pa, pb = (ConnectionPool(dsn, min_size=1, max_size=2, open=True) for _ in range(2))
    a = runtime_api.RateLimiter({"policy": 60}, pool=pa, replica_id="dash_a")
    b = runtime_api.RateLimiter({"policy": 60}, pool=pb, replica_id="dash_b")
    try:
        assert _wait(lambda: a.sync.last_sync_at and b.sync.last_sync_at, 5) is not None
        while 60 - time.time() % 60 < 8:  # the calls below stay in one window
            time.sleep(0.2)
        assert all(a.hit("policy", "cred") is None for _ in range(30))
        assert all(b.hit("policy", "cred") is None for _ in range(30))  # b alone: 30 so far, within its view
        # within 2 s each sees the other's 30: the 61st is refused on either instance
        took = _wait(lambda: a.status()["mode"] == "shared" and b.status()["mode"] == "shared"
                     and _view(a) == 60 and _view(b) == 60, 2.0)
        assert took is not None and took <= 2.0, (_view(a), _view(b))
        wa, wb = a.hit("policy", "cred"), b.hit("policy", "cred")
        assert wa is not None and wb is not None and 1 <= wa <= 60 and 1 <= wb <= 60
        assert a.hit("policy", "other") is None  # another credential
    finally:
        a.stop(), b.stop()
        pa.close(), pb.close()


def _view(lim):
    import json
    key = f"policy:{runtime_api._route_key('cred')}"
    return json.loads(lim._book.view(lim.SCOPE, key, 60, time.time()))["count"]

