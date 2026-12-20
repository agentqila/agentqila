"""pg_local: which Postgres `cc up` / `cc demo` get, in what order, and what happens when there is none. No server is started."""
import pytest

from context_compiler import pg_local


def test_an_admin_dsn_always_wins_and_nothing_is_started(tmp_path, monkeypatch):
    monkeypatch.setattr(pg_local, "embedded_available", lambda: (_ for _ in ()).throw(AssertionError("not asked")))
    pg = pg_local.provide(tmp_path, dsn="postgresql://u:p@h:1/postgres")
    assert pg.kind == "dsn" and pg.admin_dsn.endswith("/postgres") and pg.where == "the Postgres you named"
    pg.stop()  # not ours to stop: no error, no call


def test_auto_prefers_the_embedded_postgres_then_docker(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pg_local, "_embedded", lambda d, port: seen.append("embedded") or pg_local.Pg("embedded", "x", "e"))
    monkeypatch.setattr(pg_local, "_docker_container", lambda d, port, n, v: seen.append("docker") or pg_local.Pg("docker", "x", "d"))
    monkeypatch.setattr(pg_local, "embedded_available", lambda: True)
    monkeypatch.setattr(pg_local, "docker_available", lambda: True)
    assert pg_local.provide(tmp_path).kind == "embedded"
    monkeypatch.setattr(pg_local, "embedded_available", lambda: False)
    assert pg_local.provide(tmp_path).kind == "docker"
    assert pg_local.provide(tmp_path, kind="docker").kind == "docker"
    assert seen == ["embedded", "docker", "docker"]


def test_nothing_available_is_an_actionable_refusal_with_all_three_ways_out(tmp_path, monkeypatch):
    monkeypatch.setattr(pg_local, "embedded_available", lambda: False)
    monkeypatch.setattr(pg_local, "docker_available", lambda: False)
    with pytest.raises(pg_local.PgError) as e:
        pg_local.provide(tmp_path)
    msg = str(e.value)
    assert 'pip install "agentqila[local]"' in msg and "Docker" in msg and "--dsn" in msg
    with pytest.raises(pg_local.PgError, match="pgserver"):
        pg_local.provide(tmp_path, kind="embedded")  # asked for explicitly: says which package is missing
    with pytest.raises(pg_local.PgError, match="auto, embedded or docker"):
        pg_local.provide(tmp_path, kind="sqlite")


def test_database_names_are_checked_before_they_reach_sql():
    for bad in ("", "Cc", "cc; drop database x", "1cc", "a" * 64, "cc-x"):
        with pytest.raises(pg_local.PgError):
            pg_local.ensure_database("postgresql://u:p@127.0.0.1:1/postgres", bad)


def test_with_database_replaces_only_the_database_name():
    out = pg_local.with_database("postgresql://cc:pw@127.0.0.1:54329/postgres", "cc_test_x")
    assert out.startswith("postgresql://") or "dbname=cc_test_x" in out
    assert "cc_test_x" in out and "54329" in out


def test_a_command_that_leaves_a_daemon_behind_does_not_hang_the_caller(tmp_path):
    """`pg_ctl start` leaves the server running with the standard handles it inherited: with a pipe the caller would wait for the
    server to exit. The output goes to a file instead (found on the first real embedded start, which hung for ever)."""
    import sys
    import time
    daemon = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); print('started', flush=True)"
    t = time.time()
    code, said = pg_local._run_detached([sys.executable, "-c", daemon], tmp_path / "out.txt", timeout=60)
    assert code == 0 and "started" in said and time.time() - t < 6  # the 8 s sleeper is still running; we did not wait for it


def test_a_slow_initdb_is_a_pg_error_removes_the_half_made_directory_and_a_retry_works(tmp_path, monkeypatch, capsys):
    import subprocess
    monkeypatch.setattr(pg_local, "_bin", lambda name: name)
    monkeypatch.setenv("CC_PG_INITDB_TIMEOUT", "7")
    calls = []

    def fake_run(cmd, timeout=120):
        calls.append(timeout)
        data = tmp_path / "pg" / "data"
        data.mkdir(parents=True, exist_ok=True)
        (data / "half").write_text("x")
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, timeout)
        (data / "PG_VERSION").write_text("16")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pg_local, "_run", fake_run)
    (tmp_path / "pg").mkdir()
    with pytest.raises(pg_local.PgError, match="more than 7 s.*CC_PG_INITDB_TIMEOUT"):
        pg_local._initdb(tmp_path / "pg" / "data", tmp_path / "pg" / "pw", "cc")
    assert not (tmp_path / "pg" / "data").exists()
    pg_local._initdb(tmp_path / "pg" / "data", tmp_path / "pg" / "pw", "cc")  # the retry starts clean
    assert (tmp_path / "pg" / "data" / "PG_VERSION").is_file()
    assert calls == [7.0, 7.0] and "few minutes" in capsys.readouterr().out


def test_initdb_skips_its_fsync_pass(tmp_path, monkeypatch):
    """The fsync pass is 10-30 s of a ten-minute setup's 60 s start budget on Windows (measured 2026-12-18: 25-44 s with it,
    14-16 s without). The new cluster holds no data yet; a torn one fails to start and `cc up` re-creates it."""
    import subprocess
    monkeypatch.setattr(pg_local, "_bin", lambda name: name)
    seen = []

    def fake_run(cmd, timeout=120):
        seen.append(cmd)
        (tmp_path / "pg" / "data").mkdir(parents=True, exist_ok=True)
        (tmp_path / "pg" / "data" / "PG_VERSION").write_text("16")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pg_local, "_run", fake_run)
    (tmp_path / "pg").mkdir()
    pg_local._initdb(tmp_path / "pg" / "data", tmp_path / "pg" / "pw", "cc")
    assert "--no-sync" in seen[0]


def test_the_default_initdb_timeout_is_generous():
    assert pg_local.initdb_timeout() >= 600
