"""Starting the dashboard: a public bind without real credentials never serves; loopback prints a first password.
The users file is shared by the running dashboard and `--reset-admin-password` (a lock, reload and merge on save)."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

from context_compiler import dashboard  # noqa: E402
from context_compiler.dashboard import auth, server  # noqa: E402
from context_compiler.dashboard.auth import Role, UserStore  # noqa: E402
from context_compiler.dashboard.security import InsecureStartup, users_path  # noqa: E402

PY_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def started(monkeypatch, tmp_path):
    """No config files, no database, no real server: records what uvicorn.run would have been called with."""
    monkeypatch.setattr(dashboard, "_config_paths", lambda: [])
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
    monkeypatch.setenv("CC_DASHBOARD_SECRET_PATH", str(tmp_path / "secret.key"))
    for k in ("CC_SECRET_KEY", "CC_ADMIN_PASSWORD", "CC_METRICS_DSN", "CC_DASHBOARD_ALLOWED_HOSTS"):
        monkeypatch.delenv(k, raising=False)
    runs = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: runs.append(kw))
    return runs


def _shown_password(text: str) -> str:
    return text.split("(shown once):")[1].split()[0]


def test_public_bind_without_credentials_exits_with_a_clear_message(started, capsys):
    with pytest.raises(SystemExit) as e:
        dashboard.main(["--host", "0.0.0.0"])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "0.0.0.0" in err and "CC_ADMIN_PASSWORD" in err and "CC_SECRET_KEY" in err
    assert "CC_DASHBOARD_ALLOWED_HOSTS" in err  # every problem is listed at once
    assert "Traceback" not in err
    assert started == []  # never bound


def test_compose_style_empty_credentials_exit_like_missing_ones(started, monkeypatch, capsys):
    # docker-compose passes ${CC_SECRET_KEY:-} etc.: set but empty must count as not set
    for k in ("CC_SECRET_KEY", "CC_ADMIN_PASSWORD", "CC_DASHBOARD_PUSH_TOKEN"):
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "localhost,127.0.0.1")
    with pytest.raises(SystemExit) as e:
        dashboard.main(["--host", "0.0.0.0"])
    err = capsys.readouterr().err
    assert e.value.code == 2 and "CC_ADMIN_PASSWORD" in err and "CC_SECRET_KEY" in err
    assert started == []


@pytest.mark.parametrize("pw", ["admin", "changeme"])
def test_public_bind_with_a_default_password_exits(started, monkeypatch, capsys, pw):
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", pw)
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "dash.example")
    with pytest.raises(SystemExit) as e:
        dashboard.main(["--host", "0.0.0.0"])
    assert e.value.code == 2 and "default password" in capsys.readouterr().err
    assert started == []


def test_public_bind_without_allowed_hosts_exits(started, monkeypatch, capsys):
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "a-long-admin-password")
    with pytest.raises(SystemExit) as e:
        dashboard.main(["--host", "0.0.0.0"])
    err = capsys.readouterr().err
    assert e.value.code == 2 and "CC_DASHBOARD_ALLOWED_HOSTS" in err and "CC_SECRET_KEY" not in err
    assert started == []


def test_public_bind_with_real_credentials_starts(started, monkeypatch):
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "a-long-admin-password")
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "dash.example")
    dashboard.main(["--host", "0.0.0.0", "--port", "8799"])
    # proxy_headers off: the peer is always the TCP peer, never an X-Forwarded-For value
    assert started == [{"host": "0.0.0.0", "port": 8799, "proxy_headers": False}]


def test_loopback_first_start_prints_the_password_once(started, capsys):
    dashboard.main([])
    pw = _shown_password(capsys.readouterr().err)
    dashboard.main([])
    assert "shown once" not in capsys.readouterr().err
    assert UserStore(users_path()).authenticate("admin", pw) is not None
    assert len(started) == 2


def test_reset_admin_password_prints_a_new_one(started, capsys):
    dashboard.main([])
    first = _shown_password(capsys.readouterr().err)
    dashboard.main(["--reset-admin-password"])
    new = _shown_password(capsys.readouterr().out)
    store = UserStore(users_path())
    assert new != first and store.authenticate("admin", new) and store.authenticate("admin", first) is None
    assert len(started) == 1  # the reset itself starts nothing


def test_corrupt_users_file_exits_2_without_a_traceback(started, capsys):
    users_path().write_text("{not json", encoding="utf-8")
    for argv in ([], ["--reset-admin-password"]):
        with pytest.raises(SystemExit) as e:
            dashboard.main(argv)
        err = capsys.readouterr().err
        assert e.value.code == 2 and "not a valid dashboard users file" in err and "Traceback" not in err
    assert users_path().read_text(encoding="utf-8") == "{not json"  # kept for the user to fix
    assert started == []


def test_python_m_entry_exists():
    assert importlib.util.find_spec("context_compiler.dashboard.__main__") is not None
    out = subprocess.run([sys.executable, "-m", "context_compiler.dashboard", "--help"], cwd=str(PY_DIR),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "--reset-admin-password" in out.stdout


def test_pusher_sends_the_push_token_only_when_set(monkeypatch):
    from context_compiler.metrics import broadcast
    seen = []

    class Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(broadcast.urllib.request, "urlopen", lambda req, timeout: seen.append(dict(req.header_items())) or Resp())
    monkeypatch.setenv("CC_DASHBOARD_PUSH_TOKEN", "p" * 40)
    broadcast.DashboardPusher("http://127.0.0.1:9")._send([{"a": 1}])
    monkeypatch.delenv("CC_DASHBOARD_PUSH_TOKEN")
    broadcast.DashboardPusher("http://127.0.0.1:9")._send([{"a": 1}])
    assert seen[0]["Authorization"] == "Bearer " + "p" * 40
    assert "Authorization" not in seen[1]


def test_pusher_warns_once_when_the_token_would_travel_in_clear(monkeypatch, caplog):
    from context_compiler.metrics import broadcast

    class Resp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(broadcast.urllib.request, "urlopen", lambda req, timeout: Resp())
    monkeypatch.setattr(broadcast, "_clear_token_warned", False)
    monkeypatch.setenv("CC_DASHBOARD_PUSH_TOKEN", "p" * 40)
    with caplog.at_level("WARNING", logger="context_compiler.metrics.broadcast"):
        for url in ("http://127.0.0.1:9", "https://dash.example:9", "http://localhost:9"):
            broadcast.DashboardPusher(url)._send([{"a": 1}])
        assert "clear text" not in caplog.text  # loopback or https: fine
        for _ in range(2):
            broadcast.DashboardPusher("http://dash.example:9")._send([{"a": 1}])
    assert caplog.text.count("clear text") == 1 and "dash.example" in caplog.text


def test_compose_passes_dashboard_credentials_without_breaking_other_services():
    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(encoding="utf-8")
    dash = compose.split("\n  dashboard:\n", 1)[1].split("\n  demo:\n", 1)[0]
    for name in ("CC_SECRET_KEY", "CC_ADMIN_PASSWORD", "CC_DASHBOARD_PUSH_TOKEN"):
        assert f"{name}: ${{{name}:-}}" in dash, name  # empty when unset: the dashboard itself exits 2
    assert "CC_DASHBOARD_ALLOWED_HOSTS:" in dash and "CC_DASHBOARD_USERS_PATH: /data/" in dash
    assert ":?" not in compose  # `docker compose up postgres` needs none of the dashboard's variables


# ── One users file, two writers: the running dashboard and --reset-admin-password ──

def _cli_reset_env(users_file: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "CC_ADMIN_PASSWORD"}
    env["CC_DASHBOARD_USERS_PATH"] = str(users_file)
    return env


def _cli_reset(users_file: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "context_compiler.dashboard", "--reset-admin-password"],
                          cwd=str(PY_DIR), env=_cli_reset_env(users_file), capture_output=True, text=True,
                          timeout=180)


def test_cli_reset_and_server_user_creation_both_survive(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_ADMIN_PASSWORD", raising=False)
    p = tmp_path / "users.json"
    running = UserStore(p)  # the dashboard's in-memory copy, loaded before the reset
    first = running.ensure_admin("127.0.0.1")
    out = _cli_reset(p)
    assert out.returncode == 0, out.stderr
    new = _shown_password(out.stdout)
    running.create_user("ana", "a-long-passphrase-1", Role.VIEWER)  # a save from the stale copy
    on_disk = UserStore(p)
    assert on_disk.get_user("ana") is not None
    assert on_disk.authenticate("admin", new) and on_disk.authenticate("admin", first) is None
    # the running dashboard sees the reset at once (no restart)
    assert running.authenticate("admin", new) and running.authenticate("admin", first) is None


def test_cli_reset_concurrent_with_server_user_creation_keeps_both(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_ADMIN_PASSWORD", raising=False)
    p = tmp_path / "users.json"
    running = UserStore(p)
    running.ensure_admin("127.0.0.1")
    proc = subprocess.Popen([sys.executable, "-m", "context_compiler.dashboard", "--reset-admin-password"],
                            cwd=str(PY_DIR), env=_cli_reset_env(p), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    created, deadline = [], time.monotonic() + 120
    try:
        # the dashboard keeps saving users for the whole life of the reset process (and a little after)
        while (proc.poll() is None or len(created) < 3) and time.monotonic() < deadline:
            name = f"user{len(created)}"
            running.create_user(name, "a-long-passphrase-" + name, Role.VIEWER)
            created.append(name)
        out, err = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    on_disk = UserStore(p)
    assert set(created) <= {u["username"] for u in on_disk.list_users()} and len(created) >= 3
    new = _shown_password(out)
    assert on_disk.authenticate("admin", new) is not None and running.authenticate("admin", new) is not None
    assert not _locked_elsewhere(tmp_path / "users.json")  # released


def test_concurrent_stores_in_one_process_merge(tmp_path):
    p = tmp_path / "users.json"
    stores = [UserStore(p) for _ in range(4)]
    threads = [threading.Thread(target=lambda i=i: stores[i].create_user(f"u{i}", f"a-long-passphrase-{i}"))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert {u["username"] for u in UserStore(p).list_users()} == {f"u{i}" for i in range(4)}


_HOLDER = """
import sys, time
from pathlib import Path
from context_compiler.dashboard.auth import _users_file_lock
with _users_file_lock(Path(sys.argv[1])):
    print("held", flush=True)
    time.sleep(120)
"""


def _hold_lock(users_file: Path) -> subprocess.Popen:
    """Another process holding the users-file lock (until killed)."""
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(users_file)], cwd=str(PY_DIR),
                            env=_cli_reset_env(users_file), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    line = proc.stdout.readline()
    if line.strip() != "held":
        proc.kill()
        raise AssertionError(f"lock holder did not start: {line!r} {proc.stderr.read()}")
    return proc


def _locked_elsewhere(users_file: Path) -> bool:
    """True when some other open file (process) holds the lock right now."""
    lock = users_file.with_name(users_file.name + ".lock")
    if not lock.exists():
        return False
    fd = os.open(str(lock), os.O_RDWR)
    try:
        if auth._try_lock(fd):
            auth._unlock(fd)
            return False
        return True
    finally:
        os.close(fd)


def test_held_lock_waits_a_bounded_time_then_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "LOCK_WAIT_S", 0.5)
    p = tmp_path / "users.json"
    s = UserStore(p)
    proc = _hold_lock(p)
    try:
        assert _locked_elsewhere(p)
        t0 = time.monotonic()
        with pytest.raises(InsecureStartup) as e:
            s.update_role("nobody", Role.VIEWER)  # no hashing: the wait is the lock alone
        waited = time.monotonic() - t0
        assert 0.4 < waited < 5, waited
        assert "locked by another process" in str(e.value) and "users.json.lock" in str(e.value)
    finally:
        proc.kill()
        proc.wait(timeout=60)


def test_crashed_lock_holder_does_not_block_the_next_writer(tmp_path):
    p = tmp_path / "users.json"
    s = UserStore(p)
    s.create_user("ana", "a-long-passphrase-1")
    proc = _hold_lock(p)
    proc.kill()  # dies holding the lock: the OS drops it, nothing to detect or evict
    proc.wait(timeout=60)
    t0 = time.monotonic()
    assert s.update_role("ana", Role.OPERATOR)
    assert time.monotonic() - t0 < 1.0
    assert UserStore(p).get_user("ana").role == Role.OPERATOR


def test_unopenable_lock_file_is_reported_as_such(tmp_path):
    p = tmp_path / "users.json"
    (tmp_path / "users.json.lock").mkdir()  # cannot be opened as a file
    with pytest.raises(InsecureStartup) as e:
        UserStore(p).create_user("ana", "a-long-passphrase-1")
    assert "cannot open the dashboard users lock file" in str(e.value) and "locked by" not in str(e.value)


def test_lock_released_after_a_change_is_refused(tmp_path):
    p = tmp_path / "users.json"
    s = UserStore(p)
    s.create_user("ana", "a-long-passphrase-1")
    with pytest.raises(ValueError):
        s.create_user("ana", "a-long-passphrase-2")
    assert not _locked_elsewhere(p)
    s.create_user("bob", "a-long-passphrase-3")  # not stuck


def test_users_file_removed_or_corrupted_while_running_denies(tmp_path):
    p = tmp_path / "users.json"
    s = UserStore(p)
    s.create_user("ana", "a-long-passphrase-1")
    p.write_text("{not json", encoding="utf-8")
    assert s.get_user("ana") is None and s.authenticate("ana", "a-long-passphrase-1") is None  # fail closed
    p.unlink()
    assert s.get_user("ana") is None


def test_unreadable_users_file_keeps_the_last_copy_only_briefly(tmp_path, monkeypatch, caplog):
    p = tmp_path / "users.json"
    s = UserStore(p)
    s.create_user("ana", "a-long-passphrase-1")
    UserStore(p).create_user("bob", "a-long-passphrase-2")  # the file changed: s will re-read it

    def unreadable():
        try:
            raise PermissionError("denied")
        except PermissionError as e:
            raise InsecureStartup("cannot read the dashboard users file") from e

    monkeypatch.setattr(s, "_read", unreadable)
    assert s.get_user("ana") is not None  # transient: the last copy, for a while
    monkeypatch.setattr(auth, "REFRESH_FAIL_S", 0.0)
    with caplog.at_level("ERROR", logger="context_compiler.dashboard.auth"):
        assert s.get_user("ana") is None and s.get_user("ana") is None  # still unreadable: everyone denied
    assert sum("no dashboard user can sign in" in r.getMessage() for r in caplog.records) == 1  # logged once
    monkeypatch.undo()
    assert s.get_user("bob") is not None  # readable again: back to normal


def test_reset_while_the_dashboard_runs_is_seen_by_its_requests(started, capsys):
    from fastapi.testclient import TestClient
    app = server.create_app("", bind_host="127.0.0.1")
    first = _shown_password(capsys.readouterr().err)
    c = TestClient(app, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 50000))
    assert c.post("/api/auth/login", json={"username": "admin", "password": first}).status_code == 200
    dashboard.main(["--reset-admin-password"])
    new = _shown_password(capsys.readouterr().out)
    assert c.post("/api/auth/login", json={"username": "admin", "password": first}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "admin", "password": new}).status_code == 200


def test_refused_loopback_start_generates_no_unseen_password(started, monkeypatch, capsys):
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "*")
    with pytest.raises(SystemExit) as e:
        dashboard.main([])
    assert e.value.code == 2 and "shown once" not in capsys.readouterr().err
    assert not UserStore(users_path()).has_admin()  # the next good start still prints a first password
    monkeypatch.delenv("CC_DASHBOARD_ALLOWED_HOSTS")
    dashboard.main([])
    assert "shown once" in capsys.readouterr().err
