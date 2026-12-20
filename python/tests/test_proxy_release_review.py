"""Final review of proxy-hardening (2026-11-08): the Windows connect bound, the idem index build, the schema lock."""
import importlib.util
import os
import socket
import sys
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
        spec = importlib.util.spec_from_file_location("cc_proxy_release_review_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _listener():
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen(4)
    return ls


# ── (1) TCP_MAXRT ──

@pytest.mark.skipif(os.name != "nt", reason="the TCP_MAXRT path is Windows only")
def test_maxrt_is_reset_after_the_connect(proxy, monkeypatch):
    calls = []
    real = socket.socket.setsockopt

    class S(socket.socket):
        def setsockopt(self, *a):
            calls.append(a)
            return real(self, *a)

    monkeypatch.setattr(proxy, "_UPSTREAM_SOCKET", S)
    ls = _listener()
    s = proxy._upstream_create_connection(("127.0.0.1", ls.getsockname()[1]), 10.0)
    try:
        maxrt = [a for a in calls if a[:2] == (socket.IPPROTO_TCP, 5)]
        assert maxrt[0][2] == 10 and maxrt[-1][2] == 0  # bounded for the connect, OS default for the stream
    finally:
        s.close()
        ls.close()


@pytest.mark.skipif(os.name != "nt", reason="the TCP_MAXRT path is Windows only")
def test_an_unsupported_maxrt_falls_back_to_a_timed_connect(proxy, monkeypatch):
    class S(socket.socket):
        def setsockopt(self, level, opt, value):
            if (level, opt) == (socket.IPPROTO_TCP, 5):
                raise OSError(10042, "unsupported option")
            return super().setsockopt(level, opt, value)

    monkeypatch.setattr(proxy, "_UPSTREAM_SOCKET", S)
    ls = _listener()
    s = proxy._upstream_create_connection(("127.0.0.1", ls.getsockname()[1]), 3.0)  # never fails the call
    try:
        assert s.gettimeout() == 3.0
    finally:
        s.close()
        ls.close()


# ── (2) idem index build ──

class _Rec:
    def __init__(self, building_elsewhere=False, valid=None):
        self.sql, self.building, self.valid = [], building_elsewhere, valid

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        q = sql.lower()
        r = self

        class Res:
            def fetchone(self_inner):
                if "pg_stat_progress_create_index" in q:
                    return (1,) if r.building else None
                if "indisvalid" in q:
                    return None if r.valid is None else (r.valid,)
                return None
        return Res()


def _sink(rec):
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._dsn = "host=h dbname=d"
    s._idem_column = True
    s._usage_idem = False
    s._direct = lambda **kw: rec
    return s


def test_the_index_build_has_no_statement_timeout(monkeypatch):
    rec = _Rec(valid=None)
    s = _sink(rec)
    s._ensure_idem_index()
    s.wait_idem_index(5)
    create = [i for i, q in enumerate(rec.sql) if "CREATE UNIQUE INDEX CONCURRENTLY" in q]
    assert create
    before = " ".join(rec.sql[:create[0]]).lower()
    assert "statement_timeout = 0" in before and "lock_timeout = '5s'" in before


def test_an_index_another_replica_is_building_is_not_dropped(monkeypatch):
    rec = _Rec(building_elsewhere=True, valid=False)
    s = _sink(rec)
    s._ensure_idem_index()
    s.wait_idem_index(5)
    assert not any("DROP INDEX" in q for q in rec.sql)
    assert s.idem_index_state == "building_elsewhere" and s._usage_idem is False


# ── (3) schema apply under a lock timeout ──

class LockNotAvailable(Exception):
    pass


class _SchemaPool:
    def __init__(self, fail_times):
        self.fail_times, self.calls, self.sql = fail_times, 0, []

    def connection(self, **kw):
        pool = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                pool.sql.append(sql)
                if sql == pgm.SCHEMA_SQL:
                    pool.calls += 1
                    if pool.calls <= pool.fail_times:
                        raise LockNotAvailable("canceling statement due to lock timeout")
                from types import SimpleNamespace  # the schema step also reads (the version marker): nothing there
                return SimpleNamespace(fetchone=lambda: (None,), fetchall=lambda: [], rowcount=0)

            def commit(self):
                pass
        return C()


def test_schema_apply_retries_a_lock_timeout(monkeypatch):
    monkeypatch.setattr(pgm.time, "sleep", lambda s: None)
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._pool = _SchemaPool(fail_times=2)
    s._ensure_schema()
    assert s.schema_state == "applied" and s._pool.calls == 3
    assert any("lock_timeout = '5s'" in q for q in s._pool.sql)


def test_schema_apply_fails_open_after_the_retries(monkeypatch):
    monkeypatch.setattr(pgm.time, "sleep", lambda s: None)
    s = pgm.PostgresSink.__new__(pgm.PostgresSink)
    s._pool = _SchemaPool(fail_times=99)
    s._ensure_schema()  # never raises: the proxy starts on the columns it already has
    assert s.schema_state == "lock_timeout"


def test_the_status_reports_the_schema_state(proxy, monkeypatch):
    class Sink:
        schema_state = "lock_timeout"
        dropped = 0

        def idem_status(self):
            return "valid"
    monkeypatch.setattr(proxy, "pg_sink", Sink())
    assert proxy._recording_health_status()["schema"] == "lock_timeout"
