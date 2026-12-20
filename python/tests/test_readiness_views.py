"""Task readiness R5 data: the Runs chip per run (Rust chip), the per-version list on the run's Quality tab, and the
evaluator spend line, kept apart from agent spend. Postgres parts on a scratch database."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler._core import readiness_chips
from context_compiler.readiness import views
from test_workspace_scope import ws_world  # noqa: E402,F401


def test_chips_come_from_the_rust_core():
    rows = [["done", "ready"], ["done", "needs_clarification"], ["late", "needs_clarification"],
            ["skipped_breaker", None], ["obsolete", "needs_clarification"]]
    assert json.loads(readiness_chips(json.dumps(rows))) == ["ready", "clarify", "late", "unavailable", None]


def test_route_permissions_and_scope():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/readiness/summary")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/readiness/summary")] == scope.WORKSPACE


def _row(c, span, *, status="done", verdict="ready", ver="v" * 16, seq_key="k" * 16, cost=None, tin=None,
         dest="local", ago_min=1, ws=""):
    c.execute("""INSERT INTO cc_readiness (workspace_id, span_id, run_id, instruction_key, instruction_version,
                   version_seq, mode, trigger, status, verdict, cost_usd, input_tokens, output_tokens,
                   evaluator_destination, latency_ms, wait_ms, questions, reason_codes, created_at, completed_at,
                   questions_protection)
                 VALUES (%s, %s, %s, %s, %s, 1, 'warn', 'new_task', %s, %s, %s, %s, %s, %s, 12.5, 0,
                   '["Which db?"]', '{target_unspecified}', NOW() - make_interval(mins => %s), NOW(), 'standard')""",
              (ws, span, span, seq_key, ver, status, verdict, cost, tin, 3 if tin else None, dest, ago_min))


@pytest.fixture
def db():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_rdyv") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.commit()
        yield dsn


@requires_postgres
def test_latest_current_row_per_run_is_the_chip(db):
    import psycopg
    a, b, c_ = (str(uuid.uuid4()) for _ in range(3))
    with psycopg.connect(db) as c:
        _row(c, a, verdict="ready", ago_min=5)
        _row(c, a, status="late", verdict="needs_clarification", ago_min=2)
        _row(c, a, status="obsolete", verdict="ready", ago_min=1)  # never the current one
        _row(c, b, status="skipped_budget", verdict=None)
        c.commit()
        got = views.run_chips(c, [a, b, c_])
    assert got[a]["chip"] == "late" and got[a]["verdict"] == "needs_clarification" and got[a]["latency_ms"] == 12.5
    assert got[b]["chip"] == "unavailable" and c_ not in got


@requires_postgres
def test_run_rows_per_version_newest_first_and_never_obsolete_as_current(db):
    import psycopg
    a = str(uuid.uuid4())
    with psycopg.connect(db) as c:
        _row(c, a, verdict="ready", ago_min=5, ver="a" * 16)
        _row(c, a, status="obsolete", verdict=None, ago_min=3, ver="b" * 16)
        c.commit()
        rows = views.run_rows(c, [a], can_view_content=True)
    assert [r["status"] for r in rows] == ["obsolete", "done"]
    assert rows[0]["chip"] is None and rows[1]["chip"] == "ready"
    assert rows[1]["questions"] == ["Which db?"] and rows[1]["reason_codes"] == ["target_unspecified"]


@requires_postgres
def test_summary_counts_and_evaluator_spend_apart_from_agent_spend(db):
    import psycopg
    with psycopg.connect(db) as c:
        _row(c, str(uuid.uuid4()), verdict="ready", cost=0.02, tin=100, dest="proxy")
        _row(c, str(uuid.uuid4()), status="late", verdict="needs_clarification", cost=0.03, tin=200, dest="proxy")
        _row(c, str(uuid.uuid4()), status="skipped_breaker", verdict=None)
        _row(c, str(uuid.uuid4()), verdict="ready", ago_min=60 * 30)  # outside the window
        c.commit()
        s = views.summary(c, hours=24)
    assert s["counts"] == {"ready": 1, "clarify": 0, "late": 1, "unavailable": 1}
    ev = s["evaluator"]
    assert ev["calls"] == 2 and ev["cost_usd"] == pytest.approx(0.05) and ev["input_tokens"] == 300


def test_a_missing_table_gives_empty_views():
    class Conn:
        def execute(self, *a, **k):
            import psycopg
            raise psycopg.errors.UndefinedTable("cc_readiness")

    assert views.run_chips(Conn(), ["x"]) == {}
    assert views.run_rows(Conn(), ["x"]) == []
    assert views.summary(Conn(), 24)["counts"] == {"ready": 0, "clarify": 0, "late": 0, "unavailable": 0}


@requires_postgres
def test_routes_and_run_fields_carry_readiness(db, monkeypatch):
    import psycopg
    from test_delegation_api import _client, _db
    a = str(uuid.uuid4())
    with psycopg.connect(db) as c:
        _row(c, a, status="late", verdict="needs_clarification", cost=0.03, tin=10, dest="proxy")
        c.commit()
    d = _db(db)
    cl = _client(monkeypatch, d)
    s = cl.get("/api/readiness/summary?hours=24")
    assert s.status_code == 200 and s.json()["counts"]["late"] == 1
    assert cl.get("/api/readiness/summary?hours=0").status_code == 422
    fields = d.run_prompt_fields([a])
    assert fields[a]["readiness"]["chip"] == "late" and fields[a]["ask_first_action"] is None


# ── R5 review: the content gate on questions, privacy modes, workspace scope ──

def _qrow(c, run, *, ws, questions, protection, dest="remote:judge.example.com"):
    c.execute("""INSERT INTO cc_readiness (workspace_id, span_id, run_id, instruction_key, instruction_version,
                   version_seq, mode, trigger, status, verdict, evaluator_destination, questions,
                   questions_protection, completed_at)
                 VALUES (%s, %s, %s, 'k', 'v', 1, 'warn', 'new_task', 'done', 'needs_clarification', %s, %s, %s,
                   NOW())""", (ws, run, run, dest, json.dumps(questions), protection))


@requires_postgres
def test_run_rows_gate_questions_by_permission_and_privacy_mode(db):
    import psycopg
    runs = {m: str(uuid.uuid4()) for m in ("standard", "sealed", "encrypted", "unknown")}
    with psycopg.connect(db) as c:
        _qrow(c, runs["standard"], ws="", questions=["Which database?"], protection="standard")
        _qrow(c, runs["sealed"], ws="", questions=["[SEALED len=15 sha256=abcd]"], protection="sealed")
        _qrow(c, runs["encrypted"], ws="", questions=["ccenc:v1:Zm9vYmFy"], protection="encrypted")
        _qrow(c, runs["unknown"], ws="", questions=["Which db?"], protection=None)  # recorded before protection
        c.commit()
        shown = {m: views.run_rows(c, [r], can_view_content=True)[0] for m, r in runs.items()}
        hidden = {m: views.run_rows(c, [r], can_view_content=False)[0] for m, r in runs.items()}
    assert shown["standard"]["questions"] == ["Which database?"] and shown["standard"]["questions_state"] == "shown"
    assert shown["sealed"]["questions"] == [] and shown["sealed"]["questions_state"] == "sealed"
    assert shown["encrypted"]["questions"] == [] and shown["encrypted"]["questions_state"] == "encrypted"
    assert shown["unknown"]["questions"] == [] and shown["unknown"]["questions_state"] == "withheld"
    for m, r in hidden.items():
        assert r["questions"] == [] and r["questions_state"] == "withheld" and r["question_count"] == 1, m
        assert r["reason_codes"] == [] or isinstance(r["reason_codes"], list)
    for r in list(shown.values()) + list(hidden.values()):
        assert "destination" not in r and "judge.example.com" not in json.dumps(r)


@requires_postgres
def test_the_store_records_the_protection_of_the_questions(db, monkeypatch):
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler import privacy_mode
    from context_compiler.readiness.store import ReadinessStore
    monkeypatch.setattr(privacy_mode, "current_mode", lambda workspace=None: "sealed")
    with ConnectionPool(db, min_size=1, max_size=1, open=True) as pool:
        ReadinessStore(pool).record({"workspace_id": "", "instruction_key": "k" * 16, "instruction_version": "v" * 16,
                                     "mode": "warn", "status": "done", "verdict": "needs_clarification",
                                     "questions": ["Which database?"]})
    with psycopg.connect(db) as c:
        q, prot = c.execute("SELECT questions, questions_protection FROM cc_readiness").fetchone()
    assert prot == "sealed" and "Which database?" not in json.dumps(q)


def test_summary_counts_assessments_and_calls_in_every_mode():
    class Conn:
        def execute(self, sql, params=None):
            assert "mode = 'warn'" not in sql  # evaluator calls counted the same way in every mode

            class R:
                def fetchall(self_inner):
                    return []
            return R()
    s = views.summary(Conn(), 24)
    assert s["unit"] == "assessments"


@requires_postgres
def test_quality_route_gates_questions_by_reader(ws_world):  # noqa: F811
    import psycopg
    from _dash import auth, remote_client
    w = ws_world
    with psycopg.connect(w.dsn) as c:
        _qrow(c, w.fin[0], ws=w.ws_fin, questions=["Which ledger?"], protection="standard")
        c.commit()
    cl = remote_client(w.app)
    fin = cl.get(f"/api/runs/{w.fin[0]}/quality", headers={**auth(w.users["fin"].token), "X-CC-Workspace": w.ws_fin})
    assert fin.status_code == 200, fin.text
    assert fin.json()["readiness"][0]["questions"] == ["Which ledger?"]
    viewer = cl.get(f"/api/runs/{w.fin[0]}/quality",
                    headers={**auth(w.users["finadm"].token), "X-CC-Workspace": w.ws_fin})
    assert viewer.status_code == 200, viewer.text
    r = viewer.json()["readiness"][0]
    assert r["questions"] == [] and r["questions_state"] == "withheld" and "Which ledger?" not in viewer.text


@requires_postgres
def test_summary_is_scoped_to_the_workspace_and_org_needs_the_permission(ws_world):  # noqa: F811
    import psycopg
    from _dash import auth, remote_client
    w = ws_world
    with psycopg.connect(w.dsn) as c:
        _qrow(c, w.fin[0], ws=w.ws_fin, questions=[], protection="standard")
        _qrow(c, w.sup[0], ws=w.ws_sup, questions=[], protection="standard")
        _qrow(c, w.sup[1], ws=w.ws_sup, questions=[], protection="standard")
        c.commit()
    cl = remote_client(w.app)
    fin = cl.get("/api/readiness/summary", headers={**auth(w.users["fin"].token), "X-CC-Workspace": w.ws_fin})
    assert fin.status_code == 200 and fin.json()["counts"]["clarify"] == 1, fin.text
    sup = cl.get("/api/readiness/summary", headers={**auth(w.users["sup"].token), "X-CC-Workspace": w.ws_sup})
    assert sup.json()["counts"]["clarify"] == 2
    org = cl.get("/api/readiness/summary?scope=org", headers={**auth(w.users["fin"].token), "X-CC-Workspace": w.ws_fin})
    assert org.status_code == 403
