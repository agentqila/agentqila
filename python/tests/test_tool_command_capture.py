"""Opt-in full shell-command capture (Task 4 of the tool-command-recording plan).

Off by default. Stored only with CC_PROXY_STORE_CONTENT on AND the workspace setting `capture_tool_commands` on AND an
org floor that allows it (`allow_tool_command_capture`). The text passes the Rust command scrubber and the secret guard
before anything is stored, then the run's privacy mode (Standard redacted, Encrypted ciphertext, Sealed a marker). The
setting goes through the privacy-mode API (manage privilege), with its audit row written first. Postgres tests run on
a scratch database (CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
if str(_DEMO) not in sys.path:
    sys.path.insert(0, str(_DEMO))

from context_compiler import _core, privacy_mode as pm  # noqa: E402
from context_compiler import tool_command_capture as tcc  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

KEY = "ab" * 32
SECRET = "sk-live-123456"
CMD = f"cargo test --token={SECRET}"


class Sink:
    def __init__(self):
        self.content, self.spans = [], []

    def emit_content(self, **kw):
        self.content.append(kw)

    def emit_span(self, d):
        self.spans.append(d)

    def emit(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("CC_PRIVACY_MODE", raising=False)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY)
    pm.set_resolver(None)
    tcc.set_settings_source(None)
    yield
    pm.set_resolver(None)
    tcc.set_settings_source(None)


def _run(store_content=True, enabled=None, floor=True, cmd=CMD, tool="Bash"):
    """Drive the real tracker and interceptor for one Bash tool_use; returns (sink, tool span starts)."""
    from cc_runs import RunTracker
    from context_compiler import ContextInterceptor
    if enabled is not None:
        tcc.set_settings_source(lambda: (floor, {pm.WS_DEFAULT: enabled}))
    sink = Sink()
    cc = ContextInterceptor(level="O2", agent_id="t", metrics_sink=sink, store_content=store_content)
    tid = "toolu_" + uuid.uuid4().hex[:8]
    RunTracker(cc).begin([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": tool, "input": {"command": cmd}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}])
    tools = [s for s in sink.spans if s.get("kind") == "tool" and s.get("is_start")]
    return sink, tools


def _commands(sink):
    return [c for c in sink.content if c["source_type"] == "tool_command"]


def test_default_off_stores_no_command_text():
    sink, tools = _run(store_content=True)
    assert _commands(sink) == [] and tools and tools[0]["command_head"] == "cargo test"


def test_setting_on_without_content_storage_stores_nothing():
    sink, tools = _run(store_content=False, enabled=True)
    assert _commands(sink) == []
    assert tools[0]["command_head"] == "cargo test"  # the head is kept regardless


def test_on_with_content_storage_stores_the_guarded_text_never_raw():
    sink, tools = _run(store_content=True, enabled=True)
    (c,) = _commands(sink)
    assert c["packet_id"] == tools[0]["span_id"] and c["source_name"] == "Bash"  # linked to the tool call
    assert SECRET not in c["original"] and SECRET not in c["compressed"] and "123456" not in c["original"]
    assert c["original"].startswith("cargo test --token=") and "REDACTED" in c["original"]
    assert c["protection"] == "redacted" and c["restorable"] is False


def test_other_credential_shapes_are_scrubbed():
    for cmd, leak in (("API_KEY=hunter2xyz cargo test", "hunter2xyz"),
                      ('curl -H "Authorization: Bearer abc123def" https://x', "abc123def"),
                      ("psql postgres://bob:pa55word@db/x", "pa55word"),
                      ("tool --password s3cr3tv4lue", "s3cr3tv4lue")):
        sink, _ = _run(enabled=True, cmd=cmd)
        (c,) = _commands(sink)
        assert leak not in c["original"], cmd


def test_the_rust_scrubber_is_the_decider():
    out = _core.tool_command_text("Bash", '{"command": "cargo test --token=sk-live-123456"}')
    assert out is not None and SECRET not in out
    assert _core.tool_command_text("Read", '{"command": "cargo test"}') is None
    assert _core.tool_command_text("Bash", "not json") is None


def test_encrypted_mode_stores_ciphertext(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "encrypted")
    pm.set_resolver(None)
    sink, _ = _run(enabled=True)
    (c,) = _commands(sink)
    assert c["original"].startswith("ccenc1:") and c["protection"] == "encrypted" and "cargo" not in c["original"]


def test_encrypted_without_a_key_stores_nothing(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "encrypted")
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    pm.set_resolver(None)
    sink, _ = _run(enabled=True)
    assert _commands(sink) == []


def test_sealed_mode_stores_only_the_marker(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "sealed")
    pm.set_resolver(None)
    sink, _ = _run(enabled=True)
    (c,) = _commands(sink)
    assert c["original"].startswith("[SEALED chars=") and "cargo" not in c["original"] and c["protection"] == "sealed"


def test_the_org_floor_forbids_capture_at_runtime():
    sink, _ = _run(enabled=True, floor=False)
    assert _commands(sink) == []


def test_a_non_shell_tool_is_never_captured():
    sink, _ = _run(enabled=True, tool="Read")
    assert _commands(sink) == []


def test_an_unreadable_setting_is_off():
    def boom():
        raise RuntimeError("db down")
    tcc.set_settings_source(boom)
    assert tcc.enabled(pm.WS_DEFAULT) is False


def test_a_failing_guard_stores_nothing(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("guard down")
    monkeypatch.setattr(_core, "secret_guard_detect", boom)
    sink, _ = _run(enabled=True)
    assert _commands(sink) == []


# ── API (scratch Postgres) ───────────────────────────────────────────────────────────────────

URL = "/api/privacy-mode"


@pytest.fixture
def world(monkeypatch):
    pytest.importorskip("fastapi")
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_tcc") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield app, dsn, psycopg, server


def _audit(psycopg, dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT action, resource_id, detail FROM cc_audit_log "
                         "WHERE action LIKE 'tool_command_capture%' ORDER BY id").fetchall()


def _flag(psycopg, dsn, scope):
    with psycopg.connect(dsn) as c:
        r = c.execute("SELECT capture_tool_commands FROM cc_privacy_settings WHERE scope = %s", (scope,)).fetchone()
        return None if r is None else r[0]


@requires_postgres
def test_default_view_is_off_and_floor_allows(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, *_ = world
    v = remote_client(app).get(URL, headers=auth(make_user(app, Role.ADMIN).token)).json()
    assert v["tool_command_capture"]["floor_allows"] is True
    assert v["tool_command_capture"]["workspaces"].get(pm.WS_DEFAULT, False) is False


@requires_postgres
def test_enabling_by_a_non_admin_is_refused(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    c = remote_client(app)
    for role in (Role.VIEWER, Role.OPERATOR):
        r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": True}, headers=auth(make_user(app, role).token))
        assert r.status_code == 403
    assert not _flag(psycopg, dsn, pm.WS_DEFAULT)


@requires_postgres
def test_enabling_writes_the_audit_row_and_applies(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": True}, headers=h)
    assert r.status_code == 200 and r.json()["capture_tool_commands"] is True
    assert _flag(psycopg, dsn, pm.WS_DEFAULT) is True
    assert c.get(URL, headers=h).json()["tool_command_capture"]["workspaces"][pm.WS_DEFAULT] is True
    assert c.get(URL, headers=h).json()["floor"] == "standard"  # the privacy mode is untouched
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": False}, headers=h)
    assert r.status_code == 200 and _flag(psycopg, dsn, pm.WS_DEFAULT) is False
    actions = [a for a, *_ in _audit(psycopg, dsn)]
    assert actions == ["tool_command_capture_enable", "tool_command_capture_disable"]
    assert all(rid == pm.WS_DEFAULT for _, rid, _ in _audit(psycopg, dsn))


@requires_postgres
def test_a_failed_audit_write_refuses_the_change(world, monkeypatch):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, server = world
    h = auth(make_user(app, Role.ADMIN).token)
    real = server._DashboardDB.log_audit

    def failing(self, action, *a, **k):
        if action.startswith("tool_command_capture"):
            raise RuntimeError("audit down")
        return real(self, action, *a, **k)
    monkeypatch.setattr(server._DashboardDB, "log_audit", failing)
    r = remote_client(app).put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": True}, headers=h)
    assert r.status_code == 503
    assert not _flag(psycopg, dsn, pm.WS_DEFAULT)


@requires_postgres
def test_the_org_floor_refuses_with_below_floor(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    assert c.put(URL, json={"scope": "org", "allow_tool_command_capture": False}, headers=h).status_code == 200
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": True}, headers=h)
    assert r.status_code == 403 and r.json()["error"] == "below_floor"
    assert not _flag(psycopg, dsn, pm.WS_DEFAULT)
    assert c.get(URL, headers=h).json()["floor"] == "standard"  # an org row for the flag is not a mode
    actions = [a for a, *_ in _audit(psycopg, dsn)]
    assert "tool_command_capture_floor_forbid" in actions and "tool_command_capture_refused" in actions


@requires_postgres
def test_the_settings_reader_reads_the_table(world):
    app, dsn, psycopg, _ = world
    with psycopg.connect(dsn) as c:
        pm.ensure_schema(c)
        c.execute("INSERT INTO cc_privacy_settings (scope, mode, capture_tool_commands) VALUES ('ws_a', '', TRUE)")
        c.execute("INSERT INTO cc_privacy_settings (scope, mode, allow_tool_command_capture) VALUES ('org', '', FALSE)")
        c.commit()
        assert tcc.read_capture(c) == (False, {"ws_a": True})
        assert pm.read_settings(c) == ("standard", {})
        pm.ensure_schema(c)  # applied twice: no change
        c.commit()


def _seed_tool_call(dsn, psycopg, run, span, text=None, protection="redacted"):
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_runs (run_id, title, model, started_at, requests) VALUES (%s, 'm', 'x', NOW(), 1)", (run,))
        c.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, turn_seq, kind, name, command_head)
                     VALUES (%s, 'a', NOW(), %s, 1, 'tool', 'Bash', 'cargo test')""", (span, run))
        if text is not None:
            c.execute("""INSERT INTO cc_content (packet_id, source_type, source_name, original_text, compressed_text,
                         original_tokens, compressed_tokens, protection) VALUES (%s, 'tool_command', 'Bash', %s, %s, 0, 0, %s)""",
                      (span, text, text, protection))
        c.commit()


@requires_postgres
def test_the_detail_api_returns_the_command_only_with_the_content_privilege(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_tool_call(dsn, psycopg, run, span, "cargo test --token=[REDACTED_SECRET]")
    c = remote_client(app)
    url = f"/api/runs/{run}/tool-calls/{span}"
    admin = c.get(url, headers=auth(make_user(app, Role.ADMIN).token)).json()
    assert admin["command_head"] == "cargo test" and admin["command"] == "cargo test --token=[REDACTED_SECRET]"
    viewer_role = next(r for r in (Role.VIEWER, Role.OPERATOR) if not Role.has_permission(r, "content"))
    v = c.get(url, headers=auth(make_user(app, viewer_role).token))
    assert v.status_code == 200 and v.json()["command"] is None and v.json()["command_head"] == "cargo test"
    assert "REDACTED" not in v.text
    assert c.get(f"/api/runs/{run}/tool-calls/{uuid.uuid4()}", headers=auth(make_user(app, Role.ADMIN).token)).status_code == 404


@requires_postgres
def test_the_detail_api_never_returns_text_when_sealed_or_encrypted(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_tool_call(dsn, psycopg, run, span, "[SEALED chars=33 h=0123456789ab]", "sealed")
    d = remote_client(app).get(f"/api/runs/{run}/tool-calls/{span}", headers=h).json()
    assert d["command"] == "[SEALED chars=33 h=0123456789ab]" and d["command_state"] == "sealed"
    run2, span2 = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_tool_call(dsn, psycopg, run2, span2, "ccenc1:abcd", "encrypted")
    d = remote_client(app).get(f"/api/runs/{run2}/tool-calls/{span2}", headers=h).json()
    assert d["command"] is None and d["command_state"] == "encrypted"
    run3, span3 = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_tool_call(dsn, psycopg, run3, span3)
    d = remote_client(app).get(f"/api/runs/{run3}/tool-calls/{span3}", headers=h).json()
    assert d["command"] is None and d["command_state"] == "not_recorded"


# ── review fixes ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd,leak", [
    ("cargo test --token=sk-live-123456", "123456"),
    ("curl -u bob:hunter2pw https://x", "hunter2pw"),
    ("curl --user bob:hunter2pw https://x", "hunter2pw"),
    ("curl https://bob:hunter2pw@host/x", "hunter2pw"),
    ("mysql -uroot -pS3cretPw db", "S3cretPw"),
    ("mariadb -pS3cretPw", "S3cretPw"),
    ('curl -H "X-Api-Key: abc123xyz" https://x', "abc123xyz"),
    ("curl -H 'Cookie: sid=abc123xyz' https://x", "abc123xyz"),
    ('curl --header "X-Auth-Thing: abc123xyz" x', "abc123xyz"),
    ('curl -d \'{"password":"abc123xyz"}\' x', "abc123xyz"),
    ('curl -d \'{"token": "abc123xyz"}\' x', "abc123xyz"),
    ('echo {"api_key":"abc123xyz"}', "abc123xyz"),
    ("tool --password abc123xyz", "abc123xyz"),
    ("tool --token abc123xyz", "abc123xyz"),
    ("tool --secret abc123xyz", "abc123xyz"),
    ('curl -d "{\\"password\\":\\"hunter2xyz\\"}" x', "hunter2xyz"),
    ('curl -d "{\\"token\\": \\"hunter2xyz\\"}" x', "hunter2xyz"),
    ('curl -d "{\\"api_key\\":\\"hunter2xyz\\"}" x', "hunter2xyz"),
    ('curl -d "{\\"secret\\":\\"hunter2xyz\\"}" x', "hunter2xyz"),
    ("curl -d 'password=hunter2xyz' x", "hunter2xyz"),
    ('curl -d "password=hunter2xyz" x', "hunter2xyz"),
    ("docker login -u bob -p hunter2xyz", "hunter2xyz"),
    ("sshpass -p hunter2xyz ssh host", "hunter2xyz"),
    ("mysql -u root -p hunter2xyz db", "hunter2xyz"),
    ("mysql -h h -P 3306 -p pw1234", "pw1234"),
    ("mysql -h h -p pw1234 -P 3306", "pw1234"),
    ("mysql -P 3306 -p pw1234 -P 1 -p pw5678 db", "pw5678"),
    ("redis-cli -h h -p 6379 -a pw1234", "pw1234"),
    ("redis-cli --pass pw1234", "pw1234"),
    ("redis-cli -a=pw1234", "pw1234"),
    ("ldapsearch -w pw1234 -D cn=x", "pw1234"),
    ("docker login -p=pw1234", "pw1234"),
    ("curl -ubob:pw1234 https://x", "pw1234"),
    ('curl -d \'{"pass":"pw1234"}\' x', "pw1234"),
    ('curl -d \'{"passwd":"pw1234"}\' x', "pw1234"),
])
def test_the_scrubber_covers_common_credential_shapes(cmd, leak):
    import json
    out = _core.tool_command_text("Bash", json.dumps({"command": cmd}))
    assert out is not None and leak not in out, out
    assert "REDACTED" in out, out


@pytest.mark.parametrize("cmd", ["cargo test -p pkg", "pytest -p plugin", "git push -u origin main",
                                 "psql -h h -p 5432 db", "redis-cli -p 6379 ping", "mysql -h h -P 3306 db"])
def test_the_scrubber_keeps_benign_short_flags(cmd):
    import json
    assert _core.tool_command_text("Bash", json.dumps({"command": cmd})) == cmd


def test_the_scrubber_never_panics_on_odd_input():
    import json
    for cmd in ("", "-p", "-H", '"', "'" * 99, "\x00\x01", "é" * 50000, "-u :", '{"password":'):
        assert isinstance(_core.tool_command_text("Bash", json.dumps({"command": cmd})), str)


def test_redact_in_the_guard_means_stored_after_redaction_not_dropped():
    d = _core.secret_guard_decide(None, True, 2, "redact")
    assert d["blocked"] is False and d["secret_action"] == "redact"
    cmd = 'curl -H "Authorization: Bearer sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789" x'
    sink, _ = _run(enabled=True, cmd=cmd)
    (c,) = _commands(sink)
    assert "abcdefghijklmnop" not in c["original"] and c["original"].startswith("curl -H")


@pytest.mark.parametrize("mode", ["bogus", ""])
def test_an_unknown_mode_stores_nothing(monkeypatch, mode):
    monkeypatch.setattr(pm, "current_mode", lambda ws=None: mode)
    sink, _ = _run(enabled=True)
    assert _commands(sink) == []


def test_a_tool_use_seen_twice_is_captured_once():
    from cc_runs import RunTracker
    from context_compiler import ContextInterceptor
    tcc.set_settings_source(lambda: (True, {pm.WS_DEFAULT: True}))
    sink = Sink()
    cc = ContextInterceptor(level="O2", agent_id="t", metrics_sink=sink, store_content=True)
    tr = RunTracker(cc)
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_dup", "name": "Bash",
                                               "input": {"command": "git status"}}]}]
    tr.begin(msgs)
    tr.begin(msgs + [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_dup", "content": "ok"}]}])
    assert len(_commands(sink)) == 1


def test_a_capture_hook_failure_logs_a_content_free_code(caplog):
    from cc_runs import RunTracker

    class AQ:
        def _emit_span_start(self, *a, **k):
            pass

        def _capture_tool_command(self, *a, **k):
            raise RuntimeError("boom sk-live-123456")
    import logging
    with caplog.at_level(logging.WARNING):
        RunTracker(AQ()).begin([{"role": "user", "content": "go"}, {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_e", "name": "Bash", "input": {"command": "git status"}}]}])
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "command_capture_failed" in msgs and "RuntimeError" in msgs and SECRET not in msgs and "git" not in msgs


def _failing_audit(monkeypatch, server):
    real = server._DashboardDB.log_audit

    def failing(self, action, *a, **k):
        if action.startswith("tool_command_capture"):
            raise RuntimeError("audit down")
        return real(self, action, *a, **k)
    monkeypatch.setattr(server._DashboardDB, "log_audit", failing)


@requires_postgres
def test_disable_and_floor_forbid_apply_during_an_audit_outage(world, monkeypatch):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, server = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    assert c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": True}, headers=h).status_code == 200
    _failing_audit(monkeypatch, server)
    assert c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_tool_commands": False}, headers=h).status_code == 200
    assert _flag(psycopg, dsn, pm.WS_DEFAULT) is False
    assert c.put(URL, json={"scope": "org", "allow_tool_command_capture": False}, headers=h).status_code == 200
    assert c.put(URL, json={"scope": "org", "allow_tool_command_capture": True}, headers=h).status_code == 503
    with psycopg.connect(dsn) as k:
        assert k.execute("SELECT allow_tool_command_capture FROM cc_privacy_settings WHERE scope='org'").fetchone()[0] is False


@requires_postgres
def test_the_org_floor_survives_a_mode_change_and_back(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    assert c.put(URL, json={"scope": "org", "allow_tool_command_capture": False}, headers=h).status_code == 200
    assert c.put(URL, json={"scope": pm.WS_DEFAULT, "mode": "sealed"}, headers=h).status_code == 200
    assert c.put(URL, json={"scope": "org", "mode": "sealed"}, headers=h).status_code == 200
    assert c.put(URL, json={"scope": "org", "mode": "standard"}, headers=h).status_code == 200
    v = c.get(URL, headers=h).json()
    assert v["floor"] == "standard" and v["tool_command_capture"]["floor_allows"] is False
    # there is no reset/delete path for cc_privacy_settings: only upserts that set `mode`
    import pathlib, re
    import context_compiler
    src = "\n".join(p.read_text(encoding="utf-8") for p in pathlib.Path(context_compiler.__file__).parent.rglob("*.py"))
    assert not re.search(r"DELETE\s+FROM\s+cc_privacy_settings", src, re.IGNORECASE)


@requires_postgres
def test_the_detail_api_works_on_a_database_without_the_head_column(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_tool_call(dsn, psycopg, run, span)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("ALTER TABLE cc_spans DROP COLUMN command_head")
    r = remote_client(app).get(f"/api/runs/{run}/tool-calls/{span}", headers=auth(make_user(app, Role.ADMIN).token))
    assert r.status_code == 200 and r.json()["name"] == "Bash" and r.json()["command_head"] is None


def test_a_client_profile_floor_seals_the_command():
    tok = pm.CURRENT_CLIENT_FLOOR.set("sealed")
    try:
        sink, _ = _run(enabled=True)
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    (c,) = _commands(sink)
    assert c["original"].startswith("[SEALED chars=") and "cargo" not in c["original"] and c["protection"] == "sealed"
