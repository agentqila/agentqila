"""Proxy hardening Task 12 (plan H10, H11): trace queue overflow is counted as optional; recording health in
/__cc_status."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

from context_compiler import outbox as ob
from context_compiler.trace import TraceRecorder, TraceWriter

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_recording_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Blocked:
    def emit_trace_steps(self, rows):
        pass


def test_trace_queue_overflow_counts_optional_drops():
    w = TraceWriter.__new__(TraceWriter)
    import queue
    import threading
    w._q, w._sink, w._exporter = queue.Queue(maxsize=1), _Blocked(), None
    w.dropped = w.dropped_runs = 0
    w._lock = threading.Lock()
    w.submit(TraceRecorder())
    w.submit(TraceRecorder())  # the queue is full: dropped, never blocking
    assert w.dropped == 1 and w.optional_dropped == 1


def test_recording_section_with_an_outbox(proxy, monkeypatch, tmp_path):
    box = ob.Outbox(tmp_path)
    box.append("usage", box.new_key("usage", "r1"), {"request_id": "r1"})
    monkeypatch.setattr(proxy, "OUTBOX", box)

    class W:
        optional_dropped = 3
    monkeypatch.setattr(proxy, "trace_writer", W())
    rec = proxy._recording_health_status()
    assert rec["outbox"] is True and rec["outbox_backlog"] == 1 and rec["mandatory_quarantined"] == 0
    assert rec["optional_dropped"] >= 3 and isinstance(rec["backlog_age_s"], int)


def test_recording_section_without_an_outbox(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "OUTBOX", None)
    rec = proxy._recording_health_status()
    assert rec["outbox"] is False and rec["outbox_backlog"] == 0


def test_the_content_recording_section_is_unchanged(proxy):
    """The content-storage section keeps its own function (a name clash once replaced it)."""
    assert set(proxy._recording_status()) == {"store_content", "content_protection", "debug_log", "content_withheld_since_start",
                                              "encryption_key_missing", "protection"}


def test_a_second_process_on_the_same_outbox_runs_without_one_and_says_so(proxy, monkeypatch, tmp_path):
    holder = ob.Outbox(tmp_path)  # another process holds the directory
    monkeypatch.setenv("CC_OUTBOX_DIR", str(tmp_path))

    class Sink:
        outbox = None
    monkeypatch.setattr(proxy, "pg_sink", Sink())
    monkeypatch.setattr(proxy, "OUTBOX", None)
    monkeypatch.setattr(proxy, "OUTBOX_LOCKED", False)
    assert proxy._start_outbox() is None
    rec = proxy._recording_health_status()
    assert rec["outbox"] is False and rec["outbox_locked_by_other"] is True and rec["error"] == "locked_by_other"
    holder.close()


def test_the_default_outbox_dir_is_per_replica(proxy, monkeypatch):
    monkeypatch.delenv("CC_OUTBOX_DIR", raising=False)
    monkeypatch.setattr(proxy, "REPLICA_ID", "replica/a b")
    d = proxy._outbox_dir()
    assert d.replace("\\", "/").endswith("outbox/replica_a_b")
