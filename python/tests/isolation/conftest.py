"""The world for the isolation suite and the `--base-url` option.

    pytest python/tests/isolation                                  # a scratch database, the dashboard in process
    pytest python/tests/isolation --base-url https://lb.example --isolation-dsn postgresql://.../scratch
        # the route checks go through a balancer in front of dashboards that share that database, the users file and
        # the token secret of this process (Task 13); the database is seeded as is (it must be a throwaway one)
    ... --stream-pin x-scale-pin:0                                 # the stream's push and subscribers on one dashboard
"""
from __future__ import annotations

import os

import pytest


def pytest_addoption(parser):
    g = parser.getgroup("isolation")
    g.addoption("--base-url", default=os.environ.get("CC_ISOLATION_BASE_URL", ""),
                help="run the route checks against this dashboard URL (a balancer) instead of in process")
    g.addoption("--isolation-dsn", default=os.environ.get("CC_ISOLATION_DSN", ""),
                help="seed this existing throwaway database instead of creating a scratch one")
    g.addoption("--stream-pin", default=os.environ.get("CC_ISOLATION_STREAM_PIN", ""),
                help="NAME:VALUE header sent with the stream's push and subscriptions (one dashboard behind the "
                     "balancer, e.g. x-scale-pin:0); a missing own event then fails over --base-url too")


def stream_headers(value: str) -> dict:
    """`NAME:VALUE` -> {NAME: VALUE}; empty -> {}."""
    if not value:
        return {}
    name, sep, val = value.partition(":")
    if not sep or not name.strip():
        raise ValueError("--stream-pin takes NAME:VALUE")
    return {name.strip(): val.strip()}


@pytest.fixture(scope="session")
def world(request):
    pytest.importorskip("fastapi")
    from _scratch_pg import POSTGRES_DSN, scratch_dsn
    from . import seed
    base_url = request.config.getoption("--base-url")
    given = request.config.getoption("--isolation-dsn")
    pin = stream_headers(request.config.getoption("--stream-pin"))
    if not given and not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    os.environ.setdefault("CC_DASHBOARD_ALLOWED_HOSTS", "testserver,dash.example,cc.test")
    if given:
        w = seed.build(given, base_url=base_url, stream_headers=pin)
        try:
            yield w
        finally:
            w.close()
        return
    with scratch_dsn("cc_isolation") as dsn:
        w = seed.build(dsn, base_url=base_url, stream_headers=pin)
        try:
            yield w
        finally:
            w.close()
