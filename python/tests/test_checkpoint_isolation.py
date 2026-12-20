"""Checkpoint isolation (C3 R3 cache recovery, Task 10; CR6, CR3, CR16): what one workspace or conversation stored
never changes what another is sent or recorded.

- Two workspaces send identical conversations through the proxy in shared mode (scratch Postgres): the second gets
  no result-cache hit, no pin and no seen piece from the first, and its rows share no digest with the first's.
- A conversation's rows copied under another workspace or another conversation (Postgres rows, and file records
  re-signed with the key) load as that scope's and are never used: cold, never the other scope's parameters, and its
  pieces are recorded as new.
- A query scoped to one workspace returns none of another's rows (the RLS-ready columns; RLS policies themselves land
  with isolation part 2).

The Postgres parts are skipped without CC_TEST_POSTGRES_DSN; they never touch ccdb."""
from __future__ import annotations

import json
import shutil
import time

import pytest

from _checkpoint_bytes import KIND_HEADER, keyed16, rewrite
from _checkpoint_proxy import Proc
from _scratch_pg import requires_postgres, scratch_dsn

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_scope_id"):
    pytest.skip("core built without the checkpoint bindings", allow_module_level=True)

KEY = "7a" * 32
NS = "proxy"
MODEL = "gpt-4o"  # a 128k window: the padding moves a request from O0 to O2
PAD_HIGH = 400_000
ROWS = 1500  # records per tool result: past the 6,000-token budget, O1 and up sample them while O0 keeps them whole: the level decides the bytes
FIRST = "Summarise the data files in this directory, one line each."
FIRST_OTHER = "List the data files in this directory with their sizes."
TABLES = ("cc_checkpoint_conversations", "cc_checkpoint_pins", "cc_checkpoint_seen")


def _rows(i):
    return json.dumps([{"id": j, "name": f"item-{i}-{j}", "status": "ok" if j % 3 else "late", "count": j * 7,
                        "owner": f"team-{j % 4}"} for j in range(ROWS)], indent=2)


def _payload(k, first=FIRST):
    """Request k of one conversation: k tool calls with JSON results; request 1 small (O0), later ones padded (O2),
    so a restart without the checkpoint changes the bytes of request 1's items."""
    msgs = [{"role": "user", "content": first}]
    for i in range(k):
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{i:04d}", "name": "Bash", "input": {"command": f"cat data{i}.json"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:04d}", "content": _rows(i)}]})
    pad = PAD_HIGH if k > 1 else 0
    return {"model": MODEL, "max_tokens": 64, "messages": msgs,
            "tools": [{"name": "pad", "description": "x" * pad, "input_schema": {"type": "object"}}]}


def _close_leftovers() -> None:
    """One Checkpoint per process: a test that failed before its close must not leave a flush thread working on the
    next test's book."""
    from context_compiler import checkpoint as _ck
    for cp in list(_ck._fork_registry._items):
        cp.close(timeout=1)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CC_CHECKPOINT_KEY", KEY)
    monkeypatch.delenv("CC_CHECKPOINT_STORE", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _close_leftovers()
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


def _sid(ws: str, conv: str) -> bytes:
    """The scope id under KEY, computed outside Rust (what a copier holding the key would compute)."""
    return keyed16(bytes.fromhex(KEY), "scope", _core.checkpoint_scope(NS, ws, conv).encode())


def _conv(p: Proc, first=FIRST) -> str:
    return p.mod.RunTracker._conv_key(_payload(1, first)["messages"])


def _pieces(row) -> tuple:
    return row["detail"]["pieces_new"], row["detail"]["pieces_resent"]


def _chunks16(blob) -> set:
    b = bytes(blob or b"")
    return {b[i:i + 16] for i in range(0, len(b) - 15)}


# ── shared mode through the proxy ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ckiso") as d:
        import psycopg
        from context_compiler import catalog_store as store
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A'),"
                      " ('ws_b', 'org_b', 'B'), ('ws_c', 'org_default', 'C')")
            c.commit()
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        yield c


@requires_postgres
def test_identical_conversations_in_two_workspaces_share_no_result_pin_or_seen_piece(dsn, conn, monkeypatch):
    p = Proc("cc_proxy_iso_two_ws", monkeypatch, pg_dsn=dsn, key=KEY)
    a = [p.send(_payload(k), workspace="ws_a") for k in (1, 2, 3)]
    b = [p.send(_payload(k), workspace="ws_b") for k in (1, 2, 3)]
    assert a == b  # the same inputs compiled the same way, each workspace on its own
    steps, usage = p.steps(), p.steps("usage_record")
    assert len(steps) == len(usage) == 6
    for sa, sb in zip(steps[:3], steps[3:]):
        assert sb["detail"]["restored"] == 0 and sb["detail"]["mismatched"] == 0
        # Every item B sent was compiled for B: as many pins as A made (a result-cache hit pins nothing).
        assert sb["detail"]["pinned"] == sa["detail"]["pinned"] > 0, (sa["detail"], sb["detail"])
    # Record-once: B's first request records every piece as new, like A's; nothing counts as resent from A.
    assert [_pieces(r) for r in usage[3:]] == [_pieces(r) for r in usage[:3]]
    assert _pieces(usage[3])[1] == 0
    assert p.checkpoint.flush()

    rows = {ws: {t: conn.execute(f"SELECT * FROM {t} WHERE workspace_id = %s", (ws,)).fetchall() for t in TABLES}
            for ws in ("ws_a", "ws_b")}
    for ws in ("ws_a", "ws_b"):
        assert len(rows[ws]["cc_checkpoint_conversations"]) == 1 and rows[ws]["cc_checkpoint_pins"], ws
        assert rows[ws]["cc_checkpoint_seen"], ws
    cols = {t: [d.name for d in conn.execute(f"SELECT * FROM {t} LIMIT 0").description] for t in TABLES}

    def values(ws, table, col):
        i = cols[table].index(col)
        return {bytes(r[i]) for r in rows[ws][table] if r[i] is not None}
    # No digest of B's equals one of A's: scope ids, item and output digests, seen digests.
    for table, col in (("cc_checkpoint_conversations", "scope_id"), ("cc_checkpoint_pins", "item"),
                       ("cc_checkpoint_pins", "out")):
        assert not values("ws_a", table, col) & values("ws_b", table, col), (table, col)
    seen = {ws: set().union(*(_chunks16(r[cols["cc_checkpoint_seen"].index("seen")])
                              for r in rows[ws]["cc_checkpoint_seen"])) for ws in ("ws_a", "ws_b")}
    assert seen["ws_a"] and not seen["ws_a"] & seen["ws_b"]
    # A query scoped to A returns no row of B (the RLS-ready columns), and each conversation row names its own org.
    for t in TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {t} WHERE workspace_id = 'ws_a' AND workspace_id <> 'ws_a'"
                            ).fetchone()[0] == 0
        n_a = conn.execute(f"SELECT COUNT(*) FROM {t} WHERE workspace_id = 'ws_a'").fetchone()[0]
        n_all = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        assert n_a == len(rows["ws_a"][t]) and n_all == n_a + len(rows["ws_b"][t]), t
    assert sorted(conn.execute("SELECT workspace_id, org_id FROM cc_checkpoint_conversations").fetchall()) == [
        ("ws_a", "org_default"), ("ws_b", "org_b")]
    p.stop()


def _copy_rows(conn, src_ws, src_sid, dst_ws, dst_sid):
    """Copy a conversation's rows (conversation, pins, seen) under another workspace and scope id, as a database
    writer could."""
    conn.execute("""INSERT INTO cc_checkpoint_conversations (org_id, workspace_id, namespace, scope_id, compat, model,
                        uses_1h, last_used_at, expires_at, pin_count)
                    SELECT w.org_id, %s, namespace, %s, compat, model, uses_1h, last_used_at, expires_at, pin_count
                    FROM cc_checkpoint_conversations c, cc_workspaces w
                    WHERE w.workspace_id = %s AND c.workspace_id = %s AND c.scope_id = %s""",
                 (dst_ws, dst_sid, dst_ws, src_ws, src_sid))
    conn.execute("""INSERT INTO cc_checkpoint_pins (workspace_id, namespace, scope_id, item, level, mask, out, created_at)
                    SELECT %s, namespace, %s, item, level, mask, out, created_at FROM cc_checkpoint_pins
                    WHERE workspace_id = %s AND scope_id = %s""", (dst_ws, dst_sid, src_ws, src_sid))
    conn.execute("""INSERT INTO cc_checkpoint_seen (workspace_id, namespace, scope_id, instance, last_order, seen)
                    SELECT %s, namespace, %s, instance, last_order, seen FROM cc_checkpoint_seen
                    WHERE workspace_id = %s AND scope_id = %s""", (dst_ws, dst_sid, src_ws, src_sid))


@requires_postgres
def test_rows_copied_under_another_workspace_or_conversation_are_cold_and_record_anew(dsn, conn, monkeypatch):
    before = Proc("cc_proxy_iso_copy_before", monkeypatch, pg_dsn=dsn, key=KEY)
    for k in (1, 2):
        before.send(_payload(k), workspace="ws_a")
    conv, conv_other = _conv(before), _conv(before, FIRST_OTHER)
    assert before.stop()
    src = _sid("ws_a", conv)
    assert conn.execute("SELECT COUNT(*) FROM cc_checkpoint_pins WHERE scope_id = %s", (src,)).fetchone()[0] > 0
    _copy_rows(conn, "ws_a", src, "ws_b", _sid("ws_b", conv))  # another workspace, the same conversation
    _copy_rows(conn, "ws_a", src, "ws_a", _sid("ws_a", conv_other))  # the same workspace, another conversation
    assert conn.execute("SELECT COUNT(*) FROM cc_checkpoint_conversations").fetchone()[0] == 3

    _core.process_cache_clear()  # a new process
    after = Proc("cc_proxy_iso_copy_after", monkeypatch, pg_dsn=dsn, key=KEY)
    # Controls: the same requests where nothing is stored (cold), in a workspace with no rows.
    cold = after.send(_payload(3), workspace="ws_c")
    cold_other = after.send(_payload(3, FIRST_OTHER), workspace="ws_c")
    ctl = after.steps("usage_record")
    got_b = after.send(_payload(3), workspace="ws_b")
    got_other = after.send(_payload(3, FIRST_OTHER), workspace="ws_a")
    assert got_b == cold and got_other == cold_other  # never the copied conversation's parameters
    steps, usage = after.steps()[2:], after.steps("usage_record")[2:]
    for s in steps:
        assert s["detail"]["restored"] == 0 and s["detail"]["pinned"] > 0, s["detail"]
    # The copied seen rows loaded as those conversations' and matched nothing: every piece is new, as in the controls.
    assert [_pieces(r) for r in usage] == [_pieces(r) for r in ctl]
    assert all(_pieces(r)[1] == 0 for r in usage)
    # The source conversation itself is restored (the copies would have mattered had they been used).
    warm = after.send(_payload(3), workspace="ws_a")
    assert after.steps()[-1]["detail"]["restored"] > 0
    assert warm != cold
    # The copies were read and loaded (as their new scopes'), not missed by a failed read.
    st = after.checkpoint.status()
    assert st["load_errors"] == 0 and st["loaded_conversations"] == 3 and st["seen_loaded"] >= 3, st
    after.stop()


# ── local mode (file store) through the proxy ────────────────────────────────────────────────────────────────────


def test_file_records_moved_to_another_conversation_are_cold_and_record_anew(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "1")
    monkeypatch.setenv("CC_CHECKPOINT_DIR", str(tmp_path / "ck"))
    before = Proc("cc_proxy_iso_file_before", monkeypatch)
    for k in (1, 2):
        before.send(_payload(k))
    conv, conv_other = _conv(before), _conv(before, FIRST_OTHER)
    assert before.stop()
    # A writer holding the key moves every record (pins and seen) of the conversation to another conversation's
    # scope and re-signs it; a second copy goes to another workspace's scope of the same conversation.
    clean = tmp_path / "clean"
    shutil.copytree(tmp_path / "ck", clean)
    target = _sid("", conv_other)

    def move(f):
        if f["kind"] != KIND_HEADER:
            assert f["sid"] == _sid("", conv)
            f["sid"] = target
        return f
    assert rewrite(tmp_path / "ck" / "snapshot.ccp", KEY, move) >= 2  # pins and seen

    _core.process_cache_clear()
    after = Proc("cc_proxy_iso_file_after", monkeypatch)
    st = after.status()
    assert st["loaded_pins"] > 0 and st["records_corrupt"] == 0  # loaded, as the other conversation's
    got = after.send(_payload(3, FIRST_OTHER))
    (step,) = after.steps()
    (usage,) = after.steps("usage_record")
    assert step["detail"]["restored"] == 0 and step["detail"]["pinned"] > 0
    assert _pieces(usage)[1] == 0  # nothing counted as resent
    # The same request in a conversation nothing was stored for is byte-identical: the moved records changed nothing.
    after.stop()
    _core.process_cache_clear()
    monkeypatch.setenv("CC_CHECKPOINT_DIR", str(tmp_path / "empty"))
    ctl = Proc("cc_proxy_iso_file_ctl", monkeypatch)
    assert ctl.send(_payload(3, FIRST_OTHER)) == got
    assert _pieces(ctl.steps("usage_record")[0]) == _pieces(usage)
    ctl.stop()
    # And the untouched copy restores the original conversation (the moved records would have mattered).
    _core.process_cache_clear()
    monkeypatch.setenv("CC_CHECKPOINT_DIR", str(clean))
    orig = Proc("cc_proxy_iso_file_orig", monkeypatch)
    orig.send(_payload(3))
    assert orig.steps()[0]["detail"]["restored"] > 0
    assert _pieces(orig.steps("usage_record")[0])[1] > 0
    orig.stop()


def test_file_records_moved_to_another_workspace_are_cold(tmp_path, monkeypatch):
    # Local mode always uses workspace "": a record carrying another workspace (re-signed with the key) loads under
    # that workspace's scope and never reaches a local request.
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "1")
    monkeypatch.setenv("CC_CHECKPOINT_DIR", str(tmp_path / "ck"))
    before = Proc("cc_proxy_iso_ws_before", monkeypatch)
    for k in (1, 2):
        before.send(_payload(k))
    conv = _conv(before)
    assert before.stop()

    def move(f):
        if f["kind"] != KIND_HEADER:
            f["sid"], f["ws"] = _sid("ws_other", conv), "ws_other"
        return f
    assert rewrite(tmp_path / "ck" / "snapshot.ccp", KEY, move) >= 2
    _core.process_cache_clear()
    after = Proc("cc_proxy_iso_ws_after", monkeypatch)
    after.send(_payload(3))
    (step,) = after.steps()
    assert step["detail"]["restored"] == 0 and step["detail"]["pinned"] > 0
    assert _pieces(after.steps("usage_record")[0])[1] == 0
    after.stop()
