"""`ContextInterceptor(checkpoint=...)` (C3 R3 cache recovery, Task 5): a restarted process sends the bytes it sent
before, and without a checkpoint the library behaves exactly as it did."""
from __future__ import annotations

import random
import re
import time

import pytest

from context_compiler import ContextInterceptor

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_open_file"):
    pytest.skip("core built without the checkpoint binding", allow_module_level=True)

from context_compiler.checkpoint import Checkpoint  # noqa: E402

KEY = "cd" * 32
WINDOW = 100_000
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


def _turns(n: int, seed: int = 11) -> list[tuple[str, str, str]]:
    """(source, name, text) in proxy order; the first n turns of one conversation (the same prefix for any n)."""
    rnd = random.Random(seed)
    items = [("system", "system_prompt", _prose(rnd, 40, 60)), ("llm_call", "user", _prose(rnd, 12, 25))]
    for _ in range(n):
        items.append(("llm_call", "assistant", _prose(rnd, 2, 7)))
        items.append(("tool", "Bash", "\n".join(f"{i:>5}\t{_prose(rnd, 1, 1)}" for i in range(rnd.randint(30, 90)))))
    return items


def _cc(checkpoint=None) -> ContextInterceptor:
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False,
                              context_window=WINDOW, stable_history=True, checkpoint=checkpoint)


def _request(cc, k: int, conv: str, workspace: str = "") -> list[str]:
    """Request k (1-based) of a conversation: its first k turns, sized so the level climbs with k."""
    cc.begin_request(9_000 * k, conversation=conv, workspace=workspace)
    try:
        return [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in _turns(k)]
    finally:
        cc.end_request()


@pytest.fixture(autouse=True)
def _clean():
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


def _open(tmp_path):
    return Checkpoint.open(store="file", dir=tmp_path / "ck", key=KEY)


def test_a_restart_sends_the_same_bytes_as_no_restart(tmp_path):
    # No restart: 12 requests with growing size (the level climbs), then the 13th.
    cp = _open(tmp_path)
    cc = _cc(cp)
    for k in range(1, 13):
        _request(cc, k, "control")
    expected = _request(cc, 13, "control")
    # Another conversation, identical content, restarted before its 13th request.
    cc = _cc(cp)
    for k in range(1, 13):
        _request(cc, k, "restarted")
    assert cp.close()
    _core.process_cache_clear()  # the new process starts with an empty result cache
    cp = _open(tmp_path)
    assert cp.status()["loaded_pins"] > 0
    cc = _cc(cp)
    got = _request(cc, 13, "restarted")
    assert got == expected
    assert cc.checkpoint_outcomes.get("restored", 0) > 0
    assert cc.checkpoint_outcomes.get("mismatched", 0) == 0
    cp.close()


def test_the_scenario_needs_the_checkpoint(tmp_path):
    # The same restart without a checkpoint: items first met at a low level come back at the new one.
    cc = _cc()
    for k in range(1, 13):
        _request(cc, k, "c")
    expected = _request(cc, 13, "c")
    cc = _cc()
    for k in range(1, 13):
        _request(cc, k, "c")
    _core.process_cache_clear()
    got = _request(_cc(), 13, "c")
    assert got != expected


def test_workspaces_never_share_pins_or_results(tmp_path):
    cp = _open(tmp_path)
    _request(_cc(cp), 3, "same-conv", workspace="ws-a")
    cc = _cc(cp)  # a fresh interceptor: its memory has not seen the texts, so they all reach the compiler
    _request(cc, 3, "same-conv", workspace="ws-b")
    st = cp.status()
    assert st["conversations"] == 2
    assert cc.checkpoint_outcomes.get("pinned", 0) > 0  # ws-b pinned its own, not restored from ws-a
    assert cc.checkpoint_outcomes.get("restored", 0) == 0
    cp.close()


def test_without_a_checkpoint_the_scope_and_outputs_are_todays(tmp_path):
    plain, none, off = _cc(), _cc(None), _cc(Checkpoint.open(store="bogus"))
    for cc in (plain, none, off):
        assert cc._reuse_base == cc._fallback_base
        cc.begin_request(10_000, conversation="conv-1")
        assert re.fullmatch(r"[0-9a-f]{32}:conv-1", cc._reuse_scope)
        cc.end_request()
        cc.begin_request(10_000, conversation="conv-1", workspace="ws")  # a workspace keys the scope (CR6)
        assert re.fullmatch(r"[0-9a-f]{32}:ws\x1econv-1", cc._reuse_scope)
        cc.end_request()
        assert cc._reuse_scope == cc._reuse_base
        assert cc.features["checkpoint"] is False
    outs = [_request(cc, 4, "conv-1") for cc in (plain, none, off)]
    assert outs[0] == outs[1] == outs[2]
    assert plain.checkpoint_outcomes == {}


def test_a_checkpoint_builds_the_scope_in_rust_and_features_report_it(tmp_path):
    cp = _open(tmp_path)
    cc = _cc(cp)
    assert cc.features["checkpoint"] is True and cc._reuse_base == "proxy"
    cc.begin_request(10_000, conversation="conv-1", workspace="ws")
    assert cc._reuse_scope == "proxy\x1fws\x1fconv-1"
    assert cp.status()["conversations"] == 1  # touched
    cc.end_request()
    assert not cc._reuse_scope.startswith("proxy")  # idle: private to the instance
    cp.close()


def test_without_a_conversation_the_instance_scope_applies(tmp_path):
    cp = _open(tmp_path)
    cc = _cc(cp)
    cc.begin_request(10_000)
    assert cc._reuse_scope == cc._fallback_base
    cc.end_request()
    cp.close()


def test_a_panic_in_the_binding_is_a_cold_start_the_request_still_works(tmp_path):
    cp = _open(tmp_path)
    cc = _cc(cp)
    expected = _request(_cc(), 3, "p")
    _core.checkpoint_arm_panic(_core.CHECKPOINT_TEST_PANIC_TOKEN)
    cc.begin_request(27_000, conversation="p")  # the scope call panics inside Rust
    assert re.fullmatch(r"[0-9a-f]{32}:p", cc._reuse_scope)  # private scope: cold start
    out = [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in _turns(3)]
    cc.end_request()
    assert out == expected
    # The next request is a normal checkpoint request again.
    cc.begin_request(27_000, conversation="p")
    assert cc._reuse_scope == "proxy\x1f\x1fp"
    cc.end_request()
    cp.close()


def test_close_flushes_what_the_interceptor_pinned(tmp_path):
    cp = _open(tmp_path)
    _request(_cc(cp), 3, "c")
    assert cp.close()
    again = _open(tmp_path)
    assert again.status()["loaded_pins"] > 0
    again.close()


def test_an_item_another_conversation_sent_first_is_pinned_for_this_one_too(tmp_path):
    # The interceptor's "already compressed" shortcut is one set of output hashes for every conversation and
    # workspace, in memory only: it must not decide a checkpointed conversation's bytes, or they change after a
    # restart (the set is empty then) and one workspace's history changes what another is sent (CR6).
    cp = _open(tmp_path)
    cc = _cc(cp)
    _request(cc, 1, "x", workspace="ws-a")  # x's first items at a low level: some pass unchanged (marked compressed)
    sent = _request(cc, 12, "y", workspace="ws-b")  # y meets the same items first, at a high level
    assert cc.checkpoint_outcomes.get("pinned", 0) == len(_turns(12))  # every item of y compiled and pinned for y
    assert cp.close()
    _core.process_cache_clear()
    cp = _open(tmp_path)
    got = _request(_cc(cp), 12, "y", workspace="ws-b")
    assert got == sent
    cp.close()


def _first_request_items(cc, conv, workspace):
    """Request 12's items (high level) for a conversation whose first sight is this request."""
    return _request(cc, 12, conv, workspace=workspace)


@pytest.mark.parametrize("variant", ["no checkpoint", "checkpoint begin raises"])
def test_without_a_checkpoint_scope_workspaces_still_share_nothing(tmp_path, variant):
    # Workspace A passes items through unchanged at a low level; workspace B then sends the same items at a high
    # level: B must get what a fresh process sends it, not A's pass-through (no checkpoint, or a checkpoint whose
    # begin fails: the fallback scope and the "already compressed" shortcut must both respect the workspace).
    _core.process_cache_clear()
    expected = _first_request_items(_cc(), "y", "ws-b")  # a fresh process
    _core.process_cache_clear()
    if variant == "no checkpoint":
        cc = _cc()
    else:
        class Broken:
            enabled, namespace = True, "proxy"

            def begin(self, workspace, conversation):
                raise RuntimeError("checkpoint down")
        cc = _cc(Broken())
    _request(cc, 1, "x", workspace="ws-a")
    got = _first_request_items(cc, "y", "ws-b")
    assert got == expected
    assert "\x1f" not in cc._reuse_scope and not cc.checkpoint_scoped


def test_local_mode_without_a_workspace_is_unchanged(tmp_path):
    # Workspace "": exactly today's scope and today's shortcut (an item another conversation sent unchanged passes).
    cc = _cc()
    cc.begin_request(10_000, conversation="conv-1")
    assert cc._reuse_scope == f"{cc._fallback_base}:conv-1"
    cc.end_request()
    cc.begin_request(10_000, conversation="conv-1", workspace="ws")
    assert cc._reuse_scope == f"{cc._fallback_base}:ws\x1econv-1"
    cc.end_request()
    assert cc._reuse_scope == cc._fallback_base
    _core.process_cache_clear()
    fresh = _request(_cc(), 12, "y")
    _core.process_cache_clear()
    _request(cc, 1, "x")
    # Today's local behaviour, kept: the item x passed through unchanged is passed through for y as well.
    assert _request(cc, 12, "y") != fresh
