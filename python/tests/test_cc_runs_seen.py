"""Record-once across a restart (C3 R3 cache recovery, Task 8): `proxy/cc_runs.py::SeenHistory` delegates to the Rust
`SeenBook`. Its decisions equal the recorded decisions of the Python reference (the `seen` conformance cases), and with
the compile checkpoint the seen pieces are saved with the pins, so the pieces a restarted proxy receives again are
not recorded again. The existing behaviour tests are in `test_history_record_skip.py` (unchanged)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "SeenBook"):
    pytest.skip("core built without the record-once binding", allow_module_level=True)

from context_compiler.checkpoint import Checkpoint  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "proxy"))
from cc_runs import RequestPieces, SeenHistory  # noqa: E402

CASES = sorted((ROOT / "crates/cc-checkpoint/tests/conformance/seen").glob("*.json"))
KEY = "5e" * 32
SYS, U, A1, R1 = ("system", "sys prompt"), ("m0", "fix the tests"), ("m1.0", "running pytest"), ("m2.0", "3 failed")
MARKER = "zq-marker-7f3a"


@pytest.fixture(autouse=True)
def _clean():
    yield
    _core.checkpoint_close(int(time.time()))
    spare = _core.SeenBook("00" * 32)  # leave no record-once book attached for the next test
    spare.attach()
    spare.detach()


def _run(seen, conv, pieces, workspace=""):
    r = seen.begin(conv, pieces, workspace=workspace)
    decisions = []
    for pos, _ in pieces:
        decisions.append(r.is_new(pos))
        r.mark(pos)
    r.commit()
    return decisions


def _open(tmp_path) -> Checkpoint:
    cp = Checkpoint.open(store="file", dir=tmp_path / "ck", key=KEY)
    assert cp.enabled, cp.off_reason
    return cp


def _history(cp) -> SeenHistory:
    return SeenHistory(checkpoint=cp)


# ── the reference's decisions ───────────────────────────────────────────────


@pytest.mark.parametrize("path", CASES, ids=[p.stem for p in CASES])
def test_decisions_equal_the_recorded_python_reference(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    seen = SeenHistory(**case["config"])
    convs = list(dict.fromkeys(r["conv"] for r in case["requests"]))
    for r, want in zip(case["requests"], case["out"]):
        pieces = [tuple(p) for p in r["pieces"]]
        req = seen.begin(r["conv"], pieces)
        before = [req.seen_before(pos) for pos, _ in pieces]
        decisions = []
        for pos, _ in pieces:
            decisions.append(req.is_new(pos))
            if pos in r["remember"]:
                req.remember(pos)
            elif pos not in r["fail"]:
                req.mark(pos)
        if r["commit"]:
            req.commit()
        got = {"seen_before": before, "decisions": decisions, "new": req.new, "resent": req.resent,
               "sizes": {c: seen.size(c) for c in convs}}
        assert got == want


def test_request_pieces_is_the_rust_request():
    r = SeenHistory().begin("c", [SYS])
    assert isinstance(r, RequestPieces) and r.was_sent("system") is False and r.is_new("unknown")


def test_text_that_is_not_valid_utf8_is_keyed_like_any_other():
    seen = SeenHistory()
    odd = ("m0", "half a pair \ud83d here")
    assert _run(seen, "c", [SYS, odd]) == [True, True]
    assert _run(seen, "c", [SYS, odd, A1]) == [False, False, True]


# ── workspaces ───────────────────────────────────────────────────────────────


def test_two_workspaces_with_the_same_conversation_never_share_instances(tmp_path):
    for seen in (SeenHistory(), _history(_open(tmp_path))):
        assert _run(seen, "conv", [SYS, U], workspace="ws_a") == [True, True]
        assert _run(seen, "conv", [SYS, U, A1], workspace="ws_b") == [True, True, True]
        assert _run(seen, "conv", [SYS, U, A1], workspace="ws_a") == [False, False, True]
        seen._book.detach()


# ── across a restart ─────────────────────────────────────────────────────────


def _restart(tmp_path, cp):
    """Close the checkpoint (final flush) and open it again, as a restarted proxy does."""
    assert cp.close(timeout=5)
    return _open(tmp_path)


def test_after_a_restart_resent_pieces_are_not_new(tmp_path):
    cp = _open(tmp_path)
    before = _history(cp)
    assert _run(before, "conv", [SYS, U, A1]) == [True] * 3
    assert _run(before, "conv", [SYS, U, A1, R1]) == [False] * 3 + [True]
    cp = _restart(tmp_path, cp)
    after = _history(cp)
    assert cp.status()["seen_loaded"] >= 1
    r = after.begin("conv", [SYS, U, A1, R1, ("m3.0", "fixed")])
    assert [r.is_new(p) for p in ("system", "m0", "m1.0", "m2.0", "m3.0")] == [False] * 4 + [True]
    assert (r.resent, r.new) == (4, 0)
    after._book.detach()


def test_a_flush_without_close_also_saves_what_was_seen(tmp_path):
    cp = _open(tmp_path)
    h = _history(cp)
    _run(h, "conv", [SYS, U])
    assert cp.flush() and cp.status()["seen_dirty"] == 0
    # A crash right after the flush: the files as they are now, without the final flush of a close.
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    for p in (tmp_path / "ck").glob("*.ccp"):
        (crashed / p.name).write_bytes(p.read_bytes())
    cp.close(timeout=5)
    cp2 = Checkpoint.open(store="file", dir=crashed, key=KEY)
    assert cp2.enabled, cp2.off_reason
    assert _run(_history(cp2), "conv", [SYS, U, A1]) == [False, False, True]


def test_the_store_holds_no_piece_text(tmp_path):
    cp = _open(tmp_path)
    h = _history(cp)
    _run(h, "conv", [SYS, ("m0", MARKER), ("m1", MARKER + " again")])
    assert cp.close(timeout=5)
    blob = b"".join(p.read_bytes() for p in (tmp_path / "ck").iterdir() if p.is_file())
    assert MARKER.encode() not in blob and b"conv" not in blob and b"sys prompt" not in blob


def test_a_corrupt_seen_record_means_the_conversation_is_recorded_again(tmp_path):
    cp = _open(tmp_path)
    h = _history(cp)
    _run(h, "conv", [SYS, U])
    assert cp.close(timeout=5)
    for p in (tmp_path / "ck").iterdir():  # flip every byte that is not framing: records fail their MAC
        if p.suffix == ".ccp":
            data = bytearray(p.read_bytes())
            for i in range(64, len(data)):
                data[i] ^= 0x5A
            p.write_bytes(bytes(data))
    cp2 = _open(tmp_path)
    assert _run(_history(cp2), "conv", [SYS, U]) == [True, True]  # never a skipped record


def test_another_key_restores_nothing(tmp_path):
    cp = _open(tmp_path)
    _run(_history(cp), "conv", [SYS, U])
    assert cp.close(timeout=5)
    cp2 = Checkpoint.open(store="file", dir=tmp_path / "ck", key="77" * 32)
    seen = SeenHistory(checkpoint=cp2 if cp2.enabled else None)
    assert _run(seen, "conv", [SYS, U]) == [True, True]
    seen._book.detach()


def test_disabled_history_with_a_checkpoint_records_everything_and_saves_nothing(tmp_path):
    cp = _open(tmp_path)
    h = SeenHistory(enabled=False, checkpoint=cp)
    _run(h, "conv", [SYS, U])
    assert _run(h, "conv", [SYS, U]) == [True, True]
    assert cp.status()["seen_dirty"] == 0
    h._book.detach()


def test_without_a_checkpoint_nothing_is_saved(tmp_path):
    cp = _open(tmp_path)
    plain = SeenHistory()  # not attached: the proxy with CC_PROXY_CHECKPOINT=0
    _run(plain, "conv", [SYS, U])
    assert cp.status()["seen_conversations"] is None
    cp = _restart(tmp_path, cp)
    assert _run(_history(cp), "conv", [SYS, U]) == [True, True]


def test_the_guards_view_of_the_last_call_is_restored_once(tmp_path):
    """C3 R3 CR17: model and 1-hour flag (ids, no content) ride with what was seen; a restart hands them to the guard."""
    cp = _open(tmp_path)
    h = _history(cp)
    _run(h, "conv", [SYS, U])
    h.note_meta("conv", "", "claude-opus-5-5", True)
    h.note_meta("conv", "", "not a model id!", False)  # refused: the store keeps ids only
    cp = _restart(tmp_path, cp)
    after = _history(cp)
    got = after.take_restored("conv")
    assert got is not None and got[1:] == (True, "claude-opus-5-5") and abs(got[0] - time.time()) < 60
    assert after.take_restored("conv") is None
    assert SeenHistory().take_restored("conv") is None  # no checkpoint: nothing restored
