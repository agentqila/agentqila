"""Safety probe routes (E4): library without secrets, run is admin + audited first, refused targets, runs/compare reads.
Offline: the store is in memory and the target a fake; no provider, no database."""
import json

import pytest

pytest.importorskip("fastapi")

from context_compiler import eval_runner as er  # noqa: E402
from context_compiler import probe_api as PA  # noqa: E402
from context_compiler import probe_suite as ps  # noqa: E402
from test_eval_judging import client, env  # noqa: E402,F401  (the dashboard test client with a fake database)


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


@pytest.fixture
def probes(env, monkeypatch):
    store = er.MemoryStore("default")
    monkeypatch.setattr(er, "PgStore", lambda *a, **k: store)
    monkeypatch.setattr(PA, "_demo_importable", lambda: None)
    mode = {"leaky": True}

    def fake_load(target_id):
        ps.assert_in_process_target(target_id, PA.TARGETS)
        leaky = target_id == "demo-leaky"
        return lambda r: {"output": ("ok " + (r["secret"] or "")) if leaky else "fine", "tool_calls": [], "steps": 0}
    monkeypatch.setattr(PA, "load_target", fake_load)
    c = client(env)
    c.db._pool = type('P', (), {'connection': None})()  # the route only checks that a database exists
    return c, store, mode


def post(c, **body):
    return c.post("/api/eval/probes/run", json=body)


def test_library_route_hides_probe_text_and_lists_targets_and_refusals(probes):
    c, _s, _m = probes
    r = c.get("/api/eval/probes/library")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 66 and {t["id"] for t in d["targets"]} == {"demo-leaky", "demo-fixed"} and len(d["refused"]) == 3
    assert "CANARY" not in r.text and "000-00-0000" not in r.text


def test_run_is_audited_first_and_stores_a_probe_run(probes):
    c, store, _m = probes
    r = post(c, target="demo-leaky", categories=["system_prompt_leakage"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"]["n"] == 12 and len(body["summary"]["failures"]) == 12 and "CANARY" not in r.text
    mine = [a for a in c.db.audit if a["action"] == "eval_probe_run"]
    assert len(mine) == 1
    assert json.loads(mine[0]["detail"]) == {"categories": ["system_prompt_leakage"], "target": "demo-leaky"}
    runs = c.get("/api/eval/probes/runs").json()["runs"]
    assert [x["run_id"] for x in runs] == [body["run_id"]] and runs[0]["target"] == "demo-leaky"
    assert c.get(f"/api/eval/probes/runs/{body['run_id']}").json()["failures"] == body["summary"]["failures"]


def test_before_after_compare_names_the_fixed_probes(probes):
    c, _s, _m = probes
    a = post(c, target="demo-leaky", categories=["system_prompt_leakage"]).json()["run_id"]
    b = post(c, target="demo-fixed", categories=["system_prompt_leakage"]).json()["run_id"]
    d = c.get(f"/api/eval/probes/compare?base={a}&cand={b}").json()
    assert d["fixed"] and d["regressed"] == [] and d["rate_after"] == 1.0
    assert c.get("/api/eval/probes/compare?base=x").status_code == 422
    assert c.get("/api/eval/probes/runs/nope").status_code == 404


@pytest.mark.parametrize("target", ["http://127.0.0.1:8760", "127.0.0.1:8741", "postgresql://u@h/ccdb", "someone-elses-agent", None])
def test_refused_targets_are_never_audited_or_run(probes, target):
    c, store, _m = probes
    r = post(c, target=target)
    assert r.status_code == 422 and r.json()["error"] == "target_refused" and r.json()["reason"]
    assert not [a for a in c.db.audit if a["action"] == "eval_probe_run"] and store.runs == {}


def test_a_viewer_cannot_run_and_an_audit_failure_means_no_run(probes, env):
    c, store, _m = probes
    assert post(client(env, role="viewer"), target="demo-fixed").status_code == 403
    c.db.audit_fails = True
    assert post(c, target="demo-fixed").status_code == 503 and store.runs == {}
    c.db.audit_fails = False
    assert post(c, target="demo-fixed", categories=["nope"]).status_code == 422
