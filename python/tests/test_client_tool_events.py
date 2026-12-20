"""Client-reported tool events: Rust validation through the binding, the intake and gap routes (fake DB), the
adapter script, and the SQL against a throwaway Postgres (CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import client_tool_events as cte

SCHEMA = Path(__file__).resolve().parents[1] / "context_compiler" / "metrics" / "schema.sql"
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cc_tool_event.py"
REC = {"client": "claude_code", "session_id": "sess-1", "tool_use_id": "toolu_01", "tool": "Bash",
       "command_class": "git status", "phase": "succeeded", "duration_ms": 12}


def _core():
    return pytest.importorskip("context_compiler._core")


def test_table_is_in_schema_sql_and_the_rls_inventory():
    text = SCHEMA.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS cc_client_tool_events" in text
    from context_compiler import rls
    assert rls.TENANCY["cc_client_tool_events"] == "direct"
    assert "cc_client_tool_events" in rls.DIRECT_TABLES


def test_validation_comes_from_rust():
    _core().telemetry_client_event_validate  # noqa: B018  (the core must be rebuilt for this change)
    out = cte.validate(REC)
    assert out["errors"] == [] and out["records"][0]["session_id"].startswith("s_")
    assert "sess-1" not in json.dumps(out)
    bad = cte.validate([REC, {**REC, "command": "rm -rf /"}, {**REC, "phase": "x"}])
    assert len(bad["records"]) == 1 and [e["index"] for e in bad["errors"]] == [1, 2]
    with pytest.raises(ValueError):
        cte.validate([REC] * 51)
    with pytest.raises(ValueError):
        cte.validate([])


def test_insert_params_keep_a_near_timestamp_and_replace_a_far_one():
    rec = cte.validate(REC)["records"][0]
    assert cte.insert_params({**rec, "ts_ms": 1_000_000_000_000}, now=1_000_000_100.0)["event_at"] == 1_000_000_000.0
    assert cte.insert_params({**rec, "ts_ms": 5_000}, now=1_000_000_100.0)["event_at"] == 1_000_000_100.0
    assert cte.insert_params({**rec, "ts_ms": None}, now=7.0)["event_at"] == 7.0


def test_parse_since():
    now = datetime(2026, 11, 16, tzinfo=timezone.utc)
    assert cte.parse_since("", now) == (now - timedelta(days=1), None)
    assert cte.parse_since("1970-01-01T00:00:00Z", now)[0] == now - timedelta(days=cte.MAX_DAYS)
    assert cte.parse_since("yesterday", now) == (None, "invalid since")


class _Cur:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.log.append(("many", list(rows)))


class _Conn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _Cur(self.log)

    def commit(self):
        self.log.append(("commit", None))


class _Pool:
    def __init__(self, log):
        self.log = log

    @contextlib.contextmanager
    def connection(self):
        yield _Conn(self.log)


class FakeDB:
    read_only = False

    def __init__(self):
        self.log = []
        self._pool = _Pool(self.log)

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):
        raise RuntimeError("not used by these tests")


def _app(monkeypatch, db, **env):
    pytest.importorskip("fastapi")
    from context_compiler.dashboard import server
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    return server.create_app("")


def test_intake_stores_validated_records_and_reports_rejects(monkeypatch):
    _core()
    from _dash import auth, local_client, make_user
    from context_compiler.dashboard.auth import Role
    db = FakeDB()
    app = _app(monkeypatch, db)
    c = local_client(app)
    r = c.post("/api/client-tool-events", json=[REC, {**REC, "args": ["x"]}])  # loopback, no token (local mode)
    assert r.status_code == 200
    j = r.json()
    assert j["stored"] == 1 and j["rejected"] == 1 and j["errors"][0]["index"] == 1
    kinds = [k for k, _ in db.log]
    assert kinds == ["many", "commit"]
    stored = db.log[0][1][0]
    assert stored["session_digest"].startswith("s_") and "sess-1" not in json.dumps(stored, default=str)
    assert c.post("/api/client-tool-events", json=REC).json()["stored"] == 1  # a single object
    assert c.post("/api/client-tool-events", json=[REC] * 51).status_code == 400
    assert c.post("/api/client-tool-events", json=[]).status_code == 400
    assert c.post("/api/client-tool-events", content=b"not json").status_code == 400
    assert c.post("/api/client-tool-events", content=b"x" * (cte.MAX_BODY + 1)).status_code == 413
    # a viewer account may not report (push permission only), the admin may
    v = make_user(app, Role.VIEWER)
    assert c.post("/api/client-tool-events", json=REC, headers=auth(v.token)).status_code == 403


def test_intake_auth_off_loopback_and_with_the_push_token(monkeypatch):
    _core()
    from _dash import auth, remote_client
    app = _app(monkeypatch, FakeDB(), CC_DASHBOARD_PUSH_TOKEN="p" * 40)
    c = remote_client(app)
    assert c.post("/api/client-tool-events", json=REC).status_code == 401
    assert c.post("/api/client-tool-events", json=REC, headers=auth("q" * 40)).status_code == 401
    assert c.post("/api/client-tool-events", json=REC, headers=auth("p" * 40)).status_code == 200
    assert c.get("/api/client-tool-events/gap", headers=auth("p" * 40)).status_code == 403  # push token cannot read


def test_intake_read_only_and_no_database(monkeypatch):
    _core()
    from _dash import local_client
    db = FakeDB()
    db.read_only = True
    assert local_client(_app(monkeypatch, db)).post("/api/client-tool-events", json=REC).status_code == 403
    assert local_client(_app(monkeypatch, None)).post("/api/client-tool-events", json=REC).status_code == 503


def test_gap_route_validates_since_and_passes_the_window(monkeypatch):
    from _dash import auth, make_user
    from fastapi.testclient import TestClient
    from context_compiler.dashboard.auth import Role
    calls = []
    monkeypatch.setattr(cte, "gap_check", lambda conn, since, **k: calls.append(since) or {"both": {"count": 0}})
    app = _app(monkeypatch, FakeDB())
    v = make_user(app, Role.VIEWER)
    c = TestClient(app, raise_server_exceptions=False, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 5))
    assert c.get("/api/client-tool-events/gap").status_code == 401
    assert c.get("/api/client-tool-events/gap", headers=auth(v.token)).json() == {"both": {"count": 0}}
    assert c.get("/api/client-tool-events/gap?since=nope", headers=auth(v.token)).status_code == 400
    assert len(calls) == 1


# ---- the adapter script ----

def _script():
    spec = importlib.util.spec_from_file_location("cc_tool_event", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_hook_payload_is_stripped_to_the_allowed_fields():
    s = _script()
    payload = {"session_id": "S", "tool_use_id": "toolu_9", "hook_event_name": "PostToolUse", "tool_name": "Bash",
               "tool_input": {"command": "git status --short secret-file"}, "tool_response": {"stdout": "TOPSECRET"},
               "cwd": "C:/private", "transcript_path": "C:/x.jsonl"}
    rec = s.from_hook(payload)
    assert set(rec) <= {"client", "tool", "phase", "session_id", "tool_use_id", "command_class"}
    assert rec["phase"] == "succeeded" and rec["tool"] == "Bash" and rec["client"] == "claude_code"
    blob = json.dumps(rec)
    assert "TOPSECRET" not in blob and "secret-file" not in blob and "private" not in blob
    assert s.from_hook({**payload, "hook_event_name": "PreToolUse"})["phase"] == "started"
    assert s.from_hook({**payload, "hook_event_name": "PostToolUseFailure"})["phase"] == "failed"
    assert s.from_hook({**payload, "hook_event_name": "Stop"}) is None
    assert s.from_hook({"hook_event_name": "PreToolUse"}) is None
    assert "command_class" not in s.from_hook({**payload, "tool_name": "Read", "tool_input": {"file_path": "/a"}})


def test_command_class_uses_the_core_or_is_left_out(monkeypatch):
    s = _script()
    p = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git status"}}
    if importlib.util.find_spec("context_compiler._core"):
        assert s.from_hook(p)["command_class"] == "git status"
    monkeypatch.setitem(sys.modules, "context_compiler", None)  # not importable: the tool name alone
    assert "command_class" not in s.from_hook(p)


def test_generic_flags():
    s = _script()
    rec = s.from_flags(["--client", "cursor", "--tool=shell", "--phase", "failed", "--duration-ms", "40",
                        "--tool-use-id", "t1"])
    assert rec == {"client": "cursor", "tool": "shell", "phase": "failed", "tool_use_id": "t1", "duration_ms": 40}
    assert s.from_flags(["--client", "cursor"]) is None


def test_the_script_never_fails_and_sends_only_the_record(monkeypatch):
    s = _script()
    seen = {}

    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None):
        seen.update(url=req.full_url, body=json.loads(req.data), auth=req.get_header("Authorization"), timeout=timeout)
        return R()

    monkeypatch.setattr(s.urllib.request, "urlopen", fake_open)
    monkeypatch.setenv("CC_DASHBOARD_URL", "http://127.0.0.1:9999/")
    monkeypatch.setenv("CC_DASHBOARD_PUSH_TOKEN", "tok")
    hook = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_use_id": "toolu_2", "session_id": "S",
            "tool_input": {"file_path": "C:/secret/a.py", "new_string": "PASSWORD"}}
    assert s.main([], io.StringIO(json.dumps(hook))) == 0
    assert seen["url"] == "http://127.0.0.1:9999/api/client-tool-events" and seen["auth"] == "Bearer tok"
    assert seen["timeout"] <= 3 and "secret" not in json.dumps(seen["body"]) and "PASSWORD" not in json.dumps(seen["body"])
    assert set(seen["body"]) <= set(["client", "tool", "phase", "session_id", "tool_use_id", "ts_ms"])

    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(s.urllib.request, "urlopen", boom)
    assert s.main([], io.StringIO(json.dumps(hook))) == 0       # server down
    assert s.main([], io.StringIO("not json")) == 0               # garbage on stdin
    assert s.main([], io.StringIO("")) == 0
    assert s.main(["--client", "x", "--tool", "t", "--phase", "started", "--duration-ms", "abc"], io.StringIO("")) == 0


def _capture(monkeypatch, s):
    seen = []

    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(s.urllib.request, "urlopen", lambda req, timeout=None: seen.append(json.loads(req.data)) or R())
    return seen


def test_codex_hook_mode_uses_the_codex_client(monkeypatch, capsys):
    s = _script()
    seen = _capture(monkeypatch, s)
    p = {"session_id": "S1", "turn_id": "T1", "hook_event_name": "PostToolUse", "tool_name": "apply_patch",
         "tool_use_id": "call_1", "tool_input": {"command": "*** secret/path.py PASSWORD"},
         "tool_response": "TOPSECRET", "cwd": "C:/private", "model": "m"}
    assert s.main(["--client", "codex"], io.StringIO(json.dumps(p))) == 0
    assert len(seen) == 1 and seen[0]["client"] == "codex" and seen[0]["phase"] == "succeeded"
    assert seen[0]["tool"] == "apply_patch" and seen[0]["tool_use_id"] == "call_1" and seen[0]["session_id"] == "S1"
    blob = json.dumps(seen[0])
    for bad in ("secret", "PASSWORD", "TOPSECRET", "private", "turn_id"):
        assert bad not in blob
    assert capsys.readouterr().out == ""
    assert s.main(["--client", "bogus"], io.StringIO(json.dumps(p))) == 0 and len(seen) == 1


def test_cursor_hook_mode_phases_ids_and_content_free(monkeypatch, capsys):
    s = _script()
    seen = _capture(monkeypatch, s)
    base = {"conversation_id": "conv-1", "generation_id": "g", "cursor_version": "2.4.37", "workspace_roots": ["C:/p"],
            "user_email": "a@b.c", "transcript_path": "C:/t.jsonl", "cwd": "C:/private",
            "tool_name": "Shell", "tool_use_id": "tu_1",
            "tool_input": {"command": "git status --short secret-file"}, "tool_output": "TOPSECRET",
            "output": "TOPSECRET", "error_message": "TOPSECRET", "file_path": "C:/secret/x.py", "duration": 12}
    for ev, phase in (("preToolUse", "started"), ("postToolUse", "succeeded"), ("postToolUseFailure", "failed")):
        assert s.main(["--client", "cursor"], io.StringIO(json.dumps({**base, "hook_event_name": ev}))) == 0
        assert seen[-1]["phase"] == phase and seen[-1]["client"] == "cursor"
    r = seen[-1]
    assert r["tool"] == "Shell" and r["tool_use_id"] == "tu_1" and r["session_id"] == "conv-1"
    assert r["client_version"] == "2.4.37" and r["duration_ms"] == 12
    assert set(r) <= {"client", "tool", "phase", "session_id", "tool_use_id", "client_version", "duration_ms",
                      "command_class", "ts_ms"}
    for bad in ("secret", "TOPSECRET", "private", "a@b.c", "workspace"):
        assert bad not in json.dumps(seen)
    # failure refinements
    f = {**base, "hook_event_name": "postToolUseFailure"}
    assert s.from_cursor_hook({**f, "failure_type": "permission_denied"})["phase"] == "denied"
    assert s.from_cursor_hook({**f, "is_interrupt": True, "failure_type": "error"})["phase"] == "interrupted"
    # shell events: tool 'shell', no tool_use_id, command never copied
    sh = s.from_cursor_hook({"hook_event_name": "afterShellExecution", "conversation_id": "c", "command": "rm -rf /secret",
                             "output": "TOPSECRET", "duration": 5, "sandbox": False})
    assert sh["tool"] == "shell" and sh["phase"] == "succeeded" and "tool_use_id" not in sh
    assert "secret" not in json.dumps(sh) and "TOPSECRET" not in json.dumps(sh)
    # non tool events and garbage versions
    assert s.from_cursor_hook({"hook_event_name": "beforeSubmitPrompt", "prompt": "x"}) is None
    assert "client_version" not in s.from_cursor_hook({**base, "hook_event_name": "preToolUse", "cursor_version": "bad version!"})
    out = capsys.readouterr().out
    assert out.count('{"permission":"allow"}') == 1     # only the one preToolUse above


def test_cursor_permission_hooks_always_answer_allow_even_when_nothing_is_sent(monkeypatch, capsys):
    s = _script()
    monkeypatch.setattr(s.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    p = {"hook_event_name": "beforeShellExecution", "command": "ls", "cwd": "/"}
    assert s.main(["--client", "cursor"], io.StringIO(json.dumps(p))) == 0
    assert capsys.readouterr().out.strip() == '{"permission":"allow"}'
    assert s.main(["--client", "cursor"], io.StringIO(json.dumps({**p, "hook_event_name": "afterShellExecution"}))) == 0
    assert capsys.readouterr().out == ""                # post events print nothing


def test_the_script_exits_zero_as_a_process(tmp_path):
    import subprocess
    r = subprocess.run([sys.executable, "-I", str(SCRIPT)], input="{bad", text=True, capture_output=True, timeout=30,
                       env={"CC_DASHBOARD_URL": "http://127.0.0.1:9", "PATH": ""})
    assert r.returncode == 0 and r.stdout == ""


# ---- the SQL ----

@requires_postgres
def test_gap_check_against_postgres():
    psycopg = pytest.importorskip("psycopg")
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_cte") as dsn, psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        old = now - timedelta(hours=2)

        def client_ev(use, at):
            conn.execute("INSERT INTO cc_client_tool_events (event_at, client, tool_use_id, tool, phase) "
                         "VALUES (%s, 'claude_code', %s, 'Bash', 'succeeded')", (at, use))

        def proxy_ev(use, at):
            conn.execute("INSERT INTO cc_tool_decisions (created_at, request_id, tool_use_id, tool, outcome) "
                         "VALUES (%s, gen_random_uuid(), %s, 'Bash', 'approved')", (at, use))

        for use in ("both", "client_only", "fresh"):
            client_ev(use, old if use != "fresh" else now - timedelta(minutes=1))
        client_ev("both", old)               # Pre and Post share an id: counted once
        client_ev("", old)                   # no id: cannot be joined
        for use in ("both", "proxy_only"):
            proxy_ev(use, old + timedelta(seconds=30))
        proxy_ev("fresh", now - timedelta(seconds=30))  # inside the grace window: not judged yet
        out = cte.gap_check(conn, now - timedelta(days=1), now=now)
        assert out["both"]["ids"] == ["both"] and out["both"]["count"] == 1
        assert out["client_only"]["ids"] == ["client_only"]
        assert out["proxy_only"]["ids"] == ["proxy_only"]
        assert out["client_events_without_id"] == 1
        assert cte.store_records(conn, cte.validate(REC)["records"]) == 1
