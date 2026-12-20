"""The shared-mode compile checkpoint store (C3 R3 cache recovery, Task 6) on a scratch Postgres database (never
ccdb): the additive schema block, the restart round trip through Postgres, first writer wins (and a replaced pin
overwrites only the value it replaced), the 250 ms read deadline, the sweeper, the workspace cascade, rows moved to
another conversation or workspace, and no content in any row."""
from __future__ import annotations

import os
import random
import re
import threading
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_scope_id"):
    pytest.skip("core built without the Postgres checkpoint binding", allow_module_level=True)

from context_compiler import ContextInterceptor  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import checkpoint as ckpt  # noqa: E402
from context_compiler.checkpoint import Checkpoint  # noqa: E402
from context_compiler.checkpoint_pg import PgStore  # noqa: E402

pytestmark = requires_postgres

KEY = "5e" * 32
NS = "proxy"
WINDOW = 100_000
TABLES = ("cc_checkpoint_conversations", "cc_checkpoint_pins", "cc_checkpoint_seen")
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


def _turns(n: int, seed: int = 11) -> list:
    rnd = random.Random(seed)
    items = [("system", "system_prompt", _prose(rnd, 40, 60)), ("llm_call", "user", _prose(rnd, 12, 25))]
    for _ in range(n):
        items.append(("llm_call", "assistant", _prose(rnd, 2, 7)))
        items.append(("tool", "Bash", "\n".join(f"{i:>5}\t{_prose(rnd, 1, 1)}" for i in range(rnd.randint(30, 90)))))
    return items


def _cc(cp) -> ContextInterceptor:
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False,
                              context_window=WINDOW, stable_history=True, checkpoint=cp)


def _request(cc, k: int, conv: str, workspace: str) -> list:
    cc.begin_request(9_000 * k, conversation=conv, workspace=workspace)
    try:
        return [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in _turns(k)]
    finally:
        cc.end_request()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in (ckpt.KEY_ENV, ckpt.KEY_FILE_ENV, ckpt.DSN_ENV):
        monkeypatch.delenv(var, raising=False)
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ckpt") as d:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A'),"
                      " ('ws_b', 'org_b', 'B')")
            c.commit()
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        yield c


def _open(dsn, wait: bool = True, **kw) -> Checkpoint:
    """A process's checkpoint. `wait`: until its loader connections are open, as they are long before a running
    proxy's first request (a read racing the background connects can miss the 250 ms deadline: a cold start)."""
    cp = Checkpoint.open(store="postgres", dsn=dsn, key=KEY, **kw)
    assert cp.enabled, cp.off_reason
    if wait:
        assert cp._pg.prewarmed.wait(10)
    return cp


def _count(conn, table, where="TRUE", params=()):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


# ── schema ───────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_block_is_additive_last_idempotent_and_cascades(conn):
    assert store.CATALOG_SCHEMA_SQL.count("-- C3 R3 cache recovery") == 1
    block = store.CATALOG_SCHEMA_SQL.split("-- C3 R3 cache recovery", 1)[1].split("\n", 1)[1]
    block = re.split(r"\n-- C3 ", block, maxsplit=1)[0]  # up to the next block
    assert "\n-- " not in block  # one block: no other block's marker inside
    assert not re.search(r"\b(ALTER|DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for stmt in (s.strip() for s in block.split(";") if s.strip()):
        assert stmt.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS")), stmt
    cols = conn.execute("SELECT table_name, column_name, data_type FROM information_schema.columns "
                        "WHERE table_name = ANY(%s) ORDER BY 1, 2", (list(TABLES),)).fetchall()
    cons = conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid::regclass::text = ANY(%s) ORDER BY 1", (list(TABLES),)).fetchall()
    with conn.transaction():
        store.ensure_schema(conn)
        store.ensure_schema(conn)
    assert conn.execute("SELECT table_name, column_name, data_type FROM information_schema.columns "
                        "WHERE table_name = ANY(%s) ORDER BY 1, 2", (list(TABLES),)).fetchall() == cols
    assert conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid::regclass::text = ANY(%s) ORDER BY 1", (list(TABLES),)).fetchall() == cons
    fks = {n: d for n, d in cons if "FOREIGN KEY" in d}
    assert set(fks) == {"cc_checkpoint_conversations_ws_fk", "cc_checkpoint_pins_conv_fk", "cc_checkpoint_seen_conv_fk"}
    assert all("ON DELETE CASCADE" in d for d in fks.values())
    # the text columns are ids and codes: content does not fit
    text_cols = {(t, c) for t, c, d in cols if d in ("text", "character varying")}
    assert text_cols == {(t, c) for t in TABLES for c in ("workspace_id", "namespace")} | {
        ("cc_checkpoint_conversations", "org_id"), ("cc_checkpoint_conversations", "model")}
    assert conn.execute("SELECT to_regclass('idx_checkpoint_conv_expires')").fetchone()[0] is not None
    ins = ("INSERT INTO cc_checkpoint_conversations (org_id, workspace_id, namespace, scope_id, compat, model, "
           "last_used_at, expires_at) VALUES ('org_default', 'ws_a', 'proxy', %s, %s, %s, now(), now())")
    conn.execute(ins, (b"\1" * 16, b"\2" * 16, "claude-opus-5-5"))
    import psycopg
    for model in ("Please summarise the attached contract", "m" * 129, "a\nb"):
        with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.StringDataRightTruncation)):
            conn.execute(ins, (b"\3" * 16, b"\2" * 16, model))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(ins.replace("'proxy'", "'Hello there'"), (b"\4" * 16, b"\2" * 16, ""))


# ── round trip and restart ───────────────────────────────────────────────────────────────────────────────────────


def test_a_restart_reloads_from_postgres_and_sends_the_same_bytes(dsn, conn):
    cp = _open(dsn)
    cc = _cc(cp)
    for k in range(1, 13):
        _request(cc, k, "control-conversation", "ws_a")
    expected = _request(cc, 13, "control-conversation", "ws_a")
    cc = _cc(cp)
    for k in range(1, 13):
        _request(cc, k, "restarted-conversation", "ws_a")
    assert cp.close()  # the final flush writes everything
    assert _count(conn, "cc_checkpoint_conversations") == 2
    pins = _count(conn, "cc_checkpoint_pins")
    assert pins > 0
    assert conn.execute("SELECT SUM(pin_count) FROM cc_checkpoint_conversations").fetchone()[0] == pins
    assert conn.execute("SELECT DISTINCT org_id, workspace_id, namespace FROM cc_checkpoint_conversations"
                        ).fetchall() == [("org_default", "ws_a", NS)]
    # Nothing stored is content: no text, no conversation key, no tool name, in any column of any row.
    dump = b"".join(
        b"|".join(bytes(v) if isinstance(v, (bytes, memoryview)) else str(v).encode() for v in row)
        for t in TABLES for row in conn.execute(f"SELECT * FROM {t}").fetchall())
    needles = [b"restarted-conversation", b"control-conversation", b"Bash"]
    needles += [t.encode()[i:i + 24] for _, _, t in _turns(12) for i in (0, 40)]
    assert not [n for n in needles if n and n in dump]

    _core.process_cache_clear()  # a new process: empty result cache and book
    cp = _open(dsn)
    cc = _cc(cp)
    got = _request(cc, 13, "restarted-conversation", "ws_a")
    assert got == expected
    assert cc.checkpoint_outcomes.get("restored", 0) > 0
    assert cc.checkpoint_outcomes.get("mismatched", 0) == 0
    st = cp.status()
    assert st["store"] == "postgres" and st["loaded_pins"] > 0 and st["load_errors"] == 0
    cp.close()


def test_a_request_without_a_workspace_gets_no_checkpoint(dsn, conn):
    cp = _open(dsn)
    assert cp.begin("", "conv") == ""
    cc = _cc(cp)
    _request(cc, 2, "conv", "")
    assert cc.checkpoint_outcomes.get("pinned", 0) == 0
    assert cp.close()
    assert _count(conn, "cc_checkpoint_conversations") == 0


# ── writes: first writer wins, replacements, lock order ──────────────────────────────────────────────────────────


def _pin(item: int, out: int, level: int = 1, mask=None, replaces=None, at: int = 1_790_000_000):
    return (bytes([item]) * 16, level, mask, bytes([out]) * 16, at, None if replaces is None else bytes([replaces]) * 16)


def _conv(sid: int, pins, ws="ws_a", compat=7, last_used=None, ttl=7200):
    lu = int(time.time()) if last_used is None else last_used
    return (bytes([sid]) * 16, ws, bytes([compat]) * 16, lu, lu + ttl, pins)


def _stored(conn, sid: int, item: int, ws="ws_a"):
    row = conn.execute("SELECT level, out FROM cc_checkpoint_pins WHERE workspace_id = %s AND namespace = %s "
                       "AND scope_id = %s AND item = %s", (ws, NS, bytes([sid]) * 16, bytes([item]) * 16)).fetchone()
    return None if row is None else (row[0], bytes(row[1])[0])


def test_two_writers_same_pin_the_first_is_kept_and_a_replacement_overwrites_only_its_value(dsn, conn):
    a, b = PgStore(dsn, NS), PgStore(dsn, NS)
    try:
        assert a.write([_conv(1, [_pin(10, 0xA1, mask=b"\x02\x01\x03")])])["pins"] == 1
        assert b.write([_conv(1, [_pin(10, 0xB1, level=3), _pin(11, 0xB2)])])["pins"] == 1  # only the new item
        assert _stored(conn, 1, 10) == (1, 0xA1) and _stored(conn, 1, 11) == (1, 0xB2)
        # a replacement after a verified mismatch overwrites exactly the value it replaced
        assert b.write([_conv(1, [_pin(10, 0xC1, level=2, replaces=0xA1)])])["replaced"] == 1
        assert _stored(conn, 1, 10) == (2, 0xC1)
        # ...never a value another writer stored meanwhile
        assert a.write([_conv(1, [_pin(10, 0xD1, level=0, replaces=0xA1)])])["replaced"] == 0
        assert _stored(conn, 1, 10) == (2, 0xC1)
        # a replacement of a pin the store never had is an insert
        assert a.write([_conv(1, [_pin(12, 0xE1, replaces=0x99)])])["pins"] == 1
        assert conn.execute("SELECT pin_count FROM cc_checkpoint_conversations").fetchone()[0] == 3
        assert _count(conn, "cc_checkpoint_pins") == 3
        # times only move forward
        before = conn.execute("SELECT last_used_at, expires_at FROM cc_checkpoint_conversations").fetchone()
        a.write([_conv(1, [], last_used=1_700_000_000)])
        assert conn.execute("SELECT last_used_at, expires_at FROM cc_checkpoint_conversations").fetchone() == before
        # a new compat (compiler upgrade) takes the conversation over and drops the old epoch's pins
        a.write([_conv(1, [_pin(13, 0xF1)], compat=8)])
        assert _count(conn, "cc_checkpoint_pins") == 1 and _stored(conn, 1, 13) == (1, 0xF1)
        assert conn.execute("SELECT pin_count, compat FROM cc_checkpoint_conversations").fetchone() == (1, b"\x08" * 16)
        # no workspace, or one that does not exist: nothing written; idempotent rewrite
        assert a.write([_conv(2, [_pin(1, 1)], ws=""), _conv(3, [_pin(1, 1)], ws="ws_gone")])["skipped"] == 2
        assert a.write([_conv(1, [_pin(13, 0xF1)], compat=8)])["pins"] == 0
        assert _count(conn, "cc_checkpoint_conversations") == 1
    finally:
        a.close()
        b.close()


def test_concurrent_writers_in_any_order_never_deadlock(dsn, conn):
    stores = [PgStore(dsn, NS) for _ in range(3)]
    errors: list = []

    def run(st, seed):
        rnd = random.Random(seed)
        for _ in range(6):
            batch = [_conv(sid, [_pin(i, rnd.randrange(256)) for i in rnd.sample(range(1, 60), 20)],
                           ws=rnd.choice(("ws_a", "ws_b"))) for sid in rnd.sample(range(1, 40), 25)]
            rnd.shuffle(batch)
            try:
                st.write(batch)
            except Exception as e:  # pragma: no cover - the assertion below shows it
                errors.append(repr(e))

    threads = [threading.Thread(target=run, args=(st, i)) for i, st in enumerate(stores)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    for st in stores:
        st.close()
    assert not errors
    assert conn.execute("SELECT bool_and(c.pin_count = (SELECT COUNT(*) FROM cc_checkpoint_pins p WHERE "
                        "p.workspace_id = c.workspace_id AND p.namespace = c.namespace AND p.scope_id = c.scope_id))"
                        " FROM cc_checkpoint_conversations c").fetchone()[0] is True


def test_a_failed_write_requeues_and_the_next_flush_writes(dsn, conn, monkeypatch):
    cp = _open(dsn)
    _request(_cc(cp), 2, "conv", "ws_a")
    down = {"on": True}
    real = cp._pg.write

    def flaky(batch):
        if down["on"]:
            raise RuntimeError("database went away")
        return real(batch)

    monkeypatch.setattr(cp._pg, "write", flaky)
    assert not cp.flush()
    assert cp.status()["flush_errors"] >= 1 and _count(conn, "cc_checkpoint_pins") == 0
    down["on"] = False
    assert cp.flush()
    assert _count(conn, "cc_checkpoint_pins") > 0
    cp.close()


# ── reads: deadline and back-off ─────────────────────────────────────────────────────────────────────────────────


def test_a_locked_table_is_a_cold_start_within_the_deadline(dsn, conn, monkeypatch):
    monkeypatch.setattr(ckpt, "PG_RETRY_S", 0.5)
    cp = _open(dsn)
    _request(_cc(cp), 3, "slow-conv", "ws_a")
    assert cp.close()
    _core.process_cache_clear()
    import psycopg
    holder = psycopg.connect(dsn)
    holder.execute("LOCK TABLE cc_checkpoint_conversations IN ACCESS EXCLUSIVE MODE")
    sleeper = threading.Thread(target=lambda: holder.execute("SELECT pg_sleep(1.2)"))
    sleeper.start()
    try:
        cp = _open(dsn)
        t0 = time.monotonic()
        scope = cp.begin("ws_a", "slow-conv")
        elapsed = time.monotonic() - t0
        assert scope and elapsed < 0.5, elapsed  # the 250 ms deadline plus a busy host's thread hand-off
        assert cp.status()["load_errors"] == 1
        # the request itself proceeds: cold compiles, pinned again in memory
        cc = _cc(cp)
        t0 = time.monotonic()
        _request(cc, 3, "slow-conv", "ws_a")
        assert cc.checkpoint_outcomes.get("restored", 0) == 0
        # within the back-off no second read is tried
        cp.begin("ws_a", "slow-conv")
        assert cp.status()["load_errors"] == 1
    finally:
        sleeper.join()
        holder.rollback()
        holder.close()
    time.sleep(0.6)  # past the back-off: the next request reads again (and the lock is gone)
    cp.begin("ws_a", "slow-conv")
    st = cp.status()
    assert st["load_errors"] == 1 and st["loaded_conversations"] == 1
    cp.close()


def test_a_bad_row_or_repeated_timeouts_settle_the_conversation_cold(dsn, conn, monkeypatch):
    monkeypatch.setattr(ckpt, "PG_RETRY_S", 0.0)
    cp = _open(dsn)
    reads = []
    real = cp._pg.load

    def counting(scope, *a, **kw):
        reads.append(scope)
        return real(scope, *a, **kw)

    monkeypatch.setattr(cp._pg, "load", counting)
    # a row that fails verification: settled at once, counted once, never read again in this process
    sid = bytes(_core.checkpoint_scope_id(_core.checkpoint_scope(NS, "ws_a", "bad")))
    conn.execute("INSERT INTO cc_checkpoint_conversations (org_id, workspace_id, namespace, scope_id, compat, "
                 "last_used_at, expires_at) VALUES ('org_default', 'ws_a', %s, %s, %s, now(), "
                 "'2200-01-01'::timestamptz)", (NS, sid, b"\x01" * 16))  # a time past u32 seconds: bad_row
    for _ in range(4):
        cp.begin("ws_a", "bad")
    assert len(reads) == 1 and cp.status()["load_errors"] == 1
    # reads that keep failing: tried PG_SETTLE_AFTER times, then settled
    monkeypatch.setattr(cp._pg, "load", lambda scope, *a, **kw: reads.append(scope) or "timeout")
    reads.clear()
    for _ in range(ckpt.PG_SETTLE_AFTER + 3):
        cp.begin("ws_a", "slow")
    assert len(reads) == ckpt.PG_SETTLE_AFTER
    assert cp.status()["load_errors"] == 1 + ckpt.PG_SETTLE_AFTER
    cp.close()


def test_repeated_read_timeouts_do_not_accumulate_connections(dsn, conn):
    st = PgStore(dsn, NS, loaders=2)
    import psycopg
    holder = psycopg.connect(dsn)
    holder.execute("LOCK TABLE cc_checkpoint_conversations IN ACCESS EXCLUSIVE MODE")
    cp = None
    try:
        cp = _open(dsn)  # for the scope id only
        scope = _core.checkpoint_scope(NS, "ws_a", "c")
        sid = bytes(_core.checkpoint_scope_id(scope))
        for _ in range(8):
            assert st.load(scope, "ws_a", sid, int(time.time())) in ("timeout", "error")
            time.sleep(0.15)  # the server cancels the read; the loader drops its session
        assert len(st._loader_conns) <= 2
    finally:
        holder.rollback()
        holder.close()
        st.close()
        if cp is not None:
            cp.close()  # one Checkpoint per process: a leaked one's flush thread would share the next test's book


def test_an_unreachable_database_never_delays_or_fails_a_request(monkeypatch):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cp = _open(f"postgresql://postgres:x@127.0.0.1:{port}/postgres", wait=False)
    cc = _cc(cp)
    t0 = time.monotonic()
    out = _request(cc, 2, "conv", "ws_a")
    assert out and time.monotonic() - t0 < 5
    t0 = time.monotonic()
    assert cp.begin("ws_a", "another-conv")
    assert time.monotonic() - t0 < 0.5  # the 250 ms deadline plus a busy host's thread hand-off
    assert not cp.flush()  # the write fails, the pins stay queued
    # The flush thread may be retrying the dead database: status says "busy" then (it never waits), so read it once
    # the thread lets go.
    deadline, st = time.monotonic() + 10, cp.status()
    while st.get("busy") and time.monotonic() < deadline:
        time.sleep(0.05)
        st = cp.status()
    assert st["dirty"] > 0
    cp.close(timeout=1)


# ── isolation: rows moved to another conversation or workspace ───────────────────────────────────────────────────


def _copy(conn, src_ws, src_sid, dst_ws, dst_sid):
    conn.execute("""INSERT INTO cc_checkpoint_conversations (org_id, workspace_id, namespace, scope_id, compat,
                        last_used_at, expires_at, pin_count)
                    SELECT w.org_id, %s, namespace, %s, compat, last_used_at, expires_at, pin_count
                    FROM cc_checkpoint_conversations c, cc_workspaces w
                    WHERE w.workspace_id = %s AND c.workspace_id = %s AND c.scope_id = %s""",
                 (dst_ws, dst_sid, dst_ws, src_ws, src_sid))
    conn.execute("""INSERT INTO cc_checkpoint_pins (workspace_id, namespace, scope_id, item, level, mask, out, created_at)
                    SELECT %s, namespace, %s, item, level, mask, out, created_at FROM cc_checkpoint_pins
                    WHERE workspace_id = %s AND scope_id = %s""", (dst_ws, dst_sid, src_ws, src_sid))


def test_rows_copied_to_another_conversation_or_workspace_only_cause_misses(dsn, conn):
    cp = _open(dsn)
    for k in (1, 2, 3):
        _request(_cc(cp), k, "victim", "ws_a")
    src = bytes(_core.checkpoint_scope_id(_core.checkpoint_scope(NS, "ws_a", "victim")))
    assert cp.close()
    targets = [("ws_a", "other-conv"), ("ws_b", "victim")]
    _core.process_cache_clear()
    cp = _open(dsn)  # same key: the copier knows where to put the rows
    for ws, conv in targets:
        _copy(conn, "ws_a", src, ws, bytes(_core.checkpoint_scope_id(_core.checkpoint_scope(NS, ws, conv))))
    for ws, conv in targets:
        cc = _cc(cp)
        _request(cc, 3, conv, ws)
        assert cc.checkpoint_outcomes.get("restored", 0) == 0, (ws, conv)
        assert cc.checkpoint_outcomes.get("pinned", 0) > 0
    # a row read for one conversation that names another is refused whole by Rust
    row = conn.execute("SELECT workspace_id, scope_id, compat, 0::bigint, 4000000000::bigint "
                       "FROM cc_checkpoint_conversations WHERE scope_id = %s AND workspace_id = 'ws_a'",
                       (src,)).fetchone()
    other = _core.checkpoint_scope(NS, "ws_a", "third-conv")
    assert _core.checkpoint_load_rows(other, "ws_a", row, [], int(time.time())) == "row_mismatch"
    assert _core.checkpoint_load_rows(_core.checkpoint_scope(NS, "ws_b", "victim"), "ws_b", row, [],
                                      int(time.time())) == "row_mismatch"
    cp.close()


# ── sweeper and retention ────────────────────────────────────────────────────────────────────────────────────────


def test_the_sweeper_drops_expired_other_compat_and_over_cap_conversations(dsn, conn):
    st = PgStore(dsn, NS)
    now = int(time.time())
    try:
        st.write([_conv(1, [_pin(1, 1)], last_used=now - 9000, ttl=7200),            # expired
                  _conv(2, [_pin(1, 1)], compat=9, last_used=now - 3600),              # other compat, idle
                  _conv(3, [_pin(1, 1)], compat=9, last_used=now - 10),                # other compat, in use
                  _conv(4, [_pin(i, i) for i in range(1, 6)], last_used=now - 300),    # oldest live
                  _conv(5, [_pin(i, i) for i in range(1, 4)], last_used=now - 200),
                  _conv(6, [_pin(1, 1)], last_used=now - 100),
                  _conv(7, [_pin(1, 1)], ws="ws_b", last_used=now - 5000)])            # another workspace
        assert st.sweep(now, b"\x07" * 16, max_pins=1000, max_conversations=1000) == {
            "expired": 1, "compat": 1, "capped": 0}
        left = {bytes(r[0])[0] for r in conn.execute("SELECT scope_id FROM cc_checkpoint_conversations")}
        assert left == {3, 4, 5, 6, 7}
        assert _count(conn, "cc_checkpoint_pins", "scope_id = %s", (b"\x01" * 16,)) == 0  # pins went with them
        # caps per workspace: least recently used first; ws_b is under its caps
        assert st.sweep(now, b"\x07" * 16, max_pins=4, max_conversations=3)["capped"] == 2
        left = {bytes(r[0])[0] for r in conn.execute("SELECT scope_id FROM cc_checkpoint_conversations")}
        assert left == {3, 6, 7}
        # one replica at a time
        import psycopg
        with psycopg.connect(dsn) as other:
            other.execute("SELECT pg_advisory_xact_lock(%s)", (0x63635F636B7074,))
            assert st.sweep(now, b"\x07" * 16) is None
    finally:
        st.close()


def test_the_checkpoint_runs_the_sweeper_on_its_schedule(dsn, conn, monkeypatch):
    cp = _open(dsn)
    _request(_cc(cp), 2, "conv", "ws_a")
    assert cp.flush()
    conn.execute("UPDATE cc_checkpoint_conversations SET expires_at = now() - interval '1 minute'")
    monkeypatch.setattr(ckpt, "PG_SWEEP_INTERVAL_S", 0.0)
    assert cp.flush()
    assert cp.last_sweep is not None  # (the flush thread may have swept first)
    assert _count(conn, "cc_checkpoint_conversations") == 0
    cp.close()


def test_deleting_a_workspace_deletes_its_rows(dsn, conn):
    st = PgStore(dsn, NS)
    try:
        st.write([_conv(1, [_pin(1, 1), _pin(2, 2)], ws="ws_a"), _conv(1, [_pin(1, 1)], ws="ws_b")])
        conn.execute("INSERT INTO cc_checkpoint_seen (workspace_id, namespace, scope_id, instance, seen) "
                     "VALUES ('ws_b', %s, %s, 0, %s)", (NS, b"\x01" * 16, b"\x00" * 16))
    finally:
        st.close()
    conn.execute("DELETE FROM cc_workspaces WHERE workspace_id = 'ws_b'")
    for t in TABLES:
        assert _count(conn, t, "workspace_id = 'ws_b'") == 0
    assert _count(conn, "cc_checkpoint_pins", "workspace_id = 'ws_a'") == 2


# ── operator commands (Task 7: `agentqila checkpoint status | clear --store postgres`) ────────────────────


def test_operator_counts_and_clear_by_namespace_and_workspace(dsn, conn):
    from context_compiler import checkpoint_pg
    st = PgStore(dsn, NS)
    try:
        st.write([_conv(1, [_pin(1, 1), _pin(2, 2)], ws="ws_a"), _conv(2, [_pin(1, 1)], ws="ws_b"),
                  _conv(3, [_pin(3, 1)], ws="ws_a", last_used=int(time.time()) - 9000)])
    finally:
        st.close()
    conn.execute("INSERT INTO cc_checkpoint_seen (workspace_id, namespace, scope_id, instance, seen) "
                 "VALUES ('ws_b', %s, %s, 0, %s)", (NS, b"\x02" * 16, b"\x00" * 16))
    counts = checkpoint_pg.stored_counts(dsn, NS, int(time.time()))
    assert counts == {"store": "postgres", "namespace": NS, "conversations": 2, "conversations_expired": 1,
                      "pins": 4, "workspaces": 2}
    assert "ws_a" not in str(counts)
    assert checkpoint_pg.stored_counts(dsn, "other", int(time.time()))["conversations"] == 0
    assert checkpoint_pg.clear_store(dsn, NS, workspace="ws_b") == 1
    for t in TABLES:
        assert _count(conn, t, "workspace_id = 'ws_b'") == 0
    assert _count(conn, "cc_checkpoint_pins", "workspace_id = 'ws_a'") == 3
    assert checkpoint_pg.clear_store(dsn, NS) == 2
    for t in TABLES:
        assert _count(conn, t) == 0


# ── record-once (Task 8) ─────────────────────────────────────────────────────────────────────────────────────────


def _seen_run(seen, conv, pieces, workspace):
    seen._checkpoint.begin(workspace, conv)  # the proxy's begin_request: notes the conversation, loads it lazily
    r = seen.begin(conv, pieces, workspace=workspace)
    out = [r.is_new(p) for p, _ in pieces]
    for p, _ in pieces:
        r.mark(p)
    r.commit()
    return out


def test_seen_pieces_survive_a_restart_through_postgres_per_workspace(dsn, conn):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    from cc_runs import SeenHistory

    marker = "zq-seen-marker-91c"
    pieces = [("system", "sys"), ("m0", marker), ("m1.0", "ran it")]
    cp = _open(dsn)
    seen = SeenHistory(checkpoint=cp)
    assert _seen_run(seen, "conv-seen", pieces, "ws_a") == [True] * 3
    assert _seen_run(seen, "conv-seen", pieces, "ws_a") == [False] * 3
    assert _seen_run(seen, "conv-seen", pieces[:2], "") == [True] * 2  # no workspace: in memory only (CR6)
    assert cp.flush()
    rows = conn.execute("SELECT workspace_id, instance, last_order, seen FROM cc_checkpoint_seen").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("ws_a", 0)]
    assert all(marker.encode() not in bytes(r[3]) and b"conv-seen" not in bytes(r[3]) for r in rows)
    assert cp.close(timeout=5)
    _core.process_cache_clear()

    cp2 = _open(dsn)
    after = SeenHistory(checkpoint=cp2)
    more = pieces + [("m2.0", "next")]
    assert _seen_run(after, "conv-seen", more, "ws_a") == [False] * 3 + [True]
    assert _seen_run(after, "conv-seen", more, "ws_b") == [True] * 4  # another workspace shares nothing
    assert cp2.status()["seen_loaded"] >= 1


def test_a_malformed_seen_row_means_the_conversation_is_recorded_again(dsn, conn):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    from cc_runs import SeenHistory

    pieces = [("system", "sys"), ("m0", "hello")]
    cp = _open(dsn)
    _seen_run(SeenHistory(checkpoint=cp), "conv-bad", pieces, "ws_a")
    assert cp.close(timeout=5)
    conn.execute("UPDATE cc_checkpoint_seen SET seen = seen || decode('00', 'hex')")
    _core.process_cache_clear()
    cp2 = _open(dsn)
    assert _seen_run(SeenHistory(checkpoint=cp2), "conv-bad", pieces, "ws_a") == [True, True]
    assert cp2.status()["seen_invalid"] >= 1


def test_rows_of_another_compiler_revision_are_cold_counted_then_recover(dsn, conn):
    cp = _open(dsn)
    cc = _cc(cp)
    for k in range(1, 13):
        _request(cc, k, "conv-rev", "ws_a")
    assert cp.close()
    conn.execute("UPDATE cc_checkpoint_conversations SET compat = %s", (b"\x07" * 16,))  # another revision's rows
    _core.process_cache_clear()
    cp = _open(dsn)
    cc = _cc(cp)
    cold = _request(cc, 13, "conv-rev", "ws_a")
    assert cc.checkpoint_outcomes.get("restored", 0) == 0
    st = cp.status()
    assert st["records_other_compat"] == 1 and st["load_errors"] == 0, st
    assert cp.close()  # the cold run's pins take the conversation row over under this revision
    _core.process_cache_clear()
    cp = _open(dsn)
    cc = _cc(cp)
    assert _request(cc, 13, "conv-rev", "ws_a") == cold
    assert cc.checkpoint_outcomes.get("restored", 0) > 0 and cp.status()["records_other_compat"] == 0
    cp.close()


def test_a_row_for_another_workspace_is_a_load_error_not_a_load():
    assert not ckpt._loaded("ignored:workspace")
    assert ckpt._loaded("ignored:compat") and ckpt._loaded("ignored:expired") and ckpt._loaded("ok")


def test_the_loader_connections_open_in_the_background_right_after_open(dsn, conn):
    from context_compiler import checkpoint_pg
    cp = _open(dsn)
    _request(_cc(cp), 3, "warm-conv", "ws_a")
    assert cp.close()
    _core.process_cache_clear()
    t0 = time.monotonic()
    cp = _open(dsn)
    assert time.monotonic() - t0 < 0.2  # open never waits for the database
    assert cp._pg.prewarmed.wait(10)
    assert len(cp._pg._loader_conns) == checkpoint_pg.LOADERS  # one connection per loader, already open
    t0 = time.monotonic()
    cp.begin("ws_a", "warm-conv")  # the first read after the restart: no connection setup inside the deadline
    assert time.monotonic() - t0 < checkpoint_pg.LOAD_DEADLINE_S
    st = cp.status()
    assert st["loaded_conversations"] == 1 and st["load_errors"] == 0, st
    cp.close()


def test_prewarm_against_an_unreachable_database_never_blocks_or_raises():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    t0 = time.monotonic()
    cp = _open(f"postgresql://postgres:x@127.0.0.1:{port}/postgres", wait=False)
    assert time.monotonic() - t0 < 0.2
    assert cp._pg.prewarmed.wait(15)
    assert not cp._pg._loader_conns
    cp.close(timeout=1)


def test_record_once_rows_are_stamped_after_the_conversation_lock_not_at_transaction_start(dsn, conn):
    """G7: `updated_at` of the seen rows is what another replica's read-through compares with its mark
    (`updated_at > mark`). A write that waits for the conversation row lock (behind another replica's flush batch) used
    to carry NOW(), the time its transaction began, i.e. a time before marks other replicas took while it waited, so
    its rows were never read and the next turn recorded the same pieces again. The stamp is taken after the lock."""
    import psycopg
    a = PgStore(dsn, NS)
    try:
        assert a.write([_conv(1, [_pin(10, 0xA1)])])["pins"] == 1
        seen_entry = (bytes([1]) * 16, "ws_a", int(time.time()), int(time.time()) + 7200,
                      [(0, b"\x01" * 8, b"\x02" * 32)], "", False)
        with psycopg.connect(dsn, autocommit=False) as holder:
            holder.execute("SELECT 1 FROM cc_checkpoint_conversations WHERE scope_id = %s FOR UPDATE",
                           (bytes([1]) * 16,))
            res = []
            t = threading.Thread(target=lambda: res.append(a.write_seen([seen_entry])))
            t.start()
            time.sleep(0.5)  # the writer is parked on the row lock; its transaction began before this instant
            mark = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            holder.commit()
        t.join(10)
        stamped = conn.execute("SELECT updated_at FROM cc_checkpoint_seen").fetchone()[0]
        assert res == [{"conversations": 1, "rows": 1, "skipped": 0}], res
        assert stamped > mark
    finally:
        a.close()


def test_record_once_rows_of_a_conversation_without_pins_are_stored_and_read_by_another_replica(dsn, conn):
    """G7: a conversation's first request often adds no pin, so no conversation row exists when its record-once rows are
    written. They used to be dropped (counted `skipped`) while the batch was reported written; the next turn on another
    replica loaded nothing and recorded the first message's pieces again. The row is now created and the rows kept."""
    a, b = PgStore(dsn, NS), PgStore(dsn, NS)
    a._compat = lambda: b"\x07" * 16
    try:
        entry = (bytes([5]) * 16, "ws_a", int(time.time()), int(time.time()) + 7200,
                 [(0, b"\x01" * 8, b"\x02" * 32)], "", False)
        assert a.write_seen([entry])["conversations"] == 1
        assert _count(conn, "cc_checkpoint_conversations") == 1 and _count(conn, "cc_checkpoint_seen") == 1
        # an unknown workspace is still skipped, and a meta-only entry never creates a row
        gone = (bytes([6]) * 16, "ws_gone", int(time.time()), int(time.time()) + 7200, [(0, b"\x01", b"\x02")], "", False)
        assert a.write_seen([gone])["skipped"] == 1 and _count(conn, "cc_checkpoint_conversations") == 1
    finally:
        a.close()
