"""`cc up` / `cc down` / `cc status`: the parts that need no server (state, ports, secrets, the admin password file, refusals) and
one real start/stop of the whole stack on a scratch Postgres (CC_TEST_POSTGRES_DSN; database cc_test_*)."""
import json
import os
import socket
import sys
from types import SimpleNamespace

import pytest

from context_compiler import local_stack as ls
from context_compiler import pg_local

from _scratch_pg import POSTGRES_DSN, requires_postgres


def _args(home, **kw):
    base = dict(home=str(home), dashboard_port=ls.DEFAULT_DASHBOARD_PORT, proxy_port=ls.DEFAULT_PROXY_PORT, no_proxy=False, dsn=None,
                db="auto", db_name="cc", db_port=None, upstream="https://api.anthropic.com", container="cc-postgres",
                show_password=False, open=False, json=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_status_and_down_with_nothing_running_say_so_and_start_nothing(tmp_path):
    lines = []
    assert ls.run_status(_args(tmp_path), lines.append) == 2 and "not running" in lines[0] and "cc up" in lines[0]
    lines.clear()
    assert ls.run_down(_args(tmp_path), lines.append) == 0 and "nothing to stop" in lines[0]
    assert list(tmp_path.iterdir()) == []  # asking changed nothing on disk


def test_pid_alive_is_true_for_this_process_and_false_for_a_dead_one():
    assert ls.pid_alive(os.getpid()) is True
    assert ls.pid_alive(0) is False and ls.pid_alive(-5) is False
    assert ls.pid_alive(2 ** 22 + 12345) is False  # no such process; on Windows this must not terminate anything


def test_secrets_are_made_once_and_kept(tmp_path):
    a = ls._secrets(tmp_path)
    b = ls._secrets(tmp_path)
    assert a == b and len(a["secret_key"]) == 64 and a["runtime_seed"]
    assert json.loads((tmp_path / "secrets.json").read_text()) == a


def test_the_admin_password_goes_to_an_owner_only_file_never_to_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "another-installs-password")  # another install's: must not become this stack's
    assert ls._ensure_admin(tmp_path, tmp_path / "users.json") is True
    pw = (tmp_path / "admin-password.txt").read_text().strip()
    assert pw and pw != "another-installs-password" and len(pw) >= 16
    assert os.environ["CC_ADMIN_PASSWORD"] == "another-installs-password"  # put back for the caller
    assert ls._ensure_admin(tmp_path, tmp_path / "users.json") is False  # second time: nothing new, the file is kept
    assert (tmp_path / "admin-password.txt").read_text().strip() == pw
    cap = capsys.readouterr()
    assert pw not in cap.out + cap.err


def test_up_refuses_with_the_fix_when_the_web_stack_is_missing(tmp_path, monkeypatch):
    real_import = __import__

    def fake(name, *a, **k):
        if name == "uvicorn":
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake)
    lines = []
    assert ls.run_up(_args(tmp_path), lines.append) == 1
    monkeypatch.undo()
    assert 'pip install "agentqila[local]"' in lines[0] and "uvicorn" in lines[0]


def test_up_refuses_a_busy_port_and_names_the_flag(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        lines = []
        rc = ls.run_up(_args(tmp_path, dashboard_port=port, proxy_port=port + 1, dsn="postgresql://u:p@127.0.0.1:1/postgres"), lines.append)
    assert rc == 1 and f"port {port}" in lines[0] and "--dashboard-port" in lines[0]


def test_up_with_no_postgres_is_an_actionable_refusal_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.setattr(pg_local, "embedded_available", lambda: False)
    monkeypatch.setattr(pg_local, "docker_available", lambda: False)
    lines = []
    assert ls.run_up(_args(tmp_path, dashboard_port=ls_free(), proxy_port=ls_free()), lines.append) == 1
    assert "no Postgres available" in lines[-1] and "--dsn" in lines[-1]


def test_up_when_everything_already_answers_changes_nothing_and_says_so(tmp_path, monkeypatch):
    state = {"version": 1, "home": str(tmp_path), "workspace": "ws_x", "workspace_name": "Local", "database": "cc",
             "pg": {"kind": "dsn", "where": "the Postgres you named"},
             "dashboard": {"port": 1, "url": "http://127.0.0.1:1", "pid": os.getpid()},
             "proxy": {"port": 2, "url": "http://127.0.0.1:2", "pid": os.getpid(), "upstream": "https://api.anthropic.com"}}
    (tmp_path / "stack.json").write_text(json.dumps(state))
    monkeypatch.setattr(ls, "_health", lambda url: True)
    lines = []
    assert ls.run_up(_args(tmp_path), lines.append) == 0
    assert any("already running" in x for x in lines)
    assert "password" in "\n".join(lines)  # where to find the password is always said
    assert sorted(p.name for p in tmp_path.iterdir()) == ["stack.json"]  # nothing started, nothing written


def test_discover_reads_the_stack_for_cc_init_and_keeps_the_password_out_of_the_state_file(tmp_path):
    (tmp_path / "stack.json").write_text(json.dumps({"workspace": "ws_x", "dashboard": {"url": "http://127.0.0.1:18741"},
                                                     "proxy": {"url": "http://127.0.0.1:18760"}}))
    (tmp_path / "admin-password.txt").write_text("pw-in-a-file\n")
    d = ls.discover(tmp_path)
    assert d["dashboard"] == "http://127.0.0.1:18741" and d["workspace"] == "ws_x" and d["admin_password"] == "pw-in-a-file"
    assert "pw-in-a-file" not in (tmp_path / "stack.json").read_text()
    assert ls.discover(tmp_path / "nowhere") is None


def test_the_cli_has_up_down_status_and_proxy():
    from context_compiler import cli
    for cmd in ("up", "down", "status", "proxy"):
        with pytest.raises(SystemExit) as e:
            cli.main([cmd, "--help"])
        assert e.value.code == 0


def test_cc_doctor_install_checks_follow_the_stack_cc_up_started_and_an_explicit_url_wins(tmp_path, monkeypatch):
    from context_compiler import cli, doctor
    seen = {}
    monkeypatch.setattr(ls, "discover", lambda home=None: {"proxy": "http://127.0.0.1:18860", "dashboard": "http://127.0.0.1:18841"})
    monkeypatch.setattr(doctor, "doctor_cli", lambda **kw: seen.update(kw) or 0)
    args = SimpleNamespace(install=True, wiring=False, json=False, only=None, mode=None, proxy_url=None, dashboard_url=None, dsn=None,
                           network=False, tls_terminated=False, backup_dir=None, project_dir=str(tmp_path), wiring_mode=None)
    assert cli.doctor_cli(args) == 0
    assert seen["proxy_url"] == "http://127.0.0.1:18860" and seen["dashboard_url"] == "http://127.0.0.1:18841"
    args.proxy_url = "http://127.0.0.1:9"
    cli.doctor_cli(args)
    assert seen["proxy_url"] == "http://127.0.0.1:9" and seen["dashboard_url"] == "http://127.0.0.1:18841"
    monkeypatch.setattr(ls, "discover", lambda home=None: None)  # no stack recorded: the doctor's own defaults, as before
    args.proxy_url = None
    cli.doctor_cli(args)
    assert seen["proxy_url"] is None and seen["dashboard_url"] is None


# ---- the real thing: database, dashboard and proxy as child processes, on a scratch Postgres ----

@requires_postgres
@pytest.mark.slow
def test_a_real_up_status_down_cycle_is_idempotent_and_prints_no_secret(tmp_path, monkeypatch, capsys):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    import secrets
    home = tmp_path / "up"
    dport, pport = ls_free(), ls_free()
    name = "cc_test_up_" + secrets.token_hex(3)
    args = _args(home, dashboard_port=dport, proxy_port=pport, dsn=POSTGRES_DSN, db_name=name)
    lines = []
    try:
        assert ls.run_up(args, lines.append) == 0
        text = "\n".join(lines)
        pw = (home / "admin-password.txt").read_text().strip()
        assert f"http://127.0.0.1:{dport}" in text and "admin-password.txt" in text and pw not in text
        st = ls.status(home)
        assert st["running"] == "all" and st["services"]["dashboard"]["up"] and st["services"]["proxy"]["up"]
        again = []
        assert ls.run_up(args, again.append) == 0 and any("already running" in x for x in again)  # idempotent
        from context_compiler import scratch_stack as ss
        code, out = ss.http_json("POST", f"http://127.0.0.1:{dport}/api/auth/login", {"username": "admin", "password": pw})
        assert code == 200 and out.get("token")  # the file's password signs in
        assert ss.http_json("GET", f"http://127.0.0.1:{pport}/__cc_ready")[0] == 200
        assert ls.run_status(args, lambda *_: None) == 0
    finally:
        ls.run_down(args, lambda *_: None)
        import psycopg
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    assert ls.status(home)["running"] == "none"
    assert ls.run_status(args, lambda *_: None) == 2


def ls_free():
    from context_compiler import scratch_stack as ss
    return ss.free_port()


def test_provider_key_warning_names_what_to_export_and_goes_quiet_with_a_key_or_a_config(tmp_path):
    msg = ls.provider_key_warning({}, tmp_path)
    assert "ANTHROPIC_API_KEY" in msg and "aq up" in msg and "cc up" not in msg and "provider_key_missing" in msg
    assert ls.provider_key_warning({"ANTHROPIC_API_KEY": "sk-x"}, tmp_path) is None
    assert ls.provider_key_warning({"OPENAI_API_KEY": " "}, tmp_path) is not None
    (tmp_path / "cc.config.json").write_text(json.dumps({"provider_keys": {"anthropic": {"env": "MY_KEY"}}}))
    assert ls.provider_key_warning({}, tmp_path) is None


def test_cc_up_and_cc_doctor_warn_when_no_provider_key_is_visible(tmp_path, monkeypatch, capsys):
    from context_compiler import cli, doctor
    for k in ls.PROVIDER_KEY_ENV:
        monkeypatch.delenv(k, raising=False)
    state = {"version": 1, "home": str(tmp_path), "workspace": "ws_x", "workspace_name": "Local", "database": "cc",
             "pg": {"kind": "dsn", "where": "x"}, "dashboard": {"port": 1, "url": "http://127.0.0.1:1", "pid": os.getpid()},
             "proxy": {"port": 2, "url": "http://127.0.0.1:2", "pid": os.getpid(), "upstream": "u"}}
    (tmp_path / "stack.json").write_text(json.dumps(state))
    monkeypatch.setattr(ls, "_health", lambda url: True)
    lines = []
    ls.run_up(_args(tmp_path), lines.append)
    assert any(x.startswith("WARNING:") and "ANTHROPIC_API_KEY" in x for x in lines)
    monkeypatch.setattr(ls, "discover", lambda home=None: {"proxy": "http://127.0.0.1:2", "dashboard": "http://127.0.0.1:1"})
    monkeypatch.setattr(doctor, "doctor_cli", lambda **kw: 0)
    args = SimpleNamespace(install=True, wiring=False, json=False, only=None, mode=None, proxy_url=None, dashboard_url=None, dsn=None,
                           network=False, tls_terminated=False, backup_dir=None, project_dir=str(tmp_path), wiring_mode=None)
    assert cli.doctor_cli(args) == 0
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_first_preparation_does_not_print_the_expected_new_database_warnings(caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        with ls._quiet_first_run_warnings():
            logging.getLogger("context_compiler.metrics.postgres").warning("cc_runs lacks agent_header: x")
            logging.getLogger("context_compiler.rls").warning("tables not in rls.TENANCY get no tenant grant: y")
            logging.getLogger("context_compiler.rls").error("a real error")
        logging.getLogger("context_compiler.rls").warning("after: back to normal")
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs == ["a real error", "after: back to normal"]


def test_cc_quickstart_runs_up_then_init_then_says_what_to_look_at(tmp_path, monkeypatch):
    from context_compiler import cli, wiring
    seen = {}
    monkeypatch.setattr(ls, "run_up", lambda args, out=print: (seen.update(up=args), 0)[1])
    monkeypatch.setattr(ls, "read_state", lambda home: {"dashboard": {"url": "http://127.0.0.1:18741"}})
    monkeypatch.setattr(wiring, "run_init", lambda args, **kw: (seen.update(init=args), 0)[1])
    lines = []
    ap = __import__("argparse").ArgumentParser()
    sub = ap.add_subparsers(dest="command")
    ls.add_arguments(sub)
    args = ap.parse_args(["quickstart", "--mode", "embedded", "--project-dir", str(tmp_path)])
    from context_compiler import quickstart as qs
    proven = lambda *a, **k: qs.Proof(True, "", "r1", "http://127.0.0.1:18741/runs/r1", 200)  # noqa: E731 - the proof has its own tests
    assert ls.run_quickstart(args, lines.append, client=type("C", (), {"signin_link": lambda s, n="/": {"url": ""}})(), verify=proven, verify_embedded=proven) == 0
    assert seen["init"].mode == "embedded" and seen["init"].yes is False and seen["init"].project_dir == str(tmp_path)
    text = "\n".join(lines)
    assert "http://127.0.0.1:18741" in text and "Runs" in text
    monkeypatch.setattr(ls, "run_up", lambda args, out=print: 1)  # a failed `cc up` stops there
    seen.clear()
    assert ls.run_quickstart(args, lines.append) == 1 and "init" not in seen


def _fake_up(home):
    return {"home": str(home), "dashboard": {"url": "http://127.0.0.1:1"}, "proxy": {"url": "http://127.0.0.1:2", "upstream": "u"},
            "pg": {"where": "embedded"}, "workspace": "ws_default", "workspace_name": "Default", "already_running": False}


def test_up_speaks_the_aq_command_the_readme_teaches(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "up", lambda o, out=print: _fake_up(tmp_path))
    (tmp_path / "admin-password.txt").write_text("pw", encoding="utf-8")
    lines = []
    assert ls.run_up(_args(tmp_path), lines.append) == 0
    text = "\n".join(lines)
    assert "aq init" in text and "aq down" in text and "aq up --show-password" in text
    assert not any(t in text for t in ("cc init", "cc down", "cc up", "cc doctor"))


def test_quickstart_s_own_start_does_not_tell_the_user_to_run_init(tmp_path, monkeypatch):
    """Inside `aq quickstart` the stack start is one step: quickstart wires and proves next, so `Next: aq init` would mislead."""
    monkeypatch.setattr(ls, "up", lambda o, out=print: _fake_up(tmp_path))
    lines = []
    assert ls.run_up(_args(tmp_path, _preset_gated=True, _quickstart=True), lines.append) == 0
    assert not any(l.lstrip().startswith("Next:") or "aq init" in l for l in lines)


def test_the_busy_port_refusal_names_aq_commands():
    msg = ls._busy_port_message("dashboard", 8741, "--dashboard-port")
    assert "--dashboard-port" in msg and "aq init" in msg and "cc init" not in msg and "cc up" not in msg


def test_wiring_s_done_line_names_the_aq_commands():
    import inspect
    from context_compiler import wiring
    src = inspect.getsource(wiring.run_init)
    assert "undo with: aq init --undo" in src and "Check it with: aq doctor" in src and "undo with: cc init" not in src


def test_a_failed_first_start_stops_the_embedded_postgres_it_started(tmp_path, monkeypatch):
    """Seen 2026-12-18 in a Linux clean room: the dashboard exited during the first start, `up` raised before stack.json
    was written, so `aq down` had nothing to stop and the embedded Postgres kept running."""
    from context_compiler import pg_local
    pg = pg_local.Pg("embedded", "postgresql://x", "embedded Postgres in t", {"data": str(tmp_path / "data")})
    stopped = []
    monkeypatch.setattr(ls.ss, "_listening", lambda port: False)
    monkeypatch.setattr(pg_local, "provide", lambda *a, **k: pg)
    monkeypatch.setattr(pg_local, "stop", lambda p, **k: stopped.append(p))

    def boom(*a, **k):
        raise ls.UpError("the dashboard did not answer")
    monkeypatch.setattr(pg_local, "ensure_database", boom)
    with pytest.raises(ls.UpError):
        ls.up(ls.Options(home=tmp_path / "home", dashboard_port=1, proxy_port=2), out=lambda s: None)
    assert stopped == [pg] and not (tmp_path / "home" / "stack.json").exists()


def test_a_slow_first_start_gets_the_antivirus_hint_and_a_fast_one_does_not(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "up", lambda o, out=print: _fake_up(tmp_path))
    clock = {"t": 1000.0}
    monkeypatch.setattr(ls.time, "time", lambda: clock["t"])

    def slow_up(o, out=print):
        clock["t"] += ls.START_BUDGET_S + 1
        return _fake_up(tmp_path)

    monkeypatch.setattr(ls, "up", slow_up)
    lines = []
    ls.run_up(_args(tmp_path), lines.append)
    assert any("first start can be slow while the OS scans the new database binaries; later starts are fast" in l for l in lines)
    monkeypatch.setattr(ls, "up", lambda o, out=print: _fake_up(tmp_path))
    lines = []
    ls.run_up(_args(tmp_path), lines.append)
    assert not any("first start can be slow" in l for l in lines)


def test_quickstart_s_own_start_never_prints_the_missing_key_warning(tmp_path, monkeypatch):
    """A subscription-login user has no key and a successful proof: the warning belongs to a failed proof only."""
    monkeypatch.setattr(ls, "up", lambda o, out=print: _fake_up(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    lines = []
    assert ls.run_up(_args(tmp_path, _preset_gated=True, _quickstart=True), lines.append) == 0
    assert not any("no provider key is visible" in l for l in lines)
