"""Evaluation judging switch: the Rust-gated settings routes, audit first, the summary figures, the scheduler's decision,
the one-call judge test (against a fake HTTP server: no real provider is ever called) and the clarity judge health."""
import copy
import datetime as dt
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import eval_agentic as EA  # noqa: E402
from context_compiler import eval_judging as EJ  # noqa: E402
from context_compiler import instance_settings as IS  # noqa: E402
from context_compiler.eval_judge_scheduler import JudgeScheduler  # noqa: E402

WS = "ws_default"
SEALED = ("Sealed privacy mode never sends content to a judge, so content judging is not allowed.")
NO_STORE = "Content storage is off for this scope, so there is nothing to judge. Turn on content storage first."


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Conn:
    """The statements eval_judging.py runs against cc_eval_judging_settings and cc_eval_runs."""

    def __init__(self, store, spend=0.0):
        self.store, self.spend = store, spend

    def execute(self, sql, params=()):
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT SETTINGS, STATE"):
            r = self.store.get(params[0])
            return Cur([(r["settings"], r["state"], dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc), r["by"])] if r else [])
        if head.startswith("SELECT WORKSPACE_ID FROM CC_EVAL_JUDGING_SETTINGS"):
            return Cur([(k,) for k, v in self.store.items() if v["settings"].get("evaluation_judging") == "content"])
        if head.startswith("SELECT COALESCE(SUM(SPEND_USD)"):
            return Cur([(self.spend,)])
        if head.startswith("INSERT INTO CC_EVAL_JUDGING_SETTINGS"):
            row = self.store.setdefault(params[0], {"settings": {}, "state": {}, "by": "system"})
            if "UPDATED_BY" in head:
                row["settings"], row["by"] = json.loads(params[1]), params[2]
            else:
                row["state"] = json.loads(params[1])
            return Cur([])
        raise AssertionError(head)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeDB:
    read_only = False

    def __init__(self):
        self.store, self.audit, self.audit_fails = {}, [], False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):
        raise RuntimeError("not used")

    def log_audit(self, **kw):
        if self.audit_fails:
            raise RuntimeError("down")
        self.audit.append(kw)

    def protection_rows(self, ws):
        return None, {"privacy_mode": self.mode, "content_storage": self.storage, "debug_logs": None, "updated_at": None, "updated_by": None}

    mode, storage = None, None

    def eval_judging_view(self, ws, mode, store, ceiling, can_edit):
        return EJ.view(Conn(self.store), ws, environ=__import__("os").environ, ceiling=ceiling, privacy_mode=mode, store_content=store, can_edit=can_edit)

    def eval_judging_values(self, ws, ceiling):
        return EJ.values_of(EJ.resolve(EJ.load_row(Conn(self.store), ws)["settings"], __import__("os").environ, ceiling))

    def eval_judging_save(self, ws, changes, actor, mode, store, ceiling, dry_run=False):
        before = copy.deepcopy(self.store)
        try:
            return EJ.save(Conn(self.store), ws, changes, actor, environ=__import__("os").environ, ceiling=ceiling, privacy_mode=mode, store_content=store)
        finally:
            if dry_run:
                self.store = before


ENV_NAMES = ("CC_EVAL_JUDGING", "CC_EVAL_JUDGE_PROVIDER", "CC_EVAL_JUDGE_MODEL", "CC_EVAL_JUDGE_KEY_ENV", "CC_EVAL_JUDGING_CEILING",
             "ANTHROPIC_API_KEY", "CC_EVAL_PROD_DAY_CAP_USD", "CC_EVAL_SAMPLE_RATE")


@pytest.fixture
def env(monkeypatch):
    for n in ENV_NAMES:
        monkeypatch.delenv(n, raising=False)
    yield monkeypatch
    IS.set_snapshot({})
    EJ._last_test.clear()


def client(monkeypatch, *, role="admin", mode="standard", storage="on", known=True):
    import os
    import secrets
    from pathlib import Path

    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import UserStore, create_token
    user = "test"
    if role != "admin":
        user = f"{role}-ej"
        store = UserStore(Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
        if store.get_user(user) is None:
            store.create_user(user, secrets.token_urlsafe(18), role)
    db = FakeDB()
    db.mode, db.storage = None, None
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": known, "recording": {"store_content": storage == "on", "debug_log": False}})
    monkeypatch.setenv("CC_PRIVACY_MODE", mode)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token(user, role)
    c.db = db
    return c


def changes(c, action="evaluation_judging_change"):
    return [a for a in c.db.audit if a["action"] == action]


def put(c, **values):
    return c.put("/api/settings/evaluation", json={"values": values})


# ---- the switch: defaults, gates with exact reasons, audit first ------------------------------------------------------

def test_default_is_metadata_and_safe(env):
    c = client(env)
    d = c.get("/api/settings/evaluation").json()
    assert (d["wanted"], d["effective"], d["downgraded_because"]) == ("metadata", "metadata", [])
    items = {i["name"]: i for i in d["items"]}
    assert (items["sample_rate"]["value"], items["daily_cap_usd"]["value"], items["judge_model"]["value"]) == ("2", "1.00", "claude-haiku-5-5")
    assert d["price"] == {"known": True, "in_per_mtok": 0.1, "out_per_mtok": 0.5}
    assert d["key"] == {"env": "ANTHROPIC_API_KEY", "state": "not set"}
    assert d["spend"]["cap_usd"] == 1.0 and d["last_run"] is None


@pytest.mark.parametrize("kw,reason", [({"mode": "sealed"}, SEALED), ({"storage": "off"}, NO_STORE)])
def test_content_refused_with_the_exact_reason_and_nothing_written(env, kw, reason):
    env.setenv("ANTHROPIC_API_KEY", "test-value")
    c = client(env, **kw)
    r = put(c, evaluation_judging="content")
    assert r.status_code == 422 and r.json()["error"] == "content_not_allowed"
    assert r.json()["errors"] == [reason]
    assert c.db.store == {} and changes(c) == []


def test_content_refused_for_unknown_price_and_missing_key(env):
    c = client(env)
    r = put(c, evaluation_judging="content", judge_model="claude-mystery")
    assert r.status_code == 422
    errs = r.json()["errors"]
    assert any("price per million tokens" in e for e in errs)
    assert "The environment variable ANTHROPIC_API_KEY is not set on the dashboard host, so the judge has no key." in errs
    assert c.db.store == {}


def test_content_allowed_when_every_gate_holds_and_audited_first(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-ant-SECRETVALUE")
    c = client(env)
    r = put(c, evaluation_judging="content", sample_rate="3", daily_cap_usd="2.5", metrics="plan_adherence,answer_relevancy")
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["wanted"], d["effective"], d["key"]["state"]) == ("content", "content", "set")
    assert "SECRETVALUE" not in r.text  # the key is never shown
    assert len(changes(c)) == 1 and '"content"' in changes(c)[0]["detail"]
    assert c.db.store[WS]["settings"]["sample_rate"] == "3"


def test_audit_failure_means_not_applied(env):
    env.setenv("ANTHROPIC_API_KEY", "x")
    c = client(env)
    c.db.audit_fails = True
    r = put(c, evaluation_judging="content")
    assert r.status_code == 503 and c.db.store == {}


def test_invalid_values_and_a_key_pasted_as_a_name_are_refused(env):
    c = client(env)
    for body in ({"sample_rate": "11"}, {"daily_cap_usd": "26"}, {"metrics": "nope"}, {"judge_provider": "x"},
                 {"judge_key_env": "sk-ant-api03-abcdef"}, {"CC_SECRET_KEY": "x"}, {"judge_key_env": "CC_SECRET_KEY"},
                 {"judge_key_env": "CC_METRICS_DSN"}, {"judge_key_env": "OPENAI_API_KEY"}):
        r = put(c, **body)
        assert r.status_code == 422 and c.db.store == {}, body


def test_a_viewer_cannot_change_it(env):
    c = client(env, role="viewer")
    assert put(c, sample_rate="1").status_code == 403


def test_env_lock_and_org_ceiling(env):
    env.setenv("CC_EVAL_JUDGING", "off")
    c = client(env)
    r = put(c, evaluation_judging="metadata")
    assert r.status_code == 422 and "environment variable CC_EVAL_JUDGING" in r.json()["errors"][0]
    d = c.get("/api/settings/evaluation").json()
    mode = {i["name"]: i for i in d["items"]}["evaluation_judging"]
    assert (mode["value"], mode["source"], mode["locked"]) == ("off", "env var", True)
    env.delenv("CC_EVAL_JUDGING")
    env.setenv("ANTHROPIC_API_KEY", "x")
    IS.set_snapshot({"CC_EVAL_JUDGING_CEILING": "metadata"})
    r = put(c, evaluation_judging="content")
    assert r.status_code == 422 and "organisation ceiling is 'metadata'" in r.json()["errors"][0]


def test_stored_content_falls_back_to_metadata_when_the_scope_turns_sealed(env):
    env.setenv("ANTHROPIC_API_KEY", "x")
    c = client(env)
    assert put(c, evaluation_judging="content").status_code == 200
    env.setenv("CC_PRIVACY_MODE", "sealed")
    d = c.get("/api/settings/evaluation").json()
    assert (d["wanted"], d["effective"]) == ("content", "metadata")
    assert d["downgraded_because"] == [SEALED]


def test_test_judge_route_audits_first_and_needs_config(env, monkeypatch):
    monkeypatch.setattr(EJ, "run_judge_test", lambda values, environ: {"ok": True, "latency_ms": 5})
    c = client(env)
    assert c.post("/api/eval/judge/test").json() == {"ok": True, "latency_ms": 5}
    assert len(changes(c, "evaluation_judge_test")) == 1
    assert client(env, role="viewer").post("/api/eval/judge/test").status_code == 403


# ---- the one-call judge test against a fake provider --------------------------------------------------------------------

class _Fake(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _Fake.seen.append((self.path, dict(self.headers), body))
        out = json.dumps({"content": [{"type": "text", "text": "{\"score\": 3, \"reason\": \"ok\"}"}],
                          "usage": {"input_tokens": 1000, "output_tokens": 10}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def fake_provider():
    _Fake.seen = []
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_run_judge_test_makes_one_tiny_capped_call_and_reports_cost(env, fake_provider):
    values = EJ.values_of(EJ.resolve({"judge_base_url": fake_provider}, {}, "content"))
    out = EJ.run_judge_test(values, {"ANTHROPIC_API_KEY": "test-value"})
    assert out["ok"] is True and (out["tokens_in"], out["tokens_out"]) == (1000, 10)
    assert out["cost_usd"] == pytest.approx(1000 * 0.10 / 1e6 + 10 * 0.50 / 1e6)
    assert len(_Fake.seen) == 1
    path, headers, body = _Fake.seen[0]
    assert path == "/v1/messages" and body["max_tokens"] == EJ.MAX_TEST_TOKENS and body["model"] == "claude-haiku-5-5"
    assert {k.lower(): v for k, v in headers.items()}.get("x-api-key") == "test-value" and "ping" in body["messages"][0]["content"]
    assert EJ.run_judge_test(values, {"ANTHROPIC_API_KEY": "test-value"}) == {"ok": False, "error": "wait_a_few_seconds"}
    assert len(_Fake.seen) == 1


def test_run_judge_test_refuses_without_price_or_key(env):
    values = EJ.values_of(EJ.resolve({"judge_model": "claude-mystery"}, {}, "content"))
    assert EJ.run_judge_test(values, {"ANTHROPIC_API_KEY": "x"})["error"] == "judge_prices_required"
    EJ._last_test.clear()
    values = EJ.values_of(EJ.resolve({}, {}, "content"))
    assert "ANTHROPIC_API_KEY" in EJ.run_judge_test(values, {})["error"]


# ---- the scheduler's decision -------------------------------------------------------------------------------------------

class SchedDB:
    read_only = False
    _pool = object()

    def __init__(self, store):
        self.store = store

    def _system_connection(self):
        import contextlib

        @contextlib.contextmanager
        def cm():
            yield Conn(self.store)
        return cm()


def scheduler(store, *, mode="standard", content=True, environ=None, calls=None):
    sampler = lambda reader, st, **kw: (calls.append(kw) or {"status": "complete", "judged": 2, "selected": 2, "candidates": 9, "spend_usd": 0.01})  # noqa: E731
    return JudgeScheduler(lambda: SchedDB(store), lambda ws: (mode, content), lambda: "content", environ=environ if environ is not None else {},
                          judge_factory=lambda values, environ, privacy_mode: object(), client_limits=lambda: {"claude_code": {"store_content": True}},
                          sampler=sampler)


def stored(**s):
    return {WS: {"settings": s, "state": {}, "by": "t"}}


def test_scheduler_runs_only_for_content_with_every_gate(env):
    calls = []
    s = scheduler(stored(evaluation_judging="content", sample_rate="3", daily_cap_usd="0.5", metrics="task_completion"), environ={"ANTHROPIC_API_KEY": "x"}, calls=calls)
    [(ws, state)] = s.tick()
    assert ws == WS and state["status"] == "complete" and state["judged"] == 2
    assert len(calls) == 1 and calls[0]["rate"] == pytest.approx(0.03) and calls[0]["day_budget_usd"] == 0.5
    assert calls[0]["metrics"] == ["task_completion"] and calls[0]["workspace_id"] == "default"
    assert calls[0]["client_limits"] == {"claude_code": {"store_content": True}}
    assert calls[0]["workspace_settings"] == {"eval.judge_content": "on"} and calls[0]["privacy_mode"] == "standard"


@pytest.mark.parametrize("kw,environ", [({"mode": "sealed"}, {"ANTHROPIC_API_KEY": "x"}), ({"content": False}, {"ANTHROPIC_API_KEY": "x"}),
                                        ({"content": None}, {"ANTHROPIC_API_KEY": "x"}), ({}, {})])
def test_scheduler_never_calls_a_judge_when_a_gate_fails(env, kw, environ):
    calls, store = [], stored(evaluation_judging="content")
    [(ws, state)] = scheduler(store, environ=environ, calls=calls, **kw).tick()
    assert calls == [] and state["status"] == "skipped" and state["reason"]
    assert store[WS]["state"]["status"] == "skipped"  # recorded for the page


def test_scheduler_ignores_metadata_and_off_workspaces(env):
    calls = []
    assert scheduler(stored(evaluation_judging="metadata"), environ={"ANTHROPIC_API_KEY": "x"}, calls=calls).tick() == []
    assert calls == []


def test_scheduler_records_a_failed_run_by_type_only(env):
    s = scheduler(stored(evaluation_judging="content"), environ={"ANTHROPIC_API_KEY": "x"}, calls=[])

    def boom(*a, **k):
        raise RuntimeError("secret text in message")
    s._sampler = boom
    [(ws, state)] = s.tick()
    assert state["status"] == "error" and state["reason"] == "RuntimeError" and "secret" not in json.dumps(state)


# ---- the summary: honest figures ---------------------------------------------------------------------------------------

class SumConn:
    """Answers the summary's reads from canned rows keyed by a SQL fragment."""

    def __init__(self, canned, fail=()):
        self.canned, self.fail = canned, fail

    def transaction(self):
        import contextlib
        return contextlib.nullcontext()

    def execute(self, sql, args=()):
        for frag in self.fail:
            if frag in sql:
                raise RuntimeError("boom")
        for frag, rows in self.canned.items():
            if frag in sql:
                return Cur(rows)
        return Cur([])


def test_row_never_reports_a_value_without_observations():
    r = EA.row("tool_success", value=0.9, n=0, reason="no data")
    assert (r["value"], r["n"], r["reason"]) == (None, 0, "no data")
    r = EA.row("tool_success", value=0.91234567, n=10, basis="heuristic")
    assert (r["value"], r["n"], r["basis"], r["judged"], r["reason"]) == (0.9123, 10, "heuristic", False, "")
    assert EA.row("x", value=0.5, n=3, basis="judged")["judged"] is True


def test_window_parsing():
    assert EA.parse_window("7d") == 168 and EA.parse_window("24h") == 24 and EA.parse_window("") == 168
    assert EA.parse_window("91d") is None and EA.parse_window("0h") is None and EA.parse_window("x") is None


def test_mechanical_figures_have_n_and_say_n0_honestly():
    conn = SumConn({"FROM cc_spans": [(40, 4, 100, 90)], "FROM cc_runs": [(300, 400, 25)], "FROM cc_quality_signals": [(50, 5)]})
    tool = {r["metric"]: r for r in EA.tool_figures(conn, 168, None, "")}
    assert (tool["tool_success"]["value"], tool["tool_success"]["n"], tool["tool_success"]["basis"]) == (0.9, 40, "mechanical")
    assert (tool["tool_call_validity"]["value"], tool["tool_call_validity"]["basis"]) == (0.9, "heuristic")
    assert EA.cache_figure(conn, 168, None, "")["value"] == 0.75
    assert EA.rework_figure(conn, 168, None, "", WS)["value"] == 0.9
    empty = EA.cache_figure(SumConn({"FROM cc_runs": [(0, 0, 0)]}), 168, None, "")
    assert (empty["value"], empty["n"]) == (None, 0) and empty["reason"]
    bad = EA.tool_figures(SumConn({}, fail=("cc_spans",)), 168, None, "")
    assert all(r["value"] is None and "could not be read" in r["reason"] for r in bad)


def test_judged_rows_explain_metadata_mode_and_no_plan():
    rows = {r["metric"]: r for r in EA.eval_figures(SumConn({}), WS, 168, None, "", "metadata")}
    assert rows["plan_adherence"]["value"] is None and "metadata mode" in rows["plan_adherence"]["reason"]
    assert rows["plan_adherence"]["basis"] == "judged" and rows["plan_adherence"]["judged"] is True
    canned = {"FROM cc_eval_scores": [("task_completion", "anthropic", 4, 4.0, 0), ("plan_adherence", "anthropic", 0, None, 3),
                                      ("step_efficiency", "local", 6, 0.5, 0)]}
    rows = {r["metric"]: r for r in EA.eval_figures(SumConn(canned), WS, 168, None, "", "content")}
    assert (rows["task_completion"]["value"], rows["task_completion"]["n"]) == (0.8, 4)
    assert rows["plan_adherence"]["value"] is None and "no recorded plan" in rows["plan_adherence"]["reason"]
    assert rows["plan_adherence"]["not_measurable_no_plan"] == 3
    assert (rows["step_efficiency"]["basis"], rows["step_efficiency"]["judged"], rows["step_efficiency"]["n"]) == ("mechanical", False, 6)


def test_prompt_clarity_is_not_shown_for_a_workspace_scope():
    r = EA.clarity_figure(SumConn({}), 168, {"workspace": "w", "namespaces": ["n"]}, "")
    assert r["value"] is None and "per workspace" in r["reason"] and r["basis"] == "judged"


# ---- the clarity judge: configurable, and its pause is visible ---------------------------------------------------------------

def test_clarity_settings_overlay_and_defaults():
    from context_compiler.prompt_scoring.config import PromptScoringConfig, apply_instance_settings
    cfg = PromptScoringConfig()
    assert cfg.judge_timeout_s == 120.0
    cfg.judge_url = "http://elsewhere:1"
    assert apply_instance_settings(cfg, {}, {}) == [] and cfg.judge_url == "http://elsewhere:1"  # the default does not override config
    changed = apply_instance_settings(cfg, {"CC_CLARITY_JUDGE_TIMEOUT_S": "240", "CC_CLARITY_JUDGE_MODEL": "m"}, {"CC_CLARITY_JUDGE_URL": "http://localhost:9"})
    assert set(changed) == {"judge_timeout_s", "judge_model", "judge_url"} and cfg.judge_timeout_s == 240.0 and cfg.judge_url == "http://localhost:9"


def test_breaker_state_reaches_platform_health():
    from context_compiler.dashboard import platform_status as ps
    from context_compiler.prompt_scoring.judges import JudgeTimeout
    from context_compiler.prompt_scoring.service import PromptScoring

    class J:
        model = "m"

    class Cfg:
        judge_timeout_s = 150.0
    p = PromptScoring(Cfg(), None, judge=J(), start=False)
    assert p.judge_status()["paused"] is False
    p._judge_failed(JudgeTimeout("slow"))
    st = p.judge_status(epoch=lambda: 1000.0)
    assert (st["paused"], st["reason"], st["failures"], st["timeout_s"]) == (True, "timeouts", 1, 150.0)
    assert 1000 < st["paused_until"] <= 1000 + 600
    block = ps.reduce({"clarity_judge": st}, 1000.0)["clarity_judge"]
    assert (block["paused"], block["reason"], block["paused_until"], block["state"]) == (True, "timeouts", st["paused_until"], "stale")
    assert ps.reduce({}, 1.0)["clarity_judge"]["state"] == "unavailable"
    assert ps.reduce({"clarity_judge": {"configured": True, "paused": False}}, 1.0)["clarity_judge"]["paused_until"] is None
