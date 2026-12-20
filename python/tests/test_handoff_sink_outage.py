"""A down database must not stall a handoff import: the pool wait is short, the import warns and the decision stays
in memory. A malformed record raises a ValueError naming the missing key."""
from __future__ import annotations

import logging
import time

import pytest

from context_compiler.handoff_governance import HandoffGovernance
from context_compiler.metrics.postgres import HANDOFF_POOL_TIMEOUT_S, PostgresSink


class _DownPool:
    """Stands in for a pool whose database is unreachable: every checkout waits out its timeout, then fails."""

    def __init__(self):
        self.timeouts = []

    def connection(self, timeout=None):
        self.timeouts.append(timeout)
        raise TimeoutError("database unreachable")

    def close(self):
        pass


def _sink(pool):
    return PostgresSink("unused", pool=pool)


def test_handoff_methods_pass_a_short_pool_timeout():
    pool = _DownPool()
    sink = _sink(pool)
    rec = {"decision_id": "d", "project": "p", "package_id": "k", "sender": "a", "recipient": "b",
           "verdict": "allow", "verified": True, "policy": {"digest": "x"}, "actor": "o", "action": "clear_blocked",
           "reason": "r"}
    for call in (lambda: sink.emit_handoff_decision(rec), lambda: sink.handoff_records("p"),
                 lambda: sink.emit_handoff_operator_event(rec)):
        with pytest.raises(TimeoutError):
            call()
    assert pool.timeouts == [HANDOFF_POOL_TIMEOUT_S] * 3 and HANDOFF_POOL_TIMEOUT_S <= 2.0


def test_import_with_the_database_down_warns_quickly_and_keeps_the_decision(caplog):
    psycopg_pool = pytest.importorskip("psycopg_pool")
    pool = psycopg_pool.ConnectionPool("host=127.0.0.1 port=1 dbname=x connect_timeout=1", min_size=1, max_size=1,
                                       open=False)
    pool.open(wait=False)
    sink = _sink(pool)
    try:
        # restore is skipped (the sink would be unreadable at construction), so build the governor without it
        gov = HandoffGovernance.ephemeral(deployment="local")
        gov._sink = sink
        pkg = gov.seal("agent-a", ["agent-b"], [{"id": "i1", "source_type": "tool", "source_name": "n",
                                                  "content": "plain text"}])
        caplog.set_level(logging.WARNING, logger="context_compiler.handoff")
        t0 = time.monotonic()
        decision = gov.import_package(pkg, "agent-b")
        elapsed = time.monotonic() - t0
    finally:
        sink.close()
    assert elapsed < 10, elapsed
    assert decision["verdict"] == "allow"
    assert list(gov.records) == [decision["record"]]
    assert any("not stored" in r.getMessage() for r in caplog.records)


def test_a_malformed_record_names_the_missing_key():
    sink = _sink(_DownPool())
    with pytest.raises(ValueError, match="'package_id'"):
        sink.emit_handoff_decision({"decision_id": "d", "project": "p"})
    with pytest.raises(ValueError, match="'digest'"):
        sink.emit_handoff_decision({"decision_id": "d", "project": "p", "package_id": "k", "sender": "a",
                                    "recipient": "b", "verdict": "allow", "verified": True, "policy": {}})
    with pytest.raises(ValueError, match="'actor'"):
        sink.emit_handoff_operator_event({"project": "p"})
