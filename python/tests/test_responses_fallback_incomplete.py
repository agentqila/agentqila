"""The proxy's fallback `response.incomplete` of a Responses stream (C3 R4 Task 7 ruling M5, RA23): when the stream guard
fails and cannot answer its own abort frames, the proxy ends the stream itself, and the `sequence_number` it writes
continues the numbering the client already saw: 0 with no frame sent, 1 after one frame (sequence_number 0), last + 1
after many."""
from __future__ import annotations

import json
import time

import pytest

import _stream_leak as sl
from test_proxy_guard import proxy  # noqa: F401  (fixture)


class _BrokenGuard:
    """A StreamGuard that releases the frames it is given, then fails: `abort()` raises, so the proxy's own fallback
    ends the stream."""

    def __init__(self, frames):
        self.frames = frames

    def feed(self, payload):
        return self.frames

    def abort(self):
        raise RuntimeError("the guard is gone")


def _frame(n):
    return json.dumps({"type": "response.output_text.delta", "sequence_number": n, "delta": "x"})


def _observer(proxy, guard):
    obs = proxy.StreamObserver(t0=time.monotonic(), responses=True)
    obs._oguard = guard
    return obs


def _fallback(obs):
    out = [json.loads(x) for x in sl.payloads_of(obs._openai_abort())]
    assert len(out) == 1 and out[0]["type"] == "response.incomplete"
    assert out[0]["response"]["incomplete_details"] == {"reason": "content_filter"}
    return out[0]["sequence_number"]


def _feed(proxy, obs, frames):
    obs._oguard.frames = frames
    assert [json.loads(x) for x in sl.payloads_of(obs._responses_guard("{}"))] == [json.loads(f) for f in frames]


def test_with_no_frame_sent_the_fallback_is_number_zero(proxy):  # noqa: F811
    obs = _observer(proxy, _BrokenGuard([]))
    assert obs._responses_guard("{}") == b""  # the guard released nothing
    assert _fallback(obs) == 0


def test_after_one_frame_numbered_zero_the_fallback_is_number_one(proxy):  # noqa: F811
    obs = _observer(proxy, _BrokenGuard([]))
    _feed(proxy, obs, [_frame(0)])
    assert _fallback(obs) == 1


@pytest.mark.parametrize("batches", [[[0, 1, 2]], [[0], [1, 2, 3], [4]], [[0, 1], [], [2, 3, 4, 5, 6]]])
def test_after_many_frames_the_fallback_is_the_last_number_plus_one(proxy, batches):  # noqa: F811
    obs = _observer(proxy, _BrokenGuard([]))
    for batch in batches:
        obs._oguard.frames = [_frame(n) for n in batch]
        obs._responses_guard("{}")
    last = max(n for b in batches for n in b)
    assert _fallback(obs) == last + 1
