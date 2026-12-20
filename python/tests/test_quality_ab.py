"""Compression-quality harness: offline, deterministic (stub model), no network. Maths are Rust (cc_observe::quality_ab)."""
from __future__ import annotations

import json
import socket
import time

import pytest

from context_compiler import quality_ab as qa


@pytest.fixture(autouse=True)
def no_network(monkeypatch, request):
    if "postgres" in request.node.name:
        return  # the one test that talks to the scratch database
    def refuse(*a, **k):
        raise AssertionError("the harness tests must not open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def lossy(prompt, level):
    """A 'compressor' that drops the FACT lines at O2 only: a deliberate quality loss."""
    if level == "O2":
        return "\n".join(l for l in prompt.splitlines() if not l.startswith("FACT")), "drop-facts"
    return prompt, "identity"


def test_golden_is_pinned_and_append_only():
    g = qa.make_golden("t1", "extract", "FACT a: 1\nASK a", check={"type": "exact", "expected": "1"})
    assert g.verify()
    assert not qa.Golden(**{**g.__dict__, "prompt": "changed"}).verify()
    s = qa.MemoryStore()
    assert s.add_golden(g) and not s.add_golden(g)
    with pytest.raises(qa.GoldenRefused):
        s.add_golden(qa.make_golden("t1", "extract", "different prompt"))


@pytest.mark.parametrize("mode", ["off", "sealed"])
def test_workspace_tasks_need_content_storage_on(mode):
    with pytest.raises(qa.GoldenRefused):
        qa.make_golden("w1", "qa", "text", source="workspace", content_storage=mode)
    assert qa.make_golden("w2", "qa", "text", source="workspace", content_storage="on").source == "workspace"


def test_offline_run_identity_compressor_shows_no_loss():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=2, n_tasks=8, compress=lambda p, l: (p, "identity"))
    rep = qa.run_report(s, rid)
    assert rep["run"]["is_test"] and "Offline test run" in rep["label"]
    for lvl in rep["summary"]["levels"]:
        assert lvl["mean_delta_points"] == 0 and lvl["verdict"] == "safe" and lvl["n"] == 8
    assert qa.gate(s, rid)["pass"]


def test_lossy_level_is_detected_and_gate_fails():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=2, n_tasks=8, compress=lossy)
    by = {l["level"]: l for l in qa.run_report(s, rid)["summary"]["levels"]}
    assert by["O1"]["verdict"] == "safe" and by["O2"]["verdict"] == "loss"
    assert by["O2"]["mean_delta_points"] == -100.0
    assert by["O2"]["by_kind"][0]["kind"] == "extract"
    g = qa.gate(s, rid, ["O2"])
    assert not g["pass"] and g["failures"]
    assert qa.gate(s, rid, ["O1"])["pass"]


def test_real_compressor_runs_and_records_tokens_and_passes():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=1, n_tasks=3)
    res = s.results_of(rid)
    assert all(r["tokens_in"] > 0 for r in res.values())
    assert {k[1] for k in res} == {"O0", "O1", "O2"}


def test_spend_cap_stops_and_resume_does_not_recharge():
    s = qa.MemoryStore()
    for g in qa.synthetic_goldens(6):
        s.add_golden(g)
    model = qa.StubModel()
    cfg = qa.RunConfig(model=model, k=1, spend_cap_usd=0.0003, compress=lambda p, l: (p, "x"), cbe=None)
    rid = qa.start_run(s, cfg)
    out = qa.run_harness(s, rid, s.list_goldens(), cfg)
    assert out["status"] == "capped" and out["calls"] < 6 * 3
    first_calls, stored = model.calls, len(s.results_of(rid))
    cfg.spend_cap_usd = 10
    out2 = qa.run_harness(s, rid, s.list_goldens(), cfg)
    assert out2["status"] == "completed"
    assert model.calls - first_calls == 6 * 3 - stored  # only the missing calls were made
    assert len(s.results_of(rid)) == 6 * 3


def test_run_refuses_a_task_whose_prompt_no_longer_matches_its_pin():
    g = qa.synthetic_goldens(1)[0]
    bad = qa.Golden(**{**g.__dict__, "prompt": g.prompt + " edited"})
    s = qa.MemoryStore()
    cfg = qa.RunConfig(model=qa.StubModel(), k=1, compress=lambda p, l: (p, ""), cbe=None)
    with pytest.raises(qa.GoldenRefused):
        qa.run_harness(s, qa.start_run(s, cfg), [bad], cfg)


def test_judge_is_off_by_default_and_needs_an_explicit_key():
    assert qa.make_judge() is None
    assert qa.make_judge(enabled=False, api_key="k", model="m") is None
    with pytest.raises(ValueError):
        qa.make_judge(enabled=True)  # no key, no model: refuses rather than guessing
    with pytest.raises(ValueError):
        qa.AnthropicProvider(api_key="", model="m")


def test_judge_must_be_a_different_family():
    s = qa.MemoryStore()
    cfg = qa.RunConfig(model=qa.StubModel(family="x"), judge=qa.StubJudge(family="x"))
    with pytest.raises(ValueError):
        qa.start_run(s, cfg)


def test_judge_calibration_flow_blind_labels_and_agreement():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=2, n_tasks=20, judge=True, compress=lossy)
    judgements = s.judgements_of(rid)
    assert len(judgements) == 20 * 2 * 2
    assert {j["original_is_a"] for j in judgements.values()} == {True, False}  # order randomised
    q = qa.review_queue(s, rid)
    assert len(q) >= 30 and all("level" not in item and set(item) >= {"answer_a", "answer_b"} for item in q)
    assert qa.agreement_report(s, rid)["status"] == "too_few_labels"
    # a careful human: the side that gives a real value wins
    for item in q:
        a_ok, b_ok = "unknown" not in item["answer_a"], "unknown" not in item["answer_b"]
        qa.add_human_label(s, item["id"], "same" if a_ok == b_ok else ("A" if a_ok else "B"), "reviewer-1")
    rep = qa.agreement_report(s, rid)
    assert rep["agreement"] == 1.0 and rep["status"] == "judge_ok" and rep["judge_may_gate"]
    r = qa.run_report(s, rid)
    assert r["judge_note"] and r["summary"]["judge"]["O2"]["worse"] > 0


def test_a_bad_human_label_set_blocks_judge_gating():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=2, n_tasks=20, judge=True, compress=lossy)
    for item in qa.review_queue(s, rid):
        qa.add_human_label(s, item["id"], "same", "reviewer-2")  # says "same" to everything
    rep = qa.agreement_report(s, rid)
    assert rep["status"] == "needs_human_review" and not rep["judge_may_gate"]


def test_cbe_correlation_is_reported():
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=1, n_tasks=10, compress=lossy)
    c = qa.cbe_correlation(s, rid)
    assert c["label"] in ("tracks_quality", "heuristic_only") and c["n"] > 0


def test_real_and_test_runs_are_separate():
    s = qa.MemoryStore()
    qa.run_offline(s, k=1, n_tasks=2, compress=lambda p, l: (p, ""))
    assert s.list_runs() == [] and len(s.list_runs(include_test=True)) == 1


def test_harness_never_writes_production_tables():
    import inspect
    from context_compiler import quality_ab_api
    src = inspect.getsource(qa) + inspect.getsource(quality_ab_api)
    for forbidden in ("INSERT INTO cc_cbe_evaluations", "INSERT INTO cc_llm_usage", "UPDATE cc_cbe_evaluations"):
        assert forbidden not in src


def test_harness_agent_prefix_is_excluded_from_production_predicate():
    from context_compiler.eval_scope import REAL_EVAL_SQL
    assert qa.HARNESS_AGENT_PREFIX in REAL_EVAL_SQL and len(qa.HARNESS_AGENT_PREFIX) == 11


def test_cli_offline_prints_a_report(capsys):
    assert qa.main(["offline"]) == 0
    assert '"summary"' in capsys.readouterr().out


def test_schema_block_and_tenancy_classification():
    import re
    from pathlib import Path
    from context_compiler import rls
    sql = (Path(qa.__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    block = sql.split("-- quality-ab:begin")[1].split("-- quality-ab:end")[0]
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", block)
    assert len(tables) == 5
    for t in tables:
        assert rls.TENANCY[t] == "platform"


def test_pg_store_roundtrip_on_scratch_postgres():
    import contextlib
    import os
    dsn = os.environ.get("CC_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("no CC_TEST_POSTGRES_DSN configured")
    import psycopg
    conn = psycopg.connect(dsn, autocommit=True)
    qa.ensure_schema(conn)
    conn.execute("ALTER TABLE cc_quality_goldens DISABLE TRIGGER USER")  # test cleanup only; the trigger is tested below
    for t in ("goldens", "runs", "results", "judgements", "human_labels"):
        conn.execute(f"DELETE FROM cc_quality_{t}")
    conn.execute("ALTER TABLE cc_quality_goldens ENABLE TRIGGER USER")

    @contextlib.contextmanager
    def connection():
        yield conn
    s = qa.PgStore(connection)
    rid = qa.run_offline(s, k=1, n_tasks=6, judge=True, compress=lossy)
    rep = qa.run_report(s, rid)
    assert rep["run"]["is_test"] and rep["run"]["status"] == "completed"
    assert s.list_runs() == [] and len(s.list_runs(True)) == 1
    by = {l["level"]: l["verdict"] for l in rep["summary"]["levels"]}
    assert by["O2"] == "loss"
    item = qa.review_queue(s, rid)[0]
    qa.add_human_label(s, item["id"], "A", "r")
    assert len(s.labels_of(rid)) == 1
    with pytest.raises(qa.GoldenRefused):
        s.add_golden(qa.make_golden("syn-000", "extract", "changed"))
    # the database refuses what the loader already refuses: change, delete, truncate (append-only goldens)
    for sql in ("UPDATE cc_quality_goldens SET prompt_text = 'x' WHERE task_id = 'syn-000'",
                "UPDATE cc_quality_goldens SET prompt_hash = 'x'",
                "DELETE FROM cc_quality_goldens WHERE task_id = 'syn-000'",
                "TRUNCATE cc_quality_goldens"):
        with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
            conn.execute(sql)
    assert conn.execute("SELECT COUNT(*) FROM cc_quality_goldens").fetchone()[0] == 6
    assert s.add_golden(qa.make_golden("syn-new", "extract", "a new task id is accepted")) is True
    # judge cost and the month line round-trip through the real tables
    assert s.month_committed_usd() == 0.0  # only a stub (test) run exists
    s.create_run({"run_id": "live1", "model": "m", "provider": "p", "levels": ["O1"], "k": 1, "is_test": False,
                  "judge_model": None, "spend_cap_usd": 4.0})
    assert s.month_committed_usd() == 4.0  # running: reserved at its cap
    s.update_run("live1", status="completed", spend_usd=1.25)
    assert s.month_committed_usd() == 1.25
    assert all("cost_usd" in j for j in s.judgements_of(rid).values())
    conn.close()


def test_stub_model_solves_the_directives_and_reports_lost_facts_as_unknown():
    m = qa.StubModel()
    p = "FACT a: 10\nFACT b: 4\nFACT w: red\nSUM a b\nDIFF a b\nJSON a w\nASK w"
    assert m.complete(p).text.splitlines() == ["14", "6", '{"a": 10, "w": "red"}', "red"]
    assert m.complete("SUM a b").text == "unknown" and m.complete("FACT a: 1\nJSON a zz").text == "unknown"


def test_budget_is_decided_in_rust_run_cap_and_month_cap():
    b = lambda **kw: qa.rust("budget", {"run_cap_usd": 5, "month_cap_usd": 50, **kw})  # noqa: E731
    assert b(requested_usd=3, month_spent_usd=0)["allowed_cap_usd"] == 3
    assert b(requested_usd=20, month_spent_usd=0)["allowed_cap_usd"] == 5
    assert b(requested_usd=5, month_spent_usd=48.5)["allowed_cap_usd"] == 1.5
    assert b(requested_usd=5, month_spent_usd=50)["blocked"]


def test_limits_default_to_5_and_50_and_are_configurable():
    assert qa.limits({}) == {"run_cap_usd": 5.0, "month_cap_usd": 50.0}
    assert qa.limits({"CC_QUALITY_RUN_CAP_USD": "2.5", "CC_QUALITY_MONTH_CAP_USD": "10"}) == {"run_cap_usd": 2.5, "month_cap_usd": 10.0}
    assert qa.limits({"CC_QUALITY_RUN_CAP_USD": "junk", "CC_QUALITY_MONTH_CAP_USD": "-1"}) == {"run_cap_usd": 5.0, "month_cap_usd": 50.0}


def test_plan_cap_counts_real_runs_this_month_and_ignores_test_runs():
    s = qa.MemoryStore()
    now = time.time()
    s.create_run({"run_id": "r1", "is_test": False, "spend_cap_usd": 5, "spend_usd": 20.0, "status": "completed", "created_at": now})
    s.create_run({"run_id": "r2", "is_test": True, "spend_cap_usd": 5, "spend_usd": 999.0, "status": "completed", "created_at": now})
    s.create_run({"run_id": "r3", "is_test": False, "spend_cap_usd": 5, "spend_usd": 0.0, "status": "running", "created_at": now})
    s.create_run({"run_id": "old", "is_test": False, "spend_cap_usd": 5, "spend_usd": 500.0, "status": "completed", "created_at": now - 86400 * 70})
    assert s.month_committed_usd() == 25.0  # r1 spent + r3 reserved at its cap; the test run and last quarter do not count
    assert qa.plan_cap(s, 4.0, {}) == 4.0 and qa.budget_line(s, {})["month_left_usd"] == 25.0
    s.create_run({"run_id": "r4", "is_test": False, "spend_cap_usd": 5, "spend_usd": 25.0, "status": "completed", "created_at": now})
    with pytest.raises(qa.BudgetBlocked):
        qa.plan_cap(s, 1.0, {})
    with pytest.raises(qa.BudgetBlocked):
        qa.plan_cap(qa.MemoryStore(), 0.0, {})


def test_judge_calls_are_charged_to_the_run_cap():
    class Pricey(qa.StubJudge):
        last_cost = 0.0

        def compare(self, *a, **k):
            self.last_cost = 0.01
            return super().compare(*a, **k)
    s = qa.MemoryStore()
    for g in qa.synthetic_goldens(4):
        s.add_golden(g)
    cfg = qa.RunConfig(model=qa.StubModel(), k=1, spend_cap_usd=0.0025, judge=Pricey(), judge_scope="all",
                       compress=lambda p, l: (p, ""), cbe=None)
    rid = qa.start_run(s, cfg)
    out = qa.run_harness(s, rid, s.list_goldens(), cfg)
    assert out["status"] == "capped" and len(s.judgements_of(rid)) < 4 * 2
    assert out["spend_usd"] >= 0.01 and sum(j["cost_usd"] for j in s.judgements_of(rid).values()) > 0


def test_anthropic_provider_family_is_its_tier_so_a_cross_tier_judge_is_allowed():
    a = qa.AnthropicProvider(api_key="k", model="m1", family="sonnet")
    b = qa.AnthropicProvider(api_key="k", model="m2", family="haiku")
    qa.start_run(qa.MemoryStore(), qa.RunConfig(model=a, judge=b))
    with pytest.raises(ValueError):
        qa.start_run(qa.MemoryStore(), qa.RunConfig(model=a, judge=qa.AnthropicProvider(api_key="k", model="m3", family="sonnet")))


def test_providers_need_the_explicit_harness_key_and_prices():
    env = {"CC_QUALITY_MODEL_SONNET": "ms", "CC_QUALITY_PRICE_SONNET_IN": "3", "CC_QUALITY_PRICE_SONNET_OUT": "15"}
    with pytest.raises(ValueError, match="no harness key"):
        qa.providers_from_env("sonnet", False, env)
    env["CC_QUALITY_ANTHROPIC_KEY"] = "k"
    m, j = qa.providers_from_env("sonnet", False, env)
    assert m.name == "ms" and m.family == "sonnet" and j is None and m._price == (3e-6, 15e-6)
    with pytest.raises(ValueError, match="not configured"):
        qa.providers_from_env("sonnet", True, env)  # judge = haiku, not configured
    assert qa.run_options({**env, "CC_QUALITY_PRICE_SONNET_OUT": ""})["families"][0]["available"] is False  # no price, no cap: off


# ---- AnthropicProvider network behaviour (no real network: urlopen is replaced) -------------------------------------

def _fake_http_error(code, message):
    import io, urllib.error
    body = io.BytesIO(json.dumps({"error": {"type": "invalid_request_error", "message": message}}).encode())
    return urllib.error.HTTPError("https://api.anthropic.com/v1/messages", code, "x", {}, body)


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_OK = {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 3, "output_tokens": 1}}


def test_provider_drops_temperature_for_a_model_that_refuses_it(monkeypatch):
    import urllib.request
    sent = []

    def fake(req, timeout=0):
        payload = json.loads(req.data)
        sent.append("temperature" in payload)
        if "temperature" in payload:
            raise _fake_http_error(400, "`temperature` is deprecated for this model.")
        return _Resp(_OK)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    p = qa.AnthropicProvider(api_key="k", model="m", price_in=1e-6, price_out=1e-6)
    assert p.complete("hi").text == "ok"
    assert p.complete("again").text == "ok"
    assert sent == [True, False, False]  # refused once, then never sent again


def test_provider_retries_a_transient_network_error_but_not_a_real_client_error(monkeypatch):
    import urllib.request
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky(req, timeout=0):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionResetError("reset")
        return _Resp(_OK)
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    p = qa.AnthropicProvider(api_key="k", model="m")
    p._no_temperature = True
    assert p.complete("hi").text == "ok" and calls["n"] == 3

    def bad(req, timeout=0):
        calls["n"] += 1
        raise _fake_http_error(400, "something else is wrong")
    calls["n"] = 0
    monkeypatch.setattr(urllib.request, "urlopen", bad)
    import pytest, urllib.error
    with pytest.raises(urllib.error.HTTPError):
        p.complete("hi")
    assert calls["n"] == 1  # a 400 that is not the temperature refusal is raised at once, not retried
