"""Opt-in capture of plan and todo item text (Task 10 of the agent-planning plan; mirrors the command capture).

Off by default. Stored only with CC_PROXY_STORE_CONTENT on AND the workspace setting `capture_plan_text` on AND an org
floor that allows it (`allow_plan_text_capture`). The titles pass the secret guard before anything is stored, then the
run's privacy mode (Standard redacted, Encrypted ciphertext, Sealed a marker). The setting goes through the
privacy-mode API (manage privilege), with its audit row written first. The plan API returns titles only to a
principal with the `content` permission. The structure rows (counts) never depend on this setting."""
from __future__ import annotations

import json
import uuid

import pytest

from context_compiler import _core, privacy_mode as pm
from context_compiler import plan_text_capture as ptc
from _scratch_pg import requires_postgres, scratch_dsn

KEY = "ab" * 32
SECRET = "sk-live-123456"
TODOS = {"todos": [{"content": f"rotate token {SECRET}", "status": "in_progress", "activeForm": "x"},
                   {"content": "update the docs", "status": "pending", "activeForm": "y"}]}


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
    ptc.set_settings_source(None)
    yield
    pm.set_resolver(None)
    ptc.set_settings_source(None)


def _capture(store_content=True, enabled=None, floor=True, tool="TodoWrite", inp=None):
    from context_compiler import ContextInterceptor
    if enabled is not None:
        ptc.set_settings_source(lambda: (floor, {pm.WS_DEFAULT: enabled}))
    sink = Sink()
    cc = ContextInterceptor(level="O2", agent_id="t", metrics_sink=sink, store_content=store_content)
    span = str(uuid.uuid4())
    ok = cc._capture_plan_text(span, tool, TODOS if inp is None else inp, "")
    return sink, span, ok


def _plans(sink):
    return [c for c in sink.content if c["source_type"] == "plan_text"]


def test_default_off_stores_no_plan_text():
    sink, _, ok = _capture(store_content=True)
    assert _plans(sink) == [] and ok is False


def test_setting_on_without_content_storage_stores_nothing():
    sink, _, ok = _capture(store_content=False, enabled=True)
    assert _plans(sink) == [] and ok is False


def test_on_with_content_storage_stores_the_guarded_titles_never_raw():
    sink, span, ok = _capture(enabled=True)
    (c,) = _plans(sink)
    assert ok is True and c["packet_id"] == span and c["source_name"] == "TodoWrite"  # linked to the snapshot's span
    assert SECRET not in c["original"] and SECRET not in c["compressed"] and "123456" not in c["original"]
    assert "update the docs" in c["original"] and c["protection"] == "redacted" and c["restorable"] is False


def test_the_rust_title_reader_per_tool():
    assert json.loads(_core.plan_titles("TodoWrite", json.dumps(TODOS)))[1] == "update the docs"
    steps = {"plan": [{"step": "one", "status": "pending"}]}
    assert json.loads(_core.plan_titles("update_plan", json.dumps(steps))) == ["one"]
    assert _core.plan_titles("Bash", json.dumps(TODOS)) is None
    assert SECRET not in _core.plan_titles("TodoWrite", json.dumps(TODOS))  # scrubbed before it leaves Rust
    assert _core.plan_titles("TodoWrite", "not json") is None


def test_encrypted_mode_stores_ciphertext(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "encrypted")
    pm.set_resolver(None)
    sink, _, _ = _capture(enabled=True)
    (c,) = _plans(sink)
    assert c["original"].startswith("ccenc1:") and c["protection"] == "encrypted" and "docs" not in c["original"]


def test_sealed_mode_stores_only_the_marker(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "sealed")
    pm.set_resolver(None)
    sink, _, _ = _capture(enabled=True)
    (c,) = _plans(sink)
    assert c["original"].startswith("[SEALED chars=") and "docs" not in c["original"] and c["protection"] == "sealed"


def test_the_org_floor_forbids_capture_at_runtime():
    sink, _, _ = _capture(enabled=True, floor=False)
    assert _plans(sink) == []


def test_a_non_plan_tool_is_never_captured():
    sink, _, _ = _capture(enabled=True, tool="Bash", inp={"command": "ls"})
    assert _plans(sink) == []


def test_an_unreadable_setting_is_off():
    def boom():
        raise RuntimeError("db down")
    ptc.set_settings_source(boom)
    assert ptc.enabled(pm.WS_DEFAULT) is False


def test_a_failing_guard_stores_nothing(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("guard down")
    monkeypatch.setattr(_core, "secret_guard_detect", boom)
    sink, _, ok = _capture(enabled=True)
    assert _plans(sink) == [] and ok is False


def test_the_command_capture_and_the_plan_capture_are_independent_settings(monkeypatch):
    from context_compiler import tool_command_capture as tcc
    tcc.set_settings_source(lambda: (True, {pm.WS_DEFAULT: True}))
    try:
        sink, _, _ = _capture(store_content=True)  # plan text not enabled
        assert _plans(sink) == []
    finally:
        tcc.set_settings_source(None)


# ── API (scratch Postgres) ───────────────────────────────────────────────────────────────────

URL = "/api/privacy-mode"


@pytest.fixture
def world(monkeypatch):
    pytest.importorskip("fastapi")
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_ptc") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield app, dsn, psycopg, server


def _audit(psycopg, dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT action, resource_id FROM cc_audit_log WHERE action LIKE 'plan_text_capture%' "
                         "ORDER BY id").fetchall()


def _flag(psycopg, dsn, scope):
    with psycopg.connect(dsn) as c:
        r = c.execute("SELECT capture_plan_text FROM cc_privacy_settings WHERE scope = %s", (scope,)).fetchone()
        return None if r is None else r[0]


@requires_postgres
def test_default_view_is_off_and_floor_allows(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, *_ = world
    v = remote_client(app).get(URL, headers=auth(make_user(app, Role.ADMIN).token)).json()
    assert v["plan_text_capture"]["floor_allows"] is True
    assert v["plan_text_capture"]["workspaces"].get(pm.WS_DEFAULT, False) is False


@requires_postgres
def test_enabling_by_a_non_admin_is_refused(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    c = remote_client(app)
    for role in (Role.VIEWER, Role.OPERATOR):
        r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True}, headers=auth(make_user(app, role).token))
        assert r.status_code == 403
    assert not _flag(psycopg, dsn, pm.WS_DEFAULT)


@requires_postgres
def test_enabling_and_disabling_write_the_audit_rows_and_apply(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True}, headers=h)
    assert r.status_code == 200 and r.json()["capture_plan_text"] is True
    assert _flag(psycopg, dsn, pm.WS_DEFAULT) is True
    assert c.get(URL, headers=h).json()["plan_text_capture"]["workspaces"][pm.WS_DEFAULT] is True
    assert c.get(URL, headers=h).json()["tool_command_capture"]["workspaces"].get(pm.WS_DEFAULT, False) is False
    assert c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": False}, headers=h).status_code == 200
    assert [a for a, _ in _audit(psycopg, dsn)] == ["plan_text_capture_enable", "plan_text_capture_disable"]


@requires_postgres
def test_a_failed_audit_write_refuses_the_change(world, monkeypatch):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, server = world
    h = auth(make_user(app, Role.ADMIN).token)

    def failing(self, action, *a, **k):
        if str(action).startswith("plan_text_capture"):
            raise RuntimeError("audit down")
        return None
    monkeypatch.setattr(server._DashboardDB, "log_audit", failing)
    r = remote_client(app).put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True}, headers=h)
    assert r.status_code == 503 and not _flag(psycopg, dsn, pm.WS_DEFAULT)


@requires_postgres
def test_the_floor_actions_are_audited_and_below_floor_is_refused(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    assert c.put(URL, json={"scope": "org", "allow_plan_text_capture": False}, headers=h).status_code == 200
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True}, headers=h)
    assert r.status_code == 403 and r.json()["error"] == "below_floor" and not _flag(psycopg, dsn, pm.WS_DEFAULT)
    assert c.put(URL, json={"scope": "org", "allow_plan_text_capture": True}, headers=h).status_code == 200
    assert [a for a, _ in _audit(psycopg, dsn)] == ["plan_text_capture_floor_forbid", "plan_text_capture_refused",
                                                     "plan_text_capture_floor_allow"]
    # one change at a time
    assert c.put(URL, json={"scope": "org", "allow_plan_text_capture": True, "capture_plan_text": True},
                 headers=h).status_code == 400


def _seed_plan(dsn, psycopg, run, span, text=None, protection="redacted"):
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_runs (run_id, title, model, started_at, requests) VALUES (%s, 'm', 'x', NOW(), 1)", (run,))
        c.execute("""INSERT INTO cc_plan_snapshots (run_id, span_id, turn_seq, tool, kind, items, pending, in_progress,
                     completed, other, statuses) VALUES (%s, %s, 1, 'TodoWrite', 'todo', 2, 1, 1, 0, 0, '{1,0}')""",
                  (run, span))
        if text is not None:
            c.execute("""INSERT INTO cc_content (packet_id, source_type, source_name, original_text, compressed_text,
                         original_tokens, compressed_tokens, protection) VALUES (%s, 'plan_text', 'TodoWrite', %s, %s, 0, 0, %s)""",
                      (span, text, text, protection))
        c.commit()


@requires_postgres
def test_the_plan_api_returns_titles_only_with_the_content_privilege(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_plan(dsn, psycopg, run, span, "rotate token [REDACTED_SECRET]\nupdate the docs")
    c = remote_client(app)
    admin = c.get(f"/api/runs/{run}/plan", headers=auth(make_user(app, Role.ADMIN).token)).json()
    snap = admin["snapshots"][0]
    assert snap["titles"] == ["rotate token [REDACTED_SECRET]", "update the docs"] and snap["titles_state"] == "stored"
    assert snap["items"] == 2 and admin["can_view_content"] is True  # the structure is the same for everyone
    role = next(r for r in (Role.VIEWER, Role.OPERATOR) if not Role.has_permission(r, "content"))
    v = c.get(f"/api/runs/{run}/plan", headers=auth(make_user(app, role).token))
    assert v.status_code == 200 and "titles" not in v.json()["snapshots"][0]
    assert v.json()["snapshots"][0]["titles_state"] == "withheld" and "update the docs" not in v.text


@requires_postgres
def test_the_plan_api_never_returns_sealed_or_encrypted_text(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    for text, prot, state in (("[SEALED chars=33 h=0123456789ab]", "sealed", "sealed"),
                              ("ccenc1:abcd", "encrypted", "encrypted"), (None, "redacted", "not_recorded")):
        run, span = str(uuid.uuid4()), str(uuid.uuid4())
        _seed_plan(dsn, psycopg, run, span, text, prot)
        d = remote_client(app).get(f"/api/runs/{run}/plan", headers=h).json()
        s = d["snapshots"][0]
        assert s["titles"] is None and s["titles_state"] == state
        assert "SEALED" not in json.dumps(d) and "ccenc1" not in json.dumps(d)


@requires_postgres
def test_structure_rows_are_written_regardless_of_the_text_setting(world):
    from context_compiler import plan_record
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(dsn) as c:
        assert plan_record.record(c, run, span, 1, "TodoWrite", TODOS) is True  # setting off: the counts are kept
        c.commit()
        assert c.execute("SELECT items FROM cc_plan_snapshots WHERE run_id = %s", (run,)).fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM cc_content WHERE source_type = 'plan_text'").fetchone()[0] == 0


# ── review round: scrub before clip, whole-token titles, scopes, guards ──────────────────────────

@pytest.mark.parametrize("tool,inp,secret", [
    ("TodoWrite", {"todos": [{"content": "use ghp_abcdefghijklmnop123456 to push", "status": "pending"}]}, "ghp_abcdefghij"),
    ("TodoWrite", {"todos": [{"content": "rotate sk-proj-abcdef123456xyz", "status": "pending"}]}, "abcdef123456"),
    ("update_plan", {"plan": [{"step": "export sk-ant-api03-abcdef123456", "status": "pending"}]}, "abcdef123456"),
    ("update_plan", {"plan": [{"step": "login with ghp_abcdefghijklmnop123456", "status": "pending"}]}, "ghp_abcdefghij"),
    ("ExitPlanMode", {"plan": "Plan\n- call the API with sk-live-abcdef123456\n- done"}, "abcdef123456"),
    ("ExitPlanMode", {"plan": "1. set ghp_abcdefghijklmnop123456 in CI\n2. done"}, "ghp_abcdefghij"),
])
def test_whole_token_titles_are_never_stored_raw(tool, inp, secret):
    sink, _, ok = _capture(enabled=True, tool=tool, inp=inp)
    (c,) = _plans(sink)
    assert ok is True and secret not in c["original"] and secret not in c["compressed"], c["original"]
    assert "REDACTED" in c["original"]


def test_a_credential_straddling_the_clip_is_scrubbed_before_the_cut():
    title = "a" * 150 + " sk-" + "z" * 120 + " tail"
    out = json.loads(_core.plan_titles("TodoWrite", json.dumps({"todos": [{"content": title}]})))[0]
    assert "zzzz" not in out and out.endswith("[REDACTED_SECRET] tail"), out[-40:]  # the tail survives the cut
    assert len(out) <= 200


def test_no_telemetry_otel_or_embedded_path_knows_plan_text():
    """Plan text is dashboard-store content only: nothing that exports (OTel, telemetry, the embedded SDK core) may name it."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    files = []
    for pat in ("otel*.py", "telemetry*.py", "embedded*.py"):
        files += list((root / "python" / "context_compiler").glob(pat))
    files += list((root / "crates" / "cc-embed" / "src").rglob("*.rs")) + list((root / "sdk").rglob("*.js"))
    files += list((root / "sdk").rglob("*.py")) + list((root / "sdk").rglob("*.ts"))
    files = [f for f in files if "node_modules" not in f.parts]
    assert files, "the scan found nothing"
    for f in files:
        text = f.read_text(encoding="utf-8", errors="ignore")
        for line in text.splitlines():
            if "plan_text" in line or "plan_titles" in line:  # only a test that the upload REFUSES such a field may name it
                assert "field_not_allowed" in line, f"{f}: {line.strip()[:80]}"


@requires_postgres
def test_scope_rules_and_one_change_per_request(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    h = auth(make_user(app, Role.ADMIN).token)
    c = remote_client(app)
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "allow_plan_text_capture": False}, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "bad_scope"  # the floor is set on the org
    r = c.put(URL, json={"scope": "org", "capture_plan_text": True}, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "bad_scope"  # capture is per workspace
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True, "capture_tool_commands": True}, headers=h)
    assert r.status_code == 400  # one change per request, across both captures
    assert not _flag(psycopg, dsn, pm.WS_DEFAULT)
    r = c.put(URL, json={"scope": pm.WS_DEFAULT, "capture_plan_text": True, "mode": "sealed"}, headers=h)
    assert r.status_code == 400


@requires_postgres
def test_a_non_content_role_gets_no_titles_key_at_all(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_plan(dsn, psycopg, run, span, "update the docs")
    role = next(r for r in (Role.VIEWER, Role.OPERATOR) if not Role.has_permission(r, "content"))
    v = remote_client(app).get(f"/api/runs/{run}/plan", headers=auth(make_user(app, role).token))
    assert v.status_code == 200 and '"titles"' not in v.text and "update the docs" not in v.text
    assert v.json()["can_view_content"] is False


@requires_postgres
def test_the_generic_content_routes_need_the_content_permission(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_plan(dsn, psycopg, run, span, "update the docs")
    role = next(r for r in (Role.VIEWER, Role.OPERATOR) if not Role.has_permission(r, "content"))
    c = remote_client(app)
    assert c.get(f"/api/content/{span}", headers=auth(make_user(app, role).token)).status_code == 403
    comp = c.get("/api/compliance", headers=auth(make_user(app, Role.ADMIN).token))
    assert comp.status_code == 200 and "update the docs" not in comp.text  # metadata rows carry no text


@requires_postgres
def test_shared_mode_a_content_holder_in_one_workspace_gets_no_titles_from_another(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    alien_text, own_text, other_ws_text = "ALIEN-SUBAGENT-TITLE", "own root title", "OTHER-WORKSPACE-TITLE"
    with psycopg.connect(w.dsn) as conn:
        alien = _wsrun(conn, parent=w.fin[0])
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (alien, w.ws_sup))
        for rid, text in ((w.fin[0], own_text), (alien, alien_text), (w.sup[0], other_ws_text)):
            span = str(uuid.uuid4())
            conn.execute("""INSERT INTO cc_plan_snapshots (run_id, span_id, turn_seq, tool, kind, items, pending,
                            in_progress, completed, other, statuses) VALUES (%s, %s, 1, 'TodoWrite', 'todo', 1, 1, 0, 0,
                            0, '{0}')""", (rid, span))
            conn.execute("""INSERT INTO cc_content (packet_id, source_type, source_name, original_text, compressed_text,
                            original_tokens, compressed_tokens, protection) VALUES (%s, 'plan_text', 'TodoWrite', %s, %s,
                            0, 0, 'redacted')""", (span, text, text))
        conn.commit()
    own = _wsget(w, "admin", f"/api/runs/{w.fin[0]}/plan", w.ws_fin)
    assert own.status_code == 200 and own.json()["can_view_content"] is True
    # Fails closed: under the tenant role cc_content is visible only for telemetry packets of runs in scope (rls shape
    # "packet"), and a plan-text row's packet id is a span id, so shared mode shows no titles at all (same as the
    # command capture); the point here is that no other workspace's text can ever appear.
    assert own.json()["snapshots"][0]["titles_state"] == "not_recorded"
    assert alien_text not in own.text and other_ws_text not in own.text and alien not in own.text
    other = _wsget(w, "admin", f"/api/runs/{w.sup[0]}/plan", w.ws_fin)
    assert other.status_code == 404 and other_ws_text not in other.text


def _wsrun(conn, parent=None):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title, model, started_at, requests) "
                 "VALUES (%s, %s, 'm', 'x', NOW(), 1)", (rid, parent))
    return rid


from test_workspace_scope import _get as _wsget, ws_world  # noqa: E402,F401


@requires_postgres
def test_a_tokenized_row_is_never_shown_as_titles(world):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard.auth import Role
    app, dsn, psycopg, _ = world
    run, span = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_plan(dsn, psycopg, run, span, "EMAIL_0123456789ab wants the docs", "tokenized")
    d = remote_client(app).get(f"/api/runs/{run}/plan", headers=auth(make_user(app, Role.ADMIN).token)).json()
    s = d["snapshots"][0]
    assert s["titles"] is None and s["titles_state"] == "withheld"
    assert "EMAIL_0123456789ab" not in json.dumps(d)


def test_a_client_profile_floor_seals_the_plan_text():
    """A client profile's privacy mode (CURRENT_CLIENT_FLOOR, set per request by the proxy) tightens the capture."""
    tok = pm.CURRENT_CLIENT_FLOOR.set("sealed")
    try:
        sink, _, _ = _capture(enabled=True)
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    (c,) = _plans(sink)
    assert c["original"].startswith("[SEALED chars=") and "docs" not in c["original"] and c["protection"] == "sealed"
