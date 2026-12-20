"""The compression-quality harness through the real FastAPI app (srv.create_app + TestClient): permissions by role,
the run form's validation, the spend limits, the blind review queue and labels, the budget line. No network, no
database: the store is in memory and the model providers are the offline stubs."""
from __future__ import annotations

import socket

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import quality_ab as qa  # noqa: E402
from context_compiler import quality_ab_api as api  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real = socket.socket.connect

    def guarded(self, addr, *a):
        if not (isinstance(addr, tuple) and addr and addr[0] in ("127.0.0.1", "::1", "localhost")):
            raise AssertionError("the harness tests must not open a network connection")
        return real(self, addr, *a)  # loopback only (the event loop's own socketpair)
    monkeypatch.setattr(socket.socket, "connect", guarded)


class _DB:
    read_only = False

    def __init__(self):
        self.store = qa.MemoryStore()

    def reap_stale_spans(self, *a, **k):
        return 0

    def quality_ab_store(self):
        return self.store


def _app(monkeypatch, role="admin", env=None):
    db = _DB()
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    for k in ("CC_QUALITY_ANTHROPIC_KEY", "CC_QUALITY_RUN_CAP_USD", "CC_QUALITY_MONTH_CAP_USD"):
        monkeypatch.delenv(k, raising=False)
    for fam in ("SONNET", "HAIKU"):
        for k in ("MODEL", "PRICE_%s_IN" % fam, "PRICE_%s_OUT" % fam):
            monkeypatch.delenv(f"CC_QUALITY_{k}" if k != "MODEL" else f"CC_QUALITY_MODEL_{fam}", raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    # providers and the background thread: stubs, run inline
    monkeypatch.setattr(api, "spawn", lambda fn: fn())
    def fake(family, judge):
        m = qa.StubModel(name=f"fake-{family}", family=family)
        m.live = True  # stands in for a paid model: the run is a real (non-test) run, with no network
        return m, (qa.StubJudge(family="other") if judge else None)
    monkeypatch.setattr(api, "make_providers", fake)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token(*_account(role))
    return c, db


def _account(role: str) -> tuple:
    """(username, role) of a signed-in account with that role in the throwaway user store."""
    import os
    import secrets
    from pathlib import Path

    from context_compiler.dashboard.auth import UserStore
    name = "test" if role == "admin" else f"qa-{role}"
    store = UserStore(Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
    if store.get_user(name) is None:
        store.create_user(name, secrets.token_urlsafe(18), role)
    return name, role


CONFIGURED = {"CC_QUALITY_ANTHROPIC_KEY": "sk-test-not-real", "CC_QUALITY_MODEL_SONNET": "m-son", "CC_QUALITY_MODEL_HAIKU": "m-hai",
              "CC_QUALITY_PRICE_SONNET_IN": "3", "CC_QUALITY_PRICE_SONNET_OUT": "15",
              "CC_QUALITY_PRICE_HAIKU_IN": "1", "CC_QUALITY_PRICE_HAIKU_OUT": "5"}


def test_routes_are_classified_and_served_by_the_real_app(monkeypatch):
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ORG, ROUTE_SCOPES
    c, _ = _app(monkeypatch)
    served = {(m, r.path) for r in c.app.routes for m in getattr(r, "methods", None) or () if r.path.startswith("/api/quality-ab/")}
    assert len(served) == 9
    for k in served:
        assert k in ROUTE_PERMISSIONS, k
        assert ROUTE_SCOPES[k] == ORG, k
    assert ROUTE_PERMISSIONS[("POST", "/api/quality-ab/runs")] == "config"
    assert ROUTE_PERMISSIONS[("GET", "/api/quality-ab/budget")] == "read"


def test_roles_viewer_reads_options_but_cannot_start_or_read_content(monkeypatch):
    c, _ = _app(monkeypatch, role="viewer")
    assert c.get("/api/quality-ab/options").status_code == 200
    assert c.get("/api/quality-ab/budget").status_code == 200
    assert c.get("/api/quality-ab/runs").status_code == 403  # stored prompts and answers
    assert c.post("/api/quality-ab/runs", json={"family": "stub", "levels": ["O1"]}).status_code == 403
    assert c.post("/api/quality-ab/labels", json={}).status_code == 403
    anon = TestClient(c.app, raise_server_exceptions=False)
    assert anon.get("/api/quality-ab/budget").status_code in (401, 403)


def test_options_expose_booleans_never_keys_or_prices(monkeypatch):
    c, _ = _app(monkeypatch, env=CONFIGURED)
    d = c.get("/api/quality-ab/options").json()
    assert d["key_present"] is True and {f["id"]: f["available"] for f in d["families"]} == {"sonnet": True, "haiku": True}
    assert d["golden_set"]["count"] == 180 and d["golden_set"]["synthetic"] is True
    assert d["limits"] == {"run_cap_usd": 5.0, "month_cap_usd": 50.0}
    text = c.get("/api/quality-ab/options").text
    for secret in ("sk-test-not-real", "m-son", "m-hai"):
        assert secret not in text
    c2, _ = _app(monkeypatch)  # nothing configured
    d2 = c2.get("/api/quality-ab/options").json()
    assert d2["key_present"] is False and not any(f["available"] for f in d2["families"])


def test_real_run_refused_without_key_or_configuration(monkeypatch):
    c, db = _app(monkeypatch)
    r = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 1})
    assert r.status_code == 400 and "harness key" in r.json()["error"]
    assert db.store.runs == {}
    c, db = _app(monkeypatch, env={"CC_QUALITY_ANTHROPIC_KEY": "sk-x"})  # key but no model / prices
    assert c.post("/api/quality-ab/runs", json={"family": "haiku", "levels": ["O1"], "k": 1, "spend_cap_usd": 1}).status_code == 400


def test_judge_needs_the_key_and_the_other_tier(monkeypatch):
    env = {k: v for k, v in CONFIGURED.items() if "HAIKU" not in k}  # judge for sonnet is haiku: not configured
    c, db = _app(monkeypatch, env=env)
    r = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 1, "judge": True})
    assert r.status_code == 400 and "judge" in r.json()["error"]
    assert db.store.runs == {}
    ok = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 1, "judge": False})
    assert ok.status_code == 200 and ok.json()["is_test"] is False


@pytest.mark.parametrize("body", [
    {"family": "stub", "levels": [], "k": 1, "spend_cap_usd": 1},
    {"family": "stub", "levels": ["O9"], "k": 1, "spend_cap_usd": 1},
    {"family": "stub", "levels": ["O1"], "k": 0, "spend_cap_usd": 1},
    {"family": "stub", "levels": ["O1"], "k": 9, "spend_cap_usd": 1},
    {"family": "stub", "levels": ["O1"], "k": "x", "spend_cap_usd": 1},
    {"family": "gpt", "levels": ["O1"], "k": 1, "spend_cap_usd": 1},
])
def test_run_form_validation(monkeypatch, body):
    c, db = _app(monkeypatch, env=CONFIGURED)
    assert c.post("/api/quality-ab/runs", json=body).status_code == 400
    assert db.store.runs == {}


def test_stub_run_through_the_app_is_a_hidden_test_run_with_a_report(monkeypatch):
    c, db = _app(monkeypatch)
    r = c.post("/api/quality-ab/runs", json={"family": "stub", "levels": ["O1", "O2"], "k": 1, "spend_cap_usd": 1, "judge": True})
    assert r.status_code == 200
    rid = r.json()["run_id"]
    assert c.get("/api/quality-ab/runs").json()["runs"] == []  # test runs are hidden by default
    listed = c.get("/api/quality-ab/runs?include_test=true").json()["runs"]
    assert [x["run_id"] for x in listed] == [rid] and listed[0]["status"] == "completed"
    rep = c.get(f"/api/quality-ab/runs/{rid}").json()
    assert rep["run"]["is_test"] and [l["level"] for l in rep["summary"]["levels"]] == ["O1", "O2"]
    assert all(l["n"] == 180 for l in rep["summary"]["levels"])
    assert c.get("/api/quality-ab/runs/nope").status_code == 404


def test_real_run_is_cut_to_the_run_cap_and_counts_against_the_month(monkeypatch):
    c, db = _app(monkeypatch, env={**CONFIGURED, "CC_QUALITY_RUN_CAP_USD": "2", "CC_QUALITY_MONTH_CAP_USD": "3"})
    r = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 99})
    assert r.status_code == 200
    run = db.store.get_run(r.json()["run_id"])
    assert run["spend_cap_usd"] == 2.0 and run["is_test"] is False
    # StubModel is free, so the stub "real" run spent ~nothing: force a month nearly used up
    db.store.update_run(run["run_id"], spend_usd=2.0, status="completed")
    line = c.get("/api/quality-ab/budget").json()
    assert line["month_spent_usd"] == 2.0 and line["month_left_usd"] == 1.0 and line["run_cap_usd"] == 2.0
    r2 = c.post("/api/quality-ab/runs", json={"family": "haiku", "levels": ["O1"], "k": 1, "spend_cap_usd": 99})
    assert db.store.get_run(r2.json()["run_id"])["spend_cap_usd"] == 1.0  # what is left of the month
    db.store.update_run(r2.json()["run_id"], spend_usd=1.0, status="completed")
    r3 = c.post("/api/quality-ab/runs", json={"family": "haiku", "levels": ["O1"], "k": 1, "spend_cap_usd": 1})
    assert r3.status_code == 400 and "used up" in r3.json()["error"]
    assert c.get("/api/quality-ab/budget").json()["blocked"] is True


def test_a_running_real_run_reserves_its_cap_so_two_cannot_overspend(monkeypatch):
    c, db = _app(monkeypatch, env={**CONFIGURED, "CC_QUALITY_RUN_CAP_USD": "5", "CC_QUALITY_MONTH_CAP_USD": "6"})
    monkeypatch.setattr(api, "spawn", lambda fn: None)  # the first run stays "running"
    a = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 5}).json()["run_id"]
    assert db.store.get_run(a)["status"] == "running"
    b = c.post("/api/quality-ab/runs", json={"family": "sonnet", "levels": ["O1"], "k": 1, "spend_cap_usd": 5}).json()["run_id"]
    assert db.store.get_run(b)["spend_cap_usd"] == 1.0


def test_blind_review_queue_labels_and_agreement_through_the_app(monkeypatch):
    c, db = _app(monkeypatch)
    rid = c.post("/api/quality-ab/runs", json={"family": "stub", "levels": ["O1"], "k": 1, "spend_cap_usd": 1, "judge": True}).json()["run_id"]
    # make O1 lose information for a few tasks so there is something to disagree about
    q = c.get(f"/api/quality-ab/review-queue?run_id={rid}").json()["queue"]
    assert q and all(set(i) == {"id", "kind", "task", "answer_a", "answer_b"} for i in q), "blind: no level, no side"
    assert c.post("/api/quality-ab/labels", json={"pair_id": q[0]["id"], "label": "bad"}).status_code == 400
    assert c.post("/api/quality-ab/labels", json={"pair_id": "x|y", "label": "A"}).status_code == 400
    assert c.post("/api/quality-ab/labels", json={"pair_id": f"{rid}|nope|O1|0", "label": "A"}).status_code == 404
    for item in q:
        assert c.post("/api/quality-ab/labels", json={"pair_id": item["id"], "label": "same"}).json() == {"ok": True}
    assert {v["labeller"] for v in db.store.labels.values()} == {"owner"}  # the owner labels by default
    assert len(c.get(f"/api/quality-ab/review-queue?run_id={rid}").json()["queue"]) == 0
    ag = c.get("/api/quality-ab/agreement").json()
    assert ag["n"] == len(q) and ag["status"] in ("judge_ok", "needs_human_review", "too_few_labels")


def test_database_missing_answers_503(monkeypatch):
    monkeypatch.setattr(srv, "_get_db", lambda dsn: None)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    assert c.get("/api/quality-ab/budget").status_code == 503
    assert c.post("/api/quality-ab/runs", json={"family": "stub", "levels": ["O1"], "k": 1, "spend_cap_usd": 1}).status_code == 503
