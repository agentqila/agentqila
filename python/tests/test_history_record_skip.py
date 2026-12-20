"""Resent conversation history is processed as before but not recorded again.

`intercept_value(record=False)` returns the same text and trace record as a recorded call,
without emitting a telemetry packet or content pair. `SeenHistory` (proxy/cc_runs.py) decides,
per conversation, which pieces were already sent in an earlier request.
"""
import sys
from pathlib import Path

from context_compiler import ContextInterceptor

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
from cc_runs import SeenHistory  # noqa: E402

LOG = "\n".join(f'INFO:     worker-{i} - "GET /x HTTP/1.1" 200 OK' for i in range(60))


class RecordingSink:
    def __init__(self):
        self.packets, self.contents = [], []

    def emit(self, packet):
        self.packets.append(packet)

    def emit_content(self, **kw):
        self.contents.append(kw)


def _cc(sink):
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True,
                              guardrails=True, store_content=True, agent_id="t", metrics_sink=sink,
                              context_window=0)


def test_record_false_processes_identically_but_emits_nothing():
    on, off = RecordingSink(), RecordingSink()
    a, b = _cc(on), _cc(off)
    steps_on, steps_off = [], []
    out_on = a.intercept_value(LOG, source="tool", name="Bash", steps=steps_on)
    out_off = b.intercept_value(LOG, source="tool", name="Bash", steps=steps_off, record=False)
    assert str(out_on) == str(out_off) and str(out_on) != LOG
    assert len(on.packets) == 1 and len(on.contents) == 1
    assert off.packets == [] and off.contents == []
    # Timings and whether the result came from the cache (the second call is a hit) are not the processing.
    untimed = lambda r: {k: v for k, v in r.items() if not k.endswith("_ms") and k != "from_cache"}  # noqa: E731
    assert len(steps_off) == 1 and untimed(steps_off[0].r) == untimed(steps_on[0].r)
    assert b._content_store is None or b._content_store.get(steps_off[0].packet_id) is None


def _run(seen, conv, pieces, fail=()):
    """One request: decide every piece, mark it once processed (unless it 'fails'), commit."""
    r = seen.begin(conv, pieces)
    decisions = []
    for pos, _ in pieces:
        decisions.append(r.is_new(pos))
        if pos not in fail:
            r.mark(pos)
    r.commit()
    return decisions, r


SYS, U, A1, R1 = ("system", "sys prompt"), ("m0", "fix the tests"), ("m1.0", "running pytest"), ("m2.0", "3 failed")


def test_seen_history_marks_only_pieces_from_earlier_requests():
    seen = SeenHistory()
    d1, r1 = _run(seen, "conv", [SYS, U])
    assert d1 == [True, True] and (r1.new, r1.resent) == (2, 0)
    d2, r2 = _run(seen, "conv", [SYS, U, A1, R1])
    assert d2 == [False, False, True, True] and (r2.new, r2.resent) == (2, 2)
    d3, _ = _run(seen, "conv", [SYS, U, A1, R1, ("m3", "same text, new position")])
    assert d3 == [False, False, False, False, True]
    other, _ = _run(seen, "other-conv", [SYS, U])  # conversations never share history
    assert other == [True, True]


def test_changed_bytes_at_a_seen_position_are_new():
    seen = SeenHistory()
    _run(seen, "c", [SYS, U, A1, R1])
    d, _ = _run(seen, "c", [SYS, U, ("m1.0", "running pytest -x"), R1, ("m3", "next")])
    assert d == [False, False, True, False, True]


def test_conversations_sharing_a_first_message_but_diverging_are_both_recorded():
    """The proxy's conversation key is a hash of the first message only."""
    seen = SeenHistory()
    a = [SYS, U, A1, R1]
    b = [SYS, U, ("m1.0", "reading the file instead"), ("m2.0", "def test(): ...")]
    assert _run(seen, "c", a)[0] == [True] * 4
    assert _run(seen, "c", b)[0] == [True] * 4          # does not extend a: a new instance
    a2 = a + [("m3.0", "fixed it")]
    assert _run(seen, "c", a2)[0] == [False] * 4 + [True]  # a still continues where it was
    b2 = b + [("m3.0", "now the file is clear")]
    assert _run(seen, "c", b2)[0] == [False] * 4 + [True]


def test_a_shorter_request_with_the_same_first_message_is_its_own_instance():
    """E.g. a side call (title/topic) that sends only the first message."""
    seen = SeenHistory()
    _run(seen, "c", [SYS, U, A1, R1])
    assert _run(seen, "c", [SYS, U])[0] == [True, True]
    assert _run(seen, "c", [SYS, U, A1, R1, ("m3.0", "next")])[0] == [False] * 4 + [True]


def test_a_piece_is_only_marked_seen_after_it_was_processed():
    seen = SeenHistory()
    d1, r1 = _run(seen, "c", [SYS, U, A1], fail={"m1.0"})
    assert (r1.new, r1.resent) == (2, 0)
    d2, _ = _run(seen, "c", [SYS, U, A1, R1])
    assert d2 == [False, False, True, True]  # the failed piece is recorded when resent


def test_seen_history_is_bounded():
    seen = SeenHistory(max_conversations=2, max_pieces=3)
    for conv in ("a", "b", "c"):
        _run(seen, conv, [U])
    assert _run(seen, "a", [U])[0] == [True]  # evicted: least recently used
    _run(seen, "c", [U] + [(f"m{i}", "y") for i in range(1, 6)])
    assert seen.size("c") <= 3


def test_seen_history_disabled_records_everything():
    seen = SeenHistory(enabled=False)
    _run(seen, "c", [SYS, U])
    d, r = _run(seen, "c", [SYS, U])
    assert d == [True, True] and (r.new, r.resent) == (2, 0)
