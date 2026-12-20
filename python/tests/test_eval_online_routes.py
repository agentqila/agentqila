"""Online quality routes (evaluation v2 E5): thresholds GET/PUT (Rust-validated, audited first, admin only), the trend
endpoint's shape and refusals, the drift route. A fake database, the real Rust core, no network."""
import json
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import eval_quality as eq  # noqa: E402
from test_eval_judging import Cur, client as judging_client, FakeDB as JudgingDB, env  # noqa: E402,F401



@pytest.fixture(autouse=True)
def _no_live_database(monkeypatch):
    """These tests use fakes only: never let the environment point them at the live database."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)

class QConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT TO_REGCLASS('CC_EVAL_QUALITY_THRESHOLDS')"):
            return Cur([(not self.db.table,)])
        if head.startswith("SELECT TO_REGCLASS('CC_MONITOR_ALERTS')"):
            return Cur([(False,)])
        if head.startswith("CREATE TABLE IF NOT EXISTS CC_EVAL_QUALITY_THRESHOLDS"):
            self.db.table = True
            return Cur([])
        if head.startswith("SELECT SETTINGS, UPDATED_AT"):
            r = self.db.rows.get(params[0])
            return Cur([(r[0], datetime(2026, 11, 19, tzinfo=timezone.utc), r[1])] if r else [])
        if head.startswith("INSERT INTO CC_EVAL_QUALITY_THRESHOLDS"):
            self.db.rows[params[0]] = (json.loads(params[1]), params[2])
            return Cur([])
        if head.startswith("SELECT STATE, ALERT_KEY, SEVERITY FROM CC_MONITOR_ALERTS"):
            return Cur([("open", "k" * 64, "warning")] if self.db.alert else [])
        raise AssertionError(head)

    def commit(self):
        pass

    def rollback(self):
        pass


class Pool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return QConn(self.db)


class DB(JudgingDB):
    def __init__(self):
        super().__init__()
        self.rows, self.table, self.alert = {}, False, False
        self._pool = Pool(self)


def client(monkeypatch, role="admin"):
    from context_compiler.dashboard import server
    c = judging_client(monkeypatch, role=role)
    db = DB()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c.db = db
    # the app was already built with the judging FakeDB: rebuild it with ours
    from context_compiler.dashboard.auth import create_token
    c2 = TestClient(server.create_app(""), raise_server_exceptions=False)
    c2.headers["Authorization"] = c.headers["Authorization"] if "Authorization" in c.headers else "Bearer " + create_token("test", role)
    c2.db = db
    return c2


def changes(c):
    return [a for a in c.db.audit if a["action"] == "evaluation_quality_thresholds_change"]


BODY = {"defaults": {"task_completion": {"enabled": True, "floor": 0.8, "margin": 0.1}},
        "agents": {"billing": {"task_completion": {"floor": 0.9}}}, "window": "7d"}


def test_default_view_lists_the_metrics_and_nothing_enabled(env):
    c = client(env)
    d = c.get("/api/settings/evaluation/quality").json()
    assert d["can_edit"] is True and d["default_min_n"] == 30 and d["window"] == "7d"
    assert {m["metric"] for m in d["metrics"]} >= {"task_completion", "tool_success"}
    assert all(r["enabled"] is False for r in d["effective"])


def test_put_validates_audits_first_and_round_trips(env):
    c = client(env)
    r = c.put("/api/settings/evaluation/quality", json=BODY)
    assert r.status_code == 200, r.text
    d = r.json()
    row = next(x for x in d["effective"] if x["metric"] == "task_completion")
    agent = next(x for x in d["effective_by_agent"]["billing"] if x["metric"] == "task_completion")
    assert (row["floor"], row["enabled"]) == (0.8, True) and (agent["floor"], agent["enabled"], agent["source"]) == (0.9, True, "agent")
    assert [a["action"] for a in changes(c)] == ["evaluation_quality_thresholds_change"]
    assert "ws_default" in c.db.rows or "default" in c.db.rows or len(c.db.rows) == 1


def test_a_floor_above_one_is_refused_422_and_nothing_is_audited_or_written(env):
    c = client(env)
    r = c.put("/api/settings/evaluation/quality", json={"defaults": {"task_completion": {"enabled": True, "floor": 1.5}}})
    assert r.status_code == 422 and "floor_out_of_range" in " ".join(r.json()["errors"])
    assert changes(c) == [] and c.db.rows == {}


def test_audit_failure_means_not_applied(env):
    c = client(env)
    c.db.audit_fails = True
    r = c.put("/api/settings/evaluation/quality", json=BODY)
    assert r.status_code == 503 and c.db.rows == {}


def test_a_viewer_can_read_but_not_change(env):
    c = client(env, role="viewer")
    assert c.get("/api/settings/evaluation/quality").status_code == 200
    assert c.put("/api/settings/evaluation/quality", json=BODY).status_code == 403
    assert c.db.rows == {} and changes(c) == []


# ---- trends ---------------------------------------------------------------------------------------------------------

def _trend_env(monkeypatch, rows=None, decision=None):
    monkeypatch.setattr(eq, "_bucket_rows", lambda *a, **k: (rows or {}, "mechanical", None))
    monkeypatch.setattr(eq, "hierarchy_of", lambda c, ws: None)
    monkeypatch.setattr(eq, "evaluate", lambda *a, **k: {"items": [decision] if decision else []})


def test_trend_shape_threshold_line_alert_state_and_links(env):
    c = client(env)
    c.put("/api/settings/evaluation/quality", json={"defaults": {"tool_success": {"enabled": True, "floor": 0.9}}})
    c.db.alert = True
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    dec = {"metric": "tool_success", "agent": "", "decision": "breach", "alert": True, "subject_id": "ws_default:all:tool_success", "explanation": "x"}
    _trend_env(env, {today: (0.5, 40)}, dec)
    d = c.get("/api/eval/trends?metric=tool_success&window=7d&bucket=1d").json()
    assert d["metric"] == "tool_success" and d["bucket"] == "1d" and d["bucket_basis"] == "UTC" and len(d["points"]) in (7, 8)
    assert set(d["points"][-1]) == {"t", "value", "n", "basis", "partial", "low_n"} and d["points"][-1]["value"] == 0.5
    assert d["points"][0]["value"] is None  # gap, not zero
    assert d["threshold"]["floor"] == 0.9 and d["decision"]["decision"] == "breach"
    assert d["alert"]["state"] == "open"
    assert d["links"]["trend"] == "/quality/results?metric=tool_success" and d["links"]["failing_runs"].startswith("/runs?")


@pytest.mark.parametrize("qs", ["metric=nope", "metric=tool_success&bucket=7d", "metric=tool_success&window=forever",
                                "metric=tool_success&window=90d&bucket=1h", "metric=tool_success&window=0d"])
def test_trend_refuses_bad_parameters(env, qs):
    c = client(env)
    _trend_env(env)
    assert c.get("/api/eval/trends?" + qs).status_code == 422


def test_drift_route_hooks_the_existing_check(env, monkeypatch):
    from context_compiler import eval_drift
    c = client(env)
    seen = {}

    def check(conn, **kw):
        seen.update(kw)
        return [{"agent_id": "billing", "metric": "task_completion", "recent_avg": 2.0, "baseline_avg": 4.0, "delta_pct": -20.0,
                 "recent_count": 30, "baseline_count": 90, "client": ""},
                {"agent_id": "other", "metric": "task_completion", "recent_avg": 1.0, "baseline_avg": 4.0, "delta_pct": -30.0,
                 "recent_count": 30, "baseline_count": 90, "client": ""}]
    monkeypatch.setattr(eval_drift, "check", check)
    d = c.get("/api/eval/drift?agent=billing&hours=48").json()
    assert [x["agent_id"] for x in d["drifting"]] == ["billing"] and seen["window_hours"] == 48
    assert d["min_samples"] == eval_drift.MIN_SAMPLES
