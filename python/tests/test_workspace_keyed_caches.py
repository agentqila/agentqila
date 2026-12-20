"""C3 R3 SO24: caches and queues keyed by workspace (isolation part 2).

Each cross-talk path between two workspaces that send the same first message is closed: guard conversations, vault
ids, the MCP session and probe caches, and the telemetry / live-event queues (one workspace's burst drops only its
own rows). Local mode (workspace "") keeps today's behaviour. Section 3a's "no key change needed" items get one
assertion each. No database, no network.
"""
from __future__ import annotations

import inspect
import threading
import time

from context_compiler import ContextInterceptor, _core, catalog
from context_compiler.content_protect import CONTENT_VAULT_SCOPE, restore_text
from context_compiler.guard import Fingerprint, GuardRequest, RunawayGuard
from context_compiler.identity import WorkspaceTokenResolver, _Entry
from context_compiler.mcp_gateway import Probe, Prober, Sessions, _row_key
from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.broadcast import DashboardPusher
from context_compiler.metrics.postgres import PostgresSink
from context_compiler.metrics.workspace_queue import (WorkspaceQueue, current_workspace, per_workspace_cap,
                                                      workspace_scope)
from context_compiler.vault import PostgresVaultStore, vault_conversation_id

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
T0 = 1_791_779_400.0


# ── (1) guard conversations ───────────────────────────────────────────────────────────────────────────────────────

def _fp(model):
    return Fingerprint(model, b"s", b"t", (b"h1",))


def _check(g, ws, model):
    # the same run id and conversation key in both workspaces: the strongest case (same first message, a host that
    # names runs itself); RunIdentity also scopes run ids per workspace in the proxy
    return g.check(GuardRequest(run_id=RUN, root_run_id=RUN, turn_seq=1, conv="c1", model=model, body_bytes=4000,
                                request_id=f"r-{ws}-{model}", fingerprint=_fp(model), workspace=ws))


def test_guard_conversations_are_independent_per_workspace():
    clock = [T0]
    g = RunawayGuard(clock=lambda: clock[0])
    _check(g, "ws_a", OPUS)
    g.record_usage({"run_id": RUN, "root_run_id": RUN, "conv": "c1", "model": OPUS, "request_bytes_sent": 4000,
                    "guard_fp": _fp(OPUS), "workspace": "ws_a"},
                   {"input_tokens": 10, "output_tokens": 10, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 200_000})
    clock[0] += 30
    assert g.conversation_uses_1h(RUN, "c1", workspace="ws_a") is False
    assert g.conversation_uses_1h(RUN, "c1", workspace="ws_b") is None
    b = _check(g, "ws_b", SONNET)  # a model switch in B predicts nothing: B has no cache state
    assert b.cache["action"] == "skipped" and b.findings == [], b.cache
    a = _check(g, "ws_a", SONNET)  # the same switch in A is A's own cache loss
    assert a.cache["action"] != "skipped" and "model" in a.cache["note"], a.cache
    assert g.conversation_uses_1h(RUN, "c1") is None, "local mode ('') has its own key"


# ── (2) vault ids ─────────────────────────────────────────────────────────────────────────────────────────────────

class FakeVaultSink:
    """PostgresSink's vault calls over a dict {(conversation_id, token): ciphertext}, recording every read."""

    def __init__(self):
        self.rows, self.reads = {}, []

    def vault_put(self, conv, token, value):
        self.rows.setdefault((conv, token), value)

    def vault_contains(self, conv, token):
        self.reads.append(conv)
        return (conv, token) in self.rows

    def vault_get(self, conv, token):
        self.reads.append(conv)
        return self.rows.get((conv, token))

    def vault_keys(self, conv):
        self.reads.append(conv)
        return [t for c, t in self.rows if c == conv]


class RecordingSink:
    def __init__(self):
        self.contents = []

    def emit(self, packet):
        pass

    def emit_content(self, **kw):
        self.contents.append(kw)


def _store_in(ws, text, vault_sink, monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ab" * 32)
    sink = RecordingSink()
    cc = ContextInterceptor(level="O2", safety=True, guardrails=False, store_content=True, agent_id="t",
                            metrics_sink=sink, context_window=0, content_vault_key="cd" * 32,
                            content_vault_store=PostgresVaultStore(vault_sink, CONTENT_VAULT_SCOPE))
    cc.begin_request(100, conversation="c1", workspace=ws)
    try:
        cc.intercept_value(text, source="tool", name="Read")
    finally:
        cc.end_request()
    (row,) = sink.contents
    assert row["protection"] == "tokenized"
    return row["original"]


def test_vault_rows_are_workspace_prefixed_and_a_restore_never_reads_another_workspace(monkeypatch):
    vs = FakeVaultSink()
    stored_a = _store_in("ws_a", "write to alice@example.com today", vs, monkeypatch)
    stored_b = _store_in("ws_b", "write to bob@example.org today", vs, monkeypatch)
    assert {c for c, _ in vs.rows} == {"ws_a/cc_content", "ws_b/cc_content"}
    # A's restore of A's row: complete
    vs.reads.clear()
    assert restore_text(stored_a, PostgresVaultStore.restoring(vs, CONTENT_VAULT_SCOPE, "ws_a")) == (
        "write to alice@example.com today", [])
    # a row of A that carries B's token (pasted, or a crafted text) stays a token: B's row is never read
    vs.reads.clear()
    text, unresolved = restore_text(stored_b, PostgresVaultStore.restoring(vs, CONTENT_VAULT_SCOPE, "ws_a"))
    assert "bob@example.org" not in text and len(unresolved) == 1
    assert vs.reads and not any(c.startswith("ws_b/") for c in vs.reads), vs.reads
    assert set(vs.reads) <= {"ws_a/cc_content", "cc_content"}  # its own scope, then pre-prefix rows only


def test_vault_local_mode_and_legacy_rows_unchanged(monkeypatch):
    vs = FakeVaultSink()
    stored = _store_in("", "write to carol@example.net today", vs, monkeypatch)
    assert {c for c, _ in vs.rows} == {"cc_content"}, "local mode writes today's scope"
    assert vault_conversation_id("", CONTENT_VAULT_SCOPE) == CONTENT_VAULT_SCOPE
    assert vault_conversation_id("ws_a", "cc_content") == "ws_a/cc_content"
    store = PostgresVaultStore(vs, CONTENT_VAULT_SCOPE)
    assert store.for_workspace("") is store
    # a legacy (unprefixed) row stays readable by a workspace's restore; an unattributed row reads only legacy
    assert restore_text(stored, PostgresVaultStore.restoring(vs, CONTENT_VAULT_SCOPE, "ws_a"))[1] == []
    assert restore_text(stored, PostgresVaultStore.restoring(vs, CONTENT_VAULT_SCOPE, None))[1] == []


# ── (3) MCP session cache ─────────────────────────────────────────────────────────────────────────────────────────

class FakeSessionStore:
    def __init__(self):
        self.sessions, self.finds = {}, []

    def open_session(self, server_id, workspace_id, principal_id, credential_id, upstream_session):
        sid = f"s{len(self.sessions)}"
        self.sessions[sid] = ((server_id, workspace_id, principal_id, credential_id), upstream_session)
        return sid

    def find_session(self, session_id, server_id, workspace_id, principal_id, credential_id):
        self.finds.append(workspace_id)
        got = self.sessions.get(session_id)
        if got is None or got[0] != (server_id, workspace_id, principal_id, credential_id):
            return None
        return {"upstream_session": got[1]}


def test_a_cached_mcp_session_of_a_presented_in_b_is_reread_and_refused():
    store = FakeSessionStore()
    s = Sessions(store, clock=lambda: T0)
    bind_a, bind_b = ("srv1", "ws_a", "p1", "-"), ("srv1", "ws_b", "p1", "-")
    sid = s.open(bind_a, "up-1")
    assert s.find(sid, bind_a) == (True, "up-1") and store.finds == ["ws_a"]
    assert s.find(sid, bind_a) == (True, "up-1") and store.finds == ["ws_a"], "A's second find is a cache hit"
    assert s.find(sid, bind_b) == (False, None)
    assert store.finds == ["ws_a", "ws_b"], "B's request read the store, which refused"
    # a cache entry answers only the workspace it was found for, even under a colliding key
    key = Sessions._key(sid, bind_b)
    s._cache[key] = ("up-1", T0, "ws_a")
    assert s.find(sid, bind_b) == (False, None) and store.finds[-1] == "ws_b"


# ── (4) MCP probe cache keyed (org, server) ───────────────────────────────────────────────────────────────────────

def test_the_probe_cache_is_keyed_by_org_and_server():
    calls = []

    class P(Prober):
        def _probe(self, row, gen, bearer=None, *, observe=True):
            calls.append(row["org_id"])
            return Probe(f"d-{row['org_id']}", None, (), (), self._clock(), _row_key(row), gen)

    p = P(store=None, replica="r1", clock=lambda: T0)
    row = {"server_id": "srv1", "endpoint": "https://mcp.example", "probe_ttl_s": 60}
    a = p.get({**row, "org_id": "org_a"})
    assert p.get({**row, "org_id": "org_a"}) is a, "fresh probe reused within its org"
    b = p.get({**row, "org_id": "org_b"})
    assert b is not a and b.digest == "d-org_b" and calls == ["org_a", "org_b"]
    assert set(p._cache) == {("org_a", "srv1"), ("org_b", "srv1")}
    assert p.ages() == {"srv1": 0.0}


# ── (5) per-workspace sub-queues ──────────────────────────────────────────────────────────────────────────────────

def test_workspace_queue_bounds_and_round_robin():
    assert per_workspace_cap(50_000) == 6250 and per_workspace_cap(2048) == 256 and per_workspace_cap(10) == 10
    q = WorkspaceQueue(2048)
    for i in range(2560):  # 10x A's share
        q.put("ws_a", ("a", i))
    for i in range(3):
        q.put("ws_b", ("b", i))
    assert q.depth_by_workspace() == {"ws_a": 256, "ws_b": 3}
    assert q.dropped_by_workspace() == {"ws_a": 2560 - 256}
    first = q.pop_many(6)
    assert [x[0] for x in first] == ["a", "b", "a", "b", "a", "b"], "drained round-robin"
    assert first[0] == ("a", 2560 - 256), "A kept its newest rows"
    # local ("") is today's single queue: the whole bound, and the owner's drop rule
    loc = WorkspaceQueue(10, local_drop="new")
    assert [loc.put("", i)[0] for i in range(12)][-2:] == [False, False] and len(loc) == 10
    old = WorkspaceQueue(10, local_drop="oldest")
    for i in range(12):
        old.put("", i)
    assert old.pop_many(10)[0] == 2 and old.dropped_by_workspace() == {"": 2}


def test_the_whole_queue_bound_evicts_from_the_noisiest_workspace():
    q = WorkspaceQueue(2048)  # 256 each: nine busy workspaces exceed the whole bound
    for w in range(8):
        for i in range(256):
            q.put(f"ws_{w}", i)
    for i in range(10):
        q.put("ws_quiet", i)
    assert len(q) == 2048 and q.depth_by_workspace()["ws_quiet"] == 10
    assert "ws_quiet" not in q.dropped_by_workspace()


class _Cur:
    def __init__(self, pool):
        self.pool = pool

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.pool.gate.wait(10)
        if "INTO cc_telemetry" in sql:
            self.pool.rows.extend(rows)


class _Conn(_Cur):
    def cursor(self):
        return _Cur(self.pool)

    def commit(self):
        pass


class GatedPool:
    def __init__(self):
        self.gate, self.rows = threading.Event(), []

    def connection(self, **kw):
        return _Conn(self)

    def close(self):
        pass


def _packet(name):
    return TelemetryPacket(agent_id="t", source_type="tool", source_name=name, input_tokens=1, output_tokens=1)


def test_a_10x_burst_from_a_drops_only_as_telemetry_rows():
    pool = GatedPool()
    sink = PostgresSink("postgresql://x@h/db", pool=pool, max_queue=2048, batch_size=1, flush_interval=0.0)
    try:
        cap = sink._q.per_workspace
        with workspace_scope("ws_a"):
            for i in range(10 * cap):
                sink.emit(_packet(f"a{i}"))
        with workspace_scope("ws_b"):
            for i in range(100):
                sink.emit(_packet(f"b{i}"))
        assert current_workspace() == ""
    finally:
        pool.gate.set()
    assert sink.flush(10.0)
    names = [r["source_name"] for r in pool.rows]
    assert sorted(n for n in names if n.startswith("b")) == sorted(f"b{i}" for i in range(100)), "all of B arrives"
    dropped = sink.dropped_by_workspace()
    assert set(dropped) == {"ws_a"} and dropped["ws_a"] >= 10 * cap - cap - 1
    assert sink.dropped == dropped["ws_a"]
    sink.close()


def test_a_guard_event_joins_its_own_workspace_queue():
    pool = GatedPool()
    sink = PostgresSink("postgresql://x@h/db", pool=pool, max_queue=2048)
    pool.gate.set()
    sink.emit_guard_event({"run_id": RUN, "kind": "loop", "action": "warn", "workspace": "ws_c", "request_id": RUN})
    assert sink.flush(5.0) and sink.dropped_by_workspace() == {}
    sink.close()


def test_a_10x_burst_from_a_drops_only_as_live_events_and_events_carry_the_workspace():
    gate, sent = threading.Event(), []
    pusher = DashboardPusher("http://127.0.0.1:1", flush_interval=0.0, max_queue=2048, max_batch=1)

    def send(batch):
        gate.wait(10)
        sent.extend(batch)

    pusher._send = send
    try:
        cap = pusher._queue.per_workspace
        with workspace_scope("ws_a"):
            for i in range(10 * cap):
                pusher.push_span({"span_id": f"a{i}"})
        with workspace_scope("ws_b"):
            for i in range(100):
                pusher.push_span({"span_id": f"b{i}"})
        pusher.push_span({"span_id": "local"})
        pusher.push_event({"type": "guard_event", "workspace": "ws_c", "kind": "loop"})
    finally:
        gate.set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len([e for e in sent if not str(e.get("span_id", "")).startswith("a")]) < 102:
        time.sleep(0.01)
    pusher.close()
    b = [e for e in sent if str(e.get("span_id", "")).startswith("b")]
    assert len(b) == 100 and all(e["workspace_id"] == "ws_b" for e in b), "all of B arrives, tagged"
    (local,) = [e for e in sent if e.get("span_id") == "local"]
    assert local == {"span_id": "local"}, "local mode pushes exactly what it pushed before"
    (ev,) = [e for e in sent if e.get("type") == "guard_event"]
    assert ev["workspace_id"] == "ws_c"
    dropped = pusher.dropped_by_workspace()
    assert set(dropped) == {"ws_a"} and dropped["ws_a"] >= 10 * cap - cap - 1 and pusher.dropped == dropped["ws_a"]


# ── trace rows: keyed conversation id (the carried envelope finding) ──────────────────────────────────────────────

def test_the_trace_conversation_id_is_keyed_by_workspace():
    key = "11" * 32
    a = _core.scale_conversation_digest(key, "ws_a", "0123456789abcdef")
    assert len(a) == 16 and a != "0123456789abcdef"
    assert a != _core.scale_conversation_digest(key, "ws_b", "0123456789abcdef")
    assert a == _core.scale_conversation_digest(key, "ws_a", "0123456789abcdef"), "the same on every replica"
    assert a != _core.scale_conversation_digest("22" * 32, "ws_a", "0123456789abcdef")


# ── stored conversation keys: spans, prompt usage, ask-first events, run projects (Task 9b) ─────────────────────────

def test_a_stored_conversation_id_is_keyed_by_workspace_and_local_mode_is_unchanged():
    from context_compiler import scale
    key, conv = "11" * 32, "0123456789abcdef"
    a = scale.stored_conversation("ws_a", conv, key)
    assert a == _core.scale_conversation_digest(key, "ws_a", conv), "the trace rows' id: one id per conversation"
    assert a != scale.stored_conversation("ws_b", conv, key) and conv not in (a, scale.stored_conversation("", conv, key))
    assert scale.stored_conversation("ws_a", conv, None) == "", "no key: left out, never the unkeyed key"
    assert scale.stored_conversation("ws_a", conv, "zz") == ""
    assert scale.stored_conversation("ws_a", "", key) == ""
    assert scale.stored_conversation("", conv, key, shared=False) == conv, "local mode: today's value"


class _SpanCC:
    def __init__(self):
        self.starts, self.ends = [], []

    def _emit_span_start(self, span_id, name, start, parent, kind, conv, **extra):
        self.starts.append((span_id, kind, parent, conv))

    def _emit_span_summary(self, span_id, name, start, elapsed, **kw):
        self.ends.append(span_id)


def _run_tracker():
    import sys
    from pathlib import Path
    demo = str(Path(__file__).resolve().parent.parent.parent / "proxy")
    if demo not in sys.path:
        sys.path.insert(0, demo)
    from cc_runs import RunTracker
    return RunTracker


def test_the_run_tracker_keys_conversation_spans_by_workspace():
    """Two workspaces with the same first message get their own conversation and run spans, and the spans carry the
    stored (keyed) conversation id, never the unkeyed key."""
    RunTracker = _run_tracker()
    from context_compiler import scale
    key = "11" * 32
    cc = _SpanCC()
    t = RunTracker(cc, stored_conversation=lambda c, ws: scale.stored_conversation(ws, c, key))
    msgs = [{"role": "user", "content": "the same first message"}]
    run_a, conv = t.begin(msgs, workspace="ws_a")
    run_b, conv_b = t.begin(msgs, workspace="ws_b")
    assert conv == conv_b, "the in-memory key is the unkeyed one; the tracker's key adds the workspace"
    convs = [s for s in cc.starts if s[1] == "conversation"]
    assert len(convs) == 2 and convs[0][0] != convs[1][0]
    assert run_a != run_b
    runs = {s[0]: s for s in cc.starts if s[1] == "run"}
    assert runs[run_a][2] == convs[0][0] and runs[run_b][2] == convs[1][0], "each run under its own conversation"
    assert {s[3] for s in cc.starts} == {scale.stored_conversation("ws_a", conv, key),
                                        scale.stored_conversation("ws_b", conv, key)}
    assert conv not in {s[3] for s in cc.starts}
    assert t.begin(msgs, workspace="ws_a")[0] == run_a, "A's next request continues A's run"
    t.end_request(conv)  # this thread's last begin() was A's
    assert set(cc.ends) == {run_a, convs[0][0]}
    t.end_request(conv, "ws_b")
    assert set(cc.ends) == {run_a, convs[0][0], run_b, convs[1][0]}


def test_the_run_tracker_in_local_mode_is_unchanged():
    RunTracker = _run_tracker()
    cc = _SpanCC()
    t = RunTracker(cc)
    msgs = [{"role": "user", "content": "hello"}]
    run, conv = t.begin(msgs)
    assert t.begin(msgs)[0] == run and {s[3] for s in cc.starts} == {conv}, "the spans carry today's key"
    assert len([s for s in cc.starts if s[1] == "conversation"]) == 1
    t.end_request(conv)
    assert run in cc.ends


# ── section 3a: no key change needed (one assertion each) ─────────────────────────────────────────────────────────

class _Healthy:
    def healthy(self):
        return True


def test_the_token_cache_is_keyed_by_token_id():
    r = WorkspaceTokenResolver(None, mode="shared", listen=False, last_used=False)
    r.listener = _Healthy()
    r._store("tok_a", _Entry("p1", "user", {"workspace_id": "ws_a"}, T0), r._gen)
    # a token id names one token, whose facts carry its one workspace: no workspace part needed in the key
    assert list(r._cache) == ["tok_a"] and r._cached("tok_a", T0).facts["workspace_id"] == "ws_a"


def test_policy_decisions_take_the_workspace():
    # the policy snapshot is global (keyed by its version); every decision over it is made per workspace in Rust
    for fn in (catalog.tool_filter, catalog.server_filter, catalog.asset_decide, catalog.mcp_gate):
        assert list(inspect.signature(fn).parameters)[2] == "workspace", fn.__name__
