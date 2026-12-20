"""Second review of the outbox (2026-11-08): malformed records are data errors, disk errors never escape, a failed ack
does not re-insert, the idem index must be valid, decision payloads are content-minimal."""
import json
import os

import pytest

from context_compiler import outbox as ob
from context_compiler.metrics import postgres as pgm

DAY = 86_400_000
PG = os.environ.get("CC_TEST_PG_DSN")


# ── (1) malformed records are DATA errors ──

class _Cur:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.store.extend((sql, dict(r)) for r in rows)


class _Conn:
    def __init__(self):
        self.store = []

    def cursor(self):
        return _Cur(self.store)

    def commit(self):
        pass

    def rollback(self):
        pass


def _session_sink(monkeypatch):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._write_order = pgm._WRITE_ORDER
    s._usage_timing = s._usage_completion = s._usage_idem = False
    conn = _Conn()

    class CM:
        def __enter__(self):
            return conn

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(s, "_replay_connection", lambda: CM(), raising=False)
    return s, conn


GOOD_GUARD = {"run_id": None, "root_run_id": None, "request_id": None, "kind": "loop", "action": "warn",
              "message": "m", "usd": 0.0}


@pytest.mark.parametrize("payload", [
    {"t": "no_such_table", "row": GOOD_GUARD},
    {"t": pgm._GUARD},  # no row
    {"t": pgm._GUARD, "row": {k: v for k, v in GOOD_GUARD.items() if k != "kind"}},  # a missing column
    {"t": pgm._GUARD, "row": {**GOOD_GUARD, "extra": 1}},  # an unknown column
    {"t": pgm._GUARD, "row": {**GOOD_GUARD, "usd": {"not": "a number"}}},  # a value of the wrong type
    {"t": pgm._GUARD, "row": "not a dict"},
])
def test_malformed_audit_records_are_data_errors(monkeypatch, payload):
    s, conn = _session_sink(monkeypatch)
    with s.replay_session() as write:
        with pytest.raises(ob.DataError):
            write("audit", payload)
    assert conn.store == []  # validated before any SQL ran


def test_a_good_audit_record_is_written(monkeypatch):
    s, conn = _session_sink(monkeypatch)
    with s.replay_session() as write:
        write("audit", {"t": pgm._GUARD, "row": GOOD_GUARD})
    assert len(conn.store) == 1


def test_a_non_json_record_quarantines_and_never_blocks_the_queue(tmp_path):
    box = ob.Outbox(tmp_path)
    box.append("usage", box.new_key("usage", "a"), {"request_id": "a"})
    box.append("usage", box.new_key("usage", "b"), {"request_id": "b"})
    seen = []

    def sink(kind, payload):
        if payload["request_id"] == "a":
            raise ob.DataError()  # the head is malformed
        seen.append(payload["request_id"])

    now = ob._now_ms()
    for _ in range(6):
        now += DAY
        box.replay(sink, now_ms=now)
    assert seen == ["b"] and box.quarantined == 1 and box.status(now)["outbox_backlog"] == 0
    box.close()


def test_a_payload_that_is_not_json_is_a_data_error(tmp_path, monkeypatch):
    box = ob.Outbox(tmp_path)
    box.append("usage", box.new_key("usage", "a"), {"request_id": "a"})
    real = json.loads
    monkeypatch.setattr(ob.json, "loads", lambda s, *a, **k: (_ for _ in ()).throw(ValueError("bad json")))
    now = ob._now_ms()
    for _ in range(6):
        now += DAY
        box.replay(lambda k, p: None, now_ms=now)
    monkeypatch.setattr(ob.json, "loads", real)
    assert box.quarantined == 1
    box.close()


# ── (2) disk errors never escape ──

def test_an_append_that_fails_on_disk_is_counted_and_never_glues(tmp_path, monkeypatch):
    box = ob.Outbox(tmp_path)
    box.append("usage", box.new_key("usage", "ok1"), {"request_id": "ok1"})
    real_fsync = os.fsync
    calls = {"n": 0}

    def failing_fsync(fd):
        calls["n"] += 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ob.os, "fsync", failing_fsync)
    assert box.append("usage", box.new_key("usage", "lost"), {"request_id": "lost"}) is False
    monkeypatch.setattr(ob.os, "fsync", real_fsync)
    assert box.status()["append_errors"] == 1
    box.append("usage", box.new_key("usage", "ok2"), {"request_id": "ok2"})
    box.close()
    again = ob.Outbox(tmp_path)
    seen = []
    again.replay(lambda k, p: seen.append(p["request_id"]), now_ms=ob._now_ms() + DAY)
    assert sorted(seen) == ["ok1", "ok2"] and again.corrupt == 0
    again.close()


def test_keep_mandatory_never_raises_on_a_disk_error(tmp_path, monkeypatch):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s.outbox = ob.Outbox(tmp_path)
    monkeypatch.setattr(s.outbox, "_append", lambda lines: (_ for _ in ()).throw(OSError(13, "denied")))
    groups = {k: [] for k, _ in pgm._WRITE_ORDER}
    groups[pgm._GUARD] = [dict(GOOD_GUARD)]
    assert s._keep_mandatory(groups) == 0  # nothing kept, nothing raised
    s.outbox.close()


def test_emit_llm_usage_keeps_the_original_error_when_the_outbox_cannot_write(tmp_path, monkeypatch):
    class OperationalError(Exception):
        pass

    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._usage_timing = s._usage_completion = s._usage_idem = False
    s.outbox = ob.Outbox(tmp_path)
    s.outbox_appended_failed = 0
    monkeypatch.setattr(s, "_insert_usage", lambda row, conn=None: (_ for _ in ()).throw(OperationalError("down")))
    monkeypatch.setattr(s.outbox, "_append", lambda lines: (_ for _ in ()).throw(OSError(28, "full")))
    with pytest.raises(OperationalError):
        s.emit_llm_usage({"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
                          "output_tokens": 1})
    s.outbox.close()


# ── (3) a failed ack does not re-insert ──

def test_a_failed_ack_is_not_replayed_again_this_run(tmp_path, monkeypatch):
    box = ob.Outbox(tmp_path)
    box.append("audit", box.new_key("audit"), {"t": "x"})
    writes = []
    real = box._append

    def no_ack(lines):
        if any(" " in ln and '"kind":"ack"' in ln for ln in lines):
            raise OSError(28, "full")
        return real(lines)

    monkeypatch.setattr(box, "_append", no_ack)
    now = ob._now_ms() + DAY
    for _ in range(3):
        box.replay(lambda k, p: writes.append(p), now_ms=now)
        now += DAY
    assert len(writes) == 1 and box.status(now)["outbox_backlog"] == 0
    box.close()


# ── (4) the idem index must be valid ──

@pytest.mark.skipif(not PG, reason="needs a throwaway Postgres (CC_TEST_PG_DSN)")
def test_an_invalid_idem_index_is_rebuilt():
    import psycopg
    s = pgm.PostgresSink(PG)
    s.wait_idem_index(30)
    with psycopg.connect(PG, autocommit=True) as c:  # simulate a failed concurrent build
        c.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (pgm.USAGE_IDEM_INDEX,))
    assert s._idem_index_exists() is False  # an invalid index never turns the dedup on
    s2 = pgm.PostgresSink(PG)  # the next start drops and rebuilds it in the background
    assert s2.wait_idem_index(30) == "valid" and s2._usage_idem is True
    assert s2._idem_index_exists() is True


@pytest.mark.skipif(not PG, reason="needs a throwaway Postgres (CC_TEST_PG_DSN)")
def test_a_decision_row_replays_into_the_real_table(tmp_path):
    import psycopg
    import uuid
    s = pgm.PostgresSink(PG)
    s.outbox = ob.Outbox(tmp_path)
    rid = str(uuid.uuid4())
    row = {**GOOD_GUARD, "request_id": rid, "message": "loop " + rid}
    s.outbox.append("audit", s.outbox.new_key("audit", rid), {"t": pgm._GUARD, "row": row})
    assert s.outbox.replay(open_sink=s.replay_session, now_ms=ob._now_ms() + DAY) == 1
    with psycopg.connect(PG) as c:
        n = c.execute("SELECT count(*) FROM cc_guard_events WHERE request_id = %s", (rid,)).fetchone()[0]
    assert n == 1
    s.outbox.close()


# ── cheap: content-minimal decision payloads ──

def test_decision_payloads_on_disk_are_content_minimal(tmp_path):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s.outbox = ob.Outbox(tmp_path)
    groups = {k: [] for k, _ in pgm._WRITE_ORDER}
    groups[pgm._GUARD] = [{**GOOD_GUARD, "message": "x" * 500 + " sk-ant-api03-" + "A" * 90}]
    groups[pgm._GUARDRAIL] = [{"packet_id": None, "agent_id": "a", "timestamp": 1.0, "rule_name": "r",
                               "action_taken": "warn", "source_type": "s", "source_name": None,
                               "detail": "the secret text", "run_id": None, "turn_seq": None}]
    groups[pgm._BREAKPOINT] = [{"breakpoint_id": "b", "span_id": None, "packet_id": None, "agent_id": "a",
                                "trigger_type": "t", "trigger_detail": json.dumps({"condition": "text", "n": 3,
                                                                                   "hit": True}),
                                "mode": "dev", "action_taken": "x", "resolution": None, "pause_duration_ms": 1}]
    assert s._keep_mandatory(groups) == 3
    with open(s.outbox.path, encoding="utf-8") as f:
        disk = f.read()
    assert "the secret text" not in disk and "sk-ant-api03" not in disk and "x" * 201 not in disk
    assert '\\"condition\\"' not in disk  # only numeric / boolean breakpoint detail
    s.outbox.close()


# ── re-review minors ──

@pytest.mark.parametrize("payload", [
    {"input_tokens": 1},  # no model: a missing column
    {"model": "m", "input_tokens": {"x": 1}, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1},
    {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1,
     "not_a_column": 1},
    "not a dict",
])
def test_malformed_usage_records_are_data_errors(monkeypatch, payload):
    s, conn = _session_sink(monkeypatch)
    with s.replay_session() as write:
        with pytest.raises(ob.DataError):
            write("usage", payload)
    assert conn.store == []


def test_a_truly_malformed_audit_line_quarantines_end_to_end(tmp_path, monkeypatch):
    s, conn = _session_sink(monkeypatch)
    box = ob.Outbox(tmp_path)
    box.append("audit", box.new_key("audit"), {"t": pgm._GUARD, "row": {"bad": 1}})
    box.append("audit", box.new_key("audit"), {"t": pgm._GUARD, "row": GOOD_GUARD})
    now = ob._now_ms()
    for _ in range(6):
        now += DAY
        box.replay(open_sink=s.replay_session, now_ms=now)
    assert box.quarantined == 1 and len(conn.store) == 1 and box.status(now)["outbox_backlog"] == 0
    box.close()


def test_a_failed_truncate_starts_the_next_append_on_a_new_line(tmp_path, monkeypatch):
    box = ob.Outbox(tmp_path)
    real_fsync, real_trunc = ob.os.fsync, ob.os.truncate
    monkeypatch.setattr(ob.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(28, "full")))
    monkeypatch.setattr(ob.os, "truncate", lambda *a: (_ for _ in ()).throw(OSError(13, "denied")))
    assert box.append("usage", box.new_key("usage", "torn"), {"request_id": "torn"}) is False
    monkeypatch.setattr(ob.os, "fsync", real_fsync)
    monkeypatch.setattr(ob.os, "truncate", real_trunc)
    with open(box.path, "r+b") as f:  # what a partial write would leave: a line without its newline
        data = f.read().rstrip(b"\n")
        f.seek(0)
        f.truncate()
        f.write(data)
    box.append("usage", box.new_key("usage", "ok"), {"request_id": "ok"})
    box.close()
    again = ob.Outbox(tmp_path)
    seen = []
    again.replay(lambda k, p: seen.append(p["request_id"]), now_ms=ob._now_ms() + DAY)
    assert "ok" in seen
    again.close()


def test_idem_state_never_says_valid_while_dedup_is_off():
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s.idem_index_state, s._usage_idem = "valid", False
    assert s.idem_status() == "valid_dedup_off"
    s._usage_idem = True
    assert s.idem_status() == "valid"


def test_a_transient_lookup_failure_is_rechecked_on_the_next_good_ping(monkeypatch):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._usage_idem, s._idem_column, s._idem_recheck_at = False, False, 0.0
    s._dsn = None
    s._pool = type("P", (), {"connection": lambda self, **k: _Ok()})()
    monkeypatch.setattr(s, "_idem_lookup", lambda: (True, True), raising=False)
    assert s.ping() is True
    assert s._usage_idem is True and s.idem_status() == "valid"


class _Ok:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        return self


@pytest.mark.skipif(not PG, reason="needs a throwaway Postgres (CC_TEST_PG_DSN)")
def test_an_already_valid_index_is_not_reported_building():
    s = pgm.PostgresSink(PG)
    s.wait_idem_index(30)
    s2 = pgm.PostgresSink(PG)
    assert s2.idem_index_state == "valid"
