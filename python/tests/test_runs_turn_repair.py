"""Turn-number repair renumbers rows stored before restart-safe numbering (live Postgres, update-only)."""
import io
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")

T0 = datetime(2001, 3, 4, tzinfo=timezone.utc)  # far from real data, so other boots never split these runs


# The --apply calls pass --force: the suite's other tests write usage rows "now", which the proxy-alive check would
# read as a live proxy (the refusals themselves are tested below, with ports these tests control; never 8760).


def _usage(conn, run, turn, at):
    conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, run_id, turn_seq)
                    VALUES (%s, 'tr-test', 'claude-opus-5-5', 1, 0, 0, 1, %s, %s)""", (at, run, turn))
    conn.execute("""INSERT INTO cc_trace_steps (request_id, conversation_id, seq, component, action, created_at,
                    run_id, turn_seq) VALUES (%s, 'tr-test', 1, 'forward', 'applied', %s, %s, %s)""",
                 (str(uuid.uuid4()), at, run, turn))


def _seed(conn, epochs=4):
    """Root + child over four proxy boots one hour apart: root turns 0-4 | 0-7 | 0-2 | 0-1; the child runs
    in turn 2, 3, 1 and 0 of the epochs."""
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    boots = [T0 + timedelta(hours=h) for h in range(epochs)]
    boot_ids = []
    for b in boots:
        sid = str(uuid.uuid4())
        boot_ids.append(sid)
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, kind, name)
                        VALUES (%s, 'claude-code', %s, 'conversation', 'claude-code-session')""", (sid, b))
    _reset_cutoff(conn)
    conn.execute("INSERT INTO cc_runs (run_id, turns) VALUES (%s, 3)", (root,))
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, turns) VALUES (%s, %s, 1)", (child, root))
    for b, top, child_turn in zip(boots, (4, 7, 2, 1), (2, 3, 1, 0)):
        for t in range(top + 1):
            _usage(conn, root, t, b + timedelta(minutes=t + 1))
        _usage(conn, child, child_turn, b + timedelta(minutes=20))
    conn.commit()
    return root, child, boot_ids


def _reset_cutoff(conn):
    if conn.execute("SELECT to_regclass('cc_turn_repair_meta') IS NOT NULL").fetchone()[0]:
        conn.execute("DELETE FROM cc_turn_repair_meta")


def _turns(conn, run, table="cc_llm_usage"):
    return [r[0] for r in conn.execute(f"SELECT turn_seq FROM {table} WHERE run_id = %s ORDER BY created_at, turn_seq",
                                       (run,))]


def _cleanup(conn, root, child, boot_ids):
    conn.rollback()
    for table in ("cc_llm_usage", "cc_trace_steps"):
        conn.execute(f"DELETE FROM {table} WHERE run_id IN (%s, %s)", (root, child))
    if conn.execute("SELECT to_regclass('cc_turn_repairs') IS NOT NULL").fetchone()[0]:
        conn.execute("DELETE FROM cc_turn_repairs WHERE run_id = %s", (root,))
    _reset_cutoff(conn)
    conn.execute("DELETE FROM cc_runs WHERE run_id IN (%s, %s)", (root, child))
    conn.execute("DELETE FROM cc_spans WHERE span_id = ANY(%s::uuid[])", (boot_ids,))
    conn.commit()


def test_repair_shifts_epochs_once_and_never_prints_the_dsn(tmp_path, capsys):
    import psycopg
    from context_compiler.runs_turn_repair import main, repair
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    before = (T0 + timedelta(hours=2, minutes=30)).isoformat()  # the fourth epoch starts later: untouched
    with psycopg.connect(POSTGRES_DSN) as conn:
        root, child, boot_ids = _seed(conn)
        try:
            original = _turns(conn, root)
            original_child = _turns(conn, child)
            args = ["--config", str(cfg), "--run", root, "--before", before]

            assert main(args) == 0  # dry run
            dry = capsys.readouterr().out
            assert "turns 0–4 → 0–4" in dry and "turns 0–7 → 4–11" in dry
            assert "turns 0–2 → 11–13" in dry and "turns 0–1" not in dry
            assert "cc_llm_usage 9" in dry and "dry run" in dry  # epoch 2: 8 root + 1 child
            assert _turns(conn, root) == original and _turns(conn, child) == original_child
            if conn.execute("SELECT to_regclass('cc_turn_repairs') IS NOT NULL").fetchone()[0]:
                assert conn.execute("SELECT COUNT(*) FROM cc_turn_repairs WHERE run_id = %s", (root,)).fetchone()[0] == 0

            assert main(args + ["--apply", "--force"]) == 0
            applied = capsys.readouterr()
            assert POSTGRES_DSN not in applied.out + applied.err and "cc_throwaway" not in applied.out + applied.err
            expect = [list(range(0, 5)), [4 + t for t in range(8)], [11 + t for t in range(3)], [0, 1]]
            assert _turns(conn, root) == sum(expect, [])
            assert [r[0] for r in conn.execute("SELECT turn_seq FROM cc_trace_steps WHERE run_id = %s "
                                               "ORDER BY created_at, turn_seq", (root,))] == sum(expect, [])
            # child rows carry the root's turn at spawn: shifted with the root's offsets
            assert _turns(conn, child) == [2, 3 + 4, 1 + 11, 0]
            assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s", (root,)).fetchone()[0] == 13
            assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s", (child,)).fetchone()[0] == 1
            assert [r[0] for r in conn.execute("SELECT turn_offset FROM cc_turn_repairs WHERE run_id = %s "
                                               "ORDER BY epoch_start", (root,))] == [0, 4, 11]

            assert main(args + ["--apply", "--force"]) == 0  # second apply: nothing left
            again = capsys.readouterr().out
            assert "0 epoch(s)" in again
            assert _turns(conn, root) == sum(expect, []) and _turns(conn, child) == [2, 7, 12, 0]

            # a later --before repairs the fourth epoch from the original numbers (offset 13), recorded epochs kept
            later = (T0 + timedelta(hours=9)).isoformat()
            assert main(["--config", str(cfg), "--run", root, "--before", later, "--apply", "--force"]) == 0
            capsys.readouterr()
            assert _turns(conn, root)[-2:] == [0, 1]  # the stored cutoff keeps the fourth epoch out
            assert main(["--config", str(cfg), "--run", root, "--before", later, "--apply", "--force", "--past-cutoff"]) == 0
            capsys.readouterr()
            assert _turns(conn, root)[-2:] == [13, 14] and _turns(conn, root)[:5] == [0, 1, 2, 3, 4]
            assert _turns(conn, child)[-1] == 13
            assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s", (root,)).fetchone()[0] == 14
        finally:
            _cleanup(conn, root, child, boot_ids)


def test_nothing_starting_before_the_cutoff_is_left_alone_untouched():
    import psycopg
    from context_compiler.runs_turn_repair import repair
    with psycopg.connect(POSTGRES_DSN) as conn:
        root, child, boot_ids = _seed(conn)
        try:
            # --before earlier than every boot: no epoch qualifies
            buf = io.StringIO()
            stats = repair(conn, run=root, before=T0 - timedelta(days=1), apply=True, out=buf)
            assert stats["epochs"] == 0
            assert _turns(conn, root)[:5] == [0, 1, 2, 3, 4] and _turns(conn, root)[5:7] == [0, 1]
        finally:
            _cleanup(conn, root, child, boot_ids)


def test_database_errors_print_only_the_exception_type(tmp_path, capsys):
    from context_compiler.runs_turn_repair import main
    secret = "pw-" + "s3cret" * 3
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": f"postgresql://nobody:{secret}@localhost:55435/none?connect_timeout=3"}), encoding="utf-8")
    assert main(["--config", str(cfg)]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err and "nobody" not in captured.out + captured.err
    assert "failed:" in captured.err


def test_epochs_numbered_after_the_fix_are_not_shifted_again(tmp_path, capsys):
    """Repaired family (max 13), then a restart-safe boot writing turns 14-15: later runs leave it alone, both
    through the stored cutoff and (with --past-cutoff) through the continuing-numbering rule alone."""
    import psycopg
    from context_compiler.runs_turn_repair import main
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    with psycopg.connect(POSTGRES_DSN) as conn:
        root, child, boot_ids = _seed(conn, epochs=3)
        try:
            base = ["--config", str(cfg), "--run", root]
            assert main(base + ["--before", (T0 + timedelta(hours=2, minutes=30)).isoformat(), "--apply", "--force"]) == 0
            capsys.readouterr()
            assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s", (root,)).fetchone()[0] == 13
            sid = str(uuid.uuid4())
            boot_ids.append(sid)
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, kind, name)
                            VALUES (%s, 'claude-code', %s, 'conversation', 'claude-code-session')""",
                         (sid, T0 + timedelta(hours=5)))
            _usage(conn, root, 14, T0 + timedelta(hours=5, minutes=1))
            _usage(conn, root, 15, T0 + timedelta(hours=5, minutes=2))
            _usage(conn, child, 15, T0 + timedelta(hours=5, minutes=3))
            conn.commit()
            snapshot = (_turns(conn, root), _turns(conn, child), _turns(conn, root, "cc_trace_steps"))
            for extra in ([], ["--past-cutoff"]):
                assert main(base + ["--before", (T0 + timedelta(hours=9)).isoformat(), "--apply", "--force"] + extra) == 0
                out = capsys.readouterr().out
                assert (_turns(conn, root), _turns(conn, child), _turns(conn, root, "cc_trace_steps")) == snapshot
                assert snapshot[0][-2:] == [14, 15]
                assert conn.execute("SELECT turns FROM cc_runs WHERE run_id = %s", (root,)).fetchone()[0] == 13
                assert "stored cutoff: 2001-03-04 02:30:00.000Z" in out  # a --run never moves it
                assert ("1 epoch(s) of 1 run(s)" in out) == bool(extra)  # only --past-cutoff plans the new epoch
            from context_compiler.runs_turn_repair import _ms
            assert conn.execute("SELECT before_ms FROM cc_turn_repair_meta").fetchone()[0] == _ms(
                T0 + timedelta(hours=2, minutes=30))
            # the epoch is recorded with offset 0 once planned past the cutoff
            assert [r[0] for r in conn.execute("SELECT turn_offset FROM cc_turn_repairs WHERE run_id = %s "
                                               "ORDER BY epoch_start", (root,))] == [0, 4, 11, 0]
        finally:
            _cleanup(conn, root, child, boot_ids)


def test_before_is_local_when_naive_and_exact_with_an_offset(tmp_path, capsys):
    from context_compiler.runs_turn_repair import _ms, main
    naive = datetime(2001, 3, 4, 7, 30)
    expected = naive.astimezone(timezone.utc)
    assert _ms(naive) == _ms(expected)
    assert _ms(datetime.fromisoformat("2001-03-04T07:30:00+05:30")) == _ms(datetime(2001, 3, 4, 2, 0, tzinfo=timezone.utc))
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    assert main(["--config", str(cfg), "--run", str(uuid.uuid4()), "--before", "2001-03-04T07:30:00+05:30"]) == 0
    assert "cutoff: 2001-03-04 02:00:00.000Z (UTC)" in capsys.readouterr().out
    assert main(["--config", str(cfg), "--run", str(uuid.uuid4()), "--before", "2001-03-04T07:30:00"]) == 0
    assert f"cutoff: {expected.strftime('%Y-%m-%d %H:%M:%S')}.000Z (UTC)" in capsys.readouterr().out


def test_a_dry_run_writes_nothing_not_even_the_repair_tables(tmp_path, capsys):
    import psycopg
    from context_compiler.runs_turn_repair import main
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    with psycopg.connect(POSTGRES_DSN) as conn:
        root, child, boot_ids = _seed(conn)
        try:
            conn.execute("DROP TABLE IF EXISTS cc_turn_repairs")
            conn.execute("DROP TABLE IF EXISTS cc_turn_repair_meta")
            conn.commit()
            assert main(["--config", str(cfg), "--run", root, "--before", (T0 + timedelta(hours=9)).isoformat()]) == 0
            assert "would change" in capsys.readouterr().out
            assert conn.execute("SELECT to_regclass('cc_turn_repairs'), to_regclass('cc_turn_repair_meta')").fetchone() \
                == (None, None)
        finally:
            _cleanup(conn, root, child, boot_ids)


def _free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_apply_refuses_while_something_listens_on_the_proxy_port(tmp_path, capsys):
    import socket
    from context_compiler.runs_turn_repair import PROXY_PORT, main
    assert PROXY_PORT == 8760
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    with socket.socket() as srv:  # a stand-in proxy on a port this test owns (never 8760)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        run = str(uuid.uuid4())
        assert main(["--config", str(cfg), "--run", run, "--apply", "--proxy-port", str(port)]) == 3
        err = capsys.readouterr().err
        assert "refusing to --apply" in err and f"localhost:{port}" in err and "--force" in err
        assert main(["--config", str(cfg), "--run", run, "--apply", "--force", "--proxy-port", str(port)]) == 0
        assert "applied:" in capsys.readouterr().out


def test_apply_refuses_after_a_recent_usage_row_and_force_overrides(tmp_path, capsys):
    import psycopg
    from context_compiler.runs_turn_repair import main
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    run, port = str(uuid.uuid4()), _free_port()  # nothing listens there: only the recent row can refuse
    with psycopg.connect(POSTGRES_DSN) as conn:
        from context_compiler.metrics.postgres import PostgresSink
        PostgresSink(POSTGRES_DSN, pool_size=1).close()
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                        cache_write_tokens, output_tokens, run_id, turn_seq)
                        VALUES (NOW(), 'tr-test', 'claude-opus-5-5', 1, 0, 0, 1, %s, 1)""", (run,))
        conn.commit()
        try:
            assert main(["--config", str(cfg), "--run", run, "--apply", "--proxy-port", str(port)]) == 3
            err = capsys.readouterr().err
            assert "newest usage row" in err and "listening" not in err
            assert main(["--config", str(cfg), "--run", run, "--proxy-port", str(port)]) == 0  # a dry run is fine
            capsys.readouterr()
            assert main(["--config", str(cfg), "--run", run, "--apply", "--force", "--proxy-port", str(port)]) == 0
        finally:
            conn.execute("DELETE FROM cc_llm_usage WHERE run_id = %s", (run,))
            conn.commit()


def test_proxy_alive_is_none_when_nothing_listens_and_usage_is_old():
    from context_compiler.runs_turn_repair import _listening, proxy_alive

    class Conn:
        def execute(self, *a):
            return self

        def fetchone(self):
            return (3600.0,)

        def rollback(self):
            pass
    port = _free_port()
    assert not _listening(port)
    assert proxy_alive(Conn(), port) is None


def test_a_span_of_another_agent_does_not_split_an_epoch(tmp_path, capsys):
    """Only the proxy's own boot span (agent_id claude-code) is a boot; the dry run lists the boots."""
    import psycopg
    from context_compiler.runs_turn_repair import main
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"metrics_dsn": POSTGRES_DSN}), encoding="utf-8")
    with psycopg.connect(POSTGRES_DSN) as conn:
        root, child, boot_ids = _seed(conn)
        try:
            sid = str(uuid.uuid4())
            boot_ids.append(sid)
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, kind, name)
                            VALUES (%s, 'other-app', %s, 'conversation', 'claude-code-session')""",
                         (sid, T0 + timedelta(hours=1, minutes=4, seconds=30)))  # inside epoch 2 (turns 0-7)
            conn.commit()
            assert main(["--config", str(cfg), "--run", root, "--before", (T0 + timedelta(hours=2, minutes=30)).isoformat()]) == 0
            out = capsys.readouterr().out
            assert "turns 0–7 → 4–11" in out and "turns 0–2 → 11–13" in out  # epoch 2 not split
            assert "boot 2001-03-04 01:00:00.000Z" in out and "boot 2001-03-04 01:04:30.000Z" not in out
        finally:
            _cleanup(conn, root, child, boot_ids)


def test_partitions_are_not_listed_next_to_their_parent():
    import psycopg
    from context_compiler.runs_turn_repair import _time_tables
    parent = "tr_part_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN) as conn:
        try:
            conn.execute(f"""CREATE TABLE {parent} (run_id UUID, turn_seq INT, created_at TIMESTAMPTZ NOT NULL)
                             PARTITION BY RANGE (created_at)""")
            conn.execute(f"""CREATE TABLE {parent}_p1 PARTITION OF {parent}
                             FOR VALUES FROM ('2000-01-01') TO ('2100-01-01')""")
            tables, _ = _time_tables(conn)
            names = [t for t, _ in tables]
            assert (parent, "created_at") in tables and f"{parent}_p1" not in names
        finally:
            conn.rollback()
