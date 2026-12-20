"""Checkpoint faults (C3 R3 cache recovery, Task 10; CR3, CR13): every fault is a cold start, never a failed request
and never a wrong prefix. For each fault: the request succeeds, the affected items are compiled cold (exactly what a
process without a checkpoint sends), a status counter or reason shows the fault, and the next restart recovers again.

One conversation is replayed to request N-1 and saved; request N then differs between a process that never restarted
(`warm`) and a restarted one without the checkpoint (`cold`), so a restored item and a cold one are told apart by
their bytes. Each test starts from a copy of that saved store and breaks it in one way. The Postgres faults (store
down or blocked at load and at flush, the flush queue overflowing, no key in shared mode) run on a scratch database
and are skipped without one."""
from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _checkpoint_bytes import BODY_FIXED, MAGIC, blake3, keyed16, records as _records, rewrite as _rewrite
from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import ContextInterceptor

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_open_file"):
    pytest.skip("core built without the checkpoint binding", allow_module_level=True)

from context_compiler import checkpoint as ckpt  # noqa: E402
from context_compiler.checkpoint import Checkpoint  # noqa: E402

KEY = "ab" * 32
KEY2 = "cd" * 32
N = 8  # request N is the one sent after the restart
CONV = "fault-conv"
WINDOW = 100_000
PY_DIR = Path(__file__).resolve().parents[1]
WORDS = ("proxy compiler request token cache window history stream thread scan prose tool output resend "
         "conversation item level budget pass graph quality floor gate result latency model provider bytes "
         "prompt summary detail profile benchmark eviction policy scope digest entry").split()

def _prose(rnd, lo, hi):
    # The compiler only changes an item it gains tokens on (db07a09eb: no gain is the exact input bytes). Filler
    # openers are a gain from O2 up and none at O1, so the level an item is first met at decides its bytes.
    sentences = [rnd.choice(("In order to ", "Please note that ", "It is important to note that ", "")) +
                 " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(6, 18))) + "."
                 for _ in range(rnd.randint(lo, hi))]
    paras, i = [], 0
    while i < len(sentences):
        k = rnd.randint(2, 5)
        paras.append(" ".join(sentences[i:i + k]))
        i += k
    return "\n\n".join(paras)


def _turns(n: int, seed: int = 11) -> list:
    rnd = random.Random(seed)
    items = [("system", "system_prompt", _prose(rnd, 40, 60)), ("llm_call", "user", _prose(rnd, 12, 25))]
    for _ in range(n):
        items.append(("llm_call", "assistant", _prose(rnd, 2, 7)))
        items.append(("tool", "Bash", "\n".join(f"{i:>5}\t{_prose(rnd, 1, 1)}" for i in range(rnd.randint(30, 90)))))
    return items


def _cc(cp=None) -> ContextInterceptor:
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False,
                              context_window=WINDOW, stable_history=True, checkpoint=cp)


def _request(cc, k: int, conv: str = CONV, workspace: str = "") -> list:
    cc.begin_request(9_000 * k, conversation=conv, workspace=workspace)
    try:
        return [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in _turns(k)]
    finally:
        cc.end_request()


def _now() -> int:
    return int(time.time())


def _close_leftovers() -> None:
    """One Checkpoint per process: a test that failed before its close must not leave a flush thread working on the
    next test's book."""
    from context_compiler import checkpoint as _ck
    for cp in list(_ck._fork_registry._items):
        cp.close(timeout=1)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for var in (ckpt.KEY_ENV, ckpt.KEY_FILE_ENV, ckpt.DIR_ENV, ckpt.DSN_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ckpt, "default_key_path", lambda: tmp_path / "home" / "checkpoint.key")
    _core.checkpoint_close(_now())
    _core.process_cache_clear()
    yield
    _close_leftovers()
    _core.checkpoint_close(_now())
    _core.process_cache_clear()


class Base:
    """The saved conversation: `warm` / `cold` (request N's items with and without a restart) and the stores."""
    warm: list
    cold: list
    closed: Path  # saved by close (compacted: snapshot.ccp)
    crashed: Path  # flushed, then the process died (records in journal.ccp, no compaction)
    pins: int  # pins a full load restores
    compat: str


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Base:
    b = Base()
    root = tmp_path_factory.mktemp("ckpt-base")
    _core.checkpoint_close(_now())
    _core.process_cache_clear()
    cc = _cc()
    for k in range(1, N):
        _request(cc, k)
    b.warm = _request(cc, N)
    _core.process_cache_clear()
    b.cold = _request(_cc(), N)
    assert b.warm != b.cold, "the scenario must change bytes on a restart"
    for name in ("closed", "crashed"):
        _core.process_cache_clear()
        d = root / name
        cp = Checkpoint.open(store="file", dir=d, key=KEY)
        assert cp.enabled, cp.off_reason
        cc = _cc(cp)
        for k in range(1, N):
            _request(cc, k)
        if name == "closed":
            assert cp.close()
        else:
            assert cp.flush()
            assert _core.checkpoint_abandon()  # the process dies: no final flush, no compaction
            cp.close()
        setattr(b, name, d)
    _core.process_cache_clear()
    cp = Checkpoint.open(store="file", dir=root / "probe", key=KEY)
    b.compat = cp.status()["compat"]
    cp.close()
    shutil.rmtree(root / "probe", ignore_errors=True)
    b.pins = _status_after_open(b.closed, root / "count")["loaded_pins"]
    assert b.pins > 0
    _core.process_cache_clear()
    return b


def _status_after_open(src: Path, dst: Path) -> dict:
    shutil.copytree(src, dst)
    cp = Checkpoint.open(store="file", dir=dst, key=KEY)
    st = cp.status()
    cp.close()
    shutil.rmtree(dst, ignore_errors=True)
    return st


def _copy(src: Path, tmp_path: Path, name: str = "ck") -> Path:
    dst = tmp_path / name
    shutil.copytree(src, dst)
    return dst


def _restart(directory: Path, key: str = KEY) -> Checkpoint:
    """A new process: empty result cache, the store opened again."""
    _core.process_cache_clear()
    return Checkpoint.open(store="file", dir=directory, key=key)


def _send(cp) -> tuple:
    cc = _cc(cp)
    return _request(cc, N), dict(cc.checkpoint_outcomes)


def _recovers(directory: Path, sent: list, key: str = KEY) -> None:
    """The next restart restores what the faulty process sent (it was pinned and flushed), with no mismatch."""
    cp = _restart(directory, key)
    assert cp.enabled, cp.off_reason
    got, outcomes = _send(cp)
    assert got == sent
    assert outcomes.get("restored", 0) > 0 and outcomes.get("mismatched", 0) == 0, outcomes
    assert cp.close()


def _assert_cold_or_warm(base: Base, got: list) -> None:
    """Never a wrong prefix: each item is the bytes it was first sent with or today's cold bytes."""
    assert len(got) == len(base.cold)
    bad = [i for i, x in enumerate(got) if x not in (base.warm[i], base.cold[i])]
    assert not bad, bad


def _fault_counters(st: dict) -> int:
    return sum(int(st.get(k) or 0) for k in ("records_corrupt", "records_other_compat", "files_quarantined",
                                             "torn_bytes"))


# ── the Python BLAKE3 and the file format helpers ──────────────────────────────────────────────────────────────


def test_the_python_blake3_matches_the_published_vectors_and_the_store(base, tmp_path):
    assert blake3(b"").hex() == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    assert blake3(b"abc").hex() == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
    for n, want in {1024: "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7",
                    3072: "b98cb0ff3623be03326b373de6b9095218513e64f1ee2edd2525c7ad1e5cffd2"}.items():
        assert blake3(bytes(i % 251 for i in range(n))).hex() == want, n
    # Keyed mode agrees with Rust (one chunk and a two-chunk tree), and with every stored MAC.
    cp = Checkpoint.open(store="memory", key=KEY)
    for conv in ("c", "x" * 500):
        scope = _core.checkpoint_scope("proxy", "w" * 500, conv)
        assert keyed16(bytes.fromhex(KEY), "scope", scope.encode()) == bytes(_core.checkpoint_scope_id(scope))
    cp.close()
    for path in (base.closed / "snapshot.ccp", base.crashed / "journal.ccp"):
        b = path.read_bytes()
        recs = _records(b)
        assert len(recs) >= 2
        for (s, e, *_rest) in recs:
            assert b[e - 16:e] == keyed16(bytes.fromhex(KEY), "mac", b[s + 4:e - 16])
    d = _copy(base.closed, tmp_path)
    assert _rewrite(d / "snapshot.ccp", KEY, lambda f: f) == 0
    assert (d / "snapshot.ccp").read_bytes() == (base.closed / "snapshot.ccp").read_bytes()


def test_baseline_a_saved_store_restores_the_warm_bytes(base, tmp_path):
    for src in (base.closed, base.crashed):
        d = _copy(src, tmp_path, src.name)
        cp = _restart(d)
        st = cp.status()
        assert st["loaded_pins"] == base.pins and _fault_counters(st) == 0, st
        got, outcomes = _send(cp)
        assert got == base.warm and outcomes.get("mismatched", 0) == 0
        cp.close()


# ── keys (CR5) ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_no_key_in_local_mode_creates_one_the_old_store_is_quarantined_cold_then_recovers(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    key_file = tmp_path / "home" / "checkpoint.key"
    assert not key_file.exists()
    _core.process_cache_clear()
    cp = Checkpoint.open(store="file", dir=d)  # no key anywhere: local mode creates one
    assert cp.enabled and key_file.exists()
    st = cp.status()
    assert st["loaded_pins"] == 0 and st["files_quarantined"] >= 1, st  # the old store is not readable: counted
    assert list(d.glob("*.corrupt-*"))
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes.get("restored", 0) == 0
    assert cp.close()
    # The next restart reads the created key: it recovers.
    _core.process_cache_clear()
    cp = Checkpoint.open(store="file", dir=d)
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes.get("restored", 0) > 0 and outcomes.get("mismatched", 0) == 0
    cp.close()


def test_a_rotated_key_quarantines_the_store_cold_then_recovers_under_the_new_key(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    cp = _restart(d, KEY2)
    assert cp.enabled
    st = cp.status()
    assert st["loaded_pins"] == 0 and st["files_quarantined"] >= 1, st
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes.get("restored", 0) == 0
    assert cp.close()
    _recovers(d, got, KEY2)


def test_a_malformed_key_is_off_and_requests_are_todays(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    for bad in ("zz" * 32, "ab" * 31, "not a key"):
        cp = _restart(d, bad)
        assert not cp.enabled and cp.off_reason == "bad_key"
        got, outcomes = _send(cp)
        assert got == base.cold and outcomes == {}
        cp.close()
    assert sorted(p.name for p in d.iterdir()) == sorted(p.name for p in base.closed.iterdir())  # untouched
    _recovers(d, base.warm)


def test_no_key_in_shared_mode_is_off_and_requests_are_todays(base, monkeypatch):
    _core.process_cache_clear()
    cp = Checkpoint.open(store="postgres", dsn="postgresql://nobody@127.0.0.1:1/none")
    assert not cp.enabled and cp.off_reason == "no_key"
    assert cp.status()["off_reason"] == "no_key"
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes == {}
    cp.close()


# ── the directory and its lock ───────────────────────────────────────────────────────────────────────────────────


def test_an_unusable_directory_is_off_cold_then_recovers_once_usable(base, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    cp = _restart(blocker / "ck")
    assert not cp.enabled and cp.off_reason in ("io", "permissions")
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes == {}
    cp.close()
    _recovers(_copy(base.closed, tmp_path), base.warm)


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="POSIX permissions (and not root)")
def test_an_unreadable_directory_is_off_cold_then_recovers(base, tmp_path):
    # The store's own directory cannot be the unreadable one: opening restricts it to its owner (mode 0700), which
    # repairs a chmod 0 on it by design. A parent the owner cannot search is beyond that repair.
    parent = tmp_path / "locked"
    parent.mkdir()
    d = _copy(base.closed, parent)
    os.chmod(parent, 0)
    try:
        try:
            os.listdir(d)
        except OSError:
            pass
        else:  # root-equivalent (CAP_DAC_OVERRIDE, a container, a mounted fs): chmod 0 does not make it unreadable
            pytest.skip("chmod 0 leaves the directory readable here, so it cannot be made unreadable")
        cp = _restart(d)
        assert not cp.enabled and cp.off_reason in ("io", "permissions")
        got, _ = _send(cp)
        assert got == base.cold
        cp.close()
    finally:
        os.chmod(parent, 0o700)
    _recovers(d, base.warm)


_HOLDER = r"""
import sys
from context_compiler.checkpoint import Checkpoint
cp = Checkpoint.open(store="file", dir=sys.argv[1], key=sys.argv[2])
print("held" if cp.enabled else "off:" + cp.off_reason, flush=True)
sys.stdin.read()
cp.close()
"""


def test_a_lock_held_by_another_process_is_off_cold_then_recovers(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    env = {**os.environ, "PYTHONPATH": str(PY_DIR), "PYTHONUTF8": "1"}
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(d), KEY], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, cwd=str(tmp_path), env=env, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        cp = _restart(d)
        assert not cp.enabled and cp.off_reason == "locked"
        assert cp.status()["off_reason"] == "locked"
        got, outcomes = _send(cp)
        assert got == base.cold and outcomes == {}
        cp.close()
    finally:
        holder.stdin.close()
        holder.wait(30)
    _recovers(d, base.warm)  # the holder's close kept the store


# ── torn, corrupt, foreign, old-fingerprint and oversized stores ────────────────────────────────────────────────


@pytest.fixture
def unrestricted(monkeypatch):
    """The sampled sweeps open the store dozens of times: skip making it user-only on each open (one icacls round
    per open on Windows). Every other test opens it as the proxy does."""
    real = _core

    class Core:
        def __getattr__(self, name):
            return getattr(real, name)

        @staticmethod
        def checkpoint_open_file(directory, key_hex, ttl_s, now):
            return real.checkpoint_open_file(directory, key_hex, ttl_s, now, False)
    monkeypatch.setattr(ckpt, "_core", lambda: Core())


def _offsets(size: int, rnd: random.Random) -> list:
    """Every byte of the magic and first record, a random sample of the rest, and the last bytes."""
    head = list(range(0, min(size, 8 + 12 + BODY_FIXED + 9 + 16)))
    rest = list(range(len(head), size))
    return sorted(set(head + rnd.sample(rest, min(len(rest), 24)) + list(range(max(0, size - 6), size))))


@pytest.mark.parametrize("which", ["closed/snapshot.ccp", "closed/journal.ccp", "crashed/journal.ccp"])
def test_every_byte_flipped_in_turn_is_cold_for_the_damaged_records_never_wrong(base, tmp_path, which, unrestricted):
    kind, name = which.split("/")
    src = getattr(base, kind)
    size = (src / name).stat().st_size
    rnd = random.Random(f"flip-{which}")
    offsets = _offsets(size, rnd)
    assert len(offsets) >= min(size, 40)
    for n, off in enumerate(offsets):
        d = _copy(src, tmp_path, f"f{n}")
        raw = bytearray((d / name).read_bytes())
        raw[off] ^= 0x01 if n % 2 else 0xFF
        (d / name).write_bytes(bytes(raw))
        cp = _restart(d)
        assert cp.enabled, (off, cp.off_reason)
        st = cp.status()
        damaged = name == "snapshot.ccp" or kind == "crashed"  # the closed journal holds only its header
        # The fault is seen: a record or file refused, or fewer pins than a clean load.
        assert _fault_counters(st) > 0 or (damaged and st["loaded_pins"] < base.pins), (off, st)
        got, outcomes = _send(cp)
        _assert_cold_or_warm(base, got)
        assert outcomes.get("mismatched", 0) == 0, (off, outcomes)
        assert cp.close()
        if n % 4 == 0:
            _recovers(d, got)
        shutil.rmtree(d, ignore_errors=True)


def test_a_truncated_journal_loads_what_is_whole_and_is_cold_for_the_rest(base, tmp_path, unrestricted):
    src = base.crashed
    raw = (src / "journal.ccp").read_bytes()
    recs = _records(raw)
    rnd = random.Random("truncate")
    cuts = sorted(set([0, 1, 7, 8, 9, recs[0][1], recs[0][1] + 1, len(raw) - 1, len(raw) - 16]
                      + rnd.sample(range(recs[0][1] + 2, len(raw) - 1), 16)))
    for n, cut in enumerate(cuts):
        d = _copy(src, tmp_path, f"t{n}")
        (d / "journal.ccp").write_bytes(raw[:cut])
        cp = _restart(d)
        assert cp.enabled, (cut, cp.off_reason)
        st = cp.status()
        whole = [r for r in recs[1:] if r[1] <= cut]
        assert st["loaded_pins"] < base.pins or len(whole) == len(recs) - 1, (cut, st)
        if cut > recs[0][1] and cut not in {r[1] for r in recs}:
            assert st["torn_bytes"] > 0, (cut, st)  # the torn tail was cut away and counted
        got, outcomes = _send(cp)
        _assert_cold_or_warm(base, got)
        if not whole:
            assert got == base.cold
        assert outcomes.get("mismatched", 0) == 0
        assert cp.close()
        if n % 3 == 0:
            _recovers(d, got)
        shutil.rmtree(d, ignore_errors=True)


@pytest.mark.parametrize("content", [b"", b"{\"pins\": []}\n", MAGIC, MAGIC + b"\0" * 64, b"CCCKPT\0\x02" + b"x" * 200,
                                     os.urandom(4096)], ids=["empty", "json", "magic-only", "zeros", "next-version",
                                                             "random"])
def test_a_foreign_file_is_quarantined_cold_then_recovers(base, tmp_path, content):
    d = _copy(base.closed, tmp_path)
    (d / "snapshot.ccp").write_bytes(content)
    cp = _restart(d)
    assert cp.enabled
    st = cp.status()
    assert st["loaded_pins"] == 0 and (st["files_quarantined"] >= 1 or content == b""), st
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes.get("restored", 0) == 0
    assert cp.close()
    _recovers(d, got)


def test_an_oversized_store_is_quarantined_cold_then_recovers(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    with open(d / "snapshot.ccp", "ab") as f:  # far over the 64 MiB cap (2x): never read into memory
        f.truncate(2 * (64 << 20) + 4096)
    cp = _restart(d)
    assert cp.enabled
    st = cp.status()
    assert st["loaded_pins"] == 0 and st["files_quarantined"] >= 1, st
    got, _ = _send(cp)
    assert got == base.cold
    assert cp.close()
    _recovers(d, got)
    for q in d.glob("*.corrupt-*"):
        q.unlink()


def test_records_of_another_compiler_revision_are_skipped_cold_then_recovers(base, tmp_path):
    # What a store written by a compiler with another PIPELINE_REVISION looks like: every record valid (MAC under
    # the right key) but under another compat fingerprint (CR7).
    d = _copy(base.closed, tmp_path)
    other = bytes(16 - 1) + b"\x01"
    assert other.hex() != base.compat

    def bump(f):
        if f["kind"] != 0:
            f["compat"] = other
        return f
    assert _rewrite(d / "snapshot.ccp", KEY, bump) >= 1
    cp = _restart(d)
    st = cp.status()
    assert st["loaded_pins"] == 0 and st["records_other_compat"] >= 1 and st["records_corrupt"] == 0, st
    got, outcomes = _send(cp)
    assert got == base.cold and outcomes.get("restored", 0) == 0
    assert cp.close()
    _recovers(d, got)


def test_a_gain_gate_change_is_a_new_compat_epoch_cold_then_recovers(base, tmp_path):
    before = _core.process_gain_gate()
    d = _copy(base.closed, tmp_path)
    try:
        _core.process_gain_gate(min_pct=before[0] + 1.0)
        _core.process_cache_clear()
        cold = _request(_cc(), N)  # today's bytes under the new gate
        cp = _restart(d)
        st = cp.status()
        assert st["compat"] != base.compat and st["loaded_pins"] == 0 and st["records_other_compat"] >= 1, st
        got, outcomes = _send(cp)
        assert got == cold and outcomes.get("restored", 0) == 0
        assert cp.close()
        _recovers(d, got)
    finally:
        _core.process_gain_gate(*before)


def test_pins_copied_into_another_conversation_or_workspace_only_cause_misses(base, tmp_path):
    # A writer holding the key moves the saved conversation's records under another scope (another conversation,
    # another workspace): they verify as records, but every pin is bound to the scope it was made in (CR3).
    key = bytes.fromhex(KEY)
    for ws, conv in (("", "another-conv"), ("ws-b", CONV)):
        d = _copy(base.closed, tmp_path, f"{ws or 'local'}-{conv}")
        target = keyed16(key, "scope", _core.checkpoint_scope("proxy", ws, conv).encode())

        def move(f):
            if f["kind"] != 0:
                f["sid"], f["ws"] = target, ws
            return f
        assert _rewrite(d / "snapshot.ccp", KEY, move) >= 1
        cp = _restart(d)
        st = cp.status()
        assert st["loaded_pins"] == base.pins and _fault_counters(st) == 0, st  # loaded under the new scope...
        cc = _cc(cp)
        got = _request(cc, N, conv, ws)
        assert got == base.cold  # ...and never used: cold, never another conversation's parameters
        assert cc.checkpoint_outcomes.get("restored", 0) == 0 and cc.checkpoint_outcomes.get("pinned", 0) > 0
        assert cp.close()


# ── the binding ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_a_panic_in_the_binding_is_cold_for_that_request_then_recovers(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    cp = _restart(d)
    assert _core.checkpoint_arm_panic(_core.CHECKPOINT_TEST_PANIC_TOKEN)
    got, outcomes = _send(cp)  # the request's scope call panics inside Rust: caught, a private scope
    assert got == base.cold and outcomes.get("restored", 0) == 0
    # The checkpoint still works in this process: the next request restores the warm bytes.
    _core.process_cache_clear()
    got, outcomes = _send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0
    assert _core.checkpoint_arm_panic(_core.CHECKPOINT_TEST_PANIC_TOKEN)
    assert cp.flush() is False  # a panicking flush is a failed flush, not an exception
    assert cp.close()
    _recovers(d, base.warm)


# ── the flush queue and the restart guard (no database needed: an unreachable one) ─────────────────────────────


def _unreachable() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"postgresql://postgres:x@127.0.0.1:{port}/postgres"


def _settled_status(cp, timeout: float = 15.0) -> dict:
    """`cp.status()` once the background flusher is not holding the store (status answers `busy` meanwhile; a refused
    connection to a closed loopback port takes about two seconds on Windows)."""
    deadline = time.monotonic() + timeout
    st = cp.status()
    while st.get("busy") and time.monotonic() < deadline:
        time.sleep(0.2)
        st = cp.status()
    return st


def _flood(scope: str, n: int, prefix: str = "item") -> list:
    """`n` small distinct tool outputs through `process` in `scope`; their checkpoint outcomes."""
    return [_core.process(f"{prefix} number {i} done", "tool", "Bash", level="O2", dict_compress_enabled=False,
                          shorthand_enabled=False, safety_enabled=True, model="", redact_pii=False, task=None,
                          reuse_scope=scope).get("checkpoint") for i in range(n)]


def test_a_full_flush_queue_drops_the_oldest_pins_and_counts_them(base):
    cp = Checkpoint.open(store="postgres", dsn=_unreachable(), key=KEY)
    assert cp.enabled
    scope = cp.begin("ws_a", "flood")
    t0 = time.monotonic()
    outcomes = _flood(scope, 7_000)  # one conversation: one lock shard, whose share of the 100,000 cap is 6,250
    assert time.monotonic() - t0 < 30
    assert set(outcomes) == {"pinned"}
    st = cp.status()
    assert st["pins_dropped"] >= 7_000 - 6_251 and st["dirty"] <= 6_251, st
    got, _ = _send(cp)  # other requests are unaffected
    assert got == base.cold
    assert cp.close(timeout=1) is False  # the final write fails too: nothing claims it was saved


def test_the_restart_guard_never_relaxes_when_the_last_flush_failed(monkeypatch):
    import proxy_session as ps
    from context_compiler.guard import RunawayGuard
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")
    mod = ps.load_proxy("cc_proxy_ckpt_faults_guard")
    cp = Checkpoint.open(store="postgres", dsn=_unreachable(), key=KEY)
    try:
        monkeypatch.setattr(mod, "CHECKPOINT", cp)
        _flood(cp.scope("ws_a", "c"), 10)
        assert cp.flush(timeout=5) is False  # the store is down
        st = _settled_status(cp)
        assert st["last_flush_error"] and st["flush_errors"] >= 1
        guard = RunawayGuard()
        guard.restore_conversation("conv-warm", time.time(), False, "claude-opus-5-5")
        for health in (mod._checkpoint_health(), mod._checkpoint_health(flush=True)):
            assert health is not None and health["healthy"] is False, health
            gs = guard.status(checkpoint=health)
            assert (gs.get("checkpoint") or {}).get("state") != "recoverable", gs
        # A flush that keeps failing never turns into "recoverable" with time either.
        time.sleep(0.3)
        assert mod._checkpoint_health()["healthy"] is False
    finally:
        cp.close(timeout=1)


# ── Postgres: the store down or blocked at load and at flush, shared mode with no key ──────────────────────────


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ckflt") as d:
        import psycopg
        from context_compiler import catalog_store as store
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A')")
            c.commit()
        yield d


class _Outage:
    """Take one scratch database down (no new connections, every session ended) and bring it back."""

    def __init__(self, dsn: str):
        from psycopg.conninfo import conninfo_to_dict
        self.name = conninfo_to_dict(dsn)["dbname"]  # a URL or key=value DSN alike

    def __enter__(self):
        import psycopg
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
            c.execute(f"ALTER DATABASE {self.name} ALLOW_CONNECTIONS false")
            c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s "
                      "AND pid <> pg_backend_pid()", (self.name,))
        return self

    def __exit__(self, *exc):
        import psycopg
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
            c.execute(f"ALTER DATABASE {self.name} ALLOW_CONNECTIONS true")


#: The shared store's read deadline (CR11), and what a busy Windows host adds to it (thread hand-off, GIL).
LOAD_DEADLINE_S = 0.25
SLACK_S = 0.1


def _pg(dsn: str, key: str = KEY, deadline: float = 2.0) -> Checkpoint:
    """A new process on the shared store. Steps that check what is stored use a 2 s read deadline (a first read that
    opens a connection can exceed 250 ms on a loaded host and would be a cold start); the deadline tests pass the
    real one."""
    from _checkpoint_proxy import set_load_deadline
    _core.process_cache_clear()
    cp = Checkpoint.open(store="postgres", dsn=dsn, key=key)
    if cp.enabled:
        set_load_deadline(cp, deadline)
    return cp


def _pg_send(cp) -> tuple:
    cc = _cc(cp)
    t0 = time.monotonic()
    cc.begin_request(9_000 * N, conversation=CONV, workspace="ws_a")
    began = time.monotonic() - t0
    try:
        out = [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in _turns(N)]
    finally:
        cc.end_request()
    return out, dict(cc.checkpoint_outcomes), began


def _pg_save(dsn: str) -> None:
    cp = _pg(dsn)
    assert cp.enabled, cp.off_reason
    cc = _cc(cp)
    for k in range(1, N):
        _request(cc, k, CONV, "ws_a")
    assert cp.close()


@requires_postgres
def test_pg_baseline_restores_the_warm_bytes(base, dsn):
    _pg_save(dsn)
    cp = _pg(dsn)
    got, outcomes, _ = _pg_send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0
    cp.close()


@requires_postgres
def test_pg_no_key_is_off_no_key_then_recovers_with_the_key(base, dsn):
    _pg_save(dsn)
    _core.process_cache_clear()
    cp = Checkpoint.open(store="postgres", dsn=dsn)
    assert not cp.enabled and cp.off_reason == "no_key"
    got, outcomes, _ = _pg_send(cp)
    assert got == base.cold and outcomes == {}
    cp.close()
    cp = _pg(dsn)
    got, outcomes, _ = _pg_send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0
    cp.close()


@requires_postgres
def test_pg_a_wrong_key_only_causes_misses_then_recovers_under_it(base, dsn):
    _pg_save(dsn)
    cp = _pg(dsn, key=KEY2)
    reads, real = [], cp._pg.load
    cp._pg.load = lambda *a, **kw: reads.append(real(*a, **kw)) or reads[-1]
    got, outcomes, began = _pg_send(cp)
    assert got == base.cold and outcomes.get("restored", 0) == 0
    # The read did happen and found nothing: under another key the conversation has another scope id.
    assert reads == ["empty"] and cp.status()["load_errors"] == 0
    assert cp.close()
    cp = _pg(dsn, key=KEY2)
    got2, outcomes, _ = _pg_send(cp)
    assert got2 == got and outcomes.get("restored", 0) > 0 and outcomes.get("mismatched", 0) == 0
    cp.close()


@requires_postgres
def test_pg_down_at_load_is_cold_within_the_deadline_then_recovers(base, dsn):
    _pg_save(dsn)
    with _Outage(dsn):
        cp = _pg(dsn, deadline=LOAD_DEADLINE_S)
        assert cp.enabled  # opening makes no round trip
        got, outcomes, began = _pg_send(cp)
        assert got == base.cold and outcomes.get("restored", 0) == 0
        assert began < LOAD_DEADLINE_S + SLACK_S, began
        assert cp.status()["load_errors"] >= 1
        assert cp.close(timeout=2) is False  # the final write cannot reach the store either
    cp = _pg(dsn)
    got, outcomes, _ = _pg_send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0  # the stored rows were never touched
    cp.close()


@requires_postgres
def test_pg_blocked_at_load_is_cold_within_the_deadline_then_recovers(base, dsn):
    import psycopg
    _pg_save(dsn)
    holder = psycopg.connect(dsn)
    holder.execute("LOCK TABLE cc_checkpoint_pins IN ACCESS EXCLUSIVE MODE")
    try:
        cp = _pg(dsn, deadline=LOAD_DEADLINE_S)
        got, outcomes, began = _pg_send(cp)
        assert got == base.cold and outcomes.get("restored", 0) == 0
        assert began < LOAD_DEADLINE_S + SLACK_S, began
        assert cp.status()["load_errors"] >= 1
    finally:
        holder.rollback()
        holder.close()
    cp.close(timeout=2)
    cp = _pg(dsn)
    got2, outcomes, _ = _pg_send(cp)
    # The stored rows were only unreadable: the store keeps its first writer (CR11), so they restore the warm bytes.
    assert got2 == base.warm and outcomes.get("restored", 0) > 0 and outcomes.get("mismatched", 0) == 0
    cp.close()


@requires_postgres
def test_pg_down_at_flush_keeps_the_pins_queued_and_writes_them_when_back(base, dsn):
    cp = _pg(dsn, deadline=LOAD_DEADLINE_S)
    with _Outage(dsn):
        cc = _cc(cp)
        for k in range(1, N):
            t0 = time.monotonic()
            _request(cc, k, CONV, "ws_a")
            assert time.monotonic() - t0 < LOAD_DEADLINE_S + SLACK_S + 0.5  # the read, then a cold compile
        assert cp.flush(timeout=5) is False
        st = cp.status()
        assert st["flush_errors"] >= 1 and st["dirty"] > 0 and st["last_flush_error"], st
    deadline = time.time() + 10
    while time.time() < deadline and not cp.flush(timeout=5):
        time.sleep(0.2)
    assert cp.status()["dirty"] == 0
    assert cp.close()
    cp = _pg(dsn)
    got, outcomes, _ = _pg_send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0
    cp.close()


@requires_postgres
def test_pg_blocked_at_flush_fails_the_flush_not_the_requests(base, dsn):
    import psycopg
    cp = _pg(dsn, deadline=LOAD_DEADLINE_S)
    holder = psycopg.connect(dsn)
    holder.execute("LOCK TABLE cc_checkpoint_conversations IN ACCESS EXCLUSIVE MODE")
    done = threading.Event()
    try:
        cc = _cc(cp)
        for k in range(1, N):
            _request(cc, k, CONV, "ws_a")
        t = threading.Thread(target=lambda: (cp.flush(timeout=30), done.set()), daemon=True)
        t.start()
        t0 = time.monotonic()
        _request(_cc(cp), 2, "another", "ws_a")  # a request while a flush waits on the lock (its read too)
        assert time.monotonic() - t0 < LOAD_DEADLINE_S + SLACK_S + 0.5  # the read, then a cold compile
    finally:
        time.sleep(0.5)
        holder.rollback()
        holder.close()
    assert done.wait(60)
    deadline = time.time() + 10
    while time.time() < deadline and not cp.flush(timeout=5):
        time.sleep(0.2)
    assert cp.close()
    cp = _pg(dsn)
    got, outcomes, _ = _pg_send(cp)
    assert got == base.warm and outcomes.get("restored", 0) > 0
    cp.close()


@requires_postgres
def test_pg_a_full_flush_queue_drops_pins_the_rest_recover(dsn):
    cp = _pg(dsn)
    scope = cp.begin("ws_a", "flood")
    with _Outage(dsn):
        assert set(_flood(scope, 7_000)) == {"pinned"}
        assert cp.flush(timeout=5) is False
        dropped = cp.status()["pins_dropped"]
        assert dropped >= 7_000 - 6_251
    deadline = time.time() + 10
    while time.time() < deadline and not cp.flush(timeout=10):
        time.sleep(0.2)
    assert cp.close()
    cp = _pg(dsn)
    scope = cp.begin("ws_a", "flood")
    outcomes = _flood(scope, 7_000)
    assert outcomes.count("restored") == 7_000 - dropped  # the kept pins come back
    assert outcomes.count("pinned") == dropped  # the dropped ones are cold, pinned again
    assert "mismatched" not in outcomes
    cp.close()


def test_status_never_shows_the_key(base, tmp_path):
    d = _copy(base.closed, tmp_path)
    cp = _restart(d)
    text = json.dumps(cp.status())
    assert KEY not in text and KEY.upper() not in text
    cp.close()
