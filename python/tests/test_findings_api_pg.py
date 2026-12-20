"""Findings workflow state routes (docs/findings-state.md) through the real dashboard app on a scratch Postgres:
workspace isolation, reopen on new evidence, snooze expiry, stale version, reason required, authoritative_elsewhere,
audit rows and audit-first 503, key validation, body cap, roles; RLS class, retention and erase registration."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")
core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "findings_op"):
    pytest.skip("core built before findings_op", allow_module_level=True)

from context_compiler.dashboard import findings_api, scope as sc, server  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

DAY_MS = 86400 * 1000


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_findapi") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        ws = {"id": "ws_a", "member": True}
        real = sc.current_scope

        def fake_scope():  # the guard's answer for a shared-mode member (or not) of ws["id"]
            base = real()
            if base is None:
                return None
            return {**base, "mode": "shared", "all": False, "workspace": ws["id"],
                    "namespaces": ["ns_x"] if ws["member"] else [], "org_wide": False}
        monkeypatch.setattr(sc, "current_scope", fake_scope)
        app = server.create_app(dsn)
        users = {r: make_user(app, r) for r in ("admin", "operator", "viewer")}
        yield SimpleNamespace(app=app, dsn=dsn, c=local_client(app), ws=ws,
                              h={r: auth(u.token) for r, u in users.items()})


def act(s, key, role="operator", **body):
    return s.c.post(f"/api/findings/{key}/action", headers=s.h[role], json={"evidence": "e1", **body})


def state(s, *keys, ev=None, role="viewer"):
    q = "keys=" + ",".join(keys) + "".join(f"&ev={e}" for e in (ev or []))
    r = s.c.get(f"/api/findings/state?{q}", headers=s.h[role])
    assert r.status_code == 200, r.text
    return r.json()["states"]


def rows(s, sql, *a):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        return c.execute(sql, a).fetchall()


def test_dismissing_one_finding_leaves_the_other_and_the_other_workspace_untouched(s):
    r = act(s, "stale-agents:r1", action="dismiss", reason="known slow job")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "dismissed" and r.json()["version"] == 1
    st = state(s, "stale-agents:r1", "stale-agents:r2", ev=["e1", "e1"])
    assert st["stale-agents:r1"]["status"] == "dismissed"
    assert st["stale-agents:r2"]["status"] == "open" and st["stale-agents:r2"]["version"] == 0
    s.ws["id"] = "ws_b"
    assert state(s, "stale-agents:r1", ev=["e1"])["stale-agents:r1"]["status"] == "open"
    assert s.c.get("/api/findings/stale-agents:r1/history", headers=s.h["viewer"]).json()["events"] == []


def test_a_non_member_sees_nothing_and_cannot_write(s):
    s.ws["member"] = False
    r = s.c.get("/api/findings/state?keys=stale-agents:r1", headers=s.h["viewer"])
    assert r.json()["states"] == {}
    assert act(s, "stale-agents:r1", action="ack").status_code == 404


def test_new_evidence_reopens_a_dismissed_finding(s):
    assert act(s, "cost-spike:run1", action="dismiss", reason="expected").status_code == 200
    assert state(s, "cost-spike:run1", ev=["e1"])["cost-spike:run1"]["status"] == "dismissed"
    v = state(s, "cost-spike:run1", ev=["e2"])["cost-spike:run1"]
    assert v["status"] == "open" and v["reason"] == "new evidence" and v["reopened"] is True
    # acting on the reopened finding with the new evidence records it
    assert act(s, "cost-spike:run1", action="dismiss", reason="still fine", evidence="e2").json()["status"] == "dismissed"


def test_snooze_expires_and_bounds_hold(s):
    now = int(time.time() * 1000)
    assert act(s, "cost-spike:a", action="snooze", until=now + 31 * DAY_MS).json()["error"] == "bad_until"
    assert act(s, "cost-spike:a", action="snooze", until=now + DAY_MS).json()["status"] == "snoozed"
    assert state(s, "cost-spike:a")["cost-spike:a"]["status"] == "snoozed"
    import psycopg
    with psycopg.connect(s.dsn) as c:  # time passes: the snooze ended a minute ago
        c.execute("UPDATE cc_finding_state SET snooze_until = NOW() - interval '1 minute'")
        c.commit()
    v = state(s, "cost-spike:a")["cost-spike:a"]
    assert v["status"] == "open" and v["reason"] == "snooze expired" and v["until"] is None


def test_stale_version_and_invalid_transition_are_409(s):
    assert act(s, "cost-spike:b", action="ack", expected_version=0).status_code == 200
    r = act(s, "cost-spike:b", action="fix", reason="patched", expected_version=0)
    assert r.status_code == 409 and r.json()["error"] == "stale" and r.json()["version"] == 1
    assert act(s, "cost-spike:b", action="ack").json()["error"] == "invalid_transition"


def test_reason_required_for_fix_and_dismiss(s):
    for a in ("fix", "dismiss"):
        r = act(s, "cost-spike:c", action=a, reason="  ")
        assert r.status_code == 400 and r.json()["error"] == "reason_required"
    assert rows(s, "select count(*) from cc_finding_state")[0][0] == 0


def test_approvals_and_incidents_take_only_ack_and_owner(s):
    for key in ("pending-approvals:r1", "incidents:INC-3"):
        r = act(s, key, action="dismiss", reason="x")
        assert r.status_code == 409 and r.json()["error"] == "authoritative_elsewhere", key
    assert act(s, "pending-approvals:r1", action="ack").status_code == 200
    r = act(s, "pending-approvals:r1", action="assign", owner="ana")
    assert r.status_code == 200 and r.json()["owner"] == "ana" and r.json()["status"] == "acknowledged"
    assert state(s, "pending-approvals:r2")["pending-approvals:r2"]["status"] == "open"


def test_audit_rows_are_written_to_both_trails(s):
    assert act(s, "cost-spike:d", action="fix", reason="patched").status_code == 200
    assert rows(s, "select action, from_status, to_status, reason, workspace_id from cc_finding_audit") == [
        ("fix", "open", "fixed", "patched", "ws_a")]
    log = rows(s, "select action, resource_id, actor from cc_audit_log where action like 'finding_%%'")
    assert log and log[-1][0] == "finding_fix" and log[-1][1] == "ws_a/cost-spike:d"
    hist = s.c.get("/api/findings/cost-spike:d/history", headers=s.h["viewer"]).json()["events"]
    assert hist[0]["action"] == "fix" and hist[0]["to"] == "fixed"



def test_key_validation_body_cap_and_unknown_action(s):
    for bad in ("nocolon", "d d:x", "a:b%20c", "x:" + "y" * 300):
        assert act(s, bad, action="ack").status_code in (400, 404), bad
    assert s.c.get("/api/findings/state?keys=" + ",".join(f"cost-spike:{i}" for i in range(201)),
                   headers=s.h["viewer"]).json()["error"] == "too_many_keys"
    assert s.c.get("/api/findings/state?keys=bad", headers=s.h["viewer"]).json()["bad_keys"] == ["bad"]
    big = s.c.post("/api/findings/cost-spike:f/action", headers=s.h["operator"],
                   json={"action": "fix", "reason": "r" * 5000, "evidence": "e"})
    assert big.status_code == 413
    assert act(s, "cost-spike:f", action="explode").json()["error"] == "unknown_action"
    assert act(s, "cost-spike:f", action="ack", evidence="x" * 300).json()["error"] == "oversized"
    assert act(s, "cost-spike:f", action="assign", owner="bob smith").json()["error"] == "bad_owner"


def test_a_viewer_cannot_post(s):
    assert act(s, "cost-spike:g", role="viewer", action="ack").status_code == 403
    assert s.c.get("/api/findings/state?keys=cost-spike:g", headers=s.h["viewer"]).status_code == 200


def test_old_core_answers_unavailable(s, monkeypatch):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    app = FastAPI()
    findings_api.register_routes(app, lambda: None, None, get_op=lambda: None)
    c = TestClient(app)
    r = c.get("/api/findings/state?keys=a:b")
    assert r.status_code == 503 and r.json() == {"error": "findings_state_unavailable", "available": False}
    assert c.post("/api/findings/a:b/action", json={"action": "ack"}).status_code == 503


def test_audit_first_failure_is_503_and_writes_nothing(s):
    """The strict audit writer raising: 503, no state row (handler-level, independent of the backend class)."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    async def broken(*a, **k):
        raise RuntimeError("audit down")
    app = FastAPI()
    db = _FakeDb(s.dsn)
    findings_api.register_routes(app, lambda: db, broken)
    c = TestClient(app)
    r = c.post("/api/findings/cost-spike:h/action", json={"action": "ack", "evidence": "e"})
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable"
    assert rows(s, "select count(*) from cc_finding_state where finding_key = 'cost-spike:h'")[0][0] == 0


class _FakeDb:
    def __init__(self, dsn):
        from psycopg_pool import ConnectionPool
        self._pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
        self.read_only = False


def test_tables_are_registered_for_rls_retention_and_erase():
    from context_compiler import rls, workspace_erase
    from context_compiler.metrics import postgres as pgm
    for t in ("cc_finding_state", "cc_finding_audit"):
        assert rls.TENANCY[t] == "direct"
        assert t in workspace_erase._BY_WORKSPACE
    assert ("cc_finding_audit", "at") in pgm.RETENTION_TABLES
    assert ("cc_finding_state", "updated_at") in pgm.RETENTION_TABLES
    assert pgm.RETENTION_MIN_DAYS["cc_finding_state"] >= 180


def test_attention_p0_keys_and_a_bad_key_is_skipped_not_fatal(s):
    import json as _json
    from pathlib import Path
    ids = _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "attention_item_ids.json").read_text())
    for k in ids[:5] + ["over-Budget_1:cat_Main"]:
        assert act(s, k, action="ack").status_code in (200, 409), k  # 409 only for authoritative families: never 400
    r = s.c.get("/api/findings/state?keys=over-Budget_1:cat_Main,bad,no-budget:org-cat-ns.56f643f4", headers=s.h["viewer"])
    assert r.status_code == 200
    body = r.json()
    assert body["bad_keys"] == ["bad"]
    assert body["states"]["over-Budget_1:cat_Main"]["status"] == "acknowledged"
    assert set(body["states"]) == {"over-Budget_1:cat_Main", "no-budget:org-cat-ns.56f643f4"}


def test_approvals_unknown_and_case_are_authoritative_elsewhere(s):
    for key in ("approvals-unknown:ws_A", "Pending-Approvals:r9", "Incident-open:x"):
        assert act(s, key, action="dismiss", reason="x").json()["error"] == "authoritative_elsewhere", key


def test_control_characters_in_a_reason_are_bad_reason(s):
    assert act(s, "cost-spike:z", action="fix", reason="a\u0007b").json()["error"] == "bad_reason"


def _side_app(s, on_audit):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    calls = []

    async def audit(actor, action, resource, request, detail=""):
        calls.append((action, detail))
        on_audit(action)
    app = FastAPI()
    db = _FakeDb(s.dsn)
    findings_api.register_routes(app, lambda: db, audit)
    return TestClient(app), calls


def test_a_stale_write_after_the_audit_row_appends_a_failed_row(s):
    import psycopg

    def race(action):  # another writer lands between the audit row and the state write
        if action == "finding_fix":
            with psycopg.connect(s.dsn) as c:
                c.execute("UPDATE cc_finding_state SET version = version + 1 WHERE finding_key = 'cost-spike:r'")
                c.commit()
    c, calls = _side_app(s, race)
    assert c.post("/api/findings/cost-spike:r/action", json={"action": "ack", "evidence": "e"}).status_code == 200
    r = c.post("/api/findings/cost-spike:r/action", json={"action": "fix", "reason": "p", "evidence": "e"})
    assert r.status_code == 409 and r.json()["error"] == "stale"
    assert [a for a, _ in calls] == ["finding_ack", "finding_fix", "finding_fix_failed"]
    assert "reason=stale" in calls[-1][1]
    assert rows(s, "select to_status from cc_finding_audit where finding_key = 'cost-spike:r' order by id") == [("acknowledged",)]


def test_a_db_error_after_the_audit_row_appends_a_failed_row(s):
    import psycopg

    def break_table(action):
        if action == "finding_ack":
            with psycopg.connect(s.dsn) as c:
                c.execute("ALTER TABLE cc_finding_audit RENAME TO cc_finding_audit_x")
                c.commit()
    c, calls = _side_app(s, break_table)
    try:
        r = c.post("/api/findings/cost-spike:q/action", json={"action": "ack", "evidence": "e"})
    finally:
        with psycopg.connect(s.dsn) as cx:
            cx.execute("ALTER TABLE IF EXISTS cc_finding_audit_x RENAME TO cc_finding_audit")
            cx.commit()
    assert r.status_code == 503
    assert [a for a, _ in calls] == ["finding_ack", "finding_ack_failed"] and "reason=db_error" in calls[-1][1]
    assert rows(s, "select count(*) from cc_finding_state where finding_key = 'cost-spike:q'")[0][0] == 0


@requires_postgres
def test_audit_index_and_append_only_for_the_tenant_role():
    import psycopg
    from context_compiler import rls
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_findrls") as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        apply_all_schemas(admin)
        rls.ensure_schema(admin)
        rls.ensure_roles(admin)
        idx = admin.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'cc_finding_audit'").fetchall()
        assert any("workspace_id, finding_key, id" in d for (d,) in idx), idx
        c = psycopg.connect(dsn)
        c.execute("SELECT set_config('app.workspace_ids', 'ws_a', false)")
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        c.execute("INSERT INTO cc_finding_audit (workspace_id, finding_key, action) VALUES ('ws_a', 'a:b', 'ack')")
        c.commit()
        for sql in ("UPDATE cc_finding_audit SET action = 'x'", "DELETE FROM cc_finding_audit"):
            with pytest.raises(psycopg.Error):
                c.execute(sql)
            c.rollback()
        assert c.execute("SELECT count(*) FROM cc_finding_audit").fetchone()[0] == 1
        c.close()
        # the privileged path (retention, erase) still deletes
        assert admin.execute("DELETE FROM cc_finding_audit").rowcount == 1
