"""The Python checkpoint wrapper (C3 R3 cache recovery, Task 5): key loading (CR5), open failures, the flush thread,
close, status (CR21) and the rule that no method raises into the caller (CR13). The Rust behaviour is covered by
`cc-checkpoint` and `cc-compiler` tests; the restart round trip through the interceptor is in
`test_interceptor_checkpoint.py`."""
from __future__ import annotations

import json
import os
import time

import pytest

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_open_file"):
    pytest.skip("core built without the checkpoint binding", allow_module_level=True)

from context_compiler import checkpoint as ckpt  # noqa: E402
from context_compiler.checkpoint import Checkpoint  # noqa: E402

KEY = "ab" * 32


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for var in (ckpt.KEY_ENV, ckpt.KEY_FILE_ENV, ckpt.DIR_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ckpt, "default_key_path", lambda: tmp_path / "home" / "checkpoint.key")
    yield
    _core.checkpoint_close(int(time.time()))


def _open(tmp_path, **kw) -> Checkpoint:
    kw.setdefault("key", KEY)
    return Checkpoint.open(store="file", dir=tmp_path / "ck", **kw)


# ── keys (CR5) ────────────────────────────────────────────────────────────────


def test_explicit_key_and_env_key(tmp_path, monkeypatch):
    assert ckpt.load_key("file", KEY) == (KEY, "")
    assert ckpt.load_key("file", bytes.fromhex(KEY)) == (KEY, "")
    monkeypatch.setenv(ckpt.KEY_ENV, "cd" * 32)
    assert ckpt.load_key("file") == ("cd" * 32, "")
    assert ckpt.load_key("postgres") == ("cd" * 32, "")


def test_malformed_key_is_off_with_bad_key(tmp_path):
    cp = _open(tmp_path, key="not a key")
    assert not cp.enabled and cp.off_reason == "bad_key"
    assert cp.status()["off_reason"] == "bad_key"


def test_local_mode_creates_the_key_file_once_owner_only(tmp_path):
    hexkey, reason = ckpt.load_key("file")
    assert reason == "" and len(hexkey) == 64
    path = ckpt.default_key_path()
    assert path.read_text(encoding="ascii").strip() == hexkey
    assert ckpt.load_key("file") == (hexkey, "")  # the same key on the next start
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_shared_mode_never_generates_a_key(tmp_path, monkeypatch):
    assert ckpt.load_key("postgres") == (None, "no_key")
    assert not ckpt.default_key_path().exists()
    keyfile = tmp_path / "shared.key"
    keyfile.write_text(KEY + "\n", encoding="ascii")
    monkeypatch.setenv(ckpt.KEY_FILE_ENV, str(keyfile))
    assert ckpt.load_key("postgres") == (KEY, "")
    keyfile.write_text("zz", encoding="ascii")
    assert ckpt.load_key("postgres") == (None, "bad_key")


def test_postgres_store_needs_a_configured_key_and_a_dsn(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_CHECKPOINT_KEY", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    monkeypatch.delenv("CC_PROXY_DSN", raising=False)
    cp = Checkpoint.open(store="postgres", dsn="postgresql://x")
    assert not cp.enabled and cp.off_reason == "no_key"  # shared mode never generates a key
    cp = Checkpoint.open(store="postgres", key=KEY)
    assert not cp.enabled and cp.off_reason == "no_dsn"
    # a namespace the rows' CHECK refuses would fail every flush: off at open instead
    for ns in ("Proxy", "", "a b", "x" * 65, "9lives"):
        cp = Checkpoint.open(store="postgres", dsn="postgresql://x", key=KEY, namespace=ns)
        assert not cp.enabled and cp.off_reason == "bad_namespace", ns


def test_unknown_store_is_off(tmp_path):
    cp = Checkpoint.open(store="redis", key=KEY)
    assert not cp.enabled and cp.off_reason == "bad_store"


def test_restrict_path_makes_a_file_user_only(tmp_path):
    f = tmp_path / "k"
    f.write_text("x")
    assert _core.checkpoint_restrict_path(str(f), False) is True
    if os.name != "nt":
        assert (f.stat().st_mode & 0o777) == 0o600


# ── open, status, flush, close ────────────────────────────────────────────────


def test_open_status_shape_and_content_free(tmp_path):
    cp = _open(tmp_path)
    assert cp.enabled and cp.off_reason == ""
    st = cp.status()
    for field in ("enabled", "store", "off_reason", "key_fp", "compat", "conversations", "pins", "dirty",
                  "last_flush_age_s", "load_errors", "flush_errors", "pins_mismatched", "pins_dropped",
                  "records_corrupt"):
        assert field in st
    assert st["enabled"] is True and st["store"] == "file"
    assert len(st["key_fp"]) == 8 and KEY not in json.dumps(st)
    cp.close()


def test_what_open_refused_is_counted_in_status(tmp_path):
    # CR13: a fault is counted. A store written under another key is quarantined (not a corrupt record): before,
    # status showed nothing but an empty book.
    cp = _open(tmp_path)
    cp.touch("", "conv-1")
    assert cp.close()
    cp = _open(tmp_path, key="cd" * 32)
    st = cp.status()
    assert st["enabled"] and st["loaded_conversations"] == 0
    assert st["files_quarantined"] >= 1 and st["records_corrupt"] == 0
    assert st["records_other_compat"] == 0 and st["torn_bytes"] == 0
    cp.close()


def test_unusable_directory_is_off_not_an_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cp = Checkpoint.open(store="file", dir=blocker / "sub", key=KEY)
    assert not cp.enabled and cp.off_reason in ("io", "permissions")
    assert cp.scope("", "conv") == ""
    cp.touch("", "conv")  # no exception
    assert cp.flush() is False
    assert cp.close() is True


def test_touch_creates_a_conversation_and_the_thread_flushes_it(tmp_path):
    cp = _open(tmp_path)
    cp.touch("", "conv-1")
    assert cp.status()["conversations"] == 1
    journal = tmp_path / "ck" / "journal.ccp"
    base = journal.stat().st_size
    deadline = time.time() + 5
    while time.time() < deadline and cp.status()["dirty"] != 0:
        time.sleep(0.05)
    # The touched conversation's header reached the journal without an explicit flush.
    assert cp.status()["dirty"] == 0
    assert journal.stat().st_size > base
    cp.close()


def test_close_flushes_is_idempotent_and_methods_stay_quiet(tmp_path):
    cp = _open(tmp_path)
    cp.touch("", "conv-1")
    assert cp.close() is True
    assert cp.close() is True
    cp.touch("", "conv-1")
    assert cp.scope("", "conv-1") == ""
    assert cp.flush() is False
    assert cp.status()["enabled"] is False
    # Reopening finds the conversation that close flushed.
    again = _open(tmp_path)
    assert again.status()["loaded_conversations"] == 1
    again.close()


def test_scope_is_namespace_workspace_conversation(tmp_path):
    cp = _open(tmp_path, namespace="proxy")
    s = cp.scope("ws1", "conv")
    assert s == "proxy\x1fws1\x1fconv"
    assert cp.scope("", "") == ""  # no conversation: refused
    assert cp.scope("", "a\x1fb") == ""  # the separator is refused
    cp.close()


def test_a_panic_in_the_binding_is_a_cold_start_not_an_exception(tmp_path):
    cp = _open(tmp_path)
    token = _core.CHECKPOINT_TEST_PANIC_TOKEN
    assert _core.checkpoint_arm_panic("wrong token") is False
    assert _core.checkpoint_arm_panic(token) is True
    assert cp.scope("", "conv") == ""  # the panic was caught: cold, no exception
    assert cp.scope("", "conv") != ""  # and the checkpoint still works
    _core.checkpoint_arm_panic(token)
    assert cp.flush() is False
    assert cp.flush() is True
    _core.checkpoint_arm_panic(token)
    assert cp.status()["enabled"] is False
    assert cp.status()["enabled"] is True
    cp.close()


def test_memory_store_needs_no_directory(tmp_path):
    cp = Checkpoint.open(store="memory")
    assert cp.enabled and cp.status()["store"] == "memory"
    cp.touch("", "c")
    assert cp.flush() is True and cp.status()["dirty"] == 0
    assert cp.close() is True


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is Unix only")
def test_fork_child_drops_the_thread_and_never_writes_the_parents_store(tmp_path):
    cp = _open(tmp_path)
    cp.touch("", "parent-conv")
    cp.flush()
    journal = tmp_path / "ck" / "journal.ccp"
    before = journal.stat().st_size
    pid = os.fork()
    if pid == 0:  # child
        code = 1
        try:
            cp.touch("", "child-conv")  # reopens lazily: the parent holds the lock, so it is off (cold)
            ok = (not cp.enabled) and cp.off_reason == "locked" and cp.flush() is False
            cp.close()
            code = 0 if ok else 2
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert journal.stat().st_size == before  # nothing from the child
    assert cp.enabled
    cp.close()


def test_status_reports_busy_instead_of_hanging_on_a_held_lock(tmp_path):
    import threading
    cp = _open(tmp_path)
    assert cp.enabled
    held, release = threading.Event(), threading.Event()

    def hold():  # a long flush or load inside the Rust runtime
        with cp._lock:
            held.set()
            release.wait(10)
    t = threading.Thread(target=hold)
    t.start()
    try:
        assert held.wait(5)
        t0 = time.monotonic()
        st = cp.status()
        assert time.monotonic() - t0 < 2
        assert st["off_reason"] == "busy" and st["busy"] is True and st["enabled"] is True
    finally:
        release.set()
        t.join(10)
    st = cp.status()
    assert st["off_reason"] == "" and "busy" not in st
    cp.close()


def test_a_superseded_checkpoint_neither_drains_nor_closes_the_newer_ones_runtime(tmp_path):
    """One runtime per process: opening a second checkpoint replaces the first. The first object (its flusher thread
    included) must then leave the runtime alone: a flush would drain the newer book's dirty pins into the older
    object's store, and a close would end the newer checkpoint (a stale proxy module in a test run did both)."""
    old = Checkpoint.open(store="file", dir=tmp_path / "old", key=KEY)
    assert old.enabled
    new = Checkpoint.open(store="file", dir=tmp_path / "new", key=KEY)
    assert new.enabled
    assert old.flush() is False and old._dirty() == 0
    scope = new.begin("ws", "conv")
    assert scope and json.loads(_core.checkpoint_status())["dirty"] >= 1  # the newer book has something to write
    assert old.flush() is False
    assert json.loads(_core.checkpoint_status())["dirty"] >= 1  # still there: the older object drained nothing
    assert old.close() is True
    assert json.loads(_core.checkpoint_status())  # the runtime is open
    assert new.status()["enabled"] is True and new.flush() is True
    assert new.close() is True
