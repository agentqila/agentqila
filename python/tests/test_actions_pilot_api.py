"""The Action card routes: verify target, preview range and verdict, pilot / promote / apply, detected assets, rank, and the
example request. A fake database and the real Rust core (`needs_core`): every number and refusal asserted here is Rust's,
the tests check that the routes read the right rows, write the right ones, audit first and refuse the right callers."""
from __future__ import annotations

import contextlib
import json

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import actions as act  # noqa: E402
from context_compiler.dashboard import access, actions_api, scope  # noqa: E402

try:
    from context_compiler import _core
    HAS_CORE = hasattr(_core, "actions_op") and hasattr(_core, "preview_op") and '"pilot"' in _core.actions_op('{"op":"pilot","action":"promote"}') + '"pilot"'
    if HAS_CORE:
        HAS_CORE = json.loads(_core.actions_op('{"op":"pilot","action":"promote"}')).get("refusal", {}).get("code") == "invalid_transition"
except Exception:  # pragma: no cover
    _core, HAS_CORE = None, False
needs_core = pytest.mark.skipif(not HAS_CORE, reason="rebuild the core: the pilot op is not in this build")

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
KEY = "stuck:agent:1"                       # the open stuck alert of FakeDB, owned at user level, escalates to workspace
SIGNAL_KEY = f"signal:safety:{RUN}"          # a run signal, escalates to department
FIX_KEY = "advisor:cache_write_heavy:session"
NOW = 1_764_460_800.0
DAY_MS = 86_400_000


class Cur:
    def __init__(self, rows=(), rowcount=1):
        self.rows, self.rowcount = list(rows), rowcount

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Conn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.sql.append((sql, params))
        if sql.startswith("SELECT"):
            if "FROM cc_action_state" in sql:
                return Cur(self.db.state_rows)
            if "FROM cc_action_meta" in sql:
                return Cur(self.db.meta_rows[:1] if "action_key = %s" in sql else self.db.meta_rows)
            if "FROM cc_action_previews" in sql:
                return Cur(self.db.preview_rows)
            if "cc_llm_usage" in sql or "cc_context_manifest" in sql:
                return Cur(self.db.request_rows)
            return Cur()
        return Cur(rowcount=self.db.write_rowcount)

    def rollback(self):
        pass

    def transaction(self):
        return contextlib.nullcontext()


class Pool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return contextlib.nullcontext(Conn(self.db))


def stuck_alert():
    return {"key": "agent:1", "detector": "agent", "root_run_id": RUN, "run_id": RUN, "age_s": 900, "quiet_s": 900,
            "threshold_min": 10, "severity": "high", "raised_at": "2026-11-29T10:00:00+00:00"}


class FakeDB:
    read_only = False

    def __init__(self, meta_rows=(), preview_rows=(), request_rows=(), write_rowcount=1):
        self.sql, self.state_rows, self.meta_rows, self.preview_rows = [], [], list(meta_rows), list(preview_rows)
        self.request_rows, self.write_rowcount = list(request_rows), write_rowcount
        self._pool = Pool(self)

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_stuck_alerts(self, state, days, f):
        return {"alerts": [stuck_alert()]}

    def query_run_advisor(self, run_id):
        return {"run_id": run_id, "findings": []}

    def query_run_signals(self, run_id):
        return {"nodes": [{"id": "agent", "signals": {"safety": {"tone": "bad", "has_data": True, "value": 5, "detail": "5 secrets"}}}]}

    def advisor_actions(self):
        return {}

    def writes(self, table):
        return [s for s in self.sql if s[0].startswith(("INSERT INTO " + table, "UPDATE " + table))]


def meta_row(key=KEY, verify_from=None, status="none", scope_="", days=0, started=None, ends=None, promoted=None, applied=None,
             applied_scope="", version=0):
    return (key, verify_from, status, scope_, days, started, ends, promoted, applied, applied_scope, version)


def preview_row(key=KEY, low=3.0, high=6.0, measured=None):
    from datetime import datetime, timezone
    return (key, low, high, 7, "workspace", datetime.fromtimestamp(NOW, tz=timezone.utc), measured)


def _client(monkeypatch, db, content=None, audit_fails=False):
    from context_compiler import usage_registry
    from context_compiler.dashboard import server
    monkeypatch.setattr(usage_registry, "registry_actions", lambda conn, now=None: [])
    monkeypatch.setattr(server, "_advisor_payload", lambda d, _db: d)
    audits = []

    async def audit(actor, action, resource, request, detail=""):
        if audit_fails:
            raise RuntimeError("no audit")
        audits.append((action, resource, detail))
    app = fastapi.FastAPI()
    actions_api.register_routes(app, lambda: db, audit, advisor_scan=lambda: {"runs": []}, clock=lambda: NOW, content_capture=content)
    c = TestClient(app, raise_server_exceptions=False)
    c.audits = audits
    return c


# -- registration, permissions, docs ---------------------------------------------------------------------------------------
NEW_ROUTES = [("POST", "/api/actions/{key}/pilot", "write"), ("POST", "/api/actions/{key}/promote", "write"),
              ("POST", "/api/actions/{key}/apply", "write"), ("GET", "/api/actions/{key}/example-request", "read")]


def test_new_routes_have_the_right_permission_and_workspace_scope():
    for m, path, perm in NEW_ROUTES:
        assert access.ROUTE_PERMISSIONS[(m, path)] == perm
        assert scope.ROUTE_SCOPES[(m, path)] == scope.WORKSPACE


def test_a_viewer_cannot_pilot_promote_or_apply_but_may_read_the_example(monkeypatch):
    from test_access_matrix import compute
    got = compute(monkeypatch)
    for m, path, perm in NEW_ROUTES:
        row = got[f"{m} {path}"]
        assert row["anonymous"] == "401" and row["api_key"] == "200" and row["admin"] == "200", (path, row)
        assert (row["viewer"] == "200") == (perm == "read"), (path, row)
        if perm == "write":
            assert row["viewer"].startswith("403"), (path, row)


# -- the list ------------------------------------------------------------------------------------------------------------------
@needs_core
def test_list_carries_rank_target_pilot_and_assets_and_keeps_the_verify_from_once(monkeypatch):
    db = FakeDB()
    r = _client(monkeypatch, db).get("/api/actions")
    assert r.status_code == 200, r.text
    a = next(x for x in r.json()["actions"] if x["id"] == KEY)
    assert a["rank"] == 1 and a["detected_assets"] == []
    assert a["verify"]["target"]["text"] == "lower than before the fix" and a["verify"]["target"]["from"] == 15.0
    assert a["pilot"]["status"] == "none" and a["pilot"]["allowed"] == ["pilot", "apply"]
    assert a["preview_range"] is None and a["range_verdict"] is None
    kept = db.writes("cc_action_meta")
    assert len(kept) == 1 and kept[0][1] == ("ws_default", KEY, 15.0)
    assert "COALESCE(cc_action_meta.verify_from" in kept[0][0]          # a later refresh never moves it
    # a stored "from" is used and not written again
    db2 = FakeDB(meta_rows=[meta_row(verify_from=40.0)])
    a2 = next(x for x in _client(monkeypatch, db2).get("/api/actions").json()["actions"] if x["id"] == KEY)
    assert a2["verify"]["target"]["from"] == 40.0 and db2.writes("cc_action_meta") == []


@needs_core
def test_list_returns_the_saved_range_and_the_within_range_verdict(monkeypatch):
    db = FakeDB(meta_rows=[meta_row(verify_from=15.0)], preview_rows=[preview_row(measured=4.2)])
    a = next(x for x in _client(monkeypatch, db).get("/api/actions").json()["actions"] if x["id"] == KEY)
    assert (a["preview_range"]["low_usd_week"], a["preview_range"]["high_usd_week"]) == (3.0, 6.0)
    assert (a["range_verdict"]["verdict"], a["range_verdict"]["promote"]) == ("within_range", True)
    out = FakeDB(meta_rows=[meta_row(verify_from=15.0)], preview_rows=[preview_row(measured=9.0)])
    v = next(x for x in _client(monkeypatch, out).get("/api/actions").json()["actions"] if x["id"] == KEY)["range_verdict"]
    assert (v["verdict"], v["side"], v["promote"]) == ("outside_range", "above", False)
    none = FakeDB(meta_rows=[meta_row(verify_from=15.0)], preview_rows=[preview_row()])
    v = next(x for x in _client(monkeypatch, none).get("/api/actions").json()["actions"] if x["id"] == KEY)["range_verdict"]
    assert v["verdict"] == "not_measured"


@needs_core
def test_list_shows_the_pilot_status_and_days_left(monkeypatch):
    from datetime import datetime, timedelta, timezone
    t0 = datetime.fromtimestamp(NOW - 2 * 86400, tz=timezone.utc)
    db = FakeDB(meta_rows=[meta_row(verify_from=15.0, status="piloting", scope_="workspace", days=7, started=t0, ends=t0 + timedelta(days=7), version=1)])
    p = next(x for x in _client(monkeypatch, db).get("/api/actions").json()["actions"] if x["id"] == KEY)["pilot"]
    assert (p["status"], p["days_left"], p["version"], p["allowed"]) == ("piloting", 5, 1, ["promote", "apply"])


def test_assets_are_named_by_the_adapters_that_know_them():
    assert act.finding_assets("slow_tools", "errors:Bash") == ["Bash"] and act.finding_assets("slow_tools", "slow:web_search") == ["web_search"]
    assert act.finding_assets("cache_loss", "cache") == []
    shadow = act.from_shadow_tools([{"tool": "curl", "count": 4, "workspaces": 1}])
    assert shadow[0]["assets"] == ["curl"]


# -- pilot ---------------------------------------------------------------------------------------------------------------------
@needs_core
def test_pilot_writes_one_row_after_the_audit_and_returns_the_view(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    r = c.post(f"/api/actions/{KEY}/pilot", json={"scope": "agent:payments", "days": 3})
    assert r.status_code == 200, r.text
    p = r.json()["pilot"]
    assert (p["status"], p["scope"], p["days"], p["days_left"], p["version"]) == ("piloting", "agent:payments", 3, 3, 1)
    assert r.json()["from"] == "none" and r.json()["step"] == "pilot"
    w = db.writes("cc_action_meta")
    assert len(w) == 1 and w[0][1][:5] == ("ws_default", KEY, "piloting", "agent:payments", 3) and w[0][1][-1] == 0   # guard: version 0
    assert c.audits == [("action_pilot", f"ws_default/{KEY}", "from=none; to=piloting; scope=agent:payments; version=1")]


@needs_core
def test_default_days_is_seven_and_default_scope_is_the_workspace(monkeypatch):
    p = _client(monkeypatch, FakeDB()).post(f"/api/actions/{KEY}/pilot", json={}).json()["pilot"]
    assert (p["days"], p["scope"]) == (7, "workspace")


@needs_core
def test_promote_then_apply_follow_the_state_machine(monkeypatch):
    from datetime import datetime, timedelta, timezone
    t0 = datetime.fromtimestamp(NOW - DAY_MS / 1000, tz=timezone.utc)
    db = FakeDB(meta_rows=[meta_row(status="piloting", scope_="workspace", days=7, started=t0, ends=t0 + timedelta(days=7), version=1)])
    c = _client(monkeypatch, db)
    r = c.post(f"/api/actions/{KEY}/promote", json={"expected_version": 1})
    assert r.status_code == 200 and r.json()["pilot"]["status"] == "promoted" and r.json()["pilot"]["version"] == 2
    db2 = FakeDB(meta_rows=[meta_row(status="promoted", scope_="workspace", days=7, version=2)])
    c2 = _client(monkeypatch, db2)
    r = c2.post(f"/api/actions/{KEY}/apply", json={"scope": "parent"})
    assert r.status_code == 200, r.text
    assert (r.json()["pilot"]["status"], r.json()["pilot"]["applied_scope"], r.json()["pilot"]["allowed"]) == ("applied", "parent:workspace", [])
    assert c2.audits[0][0] == "action_apply" and "scope=parent:workspace" in c2.audits[0][2]
    assert db2.writes("cc_action_meta")[0][1][-1] == 2                       # the version guard of the write


@needs_core
def test_refusals_bad_input_and_stale_versions(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    url = f"/api/actions/{KEY}"
    assert c.post(f"{url}/promote", json={}).status_code == 409                       # nothing to promote
    assert c.post(f"{url}/promote", json={}).json() == {"error": "invalid_transition"}
    assert c.post(f"{url}/apply", json={"scope": "workspace"}).json() == {"error": "bad_scope"}
    assert c.post(f"{url}/apply", json={}).status_code == 400
    assert c.post(f"{url}/pilot", json={"days": 0}).json() == {"error": "bad_days"}
    assert c.post(f"{url}/pilot", json={"days": 31}).status_code == 400
    assert c.post(f"{url}/pilot", json={"days": "7"}).json() == {"error": "bad_body"}
    assert c.post(f"{url}/pilot", json={"scope": "everything"}).json() == {"error": "bad_body"}
    assert c.post(f"{url}/pilot", json={"scope": "agent:"}).status_code == 400
    assert c.post(f"{url}/pilot", json=[1]).json() == {"error": "bad_body"}
    assert c.post(f"{url}/pilot", json={"expected_version": 5}).json() == {"error": "stale", "version": 0}
    assert c.post(f"{url}/pilot", content=b"x" * 5000).status_code == 413
    assert c.post("/api/actions/ab/pilot", json={}).status_code == 400
    assert c.post("/api/actions/stuck:nothing:here/pilot", json={}).status_code == 404
    assert c.audits == []                                                              # a refusal leaves no audit row
    lost = _client(monkeypatch, FakeDB(write_rowcount=0))
    assert lost.post(f"{url}/pilot", json={}).json() == {"error": "stale"}            # lost the race at write time


@needs_core
def test_a_running_pilot_cannot_be_started_again_and_an_applied_one_is_final(monkeypatch):
    from datetime import datetime, timedelta, timezone
    t0 = datetime.fromtimestamp(NOW - 3600, tz=timezone.utc)
    running = FakeDB(meta_rows=[meta_row(status="piloting", scope_="workspace", days=7, started=t0, ends=t0 + timedelta(days=7), version=1)])
    assert _client(monkeypatch, running).post(f"/api/actions/{KEY}/pilot", json={}).status_code == 409
    done = FakeDB(meta_rows=[meta_row(status="applied", applied_scope="parent:workspace", version=3)])
    c = _client(monkeypatch, done)
    assert c.post(f"/api/actions/{KEY}/apply", json={"scope": "parent"}).status_code == 409
    assert c.post(f"/api/actions/{KEY}/promote", json={}).status_code == 409


@needs_core
def test_a_refused_audit_or_a_read_only_install_changes_nothing(monkeypatch):
    db = FakeDB()
    r = _client(monkeypatch, db, audit_fails=True).post(f"/api/actions/{KEY}/pilot", json={})
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable" and db.writes("cc_action_meta") == []
    ro = FakeDB()
    ro.read_only = True
    r = _client(monkeypatch, ro).post(f"/api/actions/{KEY}/pilot", json={})
    assert r.status_code == 503 and r.json()["available"] is False


def test_pilot_routes_answer_503_without_the_rust_op():
    app = fastapi.FastAPI()
    actions_api.register_routes(app, lambda: FakeDB(), None, get_core=lambda: None)
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post(f"/api/actions/{KEY}/pilot", json={}).status_code == 503
    assert c.get(f"/api/actions/{FIX_KEY}/example-request").status_code == 503


@needs_core
def test_apply_needs_a_parent_level_the_caller_reaches(monkeypatch):
    # a signal escalates to department; a workspace-level shared caller may not apply there
    f = {"workspace": "ws_a", "namespaces": ["n"], "org_wide": False}
    monkeypatch.setattr(scope, "workspace_filter", lambda: f)
    monkeypatch.setattr(scope, "current_scope", lambda: {"mode": "shared", "workspace": "ws_a", "namespaces": ["n"]})
    c = _client(monkeypatch, FakeDB())
    r = c.post(f"/api/actions/{SIGNAL_KEY}/apply", json={"scope": "parent", "run_id": RUN})
    assert r.status_code == 403 and r.json() == {"error": "level_not_allowed"}
    # the stuck alert escalates to workspace, which the caller reaches
    assert c.post(f"/api/actions/{KEY}/apply", json={"scope": "parent"}).status_code == 200


# -- example request -------------------------------------------------------------------------------------------------------------
def _req_row(k, conv="c1"):
    """A 15-column usage row (see action_preview._COLS) plus the request id."""
    units = [{"unit_id": "big", "kind": "tool", "ref_key": "rk-big", "tokens_after": 10000},
             {"unit_id": f"s{k}", "kind": "tool", "ref_key": None, "tokens_after": 20}]
    return (NOW - 86400 + k * 60.0, "payments", "claude-sonnet-4-5", 2000, 17000, 1000, 0, False, True, conv, True, False, 0,
            json.dumps(["rk-other"]), json.dumps(units), f"req-{k:04d}")


@needs_core
def test_example_request_is_metadata_only_when_content_is_off_or_unknown(monkeypatch):
    rows = [_req_row(k) for k in range(60)]
    for content in (None, lambda: False, lambda: None):
        r = _client(monkeypatch, FakeDB(request_rows=rows), content=content).get(f"/api/actions/{FIX_KEY}/example-request")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["content_capture"] == "off" and j["example"]["content"]["mode"] == "metadata_only"
        assert j["example"]["content"]["stub_text"] is None
        ex = j["example"]
        assert ex["request_id"] == "req-0050" and ex["tokens_removed"] > 0
        assert ex["after"]["input_tokens"] == ex["before"]["input_tokens"] - ex["tokens_removed"]
        assert ex["before"]["units"][0]["stubbed"] is False and ex["after"]["units"][0]["stubbed"] is True
        assert "text" not in json.dumps(j).replace("stub_text", "").replace("metadata", "")  # no text field anywhere


@needs_core
def test_example_request_adds_the_stub_sentence_when_content_is_on(monkeypatch):
    rows = [_req_row(k) for k in range(60)]
    j = _client(monkeypatch, FakeDB(request_rows=rows), content=lambda: True).get(f"/api/actions/{FIX_KEY}/example-request").json()
    assert j["content_capture"] == "on" and j["example"]["content"]["mode"] == "stub_text"
    assert j["example"]["content"]["stub_text"].startswith("[An earlier tool result was removed")


@needs_core
def test_example_request_refusals(monkeypatch):
    c = _client(monkeypatch, FakeDB(request_rows=[_req_row(k) for k in range(10)]))
    assert c.get(f"/api/actions/{FIX_KEY}/example-request").json() == {"error": "no_example_request"}        # nothing would change
    assert c.get(f"/api/actions/{KEY}/example-request").json() == {"error": "no_example"}                     # this action offers no fix
    assert c.get(f"/api/actions/{FIX_KEY}/example-request?window_days=14").json() == {"error": "bad_query"}
    assert c.get(f"/api/actions/{FIX_KEY}/example-request?scope=everything").status_code == 400
    assert c.get("/api/actions/ab/example-request").status_code == 400
