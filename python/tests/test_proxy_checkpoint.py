"""The proxy's compile checkpoint (C3 R3 cache recovery, Task 7): on by default, a restarted proxy forwards the bytes
a proxy that never restarted forwards, the status and trace show counts and codes only, CC_PROXY_CHECKPOINT=0 is
today's behaviour, and the scope's workspace is the resolved identity's, never a header.

Each "process" is a fresh proxy/cc_proxy.py module with its own `cc` as configured at import (context_window default);
a restart in between is the module's checkpoint shutdown plus an emptied Rust result cache."""
from __future__ import annotations

import json
import time

import pytest

import proxy_session as ps
from context_compiler.trace import TraceWriter

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_inspect_file"):
    pytest.skip("core built without the checkpoint bindings", allow_module_level=True)

KEY = "ab" * 32
MODEL = "gpt-4o"  # a 128k window: the padding below moves a request from O0 to O2
PAD_HIGH = 400_000  # bytes of tool schema: ~100k tokens, pressure ~0.8 (O2)
FIRST = "Summarise the data files in this directory, one line each."


def _rows(i):
    return json.dumps([{"id": j, "name": f"item-{i}-{j}", "status": "ok" if j % 3 else "late", "count": j * 7,
                        "owner": f"team-{j % 4}"} for j in range(40)], indent=2)


# Assistant prose is what the compiler still rewrites at O2 and leaves alone at O0. A JSON tool result is no longer
# level-dependent: the stateless `json_toon` step turns it into TOON at every level, so a conversation of JSON results
# alone is byte-identical across a restart with or without the checkpoint and proves nothing about it
# (docs/compatibility.md, "Request bytes").
PROSE = ("In order to be able to proceed, I would like to basically take a look at the file, and as a matter of fact "
         "it is very important that we carefully examine the contents. Please note that the following results are "
         "approximately correct. ") * 12


def _payload(k, pad):
    """Request k of one conversation: k turns of assistant prose (rewritten at O2, untouched at O0) and a tool call
    with a JSON result (TOON at every level)."""
    msgs = [{"role": "user", "content": FIRST}]
    for i in range(k):
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": PROSE + str(i)},
            {"type": "tool_use", "id": f"toolu_{i:04d}", "name": "Bash", "input": {"command": f"cat data{i}.json"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:04d}", "content": _rows(i)}]})
    return {"model": MODEL, "max_tokens": 64, "messages": msgs,
            "tools": [{"name": "pad", "description": "x" * pad, "input_schema": {"type": "object"}}]}


@pytest.fixture(autouse=True)
def _clean():
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "1")
    monkeypatch.setenv("CC_CHECKPOINT_KEY", KEY)
    monkeypatch.delenv("CC_CHECKPOINT_STORE", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)

    def at(name):
        monkeypatch.setenv("CC_CHECKPOINT_DIR", str(tmp_path / name))
        return tmp_path / name
    return at


class Proc:
    """One proxy process: a fresh module, its own cc, a live session."""

    def __init__(self, name, monkeypatch):
        self.mod = ps.load_proxy(name)
        self.mod_mp = monkeypatch
        self.sink = ps.Sink()
        self.s = ps.start(self.mod, monkeypatch, TraceWriter(self.sink), cc=self.mod.cc)
        self.n = 0

    def send(self, payload, headers=None):
        status, _ = self.s.post(payload, headers=headers)
        assert status == 200
        self.n += 1
        assert self.s.settle(self.n)
        return ps.Upstream.bodies[-1]

    def steps(self, component="checkpoint"):
        rows = [dict(r) for r in self.sink.rows if r["component"] == component]
        for r in rows:
            if isinstance(r.get("detail"), str):
                r["detail"] = json.loads(r["detail"])
        return rows

    def status(self):
        code, raw = self.s.get("/__cc_status")
        assert code == 200
        return json.loads(raw)["checkpoint"]

    def stop(self):
        self.s.close()
        assert self.mod._shutdown_checkpoint() is True


def _run(monkeypatch, name, ks):
    p = Proc(name, monkeypatch)
    bodies = [p.send(_payload(k, PAD_HIGH if k > 1 else 0)) for k in ks]
    return p, bodies


def test_a_restarted_proxy_forwards_the_bytes_of_one_that_never_restarted(env, monkeypatch):
    env("control")
    control, bodies = _run(monkeypatch, "cc_proxy_ckpt_control", (1, 2, 3))
    expected = bodies[-1]
    control.stop()
    _core.process_cache_clear()

    env("restarted")
    before, _ = _run(monkeypatch, "cc_proxy_ckpt_before", (1, 2))
    assert before.status()["pins"] > 0
    before.stop()  # the shutdown path: final flush, compact, release the store
    _core.process_cache_clear()  # an in-process restart: the new process starts with an empty result cache
    after = Proc("cc_proxy_ckpt_after", monkeypatch)
    st = after.status()
    assert st["enabled"] and st["loaded_pins"] > 0 and st["off_reason"] == ""
    got = after.send(_payload(3, PAD_HIGH))
    assert got == expected
    (row,) = after.steps()
    assert row["action"] == "applied" and row["detail"]["restored"] > 0 and row["detail"]["mismatched"] == 0
    # Record-once survived too (Task 8): request 3 records exactly what it records without a restart.
    (usage,) = after.steps("usage_record")
    pieces = lambda d: (d["pieces_new"], d["pieces_resent"])  # noqa: E731
    assert pieces(usage["detail"]) == pieces(control.steps("usage_record")[-1]["detail"])
    assert usage["detail"]["pieces_resent"] > 0
    after.stop()


def test_the_restart_changes_the_bytes_without_the_checkpoint(env, monkeypatch):
    env("unused")
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")
    control, bodies = _run(monkeypatch, "cc_proxy_nockpt_control", (1, 2, 3))
    expected = bodies[-1]
    control.stop()
    _core.process_cache_clear()
    before, _ = _run(monkeypatch, "cc_proxy_nockpt_before", (1, 2))
    before.stop()
    _core.process_cache_clear()
    after = Proc("cc_proxy_nockpt_after", monkeypatch)
    assert after.send(_payload(3, PAD_HIGH)) != expected  # the scenario exercises the loss


def test_off_is_todays_behaviour(env, monkeypatch, tmp_path):
    d = env("off")
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")
    p = Proc("cc_proxy_ckpt_off", monkeypatch)
    assert p.mod.cc._checkpoint is None and p.mod.cc._reuse_base == p.mod.cc._fallback_base
    p.send(_payload(1, 0))
    assert p.steps() == []  # no trace row: the stage is off
    st = p.status()
    assert st["enabled"] is False and st["off_reason"] == "disabled"
    assert not d.exists()  # nothing written
    p.stop()


def test_status_and_trace_show_counts_and_codes_only(env, monkeypatch):
    d = env("status")
    p = Proc("cc_proxy_ckpt_status", monkeypatch)
    p.send(_payload(1, 0))
    (row,) = p.steps()
    assert row["action"] == "passed" and row["detail"]["pinned"] > 0 and row["detail"]["restored"] == 0
    assert "pinned " in row["decision"] and "restored 0" in row["decision"]
    st = p.status()
    for field in ("enabled", "store", "off_reason", "key_fp", "compat", "conversations", "pins", "dirty",
                  "last_flush_age_s", "load_errors", "flush_errors", "pins_mismatched", "pins_dropped",
                  "records_corrupt"):
        assert field in st, field
    assert st["enabled"] is True and st["store"] == "file" and st["conversations"] == 1
    text = json.dumps(st) + row["decision"] + json.dumps(row["detail"])
    assert KEY not in text and "item-0-" not in text and FIRST not in text and str(d) not in text
    # The conversation key and the scope never show either.
    conv = p.mod.RunTracker._conv_key(_payload(1, 0)["messages"])
    assert conv and conv not in text
    p.stop()


def test_shared_mode_scopes_by_the_identity_workspace_never_a_header(env, monkeypatch):
    env("shared")
    monkeypatch.setenv("CC_CHECKPOINT_STORE", "file")  # the scope rule is the same for every store
    p = Proc("cc_proxy_ckpt_shared", monkeypatch)
    monkeypatch.setattr(p.mod, "INSTALL_MODE", "shared")
    ident = {"org": "org_default", "workspace": "ws_alpha", "principal": "pr_1", "role": "member",
             "credential_id": "tok_1", "chain": [], "unattributed": False, "project": None, "conversation": ""}

    def identify(self, trace, path):
        p.mod._REQUEST_IDENTITY.value = ident
        return dict(ident), None
    monkeypatch.setattr(p.mod.CCProxyHandler, "_identify", identify)
    seen = []
    real = p.mod.CHECKPOINT.begin
    monkeypatch.setattr(p.mod.CHECKPOINT, "begin", lambda ws, conv: (seen.append(ws), real(ws, conv))[1])
    p.send(_payload(1, 0), headers={"X-CC-Workspace": "ws_evil", "X-CC-Conversation": "c-1"})
    assert seen == ["ws_alpha"]
    assert p.steps()[0]["detail"]["pinned"] > 0
    # No identity in shared mode: no workspace, so no checkpoint (CR6), whatever the store (here the file store):
    # the rule follows the install mode, not the store type.
    monkeypatch.setattr(p.mod.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    convs = p.status()["conversations"]
    p.send(_payload(1, 0))
    assert seen == ["ws_alpha"]  # never asked for a no-identity scope
    row = p.steps()[-1]
    assert row["decision"] == "cold: no workspace" and not (row.get("detail") or {}).get("pinned")
    assert p.status()["conversations"] == convs
    p.stop()


def test_shared_mode_without_a_key_is_off_with_the_reason(monkeypatch):
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")  # the module's own stays off; the shared opens are asked below
    monkeypatch.delenv("CC_CHECKPOINT_KEY", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    p = Proc("cc_proxy_ckpt_nokey", monkeypatch)
    cp = p.mod._open_checkpoint({"CC_PROXY_DSN": "postgresql://x/y"}, "shared", "postgresql://x/y")
    assert cp.enabled is False and cp.off_reason == "no_key"
    cp = p.mod._open_checkpoint({}, "shared", "")
    assert cp.enabled is False and cp.off_reason == "no_key"
    monkeypatch.setenv("CC_CHECKPOINT_KEY", KEY)
    cp = p.mod._open_checkpoint({}, "shared", "")
    assert cp.enabled is False and cp.off_reason == "no_dsn"
    p.stop()


def test_shutdown_is_bounded_and_never_raises(env, monkeypatch):
    env("bounded")
    p = Proc("cc_proxy_ckpt_bounded", monkeypatch)
    p.s.close()
    assert p.mod.CHECKPOINT.close()  # one Checkpoint per process: the real one is done before the fakes

    class Slow:
        def close(self, timeout=5.0):
            time.sleep(30)
    monkeypatch.setattr(p.mod, "CHECKPOINT", Slow())
    t = time.monotonic()
    assert p.mod._shutdown_checkpoint(limit=0.3) is False
    assert time.monotonic() - t < 2

    class Boom:
        def close(self, timeout=5.0):
            raise RuntimeError("store down")
    monkeypatch.setattr(p.mod, "CHECKPOINT", Boom())
    assert p.mod._shutdown_checkpoint() is False


def test_a_checkpoint_fault_never_fails_a_request(env, monkeypatch):
    env("fault")
    p = Proc("cc_proxy_ckpt_fault", monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("checkpoint broke")
    monkeypatch.setattr(p.mod.CHECKPOINT, "begin", boom)  # Checkpoint.begin never raises; even if it did
    p.send(_payload(1, 0))
    assert not [r for r in p.sink.rows if r["action"] == "error"]  # compressed as usual, only cold
    assert p.steps()[0]["decision"] == "cold: refused"
    p.stop()


def test_sigterm_and_sigint_take_the_shutdown_path(env, monkeypatch):
    import signal
    import threading
    env("signals")
    p = Proc("cc_proxy_ckpt_signals", monkeypatch)
    p.stop()
    stopped = threading.Event()

    class Server:
        def shutdown(self):
            stopped.set()
    names = [n for n in ("SIGTERM", "SIGINT", "SIGBREAK") if hasattr(signal, n)]
    old = {n: signal.getsignal(getattr(signal, n)) for n in names}
    try:
        handler = p.mod._install_stop_signals(Server())
        assert all(signal.getsignal(getattr(signal, n)) is handler for n in names)
        handler(signal.SIGTERM, None)
        assert stopped.wait(2)
        with pytest.raises(KeyboardInterrupt):  # a second signal stops at once
            handler(signal.SIGINT, None)
    finally:
        for n, h in old.items():
            signal.signal(getattr(signal, n), h)
    # main() runs the bounded checkpoint shutdown first in its finally (the path every stop reaches).
    import inspect
    src = inspect.getsource(p.mod.main)
    assert src.index("_install_stop_signals(server)") < src.index("server.serve_forever()") < src.index(
        "_shutdown_checkpoint()")


def _cc_payload(k, pad):
    """Claude Code's shape: request k of one conversation, the cache breakpoint on the last message's last block, so
    request 1 carries it on the first message (the one the conversation key is derived from)."""
    first = {"role": "user", "content": [{"type": "text", "text": FIRST}, {"type": "text", "text": _rows(99)}]}
    msgs = json.loads(json.dumps(_payload(k - 1, 0)["messages"]))
    msgs[0] = json.loads(json.dumps(first))
    msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return {**_payload(k - 1, pad), "messages": msgs}


def test_a_claude_code_conversation_is_one_conversation_from_its_first_request(env, monkeypatch):
    # Request 1 (breakpoint on its first message) and requests 2+ (none there) key one conversation: one checkpoint
    # scope, one record-once scope, one guard session, and request 2 resends request 1's bytes although its level
    # differs (O0 -> O2): no prefix break without a restart.
    env("one_conversation")
    p = Proc("cc_proxy_ckpt_one_conv", monkeypatch)
    keys = {p.mod.RunTracker._conv_key(_cc_payload(k, 0)["messages"]) for k in (1, 2, 3)}
    assert len(keys) == 1
    b1 = json.loads(p.send(_cc_payload(1, 0)))
    b2 = json.loads(p.send(_cc_payload(2, PAD_HIGH)))
    p.send(_cc_payload(3, PAD_HIGH))
    strip = lambda m: [{k: v for k, v in blk.items() if k != "cache_control"} for blk in m["content"]]  # noqa: E731
    assert strip(b1["messages"][0]) == strip(b2["messages"][0])
    st = p.status()
    assert st["conversations"] == 1 and st["seen_conversations"] == 1
    assert p.mod.guard.status()["active_sessions"] == 1
    p.stop()


def _small(i, k):
    """Request k (1-based) of small conversation i: Claude Code's shape, its own first message."""
    msgs = [{"role": "user", "content": [{"type": "text", "text": f"Task {i}: summarise data file {i}."}]}]
    for j in range(k - 1):
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{i:03d}_{j}", "name": "Bash", "input": {"command": f"cat d{j}"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:03d}_{j}", "content": f"rows {i} {j}"}]})
    msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": msgs}


def test_the_guard_view_of_every_restored_conversation_survives_a_restart_beyond_64_conversations(env, monkeypatch):
    # The record-once book keeps 64 conversations; the guard's restored view (CR17) is bounded like the pin book,
    # so after a restart every recent conversation is predicted warm, not only the 64 most recent.
    env("many")
    n = 80
    before = Proc("cc_proxy_ckpt_many_before", monkeypatch)
    for i in range(n):
        for k in (1, 2):
            before.send(_small(i, k))
    assert before.status()["conversations"] == n
    before.stop()
    _core.process_cache_clear()
    after = Proc("cc_proxy_ckpt_many_after", monkeypatch)
    assert after.status()["seen_loaded"] == n
    for i in range(n):
        after.send(_small(i, 3))
    rows = after.steps("cache_check")
    assert len(rows) == n
    warm = [r for r in rows if "restored from the compile checkpoint" in r["decision"]]
    assert len(warm) == n, [r["decision"] for r in rows if r not in warm][:3]
    after.stop()


def test_a_non_default_gain_gate_still_recovers_the_pins_after_a_restart(env, monkeypatch):
    """The gain gate is part of the checkpoint's compat: the proxy sets it (CC_GAIN_GATE_*) before it opens the
    checkpoint, so a restart with the same gate reads the previous run's records instead of skipping them."""
    env("gate")
    monkeypatch.setenv("CC_GAIN_GATE_PCT", "2")
    monkeypatch.setenv("CC_GAIN_GATE_TOKENS", "80")
    try:
        _core.process_gain_gate(1.0, 50, True)  # a fresh process starts with the default gate
        before, _ = _run(monkeypatch, "cc_proxy_ckpt_gate_before", (1, 2))
        pins = before.status()["pins"]
        assert pins > 0
        before.stop()
        _core.process_cache_clear()
        _core.process_gain_gate(1.0, 50, True)  # the restarted process: the default again until the proxy sets it
        after = Proc("cc_proxy_ckpt_gate_after", monkeypatch)
        st = after.status()
        assert st["enabled"] and st["off_reason"] == "" and st["loaded_pins"] == pins
        after.stop()
    finally:
        _core.process_gain_gate(1.0, 50, True)


def test_a_slow_checkpoint_load_never_stacks_across_requests(env, monkeypatch):
    """Shared mode reads a new conversation's checkpoint lazily (up to 250 ms, CR11). That read runs before the
    global compression lock, so N new conversations at once each wait about one read, not the sum of all of them."""
    import threading
    env("slow")
    p = Proc("cc_proxy_ckpt_slow", monkeypatch)
    real, calls = p.mod.CHECKPOINT.begin, []

    def slow(ws, conv):  # a slow database: the lazy load takes its full deadline
        calls.append(conv)
        time.sleep(0.25)
        return real(ws, conv)
    monkeypatch.setattr(p.mod.CHECKPOINT, "begin", slow)
    n, took = 6, []

    def one(i):
        payload = _payload(1, 0)
        payload["messages"][0]["content"] = f"{FIRST} Conversation {i}."
        t = time.monotonic()
        status, _ = p.s.post(payload)
        took.append(time.monotonic() - t)
        assert status == 200
    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(took) == n and len(calls) == n  # one checkpoint read per request, none inside begin_request
    assert max(took) < 1.0, took  # serialised behind the lock, the last one waits n x 250 ms = 1.5 s
    assert p.s.settle(n)
    assert all(r["detail"]["pinned"] > 0 for r in p.steps())
    p.stop()
