"""The command line without a database: settings merge, atomic write, the device-flow loop against a scripted HTTP
client, and the dispatch on `args.command` (the telemetry data sheet is not run for `login`)."""
from __future__ import annotations

import json

import pytest

from context_compiler import cli

TOKEN = "ccwt_0123456789abcdef_SECRETSECRETSECRET"
DASH = "https://cc.example.com"


class Script:
    """A scripted HTTP client: answers `post_form` from a list, recording the calls."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def post_form(self, url, data):
        self.calls.append((url, data))
        return self.answers.pop(0)


START = (200, {"device_code": "d" * 40, "user_code": "BCDF-GHJK", "verification_uri": DASH + "/device",
               "verification_uri_complete": DASH + "/device?user_code=BCDF-GHJK", "expires_in": 600, "interval": 5})
DONE = (200, {"access_token": TOKEN, "token_type": "Bearer", "expires_in": 100, "proxy_url": "https://p.example.com",
              "workspace": "ws_default"})


def test_merge_keeps_every_other_key():
    got = cli.merge_settings({"model": "x", "env": {"A": "1", "ANTHROPIC_BASE_URL": "old"}}, "https://p", TOKEN)
    assert got["model"] == "x" and got["env"]["A"] == "1"
    assert got["env"]["ANTHROPIC_BASE_URL"] == "https://p"
    assert got["env"]["ANTHROPIC_CUSTOM_HEADERS"] == "X-CC-Token: " + TOKEN
    assert cli.merge_settings({}, "https://p", TOKEN)["env"]["ANTHROPIC_BASE_URL"] == "https://p"


def test_read_settings_refuses_what_it_cannot_keep(tmp_path):
    assert cli.read_settings(tmp_path / "missing.json") == {}
    for text in ("{oops", "[1]", '{"env": 3}'):
        f = tmp_path / "s.json"
        f.write_text(text)
        with pytest.raises(cli.LoginError):
            cli.read_settings(f)


def test_poll_loop_slows_down_and_prints_only_the_prefix(tmp_path):
    http = Script(START, (400, {"error": "authorization_pending"}), (400, {"error": "slow_down"}), DONE)
    sleeps, lines = [], []
    f = tmp_path / "s.json"
    assert cli.login(DASH, str(f), False, http=http, sleep=sleeps.append, out=lines.append) == 0
    assert sleeps == [5, 5, 10]  # slow_down adds 5 s (RFC 8628)
    assert http.calls[1][1]["grant_type"] == cli.GRANT
    text = "\n".join(lines)
    assert "BCDF-GHJK" in text and TOKEN not in text and "SECRET" not in text and "ccwt_0123456789abcdef" in text
    assert json.loads(f.read_text())["env"]["ANTHROPIC_CUSTOM_HEADERS"] == "X-CC-Token: " + TOKEN


@pytest.mark.parametrize("error", ["access_denied", "expired_token", "invalid_grant"])
def test_terminal_errors_fail_without_writing(tmp_path, error):
    f = tmp_path / "s.json"
    assert cli.login(DASH, str(f), False, http=Script(START, (400, {"error": error})), sleep=lambda _: None,
                     out=lambda _: None) == 1
    assert not f.exists()


def test_dashboard_that_is_not_shared_mode_fails_cleanly(tmp_path):
    assert cli.login(DASH, str(tmp_path / "s.json"), False, http=Script((404, {"error": "not_found"})),
                     out=lambda _: None) == 1


def test_main_dispatches_on_the_command(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(cli, "login", lambda d, s, n, config=None: seen.update(args=(d, s, n)) or 0)
    assert cli.main(["login", "--dashboard", DASH, "--settings", "/x/s.json", "--no-write"]) == 0
    assert seen["args"] == (DASH, "/x/s.json", True)
    assert capsys.readouterr().out == ""  # the data sheet was not printed
    assert cli.main(["telemetry", "datasheet", "--format", "json"]) == 0
    json.loads(capsys.readouterr().out)


# --- fix round 1 ---

@pytest.mark.parametrize("secret", ["a_b_c_d_SECRETSECRETSECRETSECRETSECRETSECRET", "SECRETSECRETSECRETSECRETSECRETSECRE_"])
def test_prefix_never_includes_secret_characters(tmp_path, secret):
    token = "ccwt_0123456789abcdef_" + secret
    done = (200, {**DONE[1], "access_token": token})
    lines = []
    assert cli.login(DASH, str(tmp_path / "s.json"), False, http=Script(START, done), sleep=lambda _: None,
                     out=lines.append) == 0
    text = "\n".join(lines)
    assert secret[:6] not in text and secret not in text and "ccwt_0123456789abcdef" in text
    assert cli.token_prefix(token) == "ccwt_0123456789abcdef" and len(cli.token_prefix(token)) == 21
    assert cli.token_prefix("not-a-token_abcdef") == "(token)"


def test_insecure_dashboard_refused_before_any_call(tmp_path):
    http = Script()
    lines = []
    assert cli.login("http://cc.example.com", str(tmp_path / "s.json"), False, http=http, out=lines.append) == 1
    assert http.calls == [] and "https" in "\n".join(lines)
    for ok in ("http://127.0.0.1:8760", "http://localhost:8760", "http://[::1]:8760", "https://cc.example.com"):
        http = Script((404, {}))
        cli.login(ok, str(tmp_path / "s.json"), False, http=http, out=lambda _: None)
        assert len(http.calls) == 1, ok


def test_insecure_proxy_url_refused_before_writing(tmp_path):
    f = tmp_path / "s.json"
    bad = (200, {**DONE[1], "proxy_url": "http://p.example.com"})
    assert cli.login(DASH, str(f), False, http=Script(START, bad), sleep=lambda _: None, out=lambda _: None) == 1
    assert not f.exists()
    loop = (200, {**DONE[1], "proxy_url": "http://127.0.0.1:8080"})
    assert cli.login(DASH, str(f), False, http=Script(START, loop), sleep=lambda _: None, out=lambda _: None) == 0


@pytest.mark.parametrize("interval,expected", [("abc", 5), (None, 5), (1, 5), (0, 5), (7, 7), (-3, 5), (True, 5)])
def test_poll_interval_is_clamped(tmp_path, interval, expected):
    start = (200, {**START[1], "interval": interval})
    sleeps = []
    assert cli.login(DASH, str(tmp_path / "s.json"), False, http=Script(start, DONE), sleep=sleeps.append,
                     out=lambda _: None) == 0
    assert sleeps == [expected]


def test_headers_merge_replaces_only_the_token_header():
    old = {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Other: 1\nx-cc-token: ccwt_old\nX-Third: 3"}}
    got = cli.merge_settings(old, "https://p", TOKEN)["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert got.split("\n") == ["X-Other: 1", "X-Third: 3", "X-CC-Token: " + TOKEN]


def test_symlinked_settings_survive(tmp_path):
    real = tmp_path / "real.json"
    real.write_text('{"model": "x"}')
    link = tmp_path / "link.json"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert cli.login(DASH, str(link), False, http=Script(START, DONE), sleep=lambda _: None, out=lambda _: None) == 0
    assert link.is_symlink() and json.loads(real.read_text())["model"] == "x"
    assert "X-CC-Token" in real.read_text()


# ── checkpoint status | clear (C3 R3 cache recovery, Task 7) ──

CKPT_KEY = "ab" * 32


@pytest.fixture
def ckpt_core():
    import time
    core = pytest.importorskip("context_compiler._core")
    if not hasattr(core, "checkpoint_inspect_file"):
        pytest.skip("core built without the checkpoint bindings")
    core.checkpoint_close(int(time.time()))
    core.process_cache_clear()
    yield core
    core.checkpoint_close(int(time.time()))
    core.process_cache_clear()


def _pinned_store(directory):
    """An open file checkpoint with one conversation's pins in it (flushed)."""
    from context_compiler import ContextInterceptor
    from context_compiler.checkpoint import Checkpoint
    cp = Checkpoint.open(store="file", dir=directory, key=CKPT_KEY)
    assert cp.enabled, cp.off_reason
    cc = ContextInterceptor(level="O2", dedup=False, context_window=0, stable_history=True, checkpoint=cp)
    cc.begin_request(1000, conversation="conv-cli")
    for i in range(3):
        cc.intercept_value(json.dumps([{"id": j, "name": f"row-{i}-{j}"} for j in range(30)]), source="tool",
                           name="Bash", record=False)
    cc.end_request()
    assert cp.flush()
    return cp


def test_checkpoint_status_and_clear_on_the_local_store(ckpt_core, tmp_path, monkeypatch, capsys):
    d = tmp_path / "ck"
    assert cli.main(["checkpoint", "status", "--dir", str(d)]) == 0
    assert "No checkpoint store" in capsys.readouterr().out
    cp = _pinned_store(d)
    # While a proxy holds the store: status reads it without the key, clear refuses.
    assert cli.main(["checkpoint", "status", "--dir", str(d), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["locked"] is True and out["conversations"] == 1 and out["pins"] == 3 and out["store"] == "file"
    assert cli.main(["checkpoint", "clear", "--dir", str(d), "--yes"]) == 1
    assert "running proxy" in capsys.readouterr().out
    assert cp.close()
    assert cli.main(["checkpoint", "status", "--dir", str(d)]) == 0
    text = capsys.readouterr().out
    assert "1 conversation(s), 3 pin(s)" in text and "running" not in text and CKPT_KEY not in text
    assert "row-0" not in text and "conv-cli" not in text
    # clear asks first: anything but yes keeps the store.
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert cli.main(["checkpoint", "clear", "--dir", str(d)]) == 1
    assert "Not cleared" in capsys.readouterr().out
    assert (d / "snapshot.ccp").exists() or (d / "journal.ccp").exists()
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    assert cli.main(["checkpoint", "clear", "--dir", str(d)]) == 0
    assert "Cleared" in capsys.readouterr().out
    assert not (d / "snapshot.ccp").exists() and not (d / "journal.ccp").exists()
    assert cli.main(["checkpoint", "status", "--dir", str(d), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["conversations"] == 0


def test_checkpoint_clear_of_the_shared_store_needs_the_flag_and_the_key(monkeypatch, capsys):
    monkeypatch.delenv("CC_CHECKPOINT_KEY", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    monkeypatch.delenv("CC_PROXY_DSN", raising=False)
    calls = []
    monkeypatch.setattr(cli, "_pg_checkpoint_clear", lambda dsn, ns, ws: calls.append((dsn, ns, ws)) or 4)
    dsn = "postgresql://u:pw@db/cc"
    base = ["checkpoint", "clear", "--store", "postgres", "--dsn", dsn]
    assert cli.main(base) == 2
    assert "--yes-delete-shared" in capsys.readouterr().out
    assert cli.main([*base, "--yes-delete-shared"]) == 2
    assert "CC_CHECKPOINT_KEY" in capsys.readouterr().out
    monkeypatch.setenv("CC_CHECKPOINT_KEY", CKPT_KEY)
    assert cli.main(["checkpoint", "clear", "--store", "postgres", "--yes-delete-shared"]) == 2  # no DSN
    capsys.readouterr()
    assert calls == []
    assert cli.main([*base, "--yes-delete-shared", "--workspace", "ws_alpha"]) == 0
    assert calls == [(dsn, "proxy", "ws_alpha")]
    out = capsys.readouterr().out
    assert "Deleted 4 conversation(s)" in out and CKPT_KEY not in out and "pw@db" not in out


def test_checkpoint_status_of_the_shared_store_prints_counts_only(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_pg_checkpoint_counts", lambda dsn, ns: {
        "store": "postgres", "namespace": ns, "conversations": 3, "conversations_expired": 1, "pins": 40,
        "workspaces": 2})
    assert cli.main(["checkpoint", "status", "--store", "postgres", "--dsn", "postgresql://u:pw@db/cc"]) == 0
    out = capsys.readouterr().out
    assert "3 conversation(s), 40 pin(s)" in out and "pw@db" not in out
    def boom(dsn, ns):
        raise OSError("connection to postgresql://u:pw@db/cc refused")
    monkeypatch.setattr(cli, "_pg_checkpoint_counts", boom)
    assert cli.main(["checkpoint", "status", "--store", "postgres", "--dsn", "postgresql://u:pw@db/cc"]) == 1
    assert "pw@db" not in capsys.readouterr().out


def test_db_setup_roles_takes_the_admin_dsn_from_the_flag_or_cc_admin_dsn(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "db_setup_roles", lambda admin, role, dsn, schema=None, out=print: seen.append(
        (admin, role, dsn, schema)) or 0)
    monkeypatch.delenv("CC_ADMIN_DSN", raising=False)
    assert cli.main(["db", "setup-roles", "--admin-dsn", "postgresql://a@h/db", "--app-role", "app"]) == 0
    monkeypatch.setenv("CC_ADMIN_DSN", "postgresql://env@h/db")
    assert cli.main(["db", "setup-roles", "--app-role", "app", "--schema", "cc"]) == 0
    assert seen == [("postgresql://a@h/db", "app", None, None), ("postgresql://env@h/db", "app", None, "cc")]


def test_db_setup_roles_without_an_admin_dsn_is_a_usage_error(monkeypatch, capsys):
    monkeypatch.delenv("CC_ADMIN_DSN", raising=False)
    with pytest.raises(SystemExit) as e:
        cli.main(["db", "setup-roles", "--app-role", "app"])
    assert e.value.code == 2 and "CC_ADMIN_DSN" in capsys.readouterr().err
