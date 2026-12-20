"""Proxy hardening Task 11 (plan D8, H10): the durable outbox for mandatory records."""
import os

import pytest

from context_compiler import outbox as ob

DAY = 86_400_000


class Sink:
    def __init__(self):
        self.rows, self.down, self.bad = [], False, set()

    def __call__(self, kind, payload):
        if self.down:
            raise ob.ConnError() from ConnectionRefusedError()
        if payload.get("request_id") in self.bad:
            raise ob.DataError()
        self.rows.append((kind, payload))


def _fill(box, n=3):
    for i in range(n):
        box.append("usage", box.new_key("usage", f"req{i}"), {"request_id": f"req{i}", "input_tokens": i})


def test_down_then_up_writes_each_row_once(tmp_path):
    box, sink = ob.Outbox(tmp_path), Sink()
    _fill(box)
    sink.down = True
    assert box.replay(sink) == 0 and box.status()["outbox_backlog"] == 3
    sink.down = False
    now = ob._now_ms() + DAY  # past any backoff
    assert box.replay(sink, now_ms=now) == 3
    assert sorted(p["request_id"] for _, p in sink.rows) == ["req0", "req1", "req2"]
    assert box.replay(sink, now_ms=now + DAY) == 0  # acked: never again
    st = box.status(now)
    assert (st["outbox_backlog"], st["backlog_age_s"], st["mandatory_quarantined"]) == (0, 0, 0)


def test_backlog_survives_a_restart_and_acked_lines_are_compacted(tmp_path):
    box, sink = ob.Outbox(tmp_path), Sink()
    _fill(box)
    sink.rows.clear()
    box.replay(sink, now_ms=ob._now_ms() + DAY, limit=1)  # one acked, two left
    box.close()
    again = ob.Outbox(tmp_path)  # a restart
    assert again.status()["outbox_backlog"] == 2
    with open(again.path, "rb") as f:
        assert len(f.read().split(b"\n")) - 1 == 2  # compacted to the live lines
    again.replay(sink, now_ms=ob._now_ms() + DAY)
    assert len(sink.rows) == 3


def test_a_torn_tail_is_counted_and_never_glued(tmp_path):
    box = ob.Outbox(tmp_path)
    _fill(box, 1)
    with open(box.path, "ab") as f:
        f.write(b"cc1 deadbeef {\"v\":1,\"ki")  # a crash mid-append
    box.close()
    again = ob.Outbox(tmp_path)
    again.append("usage", again.new_key("usage", "req9"), {"request_id": "req9"})
    sink = Sink()
    again.replay(sink, now_ms=ob._now_ms() + DAY)
    assert sorted(p["request_id"] for _, p in sink.rows) == ["req0", "req9"]


def test_data_errors_quarantine_after_five(tmp_path):
    box, sink = ob.Outbox(tmp_path), Sink()
    _fill(box, 1)
    sink.bad.add("req0")
    now = ob._now_ms()
    for _ in range(6):
        now += DAY
        box.replay(sink, now_ms=now)
    st = box.status(now)
    assert st["mandatory_quarantined"] == 1 and st["outbox_backlog"] == 0 and sink.rows == []


def test_connection_failures_never_quarantine(tmp_path):
    box, sink = ob.Outbox(tmp_path), Sink()
    _fill(box, 1)
    sink.down = True
    now = ob._now_ms()
    for _ in range(20):
        now += DAY
        box.replay(sink, now_ms=now)
    assert box.status(now)["outbox_backlog"] == 1 and box.quarantined == 0


def test_full_outbox_counts_the_drop(tmp_path):
    box = ob.Outbox(tmp_path, max_bytes=600)
    results = [box.append("usage", box.new_key("usage", f"r{i}"), {"request_id": f"r{i}", "pad": "x" * 200})
               for i in range(5)]
    assert results[0] is True and results[-1] is False
    st = box.status()
    assert st["ever_full"] is True and st["full"] is True and box.dropped_full >= 1


def test_keys_are_unique_per_call():
    assert ob.Outbox.key("usage", "abc", "0") == "usage:abc:0"
    assert ob.Outbox.new_key("usage", None) != ob.Outbox.new_key("usage", None)  # no request id: still unique
    assert ob.Outbox.new_key("usage", "abc") != ob.Outbox.new_key("usage", "abc")  # one request, two rows


class OperationalError(Exception):
    """Stands in for psycopg.OperationalError (matched by name)."""


class _Conn:
    def __init__(self, store, fail):
        self.store, self.fail = store, fail

    def __enter__(self):
        if self.fail():
            raise OperationalError("connection refused")
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.store.append((sql, dict(params)))

    def commit(self):
        pass


class _Pool:
    def __init__(self):
        self.store, self.down = [], False

    def connection(self, **kw):
        return _Conn(self.store, lambda: self.down)


def _sink(tmp_path):
    from context_compiler.metrics.postgres import PostgresSink
    s = PostgresSink.__new__(PostgresSink)
    s._pool = _Pool()
    s._usage_timing = s._usage_completion = False
    s._usage_idem = True
    s.outbox = ob.Outbox(tmp_path)
    return s


ROW = {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1,
       "request_id": "req-1"}


def test_sink_puts_a_row_in_the_outbox_when_the_database_is_down_and_replays_it_once(tmp_path):
    s = _sink(tmp_path)
    s._usage_upstream = True
    s._pool.down = True
    s.emit_llm_usage({**ROW, "upstream_id": "chatgpt", "unpriced": True, "secret_text": "never stored"})
    assert s.outbox.status()["outbox_backlog"] == 1 and s._pool.store == []
    s._pool.down = False
    assert s.outbox.replay(open_sink=s.replay_session, now_ms=ob._now_ms() + DAY) == 1
    (sql, params), = s._pool.store
    assert "idem_key" in sql and "ON CONFLICT DO NOTHING" in sql and params["idem_key"].startswith("usage:req-1:")
    assert "secret_text" not in params and set(params) <= PostgresSinkKeys()
    assert params["upstream_id"] == "chatgpt" and params["unpriced"] is True
    assert s.outbox.status()["outbox_backlog"] == 0


def test_sink_raises_a_refused_row_as_before(tmp_path):
    s = _sink(tmp_path)

    def boom(sql, params):
        raise ValueError("bad row")

    s._pool.connection = lambda: type("C", (), {"__enter__": lambda self: self, "__exit__": lambda *a: False,
                                                 "execute": lambda self, q, p: boom(q, p),
                                                 "commit": lambda self: None})()
    with pytest.raises(ValueError):
        s.emit_llm_usage(ROW)
    assert s.outbox.status()["outbox_backlog"] == 0


def test_when_the_database_returns_the_backlog_replays_at_once(tmp_path):
    """After a long outage every record has backed off (up to 60 s); a successful probe makes them due now."""
    box, sink = ob.Outbox(tmp_path), Sink()
    _fill(box)
    sink.down = True
    now = ob._now_ms()
    for _ in range(12):  # many failed passes: the backoff reaches its cap
        box.replay(sink, now_ms=now, probe=lambda: False)
        now += 30_000
    sink.down = False
    assert box.replay(sink, now_ms=now, probe=lambda: True) >= 1
    box.replay(sink, now_ms=now, probe=lambda: True)
    assert box.status(now)["outbox_backlog"] == 0 and len(sink.rows) == 3



def PostgresSinkKeys():
    from context_compiler.metrics.postgres import USAGE_PAYLOAD_KEYS
    return set(USAGE_PAYLOAD_KEYS)


def test_unterminated_last_line_is_terminated_on_open_without_compaction(tmp_path):
    box = ob.Outbox(tmp_path)
    _fill(box, 1)
    box.close()
    with open(box.path, "rb") as f:
        data = f.read()
    with open(box.path, "wb") as f:
        f.write(data.rstrip(b"\n"))  # a complete last line, no newline, no dead lines
    again = ob.Outbox(tmp_path)
    again.append("usage", again.new_key("usage", "req7"), {"request_id": "req7"})
    sink = Sink()
    again.replay(sink, now_ms=ob._now_ms() + DAY)
    assert sorted(p["request_id"] for _, p in sink.rows) == ["req0", "req7"]


def test_a_crash_before_the_compaction_rename_keeps_the_original(tmp_path):
    box = ob.Outbox(tmp_path)
    _fill(box, 2)
    box.close()
    with open(box.path + ".tmp", "wb") as f:
        f.write(b"half a compaction")
    again = ob.Outbox(tmp_path)
    assert not os.path.exists(again.path + ".tmp") and again.status()["outbox_backlog"] == 2


def test_one_process_per_directory(tmp_path):
    box = ob.Outbox(tmp_path)
    with pytest.raises(ob.OutboxLocked):
        ob.Outbox(tmp_path)
    box.close()
    ob.Outbox(tmp_path).close()  # free again


def test_a_schema_error_never_quarantines(tmp_path):
    box = ob.Outbox(tmp_path)
    _fill(box, 1)

    def broken(kind, payload):
        raise ob.ConnError() from RuntimeError("UndefinedColumn")

    now = ob._now_ms()
    for _ in range(8):
        now += DAY
        box.replay(broken, now_ms=now)
    assert box.quarantined == 0 and box.status(now)["outbox_backlog"] == 1


def test_data_vs_schema_errors_are_told_apart():
    from context_compiler.metrics.postgres import _is_data_error

    class IntegrityError(Exception):
        pass

    class CheckViolation(IntegrityError):
        pass

    class UndefinedColumn(Exception):
        pass

    assert _is_data_error(CheckViolation()) and not _is_data_error(UndefinedColumn())


def test_replay_uses_one_connection_per_pass(tmp_path):
    s = _sink(tmp_path)
    opened = []
    real = s._pool.connection

    def counting(**kw):
        opened.append(1)
        return real(**kw)

    s._pool.connection = counting
    for i in range(3):
        s.outbox.append("usage", s.outbox.new_key("usage", f"r{i}"), {**ROW, "request_id": f"r{i}"})
    assert s.outbox.replay(open_sink=s.replay_session, now_ms=ob._now_ms() + DAY) == 3
    assert len(opened) == 1


def test_index_missing_turns_the_dedup_off(tmp_path):
    s = _sink(tmp_path)
    s._usage_idem = False  # the column exists but the unique index does not
    s.emit_llm_usage(ROW)
    (sql, params), = s._pool.store
    assert "idem_key" not in sql and "ON CONFLICT" not in sql


PG = os.environ.get("CC_TEST_PG_DSN")


@pytest.mark.skipif(not PG, reason="needs a throwaway Postgres (CC_TEST_PG_DSN)")
def test_real_database_unique_rows_and_one_replay(tmp_path):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    s = PostgresSink(PG)
    try:
        assert s.wait_idem_index(30) == "valid" and s._usage_idem is True  # built in the background
        run = str(ob.uuid.uuid4())
        base = {**ROW, "run_id": run}
        s.emit_llm_usage({**base, "request_id": None})
        s.emit_llm_usage({**base, "request_id": None})  # no request id x2: two rows
        same, rep = str(ob.uuid.uuid4()), str(ob.uuid.uuid4())
        s.emit_llm_usage({**base, "request_id": same})
        s.emit_llm_usage({**base, "request_id": same})  # same request, two calls: two rows
        row = {**base, "request_id": rep, "idem_key": ob.Outbox.new_key("usage", rep)}
        s.emit_llm_usage(row)
        s.emit_llm_usage(row)  # the SAME row again (a replay after a crash): one row
        with psycopg.connect(PG) as c:
            n = c.execute("SELECT count(*) FROM cc_llm_usage WHERE run_id=%s", (run,)).fetchone()[0]
        assert n == 5
    finally:
        s.close() if hasattr(s, "close") else None
