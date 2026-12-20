"""close() delivers the final batch or counts what it could not deliver; it never loses records silently.

Regression for the concurrent-AutoGen live acceptance: batches took 2-5 s under load, the background thread had
already taken the final batch off the queues (so close() saw nothing left) and the process exited mid-request:
records gone, records_dropped / batches_dropped / queues all 0.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded  # noqa: E402
from context_compiler.embedded import Runtime  # noqa: E402

RECORDS = "/api/runtime/records"
BODY = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                   "messages": [{"role": "user", "content": "hello there"}]})
REPLY = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "output_tokens": 20}})


def make(cp, **kw) -> Runtime:
    kw.setdefault("background", False)
    return Runtime(cp.url, cp.token(), "ws_fin", transport=cp, **kw)


def one_call(rt):
    call = rt.begin("/v1/messages", {"content-type": "application/json"}, BODY)
    assert call.reply(200, REPLY)["ok"]
    call.close()


def test_a_slow_control_plane_still_gets_the_final_batch_taken_by_the_background_thread():
    cp = FakeControlPlane()
    cp.broken[RECORDS] = ("slow", 1.5)
    rt = make(cp)
    one_call(rt)
    rt._last_upload -= 60  # the background round is due
    bg = threading.Thread(target=rt.tick)  # takes the batch off the queues, then waits 1.5 s for the answer
    bg.start()
    deadline = time.monotonic() + 5
    while rt.status()["inflight"]["records"] == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rt.status()["queues"] == {"usage": 0, "telemetry": 0, "retry_batches": 0}  # the old close() saw "empty"
    assert rt.status()["inflight"]["records"] > 0
    rt.close()
    bg.join()
    kinds = {r["kind"] for r in cp.records}
    assert {"usage", "decision", "step"} <= kinds
    st = rt.status()
    assert st["records_dropped"] == 0 and st["batches_dropped"] == 0
    assert st["close"]["records_unsent"] == 0 and st["close"]["timed_out"] is False
    assert st["inflight"] == {"records": 0, "batches": 0}


def test_close_with_a_slow_answer_on_its_own_upload_delivers():
    cp = FakeControlPlane()
    cp.broken[RECORDS] = ("slow", 1.0)
    rt = make(cp)
    one_call(rt)
    rt.close()
    assert cp.records and rt.status()["records_dropped"] == 0


def test_a_control_plane_that_never_answers_is_counted_and_close_returns_within_the_bound():
    cp = FakeControlPlane()
    rt = make(cp, close_timeout=0.6)
    one_call(rt)
    queued = sum(1 for _ in list(rt._usage) + list(rt._telemetry)) + 1  # + the outcomes row close() adds
    cp.broken[RECORDS] = ("slow", 30)  # the request just hangs
    started = time.monotonic()
    rt.close()
    took = time.monotonic() - started
    assert took < 2.0, took
    st = rt.status()
    assert st["close"]["timed_out"] is True and st["close"]["timeout_s"] == 0.6
    assert st["close"]["records_unsent"] >= queued - 1 > 0
    assert st["records_dropped"] == st["close"]["records_unsent"]
    assert st["batches_dropped"] >= 1 and st["errors"].get("close_unsent") == 1
    assert cp.records == []


def test_a_control_plane_that_is_down_is_counted_not_lost():
    cp = FakeControlPlane()
    rt = make(cp, close_timeout=0.6)
    one_call(rt)
    cp.down = True
    started = time.monotonic()
    rt.close()
    assert time.monotonic() - started < 2.0
    st = rt.status()
    assert st["close"]["records_unsent"] > 0 and st["records_dropped"] == st["close"]["records_unsent"]
    assert st["batches_dropped"] >= 1


def test_records_queued_after_close_are_counted():
    cp = FakeControlPlane()
    rt = make(cp)
    rt.close()
    held = next(iter(rt._held.values()), None) or rt._bundle(embedded._ACTING.get())
    before = rt.status()["records_dropped"]
    rt._finished(held, (None, "ws_fin"), [{"kind": "exec", "v": 1}, {"kind": "step"}], None, None)
    assert rt.status()["records_dropped"] == before + 2
    assert not rt._usage and not rt._telemetry


def test_close_timeout_setting(monkeypatch):
    cp = FakeControlPlane()
    assert make(cp)._close_timeout == embedded.CLOSE_TIMEOUT_S == 10.0
    assert make(cp, close_timeout=3)._close_timeout == 3.0
    assert make(cp, environ={"CC_RUNTIME_CLOSE_TIMEOUT_S": "7"})._close_timeout == 7.0
    assert make(cp, environ={"CC_RUNTIME_CLOSE_TIMEOUT_S": "junk"})._close_timeout == 10.0
    assert make(cp, close_timeout=0)._close_timeout == 0.5      # clamped
    assert make(cp, close_timeout=9999)._close_timeout == 120.0


def test_concurrent_runtimes_each_deliver_their_final_batch_under_a_slow_control_plane():
    cps = [FakeControlPlane() for _ in range(4)]
    for cp in cps:
        cp.broken[RECORDS] = ("slow", 1.0)
    rts = [make(cp) for cp in cps]
    for rt in rts:
        for _ in range(5):
            one_call(rt)
        rt._last_upload -= 60
    bgs = [threading.Thread(target=rt.tick) for rt in rts]
    for b in bgs:
        b.start()
    time.sleep(0.2)
    closers = [threading.Thread(target=rt.close) for rt in rts]
    for c in closers:
        c.start()
    for t in closers + bgs:
        t.join(20)
    for rt, cp in zip(rts, cps):
        st = rt.status()
        assert st["records_dropped"] == 0 and st["close"]["records_unsent"] == 0, st
        assert sum(1 for r in cp.records if r["kind"] == "usage") == 5
