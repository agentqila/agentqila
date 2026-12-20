"""/api/eval/baseline and /api/eval/gate (evaluation v2, E6): pin audited first, admin-only writes, gate verdict JSON,
markdown and JUnit downloads, no content in bodies. The store is an in-memory eval store (the routes' own logic is what is
under test); the schema of the new table is checked against a scratch Postgres when CC_TEST_POSTGRES_DSN is set."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
from context_compiler import eval_datasets as ed  # noqa: E402
from context_compiler import eval_gate_api  # noqa: E402
from context_compiler import eval_runner as er  # noqa: E402

N = 20


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch):
    """CC_METRICS_DSN in the developer's environment points at the live database: no test here may reach it."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


class _Db:
    _pool = object()
    _ensure_eval_schema = True
    read_only = False


def _run(store, ds, wrong=(), label="main"):
    answers = {i["input"]: ("nope" if i["item_id"] in wrong else i["expected_output"]) for i in ds.items}
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda text: answers[text]), metrics=["reference_check"], target_label=label, workspace_id=store.workspace_id)
    rid = er.start_run(store, cfg)
    er.run(store, rid, cfg)
    return rid


@pytest.fixture
def world(monkeypatch):
    store = er.MemoryStore()
    ds = ed.from_items("golden", [{"item_id": f"i{i:02d}", "input": f"secret question {i}", "expected_output": f"a {i}",
                                   "check": {"type": "exact", "expected": f"a {i}"}} for i in range(N)])
    audits = []

    def scoped(request, write=False):
        if write and request.headers.get("x-role") != "admin":
            return None, JSONResponse({"error": "ws_admin_required"}, status_code=403)
        return "default", None

    async def audit(actor, action, resource_id, request, detail=""):
        if request.headers.get("x-audit") == "down":
            raise RuntimeError("audit unavailable")
        audits.append((actor, action, detail))

    monkeypatch.setattr(eval_gate_api, "_store", lambda get_db, ws: (store, None))
    app = FastAPI()
    eval_gate_api.register_routes(app, lambda: _Db(), scoped, audit)
    return TestClient(app), store, ds, audits


def _runs(world):
    _c, store, ds, _a = world
    good = _run(store, ds, label="main")
    same = _run(store, ds, label="pr-1")
    bad = _run(store, ds, wrong=["i01", "i02", "i03", "i04", "i05", "i06"], label="pr-2")
    return good, same, bad


def test_pin_needs_admin_audits_first_and_get_returns_the_pin(world):
    c, store, ds, audits = world
    good, _same, _bad = _runs(world)
    body = {"dataset": "golden", "target": "svc", "run_id": good}
    assert c.put("/api/eval/baseline", json=body).status_code == 403
    assert audits == []
    r = c.put("/api/eval/baseline", json=body, headers={"x-role": "admin"})
    assert r.status_code == 200 and r.json()["baseline"]["run_id"] == good
    assert audits[0][1] == "evaluation_baseline_pin" and good in audits[0][2]
    g = c.get("/api/eval/baseline", params={"dataset": "golden", "target": "svc"}).json()
    assert g["baseline"]["run_id"] == good and g["baseline"]["target_label"] == "main"
    assert c.get("/api/eval/baseline", params={"dataset": "golden", "target": "other"}).json()["baseline"] is None
    assert c.get("/api/eval/baseline").status_code == 422


def test_an_audit_failure_leaves_the_pin_unchanged_and_bad_pins_are_refused_before_auditing(world):
    c, _s, _ds, audits = world
    good, _same, _bad = _runs(world)
    h = {"x-role": "admin"}
    assert c.put("/api/eval/baseline", json={"dataset": "golden", "run_id": good}, headers={**h, "x-audit": "down"}).status_code == 503
    assert c.get("/api/eval/baseline", params={"dataset": "golden"}).json()["baseline"] is None
    assert c.put("/api/eval/baseline", json={"dataset": "other", "run_id": good}, headers=h).status_code == 422  # not that dataset's run
    assert c.put("/api/eval/baseline", json={"dataset": "golden", "run_id": "nope"}, headers=h).status_code == 404
    assert c.put("/api/eval/baseline", json={"run_id": good}, headers=h).status_code == 422
    assert c.put("/api/eval/baseline", content="x", headers={**h, "content-type": "text/plain"}).status_code == 415
    assert audits == []
    assert c.put("/api/eval/baseline", json={"dataset": "golden", "run_id": good}, headers=h).status_code == 200
    r = c.put("/api/eval/baseline", json={"dataset": "golden", "run_id": None}, headers=h)  # clear
    assert r.status_code == 200 and r.json()["baseline"] is None and audits[-1][1] == "evaluation_baseline_clear"


def test_gate_against_the_pinned_baseline_and_against_a_run_id(world):
    c, _s, _ds, audits = world
    good, same, bad = _runs(world)
    assert c.post("/api/eval/gate", json={"candidate": same, "dataset": "golden"}).status_code == 422  # nothing pinned
    c.put("/api/eval/baseline", json={"dataset": "golden", "run_id": good}, headers={"x-role": "admin"})
    n = len(audits)
    ok = c.post("/api/eval/gate", json={"candidate": same, "dataset": "golden"}).json()
    assert (ok["verdict"], ok["exit_code"]) == ("pass", 0)
    r = c.post("/api/eval/gate", json={"candidate": bad, "dataset": "golden", "baseline": "pinned"}).json()
    assert (r["verdict"], r["exit_code"]) == ("regressed", 1)
    m = r["metrics"][0]
    assert sorted(i["item_id"] for i in m["regressed_items"]) == [f"i0{k}" for k in range(1, 7)] and m["ci_high"] < 0
    r2 = c.post("/api/eval/gate", json={"candidate": bad, "baseline": good}).json()
    assert r2["exit_code"] == 1 and r2["baseline"]["run_id"] == good
    assert len(audits) == n  # a gate computation writes nothing, audit included
    assert "secret question" not in json.dumps(r)


def test_gate_policy_is_validated_and_formats_download(world):
    c, _s, _ds, _a = world
    good, _same, bad = _runs(world)
    assert c.post("/api/eval/gate", json={"candidate": bad, "baseline": good, "policy": {"min_item": 3}}).status_code == 422
    assert c.post("/api/eval/gate", json={"candidate": bad, "baseline": good, "policy": {"max_regression": {"*": 0.9}}}).json()["exit_code"] == 0
    assert c.post("/api/eval/gate", json={"candidate": "missing", "baseline": good}).status_code == 422
    md = c.post("/api/eval/gate?format=markdown", json={"candidate": bad, "baseline": good})
    assert md.headers["content-type"].startswith("text/markdown") and md.text.startswith("### Eval gate: REGRESSED") and "attachment" in md.headers["content-disposition"]
    xml = c.post("/api/eval/gate?format=junit", json={"candidate": bad, "baseline": good})
    assert ET.fromstring(xml.text).get("failures") == "7"
    assert c.post("/api/eval/gate?format=pdf", json={"candidate": bad, "baseline": good}).status_code == 422


@requires_postgres
def test_baseline_pins_live_in_the_eval_schema_and_survive_a_second_ensure():
    import psycopg
    from context_compiler import eval_gate as eg
    with scratch_dsn("cc_e6") as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            er.ensure_schema(conn)
            er.ensure_schema(conn)  # idempotent
            conn.execute("SELECT 1 FROM cc_eval_baselines LIMIT 1")
        import contextlib

        @contextlib.contextmanager
        def pool():
            with psycopg.connect(dsn, autocommit=True) as conn:
                yield conn
        store = er.PgStore(pool, workspace_id="ws_a")
        ds = ed.from_items("golden", [{"item_id": f"i{i:02d}", "input": "q", "expected_output": "a", "check": {"type": "exact", "expected": "a"}}
                                     for i in range(12)])
        rid = _run(store, ds)
        pin = eg.pin_run(store, "golden", rid, "svc", "alice")
        assert pin["run_id"] == rid
        assert eg.get_pin(er.PgStore(pool, workspace_id="ws_b"), "golden", "svc") is None  # another workspace sees nothing
        assert eg.clear_pin(store, "golden", "svc") and eg.get_pin(store, "golden", "svc") is None
