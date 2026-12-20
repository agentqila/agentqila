"""What the Overview trend tiles are made of on the write side: the proxy's overhead figure, the debug-hold record and the
sink's two inserts. No database; a failed record never reaches the request."""
import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

from context_compiler.metrics import postgres as pgm

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_trend_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Trace:
    def __init__(self, send=None, held_ms=None):
        self._m = {} if send is None else {"send": send}
        if held_ms is not None:
            self.debug_held_ms = held_ms

    def marks(self):
        return dict(self._m)


def test_overhead_is_arrival_to_forward(proxy):
    assert proxy._proxy_overhead_ms(_Trace(send=12.34)) == 12.3


def test_overhead_leaves_out_the_debug_hold_wait(proxy):
    assert proxy._proxy_overhead_ms(_Trace(send=5012.0, held_ms=5000.0)) == 12.0


def test_overhead_is_none_when_never_forwarded_or_not_above_zero(proxy):
    assert proxy._proxy_overhead_ms(_Trace()) is None  # refused or answered here: nothing was forwarded
    assert proxy._proxy_overhead_ms(_Trace(send=0.0)) is None  # zero is "not recorded", never a healthy 0
    assert proxy._proxy_overhead_ms(_Trace(send=100.0, held_ms=100.0)) is None
    assert proxy._proxy_overhead_ms(object()) is None  # a trace without marks never raises


def test_a_released_hold_is_recorded_off_the_request_thread(proxy, monkeypatch):
    got = []

    class _Sink:
        def emit_debug_hold(self, run_id, held_s, outcome):
            got.append((run_id, held_s, outcome))

    class _Run:
        run_id = "11111111-1111-1111-1111-111111111111"

    monkeypatch.setattr(proxy, "pg_sink", _Sink())
    tr = _Trace(send=1.0)
    proxy._record_debug_hold(tr, _Run(), 2.5, "forward")
    deadline = time.time() + 2
    while not got and time.time() < deadline:
        time.sleep(0.01)
    assert got == [(_Run.run_id, 2.5, "forward")] and tr.debug_held_ms == 2500.0


def test_a_failing_hold_record_never_raises_into_the_request(proxy, monkeypatch):
    class _Boom:
        def __getattr__(self, name):
            raise RuntimeError("down")

    monkeypatch.setattr(proxy, "pg_sink", _Boom())
    proxy._record_debug_hold(_Trace(), None, 1.0, "reject")  # no exception
    monkeypatch.setattr(proxy, "pg_sink", None)
    tr = _Trace()
    proxy._record_debug_hold(tr, None, 1.0, "forward")  # no database: nothing written, the wait is still noted
    assert tr.debug_held_ms == 1000.0


class _Conn:
    def __init__(self, log, fail=False):
        self.log, self.fail = log, fail

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self.fail:
            raise RuntimeError("no table")
        self.log.append((sql, params))

    def commit(self):
        pass


class _Pool:
    def __init__(self, fail=False):
        self.log, self.fail = [], fail

    def connection(self):
        return _Conn(self.log, self.fail)


def _sink(pool, overhead=True):
    s = object.__new__(pgm.PostgresSink)
    s._pool = pool
    s._usage_timing = s._usage_completion = s._usage_upstream = s._usage_idem = False
    s._usage_overhead = overhead
    return s


def test_emit_debug_hold_inserts_one_row_and_never_raises():
    pool = _Pool()
    assert _sink(pool).emit_debug_hold("11111111-1111-1111-1111-111111111111", 3.14159, "forward") is True
    sql, params = pool.log[0]
    assert "INSERT INTO cc_debug_holds" in sql and params == ("11111111-1111-1111-1111-111111111111", 3.142, "forward")
    assert _sink(_Pool(fail=True)).emit_debug_hold(None, 1, "x") is False


def _usage(**kw):
    return {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1, **kw}


def test_usage_row_carries_overhead_only_when_measured_and_the_column_exists():
    pool = _Pool()
    _sink(pool)._insert_usage(_usage(proxy_overhead_ms=7.26))
    sql, params = pool.log[0]
    assert "proxy_overhead_ms" in sql and params["proxy_overhead_ms"] == 7.3
    for bad in (0, 0.0, None, -1, True):
        p = _Pool()
        _sink(p)._insert_usage(_usage(proxy_overhead_ms=bad))
        assert "proxy_overhead_ms" not in p.log[0][0]  # 0 / NULL stay NULL: "not recorded"
    old = _Pool()
    _sink(old, overhead=False)._insert_usage(_usage(proxy_overhead_ms=7.0))  # a database before the column
    assert "proxy_overhead_ms" not in old.log[0][0]


def test_the_outbox_payload_may_carry_the_overhead():
    assert "proxy_overhead_ms" in pgm.USAGE_PAYLOAD_KEYS
    assert ("cc_debug_holds", "ts") in pgm.RETENTION_TABLES
