"""Stuck agents and tool calls (stuck_alerts.py, detection in cc_analytics::stuck): the periodic check raises once per
episode, updates its age, resolves it on activity / the run's end / the reaper, rate-limits notifications, keeps each
workspace's episodes to itself; the settings route only tightens and is audited. Postgres tests on a scratch DB."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler import stuck_alerts as sa  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _client, _db, dsn  # noqa: E402,F401
from test_workspace_scope import ws_world, _get  # noqa: E402,F401

core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "stuck_evaluate"):
    pytest.skip("core without stuck_evaluate", allow_module_level=True)

#: The thresholds these seeds were written for (the shipped defaults are 15 / 10 / 10, cooldown 30).
ENV: dict = {"CC_STUCK_AGENT_MIN": "10", "CC_STUCK_TOOL_MIN": "5", "CC_STUCK_COOLDOWN_MIN": "10"}


def _run(conn, parent=None, client="claude-code", agent_type="", started_min=60):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, agent_type, started_at, ended_at) "
                 "VALUES (%s, %s, %s, %s, NOW() - make_interval(mins => %s), NOW())",
                 (rid, parent, client, agent_type, started_min))
    return rid


def _usage(conn, rid, ago_min):
    conn.execute("INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id) "
                 "VALUES (NOW() - make_interval(mins => %s), 'claude-opus-5-5', 1, 1, %s, %s)",
                 (ago_min, str(uuid.uuid4()), rid))


def _span(conn, rid, kind, ago_min, name="Bash", open_=True):
    sid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name) VALUES "
                 "(%s, 'h', NOW() - make_interval(mins => %s), CASE WHEN %s THEN NULL ELSE NOW() - make_interval(mins => %s) END, %s, %s, %s)",
                 (sid, ago_min, open_, ago_min, rid, kind, name))
    return sid


def _tick(d, env=None, notify=None, now=None):
    import psycopg
    with psycopg.connect(d) as conn:
        return sa.run_tick(conn, now=now, env=ENV if env is None else env, notify=notify)


def _rows(d, where="TRUE"):
    import psycopg
    with psycopg.connect(d) as conn:
        cur = conn.execute(f"SELECT detector, root_run_id::text, run_id::text, span_id::text, tool, agent_type, severity, "
                           f"resolved_at, resolve_reason, quiet_s, age_s, notify_outcome, workspace_id, dedup_key "
                           f"FROM cc_stuck_alerts WHERE {where} ORDER BY id")
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


@requires_postgres
def test_the_three_detectors_raise_once_and_update(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        agent = _run(conn)
        _span(conn, agent, "run", 30, name="turn")
        _usage(conn, agent, 12)                                  # model replied 12 min ago, then nothing
        tool = _run(conn)
        _span(conn, tool, "run", 30, name="turn")
        _usage(conn, tool, 9)
        child = _run(conn, parent=tool, agent_type="Explore")
        tsid = _span(conn, child, "tool", 8, name="build")         # a sub-agent's tool open 8 min (> 5)
        model = _run(conn)
        _span(conn, model, "run", 30, name="turn")
        _usage(conn, model, 20)
        _span(conn, model, "tool", 14, name="Read", open_=False)   # tool result 14 min ago, no reply since
        busy = _run(conn)
        _span(conn, busy, "run", 30, name="turn")
        _usage(conn, busy, 1)
        conn.commit()
    r = _tick(dsn)
    assert r["raised"] == 3, r
    by = {x["detector"]: x for x in _rows(dsn)}
    assert by["agent"]["root_run_id"] == agent and by["agent"]["severity"] == "warn"
    assert by["tool"]["span_id"] == tsid and by["tool"]["tool"] == "build" and by["tool"]["run_id"] == child
    assert by["tool"]["agent_type"] == "Explore"
    assert by["model"]["root_run_id"] == model and by["model"]["tool"] == "Read"
    assert busy not in {x["root_run_id"] for x in _rows(dsn)}
    r2 = _tick(dsn)
    assert r2["raised"] == 0 and r2["updated"] == 3          # dedup: the same episodes, ages updated
    assert len(_rows(dsn)) == 3


@requires_postgres
def test_resolve_on_activity_end_and_reaper(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        a = _run(conn)
        _span(conn, a, "run", 30, name="turn")
        _usage(conn, a, 12)
        b = _run(conn)
        _span(conn, b, "run", 30, name="turn")
        _usage(conn, b, 12)
        c = _run(conn)
        _span(conn, c, "run", 30, name="turn")
        _usage(conn, c, 12)
        conn.commit()
    assert _tick(dsn)["raised"] == 3
    with psycopg.connect(dsn) as conn:
        _usage(conn, a, 0)                                                         # activity resumes
        conn.execute("UPDATE cc_spans SET end_time = NOW() WHERE run_id = %s", (b,))  # the run ends now
        conn.execute("UPDATE cc_spans SET end_time = start_time WHERE run_id = %s", (c,))  # the reaper back-dates
        conn.commit()
    assert _tick(dsn)["resolved"] == 3
    reason = {x["root_run_id"]: x for x in _rows(dsn)}
    assert reason[a]["resolve_reason"] == "activity" and 600 <= reason[a]["quiet_s"] <= 800
    assert reason[b]["resolve_reason"] == "ended"
    assert reason[c]["resolve_reason"] == "reaped" and reason[c]["quiet_s"] >= 0
    # never the same episode twice: the reaped run is quiet still, but its spans are closed
    assert _tick(dsn)["raised"] == 0


@requires_postgres
def test_reaped_tool_span(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _run(conn)
        _span(conn, r, "run", 30, name="turn")
        sid = _span(conn, r, "tool", 9, name="cargo")
        conn.commit()
    _tick(dsn, now=datetime.now(timezone.utc))
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE cc_spans SET end_time = start_time WHERE span_id = %s", (sid,))
        conn.commit()
    _tick(dsn)
    t = [x for x in _rows(dsn) if x["detector"] == "tool"][0]
    assert t["resolve_reason"] == "reaped"


@requires_postgres
def test_per_tool_override_and_ignore(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _run(conn)
        _span(conn, r, "run", 30, name="turn")
        _span(conn, r, "tool", 8, name="cargo")
        q = _run(conn, client="codex")
        _span(conn, q, "run", 30, name="turn")
        _usage(conn, q, 15)
        conn.commit()
    env = {**ENV, "CC_STUCK_TOOLS": "cargo=20", "CC_STUCK_IGNORE_CLIENTS": "codex"}
    assert _tick(dsn, env=env)["raised"] == 0


@requires_postgres
def test_notifications_are_rate_limited(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for i in range(4):
            r = _run(conn)
            _span(conn, r, "run", 30, name="turn")
            _usage(conn, r, 12 + i)
        conn.commit()
    sent = []
    env = {**ENV, "CC_STUCK_WEBHOOK_URL": "https://example.invalid/hook", "CC_STUCK_NOTIFY_PER_HOUR": "2"}
    _tick(dsn, env=env, notify=lambda r: sent.append(r) or "sent")
    assert len(sent) == 2
    assert sorted(x["notify_outcome"] or "" for x in _rows(dsn)) == ["", "", "sent", "sent"]
    text = sa.notice_text(sent[0])
    assert "no activity" in text and "dead" not in text.lower()
    # no channel configured: notifications stay off
    assert sa.install_config({})["notify"] is False and sa.install_config(env)["notify"] is True


@requires_postgres
def test_a_second_replica_skips_while_the_lock_is_held(dsn):
    import psycopg
    with psycopg.connect(dsn) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(hashtextextended('cc_stuck_check', 0))")
        assert _tick(dsn) == {"skipped": "locked"}
        holder.rollback()


@requires_postgres
def test_route_lists_open_and_resolved_and_settings_audit(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _run(conn)
        _span(conn, r, "run", 30, name="turn")
        _usage(conn, r, 12)
        conn.commit()
    _tick(dsn)
    c = _client(monkeypatch, _db(dsn))
    d = c.get("/api/alerts/stuck").json()
    assert d["count"] == 1 and d["alerts"][0]["root_run_id"] == r and d["alerts"][0]["workspace_id"] == "ws_default"
    assert "cannot tell a finished run" in d["note"] and d["enabled"] is True
    assert c.get("/api/alerts/stuck?state=resolved").json()["count"] == 0
    assert c.get("/api/alerts/stuck?state=bogus").status_code == 422
    assert c.get("/api/alerts/stuck?days=99").status_code == 422
    assert c.get("/api/alerts/stuck?clients=a%01b").status_code == 422
    s = c.get("/api/alerts/stuck/settings").json()
    assert s["effective"]["agent_min"] == 15 and s["limits"]["max"] == 25
    bad = c.put("/api/alerts/stuck/settings", json={"agent_min": 30})
    assert bad.status_code == 422 and bad.json()["errors"]
    assert c.put("/api/alerts/stuck/settings", json={"surprise": 1}).status_code == 422
    ok = c.put("/api/alerts/stuck/settings", json={"agent_min": 7, "tools": {"cargo": 4}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["effective"]["agent_min"] == 7 and ok.json()["updated_by"] == "test"
    with psycopg.connect(dsn) as conn:
        n = conn.execute("SELECT COUNT(*) FROM cc_audit_log WHERE action = 'stuck_settings_change'").fetchone()[0]
    assert n == 1
    # the run ends: the episode is resolved and shows up in the history
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE cc_spans SET end_time = NOW() WHERE run_id = %s", (r,))
        conn.commit()
    _tick(dsn)
    server_cache_buster = c.get("/api/alerts/stuck?state=resolved&days=1").json()
    assert server_cache_buster["count"] == 1 and server_cache_buster["alerts"][0]["resolve_reason"] == "ended"


@requires_postgres
def test_a_viewer_cannot_change_settings_and_overrides_stay_per_workspace(ws_world):  # noqa: F811
    from _dash import auth, remote_client
    w = ws_world
    c = remote_client(w.app)
    h = {**auth(w.users["sup"].token), "X-CC-Workspace": w.ws_sup}
    assert c.get("/api/alerts/stuck/settings", headers=h).status_code == 200
    assert c.put("/api/alerts/stuck/settings", json={"agent_min": 5}, headers=h).status_code == 403
    adm = {**auth(w.users["admin"].token), "X-CC-Workspace": w.ws_fin}
    r = c.put("/api/alerts/stuck/settings", json={"agent_min": 5}, headers=adm)
    assert r.status_code == 200, r.text
    assert r.json()["workspace_id"] == w.ws_fin and r.json()["effective"]["agent_min"] == 5
    other = c.get("/api/alerts/stuck/settings", headers={**auth(w.users["admin"].token), "X-CC-Workspace": w.ws_sup})
    assert other.json()["effective"]["agent_min"] == 15


@requires_postgres
def test_workspace_isolation_and_foreign_children(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_runs SET started_at = NOW() - interval '1 hour'")
        for rid in (w.fin[0], w.sup[1]):  # (the fixture gave fin[1] and sup[0] a usage row just now)
            _span(conn, rid, "run", 30, name="turn")
            _usage(conn, rid, 12)
        # a child of a fin root attributed to ws_sup with a stuck tool: never part of fin's family
        foreign = _run(conn, parent=w.fin[2], agent_type="Explore")
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (foreign, w.ws_sup))
        _span(conn, foreign, "tool", 9, name="secretTool")
        conn.commit()
    _tick(w.dsn)
    rows = _rows(w.dsn)
    assert {(x["root_run_id"], x["workspace_id"]) for x in rows} == {(w.fin[0], w.ws_fin), (w.sup[1], w.ws_sup)}
    assert all(x["tool"] != "secretTool" for x in rows)
    fin = _get(w, "fin", "/api/alerts/stuck", w.ws_fin).json()
    sup = _get(w, "sup", "/api/alerts/stuck", w.ws_sup).json()
    assert [a["root_run_id"] for a in fin["alerts"]] == [w.fin[0]]
    assert [a["root_run_id"] for a in sup["alerts"]] == [w.sup[1]]
    assert _get(w, "sup", "/api/alerts/stuck", w.ws_fin).json().get("alerts", []) == []


def test_install_config_parsing():
    cfg = sa.install_config({"CC_STUCK": "off", "CC_STUCK_AGENT_MIN": "12", "CC_STUCK_TOOLS": "cargo=20,bad",
                             "CC_STUCK_IGNORE_TOOLS": "sleep, wait"})
    assert cfg["enabled"] is False and cfg["agent_min"] == 12 and cfg["tools"] == {"cargo": 20}
    assert cfg["ignore_tools"] == ["sleep", "wait"] and cfg["notify"] is False
    assert sa.interval_s({"CC_STUCK_INTERVAL_S": "1"}) == 15.0 and sa.interval_s({}) == 60.0
    eff = sa.resolve(None, {"CC_STUCK_AGENT_MIN": "99"})["effective"]
    assert eff["agent_min"] == 25  # the reaper cap
    assert sa.resolve({"tool_min": 11}, {})["ok"] is False
    assert json.loads(json.dumps(sa.resolve({"tool_min": 3}, {})))["effective"]["tool_min"] == 3


# ---- review fixes ------------------------------------------------------------------------------------------------

@requires_postgres
def test_a_grandchild_at_work_keeps_its_root_quiet_free(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        root = _run(conn)
        _span(conn, root, "run", 30, name="turn")
        _usage(conn, root, 20)                       # the root itself is quiet for 20 min
        child = _run(conn, parent=root, agent_type="Plan")
        grand = _run(conn, parent=child, agent_type="Explore")
        _usage(conn, grand, 1)                       # but its grandchild called the model a minute ago
        lone = _run(conn)
        child2 = _run(conn, parent=lone)
        grand2 = _run(conn, parent=child2)
        _span(conn, grand2, "run", 30, name="turn")  # only the grandchild has an open span
        _usage(conn, grand2, 12)
        conn.commit()
    _tick(dsn)
    rows = _rows(dsn)
    assert root not in {r["root_run_id"] for r in rows}
    assert [r["root_run_id"] for r in rows] == [lone], "a grandchild's open span makes its ROOT a candidate"


@requires_postgres
def test_missing_attribution_counts_as_ws_default_on_both_sides(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_runs SET started_at = NOW() - interval '1 hour'")
        root = _run(conn)                       # no cc_run_workspaces row: ws_default
        _span(conn, root, "run", 30, name="turn")
        _usage(conn, root, 20)
        same = _run(conn, parent=root)          # no row either: the same workspace, part of the family
        _usage(conn, same, 1)
        conn.commit()
    _tick(w.dsn)
    assert root not in {r["root_run_id"] for r in _rows(w.dsn)}, "the unattributed child's activity counts"
    with psycopg.connect(w.dsn) as conn:
        root2 = _run(conn)                      # ws_default root with a child attributed to ws_fin
        _span(conn, root2, "run", 30, name="turn")
        _usage(conn, root2, 20)
        foreign = _run(conn, parent=root2)
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (foreign, w.ws_fin))
        _usage(conn, foreign, 1)
        conn.commit()
    _tick(w.dsn)
    assert root2 in {r["root_run_id"] for r in _rows(w.dsn)}, "a foreign child's activity never refreshes the root"


@requires_postgres
def test_put_above_the_cap_or_the_install_value_and_install_forbids(dsn, monkeypatch):
    c = _client(monkeypatch, _db(dsn))
    for body in ({"agent_min": 26}, {"agent_min": 16}, {"tool_min": 11}, {"tools": {"cargo": 30}}):
        r = c.put("/api/alerts/stuck/settings", json=body)
        assert r.status_code == 422 and r.json()["error"] == "invalid settings", (body, r.text)
    r = c.put("/api/alerts/stuck/settings", json={"enabled": False, "ignore_tools": ["sleep"]})
    assert r.status_code == 422 and r.json()["error"] == "install_forbids"
    assert set(r.json()["fields"]) == {"enabled", "ignore_tools"}
    monkeypatch.setenv("CC_STUCK_ALLOW_WS_DISABLE", "1")
    r = c.put("/api/alerts/stuck/settings", json={"ignore_tools": ["sleep", "wait"]})
    assert r.status_code == 200, r.text
    d = c.get("/api/alerts/stuck").json()  # local mode is the org-wide view: the suppression is stated, counts only
    assert d["suppressed"] == [{"workspace_id": "ws_default", "ignore_entries": 2, "disabled": False}]
    assert "sleep" not in json.dumps(d["suppressed"])


@requires_postgres
def test_the_list_says_whether_the_check_runs(dsn, monkeypatch):
    import psycopg
    sa.STATUS.update(last_tick_at=None, last_ok_at=None, last_error=None, fail_count=0, available=None)
    with psycopg.connect(dsn) as conn:
        assert sa.run_tick(conn, env=ENV, budget_s=0.0) == {"skipped": "budget"}
    assert sa.STATUS["fail_count"] == 1 and sa.STATUS["last_error"] == "budget"
    c = _client(monkeypatch, _db(dsn))
    d = c.get("/api/alerts/stuck?days=2").json()
    assert d["check"]["last_error"] == "budget" and d["check"]["fail_count"] == 1 and d["available"] is True
    _tick(dsn)
    assert sa.STATUS["last_error"] is None and sa.STATUS["fail_count"] == 0 and sa.STATUS["last_ok_at"]


@requires_postgres
def test_a_failed_send_is_recorded_as_failed_and_not_counted(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        for i in range(3):
            r = _run(conn)
            _span(conn, r, "run", 30, name="turn")
            _usage(conn, r, 12 + i)
        conn.commit()
    env = {**ENV, "CC_STUCK_WEBHOOK_URL": "https://example.invalid/hook", "CC_STUCK_NOTIFY_PER_HOUR": "2"}
    outcomes = iter(["failed", "timeout"])
    _tick(dsn, env=env, notify=lambda r: next(outcomes))
    got = sorted(x["notify_outcome"] or "" for x in _rows(dsn))
    assert got == ["", "failed", "timeout"]
    sent = []
    _tick(dsn, env=env, notify=lambda r: sent.append(r) or "sent")  # within the cooldown: no retry yet, cap unused
    assert sent == []
    with psycopg.connect(dsn) as conn:  # the cooldown has passed: one retry each, then never again
        conn.execute("UPDATE cc_stuck_alerts SET notified_at = notified_at - interval '11 minutes'")
        conn.commit()
    _tick(dsn, env=env, notify=lambda r: sent.append(r) or "sent")
    assert len(sent) == 2
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE cc_stuck_alerts SET notified_at = notified_at - interval '11 minutes', "
                     "notify_outcome = 'failed'")
        conn.commit()
    _tick(dsn, env=env, notify=lambda r: sent.append(r) or "sent")
    assert len(sent) == 2, "at most one retry per episode"


def _receiver(handler_status, delay=0.0, location=None):
    import http.server
    import threading
    import time

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            time.sleep(delay)
            self.send_response(handler_status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/hook"


def test_send_notice_records_the_real_outcome(monkeypatch):
    from context_compiler.outbound_url import pinned_opener
    alert = {"detector": "agent", "severity": "warn", "root_run_id": "a" * 36, "workspace_id": "ws_default", "age_s": 900}
    lo = pinned_opener(follow_redirects=False, loopback_ok=True)
    for status, want in ((200, "sent"), (204, "sent"), (500, "failed"), (302, "failed")):
        srv, url = _receiver(status, location="http://169.254.169.254/" if status == 302 else None)
        try:
            assert sa.send_notice(alert, url, opener=lo) == want, status
        finally:
            srv.shutdown()
    srv, url = _receiver(200, delay=1.5)
    try:
        assert sa.send_notice(alert, url, opener=lo, timeout=0.3) == "timeout"
    finally:
        srv.shutdown()
    assert sa.send_notice(alert, "http://169.254.169.254/latest") == "refused_by_outbound_policy", "metadata, any mode"
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")  # shared mode: no loopback or private target either
    assert sa.send_notice(alert, "http://127.0.0.1:9/hook") == "refused_by_outbound_policy"
    assert sa.send_notice(alert, "http://10.0.0.5/hook") == "refused_by_outbound_policy"
    assert sa.send_notice(alert, "file:///etc/passwd") == "refused_by_outbound_policy"
    assert sa.webhook({"CC_ANOMALY_WEBHOOK_URL": "https://x.example/h"}) == ("", ""), "no fallback channel"
