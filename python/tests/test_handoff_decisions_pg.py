"""Decision records are stored in cc_handoff_decisions (scratch Postgres database, never ccdb): one row per decision,
idempotent on decision_id, no content anywhere in a row, and the governor's replay and blocked sets come back after
a restart on the same database."""
from __future__ import annotations

import json

import pytest

from _leak_corpus import CORPUS, TEXT
from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler.handoff_governance import HandoffGovernance

EMAIL = "alice.smith@acme-corp.example"
KEY = bytes(range(32))


def _item(content: str, item_id: str = "i1", **extra) -> dict:
    return {"id": item_id, "source_type": "tool", "source_name": "crm", "content": content, **extra}


@requires_postgres
def test_records_are_stored_once_and_hold_no_content():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance.ephemeral(deployment="local", sink=sink)
            pkg = gov.seal("agent-a", ["agent-b"], [_item(f"Mail {EMAIL} today.")])
            allowed = gov.import_package(pkg, "agent-b")
            replayed = gov.import_package(pkg, "agent-b")
            sink.emit_handoff_decision(allowed["record"])  # a retry of the same record is ignored
            with psycopg.connect(dsn) as conn:
                rows = conn.execute(
                    "SELECT decision_id, project, package_id, sender, recipient, verdict, verified, policy_digest,"
                    " record::text, expires_at FROM cc_handoff_decisions ORDER BY id").fetchall()
        finally:
            sink.close()
    assert [(r[0], r[5]) for r in rows] == [(allowed["record"]["decision_id"], "redact"),
                                            (replayed["record"]["decision_id"], "block")]
    first = rows[0]
    assert first[1:5] == ("local", allowed["record"]["package_id"], "agent-a", "agent-b")
    assert first[6] is True and first[7] == gov.policy["digest"]
    assert first[9] == allowed["record"]["expires_at"]
    assert all(EMAIL not in r[8] and "Mail" not in r[8] for r in rows)


@requires_postgres
def test_a_restart_on_the_same_database_refuses_a_replayed_package(tmp_path):
    from context_compiler.metrics.postgres import PostgresSink

    key_path = tmp_path / "handoff.key"
    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            pkg = gov.seal("agent-a", ["agent-b"], [_item("plain text")])
            first = gov.import_package(pkg, "agent-b")
            assert first["verdict"] == "allow"
            restarted = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            again = restarted.import_package(pkg, "agent-b")
            assert again["verdict"] == "block"
            assert [r["code"] for r in again["record"]["reasons"]] == ["replayed"]
            # decision ids do not repeat across the restart (seq floor = total decisions)
            assert again["record"]["decision_id"] != first["record"]["decision_id"]
        finally:
            sink.close()


@requires_postgres
def test_a_blocked_item_stays_blocked_across_a_restart(tmp_path):
    from context_compiler.metrics.postgres import PostgresSink

    key_path = tmp_path / "handoff.key"
    note = "quarterly numbers"
    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            fin = {**_item(note, "fin"), "restrictions": {"labels": ["finance"]}}  # agent-b holds no finance role
            blocked = gov.import_package(gov.seal("agent-a", ["agent-b"], [fin]), "agent-b")
            assert blocked["verdict"] == "block" and gov.blocked()
            restarted = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            assert restarted.blocked() == gov.blocked()
            # the same content, relabelled and in a fresh package, is still refused
            relabelled = restarted.seal("agent-a", ["agent-b"], [_item(note, "other")])
            second = restarted.import_package(relabelled, "agent-b")
            assert second["verdict"] == "block"
            assert [r["code"] for r in second["record"]["reasons"]] == ["previously_blocked"]
        finally:
            sink.close()


@requires_postgres
def test_clear_blocked_writes_an_audit_row_with_actor_and_reason():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance.ephemeral("p", deployment="local", sink=sink)
            gov.clear_blocked("ops-jane", "false positive on the finance label")
            with psycopg.connect(dsn) as conn:
                rows = conn.execute("SELECT project, actor, action, reason, cleared_entries, record::text"
                                    " FROM cc_handoff_operator_events").fetchall()
        finally:
            sink.close()
    assert len(rows) == 1
    assert rows[0][:5] == ("p", "ops-jane", "clear_blocked", "false positive on the finance label", 0)
    assert json.loads(rows[0][5])["actor"] == "ops-jane"


@requires_postgres
def test_clear_blocked_survives_a_restart_and_the_content_is_allowed_again(tmp_path):
    from context_compiler.metrics.postgres import PostgresSink

    key_path = tmp_path / "handoff.key"
    note = "quarterly numbers"
    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            fin = {**_item(note, "fin"), "restrictions": {"labels": ["finance"]}}
            assert gov.import_package(gov.seal("agent-a", ["agent-b"], [fin]), "agent-b")["verdict"] == "block"
            assert gov.blocked()
            gov.clear_blocked("ops-jane", "reviewed")
            assert gov.blocked() == []
            restarted = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            assert restarted.blocked() == [], "the stored block rows are below the clear watermark"
            again = restarted.import_package(restarted.seal("agent-a", ["agent-b"], [_item(note, "other")]), "agent-b")
            assert again["verdict"] == "allow"
            # a block decided after the clear is above the watermark and does survive the next restart
            fin2 = {**_item("other numbers", "fin2"), "restrictions": {"labels": ["finance"]}}
            assert restarted.import_package(restarted.seal("agent-a", ["agent-b"], [fin2]), "agent-b")["verdict"] == "block"
            third = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink)
            assert third.blocked() == restarted.blocked() and third.blocked()
        finally:
            sink.close()


@requires_postgres
def test_an_expired_non_block_row_is_not_restored_but_still_counts_toward_the_id_floor(tmp_path):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    key_path = tmp_path / "handoff.key"
    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink, clock=lambda: 1000)
            pkg = gov.seal("agent-a", ["agent-b"], [_item("plain text")], ttl_s=10)
            assert gov.import_package(pkg, "agent-b")["verdict"] == "allow"
            records_json, total = sink.handoff_records("p", now=5000)
            assert json.loads(records_json) == [], "the expired allow row is not restored"
            assert total == 1, "but it is counted"
            restarted = HandoffGovernance("p", deployment="local", key_path=key_path, sink=sink, clock=lambda: 5000)
            with psycopg.connect(dsn) as conn:
                stored = {r[0] for r in conn.execute("SELECT decision_id FROM cc_handoff_decisions").fetchall()}
            nxt = restarted.import_package("{", "agent-b")["record"]["decision_id"]
            assert len(stored) == 1 and nxt not in stored
        finally:
            sink.close()


class _BrokenSink:
    def emit_handoff_decision(self, record):
        pass

    def handoff_records(self, project):
        raise ConnectionError("database down")


def test_a_sink_whose_handoff_records_raises_makes_the_governor_refuse_to_start():
    with pytest.raises(RuntimeError, match="handoff state unreadable"):
        HandoffGovernance.ephemeral(sink=_BrokenSink())


@requires_postgres
def test_leak_corpus_never_reaches_a_stored_row():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    with scratch_dsn("cc_handoff") as dsn:
        sink = PostgresSink(dsn)
        try:
            gov = HandoffGovernance.ephemeral("p", deployment="local", sink=sink)
            pkg = gov.seal("agent-a", ["agent-b"], [_item(TEXT)])
            gov.import_package(pkg, "agent-b")
            gov.import_package(pkg, "agent-b")  # replayed
            gov.clear_blocked("ops-jane", f"cleared after {EMAIL.split('@')[0]} reviewed")
            with psycopg.connect(dsn) as conn:
                dumps = [r[0] for r in conn.execute("SELECT t::text FROM cc_handoff_decisions t").fetchall()]
                dumps += [r[0] for r in conn.execute("SELECT t::text FROM cc_handoff_operator_events t").fetchall()]
        finally:
            sink.close()
    assert dumps
    for value in CORPUS:
        assert not any(value in d for d in dumps), value
