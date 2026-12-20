"""Sampled shadow runs on a scratch PostgreSQL (never ccdb) with a FAKE provider: off by default, consent, the kill switch, the
sample, and a hard spend cap enforced BEFORE any call (the provider is never called once the cap is reached), settlement,
the audited cap event, concurrent workers sharing one cap, and measured versus estimated recorded."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import psycopg
import pytest
from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import shadow_runs as sr

pytestmark = requires_postgres
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
MODEL = "claude-sonnet-4-5"
ON = {"CC_SHADOW_RUNS": "on", "CC_SHADOW_CONSENT": "on", "CC_SHADOW_SAMPLE_PCT": "100", "CC_SHADOW_CAP_CENTS": "100"}


class Fake:
    """A provider that never touches the network: counts calls and answers a fixed usage."""

    def __init__(self, input_tokens=1000, output_tokens=50, fail=False):
        self.calls, self.usage, self.fail = 0, (input_tokens, output_tokens), fail
        self._lock = threading.Lock()

    def send(self, body):
        with self._lock:
            self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return {"input_tokens": self.usage[0], "output_tokens": self.usage[1]}


@pytest.fixture
def dsn():
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_test_shadow") as d:
        with psycopg.connect(d) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        yield d


def _go(dsn, provider, rid="r1", env=ON, **kw):
    with psycopg.connect(dsn) as conn:
        args = dict(request_id=rid, run_id=None, shadow_model=MODEL, body={"max_tokens": 100}, actual_input_tokens=600,
                    estimated_saved_tokens=400, now=NOW, environ=env)
        args.update(kw)
        return sr.maybe_shadow(conn, "ws_a", provider, **args)


def _q(dsn, sql, args=()):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, args).fetchall()


def test_off_by_default_never_calls_the_provider(dsn):
    p = Fake()
    for env in ({}, {"CC_SHADOW_RUNS": "on"}, {"CC_SHADOW_CONSENT": "on"}):
        assert _go(dsn, p, env={**env, "CC_SHADOW_SAMPLE_PCT": "100"})["state"] == "skipped"
    assert p.calls == 0 and _q(dsn, "SELECT COUNT(*) FROM cc_shadow_runs")[0][0] == 0


def test_kill_switch_stops_the_call_and_is_audited(dsn):
    p = Fake()
    r = _go(dsn, p, env={**ON, "CC_SHADOW_KILL": "on"})
    assert (r["state"], r["code"]) == ("skipped", "kill_switch") and p.calls == 0
    assert _q(dsn, "SELECT code FROM cc_shadow_cap_events") == [("kill_switch",)]


def test_a_sampled_request_is_measured_and_recorded_against_the_estimate(dsn):
    p = Fake(input_tokens=1000, output_tokens=50)
    r = _go(dsn, p, rid="req-1")
    assert r["state"] == "done" and p.calls == 1
    assert r["measured_saved_tokens"] == 400 and r["verdict"] == "agrees"  # 1000 - 600 measured, 400 claimed
    row = _q(dsn, "SELECT actual_input_tokens, shadow_input_tokens, estimated_saved_tokens, measured_saved_tokens, verdict, cost_usd "
                  "FROM cc_shadow_runs WHERE request_id = 'req-1'")[0]
    assert row[:5] == (600, 1000, 400, 400, "agrees") and row[5] > 0
    spend = _q(dsn, "SELECT reserved_usd, settled_usd FROM cc_shadow_spend_day")[0]
    assert spend[0] == pytest.approx(0.0) and spend[1] == pytest.approx(row[5])  # the hold is released, the real cost settled
    # a retry of the same request id records nothing twice
    _go(dsn, p, rid="req-1")
    assert _q(dsn, "SELECT COUNT(*) FROM cc_shadow_runs")[0][0] == 1
    # an estimate that claimed far more than was measured is recorded as overstated
    r2 = _go(dsn, Fake(1000, 10), rid="req-2", estimated_saved_tokens=1500)
    assert r2["verdict"] == "overstated"


def test_the_cap_is_enforced_before_the_call_and_the_provider_is_never_over_called(dsn):
    p = Fake(input_tokens=1000, output_tokens=50)
    env = {**ON, "CC_SHADOW_CAP_CENTS": "1"}  # one cent
    states = [_go(dsn, p, rid=f"c{i}", env=env, body={"max_tokens": 100})["state"] for i in range(30)]
    assert states.count("done") >= 1 and "skipped" in states
    spent = _q(dsn, "SELECT settled_usd + reserved_usd FROM cc_shadow_spend_day")[0][0]
    assert spent <= 0.01 + 1e-9, spent
    assert p.calls == states.count("done")  # every call that was made had room under the cap first
    ev = _q(dsn, "SELECT code, cap_usd FROM cc_shadow_cap_events")
    assert ev == [("workspace_cap", pytest.approx(0.01))]  # one audited row per day and cause


def test_concurrent_workers_cannot_pass_the_cap_together(dsn):
    p = Fake(input_tokens=1000, output_tokens=50)
    env = {**ON, "CC_SHADOW_CAP_CENTS": "2"}
    out = []

    def work(i):
        out.append(_go(dsn, p, rid=f"w{i}", env=env)["state"])
    ts = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    spent = _q(dsn, "SELECT settled_usd + reserved_usd FROM cc_shadow_spend_day")[0][0]
    assert spent <= 0.02 + 1e-9 and p.calls == out.count("done") and out.count("skipped") >= 1


def test_a_failed_provider_call_releases_the_hold_and_never_raises(dsn):
    r = _go(dsn, Fake(fail=True))
    assert r["state"] == "error"
    assert _q(dsn, "SELECT reserved_usd, settled_usd FROM cc_shadow_spend_day")[0] == (0.0, 0.0)
    assert _q(dsn, "SELECT COUNT(*) FROM cc_shadow_runs")[0][0] == 0


def test_an_unpriced_model_is_never_shadowed(dsn):
    p = Fake()
    r = _go(dsn, p, shadow_model="totally-unknown-model-xyz")
    assert (r["state"], r["code"]) == ("skipped", "no_price") and p.calls == 0


def test_the_sample_rate_is_respected(dsn):
    p = Fake()
    env = {**ON, "CC_SHADOW_SAMPLE_PCT": "0"}
    assert _go(dsn, p, env=env)["code"] == "not_sampled" and p.calls == 0
    assert _q(dsn, "SELECT COUNT(*) FROM cc_shadow_cap_events")[0][0] == 0  # not sampled is not a cap event


def test_summary_counts_what_was_measured(dsn):
    _go(dsn, Fake(1000, 10), rid="s1")
    _go(dsn, Fake(1000, 10), rid="s2", estimated_saved_tokens=1500)
    with psycopg.connect(dsn) as conn:
        s = sr.summary(conn, "ws_a", 3650)
    assert s["runs"] == 2 and s["measured_saved_tokens"] == 800 and s["verdicts"] == {"agrees": 1, "overstated": 1}


def test_without_a_shadow_role_binding_in_model_connections_nothing_is_called(dsn):
    p = Fake()
    r = _go(dsn, p, shadow_model=None)
    assert (r["state"], r["code"]) == ("skipped", "no_model_binding") and p.calls == 0
