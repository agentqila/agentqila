"""Task readiness R0: the prompt-cache byte harness (plan docs/superpowers/plans/2026-11-08-task-readiness.md, Q2/Q3).

A sandbox proxy over the fake upstream (proxy_session) replays the same 5-turn Claude Code conversations, two of whose
turns start with `!`, once per ask-first mode. The readiness evaluator is a fake gate and judge with an injected delay,
so nothing reaches a real provider, Decider or Ollama. The harness checks:

* Q3: the bodies the upstream receives are byte-identical with readiness Off and Warn async (today's `shadow`).
  and Local (R2: the Rust checks, record only).
* Q3, prefix continuity: each turn's earlier messages are the bytes the previous turn sent, also when the mode is
  toggled mid-conversation. Toggling block -> shadow breaks it today (A2: `!` stripping); slice R7 removes the
  stripping, and the strict xfail below then turns into a failure that tells R7 to drop the marker.
* Q2: the request-path time of the check (the `_shadow_check` / `_ask_first_decision` hooks), p50/p95 per mode,
  Warn async within 2 ms / 5 ms although the fake judge takes 10 s.

The sensitivity tests prove the harness can fail: a single changed byte is found, and block mode's real rewrite is
seen as a difference.
"""
from __future__ import annotations

import json
import statistics
import threading
import time

import pytest

import proxy_session as ps
from context_compiler.prompt_scoring.ask_first import AskFirst
from context_compiler.trace import TraceWriter

TOOLS = [{"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {
    "path": {"type": "string"}}, "required": ["path"]}}]
SYSTEM = "You are Claude Code, a coding agent."
TURNS = ["Add a retry to the upload client.", "!just do it, no questions", "Now write a test for it.",
         "!fix the lint too", "Thanks, summarise the change."]
CONVERSATIONS = 4  # 4 x 5 = 20 timing samples per mode
WARN_JUDGE_DELAY_S = 10.0
BLOCK_GATE_DELAY_S = 0.05
MODES_IDENTICAL = ("off", "local", "shadow")
GATE_CALLS: list = []  # one entry per gate call: proves the check really ran (not a vacuous pass)


def first_diff(a: bytes, b: bytes) -> int | None:
    """Offset of the first differing byte (a length difference counts at the shorter length), or None if equal."""
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return None if len(a) == len(b) else min(len(a), len(b))


def prefix_breaks(bodies: list[bytes]) -> list[int]:
    """Indexes k of the bodies whose earlier messages are not the bytes body k-1 sent (message by message, as compact
    JSON): the turns at which a prompt-cache prefix match would stop."""
    out = []
    for k in range(1, len(bodies)):
        prev = json.loads(bodies[k - 1])["messages"]
        cur = json.loads(bodies[k])["messages"]
        enc = lambda m: json.dumps(m, separators=(",", ":"), sort_keys=True)
        if [enc(m) for m in cur[:len(prev)]] != [enc(m) for m in prev]:
            out.append(k)
    return out


class _Gate:
    def __init__(self, delay, release):
        self.delay, self.release = delay, release

    def p_ambiguous(self, user, prev, timeout=1.0):
        GATE_CALLS.append(user)
        self.release.wait(self.delay)
        return 0.1  # never flagged: block mode forwards every turn, so its bytes can be compared


class _Judge:
    def __init__(self, delay, release):
        self.delay, self.release = delay, release

    def questions(self, user, prev, timeout=4.0):
        self.release.wait(self.delay)
        return {"clarity": 90, "questions": []}


_QUEUE = None


def _queue():
    """One pool of worker threads for the whole module (started once, outside any timed request): `submit` is a
    `put_nowait`, as the proxy's scoring worker queue is. Enough workers that every shadow job reaches its fake gate
    at once although each one sleeps (WARN_JUDGE_DELAY_S)."""
    global _QUEUE
    if _QUEUE is None:
        import queue
        _QUEUE = queue.Queue()

        def work():
            while True:
                fn = _QUEUE.get()
                try:
                    fn()
                except Exception:
                    pass

        for _ in range(64):
            threading.Thread(target=work, daemon=True).start()
    return _QUEUE


class _Scoring:
    """The scoring worker: `submit` queues the job (off the request path), like the real queue."""

    def __init__(self):
        self.q = _queue()

    def observe(self, *a, **k):
        pass

    def submit(self, fn):
        self.q.put_nowait(fn)
        return True


class _Store:
    def __init__(self):
        self.events = []

    def record_ask_first(self, row):
        self.events.append(row)


@pytest.fixture
def release():
    ev = threading.Event()
    yield ev
    ev.set()  # let the sleeping fake judges finish


def _set_mode(proxy, monkeypatch, mode, release):
    cfg = proxy.PROMPT_CFG
    monkeypatch.setattr(cfg, "enabled", mode != "off")
    monkeypatch.setattr(cfg, "ask_first", "off" if mode == "off" else mode)
    delay = BLOCK_GATE_DELAY_S if mode == "block" else WARN_JUDGE_DELAY_S
    monkeypatch.setattr(proxy, "prompt_scoring", None if mode == "off" else _Scoring())
    monkeypatch.setattr(proxy, "prompt_store", None if mode == "off" else _Store())
    monkeypatch.setattr(proxy, "ask_first",
                        None if mode == "off" else AskFirst(cfg, _Gate(delay, release), _Judge(delay, release)))


def _timed(proxy, monkeypatch, samples):
    """Wrap the two check hooks so each request's time in them is one sample."""
    for name in ("_shadow_check", "_ask_first_decision", "_local_check"):
        real = getattr(proxy, name)

        def wrapper(*a, _real=real, **k):
            t0 = time.perf_counter()
            try:
                return _real(*a, **k)
            finally:
                samples.append((time.perf_counter() - t0) * 1000)

        monkeypatch.setattr(proxy, name, wrapper)


def _replay(monkeypatch, release, modes, tag):
    """Replay the conversations; `modes(turn_index)` names the mode for each turn. Returns (bodies per conversation,
    per-request check time in ms)."""
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")  # a later replay must not be served from an earlier one's bytes
    proxy = ps.load_proxy(f"cc_readiness_r0_{tag}")
    session = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    per_req = []
    bodies = []
    try:
        for c in range(CONVERSATIONS):
            msgs, conv_bodies = [], []
            for i, text in enumerate(TURNS):
                samples = []
                with monkeypatch.context() as m:
                    _set_mode(proxy, m, modes(i), release)
                    _timed(proxy, m, samples)
                    content = f"{text} (conversation {c})" if i == 0 else text
                    msgs = msgs + [{"role": "user", "content": [{"type": "text", "text": content}]}]
                    n = len(ps.Upstream.bodies)
                    status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 1024, "system": SYSTEM,
                                              "tools": TOOLS, "messages": msgs})
                    assert status == 200
                    assert len(ps.Upstream.bodies) == n + 1, "the turn was not forwarded"
                conv_bodies.append(ps.Upstream.bodies[-1])
                per_req.append(sum(samples))
                msgs = msgs + [{"role": "assistant", "content": [{"type": "text", "text": "Done."}]}]
            bodies.append(conv_bodies)
    finally:
        session.close()
    return bodies, per_req


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


# ── sensitivity: the harness can fail ──

def test_first_diff_finds_a_single_changed_byte():
    a = json.dumps({"messages": [{"role": "user", "content": "!fix the lint too"}]}).encode()
    b = bytearray(a)
    b[a.index(b"!")] = ord("?")
    assert first_diff(a, a) is None
    assert first_diff(a, bytes(b)) == a.index(b"!")
    assert first_diff(a, a + b" ") == len(a)


def test_prefix_breaks_finds_a_rewritten_earlier_turn():
    t1 = json.dumps({"messages": [{"role": "user", "content": "!a"}]}).encode()
    t2 = json.dumps({"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "x"},
                                  {"role": "user", "content": "b"}]}).encode()
    assert prefix_breaks([t1, t2]) == [1]


def test_harness_sees_block_modes_rewrite(monkeypatch, release):
    off, _ = _replay(monkeypatch, release, lambda i: "off", "sens_off")
    block, _ = _replay(monkeypatch, release, lambda i: "block", "sens_block")
    diffs = [(c, k) for c in range(CONVERSATIONS) for k in range(len(TURNS))
             if first_diff(off[c][k], block[c][k]) is not None]
    assert diffs, "block mode strips `!` today; the harness must see that as a byte difference"
    assert all(k >= 1 for _, k in diffs)  # turn 0 has no `!`


# ── Q3: cache safety ──

def test_forwarded_bytes_identical_across_modes(monkeypatch, release):
    runs = {m: _replay(monkeypatch, release, lambda i, m=m: m, f"id_{m}")[0] for m in MODES_IDENTICAL}
    base = runs["off"]
    for mode, bodies in runs.items():
        for c in range(CONVERSATIONS):
            for k in range(len(TURNS)):
                d = first_diff(base[c][k], bodies[c][k])
                assert d is None, f"{mode}: conversation {c} turn {k} differs from off at byte {d}"
            assert prefix_breaks(bodies[c]) == [], mode


@pytest.mark.xfail(strict=True, reason="A2: block strips `!` from earlier turns, so toggling block -> shadow "
                                       "breaks the cache prefix; slice R7 removes the stripping (drop this marker)")
def test_toggling_block_to_warn_keeps_the_prefix(monkeypatch, release):
    bodies, _ = _replay(monkeypatch, release, lambda i: "block" if i < 3 else "shadow", "toggle")
    for c in range(CONVERSATIONS):
        assert prefix_breaks(bodies[c]) == [], f"conversation {c}"


# ── Q2: request-path latency ──

def test_check_latency_per_mode(monkeypatch, release):
    stats = {}
    for mode in ("off", "local", "shadow", "block"):
        GATE_CALLS.clear()
        _, ms = _replay(monkeypatch, release, lambda i, m=mode: m, f"lat_{mode}")
        deadline = time.monotonic() + 5  # shadow calls the gate on the worker thread
        while mode != "off" and len(GATE_CALLS) < len(ms) and time.monotonic() < deadline:
            time.sleep(0.01)
        # block treats a `!` turn as an override and skips the gate for it
        want = {"off": 0, "local": 0, "shadow": len(ms), "block": CONVERSATIONS * sum(not t.startswith("!") for t in TURNS)}
        assert len(GATE_CALLS) == want[mode], (mode, len(GATE_CALLS))
        stats[mode] = (statistics.median(ms), _p(ms, 0.95))
    print("\nreadiness check request-path ms (p50, p95):",
          {m: (round(a, 3), round(b, 3)) for m, (a, b) in stats.items()})
    assert stats["off"][1] <= 2.0
    assert stats["local"][0] <= 2.0 and stats["local"][1] <= 5.0, stats["local"]  # Q2 budget for Local
    assert stats["shadow"][0] <= 2.0 and stats["shadow"][1] <= 5.0, stats["shadow"]  # judge sleeps 10 s
    # the timer sees inline work: block waits on the gate on every turn
    assert stats["block"][0] >= BLOCK_GATE_DELAY_S * 1000, stats["block"]
