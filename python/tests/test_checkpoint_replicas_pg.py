"""C3 R3 scale-out Task 7 (SO16-SO18): the compile checkpoint and record-once across proxy replicas.

With more than one live proxy replica (`CC_CHECKPOINT_SYNC=auto`; `always`; `off`) a request reads the pins it lacks
before compiling (read-through: `checkpoint_missing`, one `item = ANY(...)` read, 250 ms deadline) and writes its new
pins and record-once rows while the upstream call runs (write-through; the response waits at most 250 ms before its
status line). So the next request of a sequential client gets byte-identical bytes on any replica.

- In process: one replica (auto, one live proxy) issues **0** statements on the request path beyond today's lazy load
  (a statement-counting wrapper around the store's connections); with sync on, a read and a write per request; read
  and write faults are cold or left to the flusher, never a failed request, and counted.
- Subprocesses (the real proxy, two replicas on one scratch database and key, a per-request A, B, A, B balancer): a
  12-turn conversation, the restart corpus's adaptive-level and oversized-tool-output cases forward exactly the bytes
  of a single-replica control run on every turn, and the record-once rows equal the control's; with sync off the
  level case differs (the test can fail); a database cut mid-conversation keeps every request at 200 (cold) and the
  bytes equal the control's again after the link is back.
"""
from __future__ import annotations

import json
import random
import threading
import time

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_missing"):
    pytest.skip("core built without the replica checkpoint bindings", allow_module_level=True)

import restart_harness as h  # noqa: E402
from context_compiler import ContextInterceptor  # noqa: E402
from context_compiler import checkpoint as ckpt  # noqa: E402
from context_compiler import checkpoint_pg  # noqa: E402
from context_compiler.checkpoint import Checkpoint  # noqa: E402

pytestmark = requires_postgres

KEY = h.CHECKPOINT_KEY
WS = h.WORKSPACE
WORDS = ("proxy compiler request token cache window history stream thread scan prose tool output resend "
         "conversation item level budget pass graph quality floor gate result latency model provider bytes "
         "prompt summary detail profile benchmark eviction policy scope digest entry").split()


def _prose(rnd, lo, hi):
    # The compiler only changes an item it gains tokens on (db07a09eb: no gain is the exact input bytes). Filler
    # openers are a gain from O2 up and none at O1, so the level an item is first met at decides its bytes.
    sentences = [rnd.choice(("In order to ", "Please note that ", "It is important to note that ", "")) +
                 " ".join(rnd.choice(WORDS) for _ in range(rnd.randint(6, 18))) + "."
                 for _ in range(rnd.randint(lo, hi))]
    return "\n\n".join(" ".join(sentences[i:i + 3]) for i in range(0, len(sentences), 3))


@pytest.fixture
def db():
    dsn = h.create_scratch_db(POSTGRES_DSN)
    try:
        yield dsn
    finally:
        h.drop_scratch_db(POSTGRES_DSN, dsn)


# ── in process: the statement count of one replica, the faults ─────────────────────────────────────────────────────

class _Counting:
    """A psycopg connection that counts its statements by the role of the thread that opened it."""

    def __init__(self, conn, role, counts):
        self._c, self._role, self._counts = conn, role, counts

    def execute(self, *a, **k):
        self._counts[self._role] = self._counts.get(self._role, 0) + 1
        return self._c.execute(*a, **k)

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.fixture
def counted(monkeypatch):
    counts: dict = {}
    real = checkpoint_pg.PgStore._connect

    def connect(self, timeout_ms):
        name = threading.current_thread().name
        role = "load" if "load" in name or "prewarm" in name else "wt" if "-wt" in name else "flush"
        return _Counting(real(self, timeout_ms), role, counts)
    monkeypatch.setattr(checkpoint_pg.PgStore, "_connect", connect)
    return counts


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in (ckpt.KEY_ENV, ckpt.KEY_FILE_ENV, ckpt.DSN_ENV, ckpt.SYNC_ENV):
        monkeypatch.delenv(var, raising=False)
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


def _turn_items(k, seed=5):
    rnd = random.Random(seed)
    items = [(_prose(rnd, 30, 40), "system", "system_prompt"), (_prose(rnd, 10, 20), "llm_call", "user_message")]
    for _ in range(k):
        items.append((_prose(rnd, 3, 8), "llm_call", "assistant_response"))
        items.append((_prose(rnd, 3, 8), "llm_call", "user_message"))
    return items


def _one_request(cp, cc, k, conv="conv-k1"):
    """One proxy-shaped request in process: begin, read-through, compile, write-through (waited)."""
    scope = cp.begin(WS, conv)
    items = _turn_items(k)
    code = cp.read_through(scope, WS, cc.prefetch_batch(items, reuse_scope=scope))
    cc.begin_request(2_000 * k, conversation=conv, workspace=WS, checkpoint_scope=scope)
    try:
        out = [str(cc.intercept_value(t, source=s, name=n, record=False)) for t, s, n in items]
    finally:
        cc.end_request()
    ok = cp.write_through(scope).wait(5.0)
    return code, ok, out


def _open(db, mode, live):
    cp = Checkpoint.open(store="postgres", dsn=db, key=KEY)
    assert cp.enabled, cp.off_reason
    cp.sync_mode, cp.sync_live = mode, (lambda: live)
    assert cp._pg.prewarmed.wait(10)
    return cp, ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False,
                                  context_window=100_000, stable_history=True, checkpoint=cp)


def test_one_replica_issues_no_extra_statement_on_the_request_path(db, counted):
    cp, cc = _open(db, "auto", live=False)
    try:
        _one_request(cp, cc, 1)  # the conversation's first request: today's lazy read
        before = dict(counted)
        for k in range(2, 6):
            code, ok, _ = _one_request(cp, cc, k)
            assert (code, ok) == ("off", True)
        assert {r: counted.get(r, 0) - before.get(r, 0) for r in ("load", "wt")} == {"load": 0, "wt": 0}
        st = cp.status()["sync"]
        assert st["mode"] == "auto" and st["active"] is False
        assert st["readthrough_reads"] == st["writethrough_writes"] == 0
    finally:
        cp.close()


def test_with_sync_on_each_request_reads_what_it_lacks_and_writes_what_it_compiled(db, counted, monkeypatch):
    monkeypatch.setenv(ckpt.SYNC_ENV, "always")
    assert ckpt.sync_mode_from() == "always"
    cp, cc = _open(db, "always", live=False)
    try:
        first = _one_request(cp, cc, 1)
        assert first[0] == "skipped" and first[1]  # the lazy read already read this conversation
        before = dict(counted)
        code, ok, _ = _one_request(cp, cc, 2)
        assert code == "ok" and ok
        assert counted.get("load", 0) - before.get("load", 0) == 2  # pins of the missing items + newer seen rows
        assert counted.get("wt", 0) > before.get("wt", 0)
        # nothing missing: no pins are read, but the record-once rows are still refreshed (a short turn on another
        # replica adds no item; without this read its pieces would be recorded again)
        before = dict(counted)
        assert _one_request(cp, cc, 2)[0] in ("ok", "empty")
        assert counted.get("load", 0) - before.get("load", 0) <= 2
        st = cp.status()["sync"]
        assert st["readthrough_reads"] == 2 and st["writethrough_writes"] >= 2 and st["readthrough_errors"] == 0
        import psycopg
        with psycopg.connect(db) as c:
            assert c.execute("SELECT COUNT(*) FROM cc_checkpoint_pins").fetchone()[0] > 0  # before any flush tick
    finally:
        cp.close()


def test_read_and_write_faults_are_cold_and_counted_never_a_failed_request(db, monkeypatch):
    cp, cc = _open(db, "always", live=True)
    try:
        _one_request(cp, cc, 1)
        baseline = _one_request(cp, cc, 2)[2]

        def boom(*a, **k):
            raise RuntimeError("database gone")
        monkeypatch.setattr(cp._pg, "_read_items", boom)
        monkeypatch.setattr(cp._pg, "_write_through", boom)
        code, ok, out = _one_request(cp, cc, 3)
        assert code == "error" and ok  # the write failed fast: nothing left to wait for
        assert out[:len(baseline)] == baseline  # what this replica sent before is sent again
        slow = threading.Event()
        monkeypatch.setattr(cp._pg, "_read_items", lambda *a, **k: slow.wait(1) or "ok")
        def slow_write(*a, **k):
            slow.wait(1)
            raise RuntimeError("statement timeout")
        monkeypatch.setattr(cp._pg, "_write_through", slow_write)
        t0 = time.monotonic()
        code, ok, _ = _one_request_nowait(cp, cc, 4)
        assert code == "timeout" and not ok
        assert time.monotonic() - t0 < 1.0  # 250 ms read deadline + 250 ms write wait
        st = cp.status()["sync"]
        assert st["readthrough_errors"] == 2 and st["writethrough_errors"] >= 1 and st["writethrough_late"] >= 1
        slow.set()
        time.sleep(0.3)  # the slow write-through fails and gives its rows back
        monkeypatch.undo()
        assert cp.flush(timeout=10)  # the failed write-throughs' rows went back to the flusher
        import psycopg
        with psycopg.connect(db) as c:
            stored = c.execute("SELECT COUNT(*) FROM cc_checkpoint_pins").fetchone()[0]
        assert stored == cp.status()["pins"] > 0  # every pin of the book is in the store
    finally:
        cp.close()


def _one_request_nowait(cp, cc, k, conv="conv-k1"):
    scope = cp.begin(WS, conv)
    items = _turn_items(k)
    code = cp.read_through(scope, WS, cc.prefetch_batch(items, reuse_scope=scope))
    cc.begin_request(2_000 * k, conversation=conv, workspace=WS, checkpoint_scope=scope)
    try:
        out = [str(cc.intercept_value(t, source=s, name=n, record=False)) for t, s, n in items]
    finally:
        cc.end_request()
    return code, cp.write_through(scope).wait(), out


# ── subprocesses: two replicas behind a per-request round-robin vs one ─────────────────────────────────────────────

UA = h.UA


def _cc_body(turns: int, seed: int = 23) -> list:
    """A 12-turn Claude-Code-shaped conversation (string system, prose turns, a tool loop every third turn): the full
    request body of every turn (the API is stateless)."""
    rnd = random.Random(seed)
    system = _prose(rnd, 30, 40)
    messages = [{"role": "user", "content": _prose(rnd, 8, 14)}]
    bodies = []
    for t in range(turns):
        bodies.append({"model": "claude-sonnet-4-5", "max_tokens": 512, "system": system,
                       "messages": json.loads(json.dumps(messages))})
        if t % 3 == 2:
            tid = f"toolu_{t:04d}"
            messages.append({"role": "assistant", "content": [
                {"type": "text", "text": _prose(rnd, 2, 4)},
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"ls {t}"}}]})
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid,
                 "content": "\n".join(f"{i:>5}\t{_prose(rnd, 1, 1)}" for i in range(40))}]})
        else:
            messages.append({"role": "assistant", "content": _prose(rnd, 3, 7)})
            messages.append({"role": "user", "content": _prose(rnd, 3, 7)})
    return bodies


def _corpus_cases() -> list:
    corpus = h.load_corpus()
    long = next(c for c in corpus if c["category"] == "long" and len(c["requests"]) >= 5)  # crosses O0 -> O1 -> O2
    tool = next(c for c in corpus if c["category"] == "tool_output")  # the task changes after the output
    return [("long", long["requests"]), ("tool_output", tool["requests"])]


def _seen_rows(dsn) -> list:
    import psycopg
    with psycopg.connect(dsn) as c:
        return sorted((bytes(r[0]), r[1], bytes(r[2] or b""), bytes(r[3])) for r in c.execute(
            "SELECT scope_id, instance, last_order, seen FROM cc_checkpoint_seen"))


def _replay(tmp_path, name, pg, convs, replicas, sync="auto", cut=None, between=None):
    """Replay `convs` [(id, [body])] turn by turn, request i of a conversation to replica i % replicas. Returns
    ({conv: [forwarded body]}, [status per replica], [statuses])."""
    home = tmp_path / name
    home.mkdir()
    provider = h.PrefixCacheProvider()
    env = {"CC_CHECKPOINT_SYNC": sync}
    procs = []
    try:
        for i in range(replicas):
            procs.append(h.Proxy(home, provider.url, home / f"trace-{i}.jsonl", True, pg, extra_env=env,
                                 extra_args=("--sync-live", "1" if replicas > 1 else "")))
        out, statuses = {}, []
        for cid, bodies in convs:
            sent = []
            for i, body in enumerate(bodies):
                if between is not None:
                    between(cid, i)
                n0 = len(provider.records)
                statuses.append(procs[i % replicas].post(h._body(body)))
                sent.append(provider.records[-1][0] if len(provider.records) == n0 + 1 else None)
            out[cid] = sent
        st = [p.checkpoint_status() for p in procs]
        for p in procs:
            p.shutdown(force=True)  # the final flush: record-once rows are compared afterwards
        return out, st, statuses
    finally:
        provider.close()
        for p in procs:
            if p.proc.poll() is None:
                p.kill()


@pytest.fixture
def dbs():
    made = []

    def make():
        made.append(h.create_scratch_db(POSTGRES_DSN))
        return made[-1]
    yield make
    for d in made:
        h.drop_scratch_db(POSTGRES_DSN, d)


def test_alternating_replicas_forward_the_single_replica_bytes_on_every_turn(tmp_path, dbs):
    convs = [("twelve", _cc_body(12))] + _corpus_cases()
    control_db, rep_db, off_db = dbs(), dbs(), dbs()
    control, _, cst = _replay(tmp_path, "control", control_db, convs, 1)
    assert set(cst) == {200}
    got, st, rst = _replay(tmp_path, "replicas", rep_db, convs, 2)
    assert set(rst) == {200}
    for cid, _ in convs:
        diff = [i for i, (a, b) in enumerate(zip(control[cid], got[cid])) if a != b]
        assert diff == [], f"{cid}: turns {diff} differ from the single-replica control"
    for s in st:
        sync = s.get("sync") or {}
        assert sync.get("active") is True and sync.get("readthrough_reads", 0) > 0, s
        assert sync.get("writethrough_writes", 0) > 0 and sync.get("readthrough_errors") == 0, s
        assert s.get("pins_mismatched") == 0
    assert _seen_rows(rep_db) == _seen_rows(control_db) != []  # record-once: what one replica would have recorded

    # Honesty: the same balancer without sync sends other bytes for the task-change case (the other replica selects
    # the oversized output's sentences again, against the new task).
    off, _, _ = _replay(tmp_path, "off", off_db, [convs[2]], 2, sync="off")
    assert off["tool_output"] != control["tool_output"]


def _pieces_new(home) -> int:
    """Pieces recorded as new (the usage_record step's `pieces_new`) summed over every replica's trace file."""
    total = 0

    def walk(x):
        nonlocal total
        if isinstance(x, dict):
            if isinstance(x.get("pieces_new"), int):
                total += x["pieces_new"]
                return
            for v in x.values():
                walk(json.loads(v) if isinstance(v, str) and v.startswith("{") else v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    for f in sorted(home.glob("trace-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                walk(json.loads(line))
    return total


def test_a_meta_only_flush_never_undoes_another_replicas_record_once_write(tmp_path, dbs):
    """G7 (record-once at k > 1): after every response the guard's meta dirties the conversation's record-once scope
    and the 1 s flusher writes it. That flush must write the meta only: writing this replica's (older) instances back
    replaced the rows the next replica had just written, and moved this replica's seen mark past them, so the request
    after that recorded the other replica's pieces again. Turns alternate A, B with a pause after each B turn, so both
    replicas' flushers run between B's write-through and A's next read."""
    bodies = _cc_body(14, seed=41)
    control_db, rep_db = dbs(), dbs()
    _, _, cst = _replay(tmp_path, "control", control_db, [("c", bodies)], 1)
    assert set(cst) == {200}

    def between(_cid, i):
        if i >= 2 and i % 2 == 0:
            time.sleep(1.6)  # > the 1 s flush interval: A's and B's meta-only flushes both land here
    _, st, rst = _replay(tmp_path, "replicas", rep_db, [("c", bodies)], 2, between=between)
    assert set(rst) == {200}
    assert all((s.get("sync") or {}).get("readthrough_errors") == 0 for s in st), st
    control_new, rep_new = _pieces_new(tmp_path / "control"), _pieces_new(tmp_path / "replicas")
    assert control_new > 0
    assert rep_new == control_new, f"recorded {rep_new} pieces as new across two replicas, one replica {control_new}"


def test_a_database_cut_mid_conversation_is_cold_then_recovers(tmp_path, dbs):
    from _tcp_relay import TcpRelay
    bodies = _cc_body(12, seed=31)
    control_db, rep_db = dbs(), dbs()
    control, _, _ = _replay(tmp_path, "control", control_db, [("c", bodies)], 1)
    relay = TcpRelay.for_dsn(rep_db)
    try:
        def between(_cid, i):
            if i == 4:
                relay.cut()
            elif i == 8:
                relay.restore()
                time.sleep(2.5)  # the flushers write what the write-throughs could not
        got, st, statuses = _replay(tmp_path, "cut", relay.dsn(rep_db), [("c", bodies)], 2, between=between)
    finally:
        relay.close()
    assert statuses == [200] * 12  # never a failed request
    assert sum((s.get("sync") or {}).get("readthrough_errors", 0) for s in st) >= 1
    assert sum((s.get("sync") or {}).get("writethrough_errors", 0) for s in st) >= 1
    assert [i for i in range(8, 12) if got["c"][i] != control["c"][i]] == []  # recovered after the link is back
