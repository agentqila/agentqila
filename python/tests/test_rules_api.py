"""Dashboard rules API (Task 8): rules CRUD / validate / describe / catalogue / preview, channels (masked), firings,
the old /api/guard/* endpoints over the rule tables, read-only refusal. A fresh database per test in the throwaway
Postgres (CC_TEST_POSTGRES_DSN); fake credentials are split literals."""
from __future__ import annotations

import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
SECRET = "Y" * 24
HOOK_URL = "https://hooks." "example.com/services/" + SECRET

RULE = {"id": "opus-over-5", "name": "Opus over $5", "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 5},
                         {"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
        "then": [{"action": "warn"}, {"action": "tag", "label": "pricey"}]}


@pytest.fixture
def env(monkeypatch):
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import PostgresSink
    name = "rules_api_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    dsn = POSTGRES_DSN.rsplit("/", 1)[0] + "/" + name
    dbs = []
    cfg = {"rules": [], "channels": {}}
    try:
        PostgresSink(dsn, pool_size=1).close()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        monkeypatch.setattr(server, "_rules_config", lambda: cfg)

        class Env:
            pass
        e = Env()
        e.dsn, e.cfg = dsn, cfg

        def client(read_only=False, auth=True):
            def make(_dsn):
                dbs.append(server._DashboardDB(dsn, read_only=read_only))
                return dbs[-1]
            monkeypatch.setattr(server, "_get_db", make)
            from context_compiler.dashboard.auth import create_token
            c = TestClient(server.create_app(""), raise_server_exceptions=False)
            if auth:
                c.headers["Authorization"] = "Bearer " + create_token("tester", "admin")
            return c
        e.client = client

        def sql(q, params=None, fetch=True):
            with psycopg.connect(dsn) as conn:
                cur = conn.execute(q, params)
                rows = cur.fetchall() if fetch and cur.description else None
                conn.commit()
                return rows
        e.sql = sql
        yield e
    finally:
        for d in dbs:
            d._pool.close()
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _rules(c):
    return {r["id"]: r for r in c.get("/api/rules").json()["rules"]}


def test_crud_round_trip(env):
    c = env.client()
    r = c.post("/api/rules", json=RULE)
    assert r.status_code == 200 and r.json() == {"ok": True, "id": RULE["id"], "version": 1}
    got = _rules(c)[RULE["id"]]
    assert got["source"] == "db" and got["version"] == 1 and got["updated_by"] == "tester" and got["active"]
    assert got["description"] and got["builtin"] is False and got["errors"] == []
    assert (got["fired_7d"], got["would_fire_7d"], got["last_fired_at"]) == (0, 0, None)
    # what GET returns can be posted back as is (the dashboard's own fields are stripped)
    r = c.post("/api/rules", json={**got, "name": "renamed"})
    assert r.json()["version"] == 2
    stored = env.sql("SELECT rule, version, updated_by FROM cc_rules WHERE id = %s", (RULE["id"],))[0]
    assert stored[0]["name"] == "renamed" and stored[0]["version"] == 2 and stored[1:] == (2, "tester")
    assert "fired_7d" not in stored[0] and "description" not in stored[0]
    assert c.delete(f"/api/rules/{RULE['id']}").json() == {"ok": True, "id": RULE["id"]}
    assert RULE["id"] not in _rules(c)
    assert c.delete(f"/api/rules/{RULE['id']}").status_code == 404
    # every built-in is listed; a default block has no level set
    rules = _rules(c)
    assert len([i for i in rules if i.startswith("builtin.")]) == 24  # 15 guard + 9 moderation
    assert rules["builtin.session_usd.block"]["level_set"] is False and rules["builtin.session_usd"]["level_set"]
    assert rules["builtin.session_usd"]["source"] == "default"


def test_invalid_rules_are_400_with_field_errors(env):
    c = env.client()
    r = c.post("/api/rules", json={**RULE, "when": {"metric": "session.bogus", "op": ">", "value": 1}})
    assert r.status_code == 400 and r.json()["error"] == "invalid rule"
    assert any(e["field"] == "when.metric" for e in r.json()["errors"])
    r = c.post("/api/rules", json={**RULE, "thn": []})
    assert r.status_code == 400 and r.json()["errors"]
    r = c.post("/api/rules", json={**RULE, "id": "builtin.mine"})
    assert r.status_code == 400 and r.json()["errors"][0]["field"] == "id"
    r = c.post("/api/rules", json={**RULE, "id": "x", "then": [{"action": "delay", "seconds": 61}]})
    assert r.status_code == 400 and r.json()["errors"][0]["field"] == "then[0].seconds"
    assert c.post("/api/rules", json=[RULE]).status_code == 400
    assert env.sql("SELECT COUNT(*) FROM cc_rules")[0][0] == 0
    # validate / describe / catalogue
    v = c.post("/api/rules/validate", json=[RULE, {**RULE, "id": "b", "on": "nope"}]).json()
    assert v["ok"] is False and {e["rule_id"] for e in v["errors"]} == {"b"}
    assert c.post("/api/rules/validate", json=RULE).json() == {"ok": True, "errors": [], "count": 1}
    assert "5" in c.post("/api/rules/describe", json=RULE).json()["description"]
    v = c.post("/api/rules/repeat-view", json={"rule": {**RULE, "repeat": "per_turn"}, "value": 1}).json()
    assert v["repeat"] == {"mode": "per_turn"} and v["applies"] in (True, False)
    assert c.post("/api/rules/repeat-view", json={"rule": {"id": 1}, "value": 1}).status_code == 400
    assert c.post("/api/rules/describe", json={"id": "x"}).status_code == 400
    cat = c.get("/api/rules/catalogue").json()
    delay = next(a for a in cat["actions"] if a["name"] == "delay")
    assert delay["params"][0]["min"] == 1 and delay["params"][0]["max"] == 60 and cat["metrics"]
    tpls = c.get("/api/rules/templates").json()
    assert len(tpls) == 8 and {t["id"] for t in tpls} >= {"session-spend-warn", "cache-loss-tag"}
    assert all(c.post("/api/rules/validate", json=t["rule"]).json()["ok"] for t in tpls)


def test_builtins_edit_canonical_never_delete_reset_restores(env):
    c = env.client()
    b = _rules(c)["builtin.session_usd"]
    edited = {**b, "name": "My session cap", "mode": "shadow", "when": {**b["when"], "value": 7}}
    assert c.post("/api/rules", json=edited).status_code == 200
    got = _rules(c)["builtin.session_usd"]
    assert got["source"] == "db" and got["when"]["value"] == 7 and got["mode"] == "shadow"
    assert c.post("/api/rules", json={**edited, "cooldown_s": 5}).status_code == 400  # not the canonical shape
    r = c.delete("/api/rules/builtin.session_usd")
    assert r.status_code == 400 and "cannot be deleted" in r.json()["error"]
    assert c.post("/api/rules/builtin.session_usd/reset").json() == {"ok": True, "id": "builtin.session_usd"}
    got = _rules(c)["builtin.session_usd"]
    assert got["source"] == "default" and got["when"]["value"] == 20.0 and got.get("mode", "enforce") == "enforce"
    assert c.post(f"/api/rules/{RULE['id']}/reset").status_code == 400
    assert c.post("/api/rules/builtin.nope/reset").status_code == 400


def test_old_settings_writes_merge_into_the_builtin_rules(env):
    c = env.client()
    # a setting stored before any rule write is migrated first, not lost
    env.sql("INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES ('loop', 4, NULL, TRUE)", fetch=False)
    b = _rules(c)["builtin.session_usd"]
    assert c.post("/api/rules", json={**b, "name": "Mine", "mode": "shadow"}).status_code == 200
    blk = _rules(c)["builtin.session_turns.block"]
    assert c.post("/api/rules", json={**blk, "enabled": False, "when": {**blk["when"], "value": 500}}).status_code == 200
    assert c.put("/api/guard/settings/session_usd", json={"warn": 9, "block": 30, "enabled": True}).status_code == 200
    assert c.put("/api/guard/settings/session_turns", json={"warn": 150, "block": None, "enabled": True}).json() == {
        "ok": True, "scope": "session_turns"}
    rules = _rules(c)
    assert rules["builtin.session_usd"]["name"] == "Mine" and rules["builtin.session_usd"]["mode"] == "shadow"
    assert rules["builtin.session_usd"]["when"]["value"] == 9 and rules["builtin.session_usd.block"]["when"]["value"] == 30
    # the block rule disabled on its own keeps its level and stays off
    assert rules["builtin.session_turns.block"]["enabled"] is False
    assert rules["builtin.session_turns.block"]["when"]["value"] == 500
    s = {x["scope"]: x for x in c.get("/api/guard/settings").json()["settings"]}
    assert (s["session_usd"]["warn"], s["session_usd"]["block"], s["session_usd"]["custom"]) == (9.0, 30.0, True)
    assert (s["session_turns"]["warn"], s["session_turns"]["block"]) == (150.0, None)
    assert (s["loop"]["warn"], s["loop"]["custom"]) == (4.0, True)
    assert rules["builtin.session_usd"]["updated_by"] == "tester"
    # reset: defaults, and the migrated cc_guard_settings row cannot come back
    assert c.delete("/api/guard/settings/loop").status_code == 200
    assert env.sql("SELECT COUNT(*) FROM cc_guard_settings WHERE scope = 'loop'")[0][0] == 0
    assert {x["scope"]: x for x in c.get("/api/guard/settings").json()["settings"]}["loop"]["warn"] == 3.0


def test_read_only_refuses_every_write(env):
    c0 = env.client()
    assert c0.post("/api/rules", json=RULE).status_code == 200
    c = env.client(read_only=True)
    for r in (c.post("/api/rules", json=RULE), c.post("/api/rules", content=b"x",
                                                      headers={"Content-Type": "application/json"}),
              c.delete(f"/api/rules/{RULE['id']}"), c.post("/api/rules/builtin.loop/reset"),
              c.post("/api/rules/channels", json={"id": "a", "kind": "desktop"}),
              c.delete("/api/rules/channels/a"), c.post("/api/rules/channels/a/test"),
              c.put("/api/guard/settings/loop", json={"warn": 4})):
        assert r.status_code == 403 and r.json() == {"error": "dashboard is read-only"}
    assert c.get("/api/rules").json()["read_only"] is True and RULE["id"] in _rules(c)
    assert c.get("/api/rules/channels").status_code == 200 and c.get("/api/rules/catalogue").status_code == 200
    assert c.get("/api/rules/templates").status_code == 200
    assert env.sql("SELECT version FROM cc_rules WHERE id = %s", (RULE["id"],))[0][0] == 1
    assert env.client(auth=False).get("/api/rules").status_code == 401


class _Hook:
    def __init__(self):
        self.got = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.got.append((dict(self.headers), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook/" + SECRET
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_channels_are_masked_and_keep_their_secrets(env):
    c = env.client()
    tok = "Bearer " + "t" * 30
    r = c.post("/api/rules/channels", json={"id": "ops", "kind": "webhook",
                                             "config": {"url": HOOK_URL, "format": "slack",
                                                        "headers": {"Authorization": tok}}})
    assert r.status_code == 200 and SECRET not in r.text and tok not in r.text
    assert r.json()["channel"]["config"] == {"url": "https://hooks.example.com/…", "format": "slack",
                                              "headers": ["Authorization"]}
    listed = c.get("/api/rules/channels")
    assert SECRET not in listed.text and tok not in listed.text
    assert listed.json()["channels"][0]["source"] == "db"
    # an update without the URL (or with the masked one) and with the header's value null keeps both
    for cfg in ({"format": "json"}, {"url": "https://hooks.example.com/…", "headers": {"Authorization": None}}):
        assert c.post("/api/rules/channels", json={"id": "ops", "kind": "webhook", "config": cfg}).status_code == 200
    stored = env.sql("SELECT config FROM cc_rule_channels WHERE id = 'ops'")[0][0]
    assert stored["url"] == HOOK_URL and stored["headers"] == {"Authorization": tok} and stored["format"] == "json"
    for bad in ({"id": "x y", "kind": "desktop"}, {"id": "a", "kind": "email"},
                {"id": "w", "kind": "webhook", "config": {"url": "ftp://x"}},
                {"id": "w", "kind": "webhook", "config": {"url": HOOK_URL, "format": "xml"}},
                {"id": "a", "kind": "desktop", "other": 1}):
        r = c.post("/api/rules/channels", json=bad)
        assert r.status_code == 400 and SECRET not in r.text, bad
    # config channels are listed too (masked); the database wins on the same id
    env.cfg["channels"] = {"cfg": {"id": "cfg", "kind": "webhook", "config": {"url": HOOK_URL, "format": "json",
                                                                              "headers": {}}}}
    ids = {ch["id"]: ch for ch in c.get("/api/rules/channels").json()["channels"]}
    assert ids["cfg"]["source"] == "config" and SECRET not in json.dumps(ids)
    # send test
    hook = _Hook()
    try:
        assert c.post("/api/rules/channels", json={"id": "live", "kind": "webhook",
                                                    "config": {"url": hook.url}}).status_code == 200
        r = c.post("/api/rules/channels/live/test")
        assert r.json() == {"ok": True, "id": "live", "outcome": "done"} and "test message" in hook.got[0][1]["text"]
    finally:
        hook.server.shutdown()
        hook.server.server_close()
    assert c.post("/api/rules/channels", json={"id": "sl", "kind": "statusline"}).status_code == 200
    assert c.post("/api/rules/channels/sl/test").status_code == 400
    assert c.post("/api/rules/channels/none/test").status_code == 404
    assert c.delete("/api/rules/channels/ops").json() == {"ok": True, "id": "ops"}
    assert c.delete("/api/rules/channels/ops").status_code == 404


def _firing(env, rule, run, root, actions, mode="enforce", outcome="done", ago="1 hour"):
    env.sql("""INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, request_id, trigger, mode,
               matched, actions, outcome) VALUES (NOW() - %s::interval, %s, %s, %s, 'q1', 'before_request', %s,
               '{"session.cost_usd": 6.5}', %s::jsonb, %s)""",
            (ago, rule, run, root, mode, json.dumps(actions), outcome), fetch=False)


def test_firings_filtered_by_rule_and_run_and_counted_per_rule(env):
    c = env.client()
    assert c.post("/api/rules", json=RULE).status_code == 200
    root, child, other = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    done = [{"action": "warn", "outcome": "done"}]
    _firing(env, RULE["id"], child, root, done, ago="3 hours")
    _firing(env, RULE["id"], root, root, [{"action": "block", "outcome": "applied"}], outcome="applied", ago="2 hours")
    _firing(env, RULE["id"], other, other, [{"action": "warn", "outcome": "shadow"}], mode="shadow", outcome="shadow")
    _firing(env, RULE["id"], root, root, done, ago="10 days")
    _firing(env, "builtin.loop", child, root, done, ago="30 minutes")
    f = c.get("/api/rules/firings").json()["firings"]
    assert len(f) == 5 and f[0]["rule_id"] == "builtin.loop" and f[0]["actions"][0]["outcome"] == "done"
    assert f[1]["rule_name"] == RULE["name"] and f[1]["matched"] == {"session.cost_usd": 6.5}
    assert len(c.get(f"/api/rules/firings?rule={RULE['id']}").json()["firings"]) == 4
    assert len(c.get(f"/api/rules/firings?run={root}").json()["firings"]) == 4  # run or root run
    assert len(c.get(f"/api/rules/firings?run={child}").json()["firings"]) == 2
    assert len(c.get(f"/api/rules/firings?run={root}&rule=builtin.loop&limit=1").json()["firings"]) == 1
    assert c.get("/api/rules/firings?run=nope").status_code == 400
    assert c.get("/api/rules/firings?limit=501").status_code == 422
    got = _rules(c)[RULE["id"]]
    assert (got["fired_7d"], got["would_fire_7d"]) == (1, 1) and got["last_fired_at"]  # applied and 10 days ago: no
    # throttles that took effect count as fired (engine acted()); overridden / skipped / failed do not
    for oc in ("wait 1200 ms", "queued", "over: warn", "overridden", "skipped: mid-loop", "failed: HTTP 500"):
        _firing(env, "throttle-1", root, root, [{"action": "delay", "seconds": 1, "outcome": oc}], ago="5 minutes")
    env.sql("""INSERT INTO cc_rules (id, rule) VALUES ('throttle-1', '{"id": "throttle-1", "on": "before_request",
               "when": {"metric": "session.turns", "op": ">", "value": 1}, "then": [{"action": "delay",
               "seconds": 1}]}')""", fetch=False)
    t = _rules(c)["throttle-1"]
    assert t["fired_7d"] == 3 and t["last_fired_at"]


def test_old_events_come_from_firings_with_older_history(env):
    c = env.client()
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    env.sql("INSERT INTO cc_runs (run_id, cost_usd, turns) VALUES (%s, 3, 4)", (root,), fetch=False)
    env.sql("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, cost_usd) VALUES (%s, %s, 't', 1)",
            (child, root), fetch=False)
    env.sql("""INSERT INTO cc_guard_events (created_at, run_id, root_run_id, kind, action, message, usd) VALUES
               (NOW() - interval '3 hours', %s, %s, 'loop', 'warn', 'history', 0),
               (NOW() - interval '30 minutes', %s, %s, 'session_usd', 'warn', 'duplicate of a firing', 3)""",
            (child, root, root, root), fetch=False)
    _firing(env, "builtin.session_usd", root, root,
            [{"action": "warn", "outcome": "done", "text": "AgentQila guard: spend", "usd": 3.25}])
    _firing(env, "builtin.stopped", root, root, [{"action": "block", "outcome": "done", "text": "stopped"}],
            ago="50 minutes")
    _firing(env, "builtin.loop.block", child, root, [{"action": "block", "outcome": "applied"}], outcome="applied",
            ago="40 minutes")
    _firing(env, "x", root, root, [{"action": "warn", "outcome": "shadow"}], mode="shadow", ago="20 minutes")
    _firing(env, "throttle", root, root, [{"action": "rate_limit", "per_min": 1, "outcome": "over: block"}],
            ago="10 minutes")
    ev = c.get(f"/api/guard/events?run={root}").json()["events"]
    assert [(e["kind"], e["action"], e["message"]) for e in ev] == [
        ("throttle", "block", ""), ("stopped", "block", "stopped"),
        ("session_usd", "warn", "AgentQila guard: spend"), ("loop", "warn", "history")]
    assert ev[2]["usd"] == 3.25 and ev[2]["request_id"] == "q1" and ev[3]["request_id"] is None
    assert set(ev[0]) == {"created_at", "run_id", "root_run_id", "request_id", "kind", "action", "message", "usd"}
    s = c.get("/api/guard/summary?days=1").json()
    assert (s["warnings"], s["blocks"]) == (2, 2)
    g = c.get(f"/api/runs/{child}/guard").json()
    assert (g["warnings"], g["blocks"]) == (2, 2) and len(g["events"]) == 4 and set(g["events"][0]) == {
        "created_at", "run_id", "kind", "action", "message", "usd"}
    runs = {r["run_id"]: r for r in c.get("/api/runs").json()["runs"]}
    assert (runs[root]["guard_warnings"], runs[root]["guard_blocks"]) == (2, 2)


def test_preview_counts_on_seeded_data(env):
    c = env.client()
    root = str(uuid.uuid4())
    env.sql("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES "
            "(%s, 'big session', 'claude_code', NOW() - interval '2 hours', NOW())", (root,), fetch=False)
    for i in range(4):
        env.sql("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, run_id, turn_seq, request_bytes_sent)
                   VALUES (NOW() - %s::interval, 'a', 'claude-opus-5-5', 10, 50, 20000000, 0, %s, %s, 400000)""",
                (f"{90 - i} minutes", root, i + 1), fetch=False)
    rule = {**RULE, "when": {"metric": "session.cost_usd", "op": ">", "value": 1}}
    r = c.post("/api/rules/preview", json=rule)
    d = r.json()
    assert r.status_code == 200 and d["would_fire_count"] == 3 and d["sessions"] == 1 and d["cached"] is False
    assert d["samples"] == [{"root_run_id": root, "title": "big session", "count": 3,
                             "first_at": d["samples"][0]["first_at"]}]
    assert d["truncated"] is False and d["runs_replayed"] == 1 and d["window_days"] == 7
    assert c.post("/api/rules/preview", json=rule).json()["cached"] is True
    never = {**rule, "id": "never", "when": {"metric": "session.cost_usd", "op": ">", "value": 1e9}}
    assert c.post("/api/rules/preview", json=never).json()["would_fire_count"] == 0  # built-ins are off
    bad = c.post("/api/rules/preview", json={**rule, "on": "sometimes"})
    assert bad.status_code == 400 and bad.json()["errors"]
    # read-only dashboards may preview (it writes nothing)
    assert env.client(read_only=True).post("/api/rules/preview", json=rule).status_code == 200


def test_a_busy_preview_is_an_immediate_503_with_a_retry_hint(env, monkeypatch):
    from context_compiler import rule_replay
    c = env.client()

    def busy(rule):
        raise rule_replay.PreviewBusy("busy")
    monkeypatch.setattr(c.app.state.rule_previews, "run", busy)
    r = c.post("/api/rules/preview", json=RULE)
    assert r.status_code == 503 and r.headers["Retry-After"] == str(rule_replay.RETRY_AFTER_S)
    assert r.json()["retry_after_s"] == rule_replay.RETRY_AFTER_S

    def slow(rule):
        raise rule_replay.PreviewTimeout("t")
    monkeypatch.setattr(c.app.state.rule_previews, "run", slow)
    r = c.post("/api/rules/preview", json=RULE)
    assert r.status_code == 503 and "time budget" in r.json()["error"]


def test_builtin_kind_names_are_refused_as_rule_ids(env):
    c = env.client()
    for rid in ("loop", "stopped", "session_usd"):
        r = c.post("/api/rules", json={**RULE, "id": rid})
        assert r.status_code == 400 and r.json()["errors"][0]["field"] == "id", rid
