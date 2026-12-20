"""Import of a DeepEval test run as gate/compare input (Confident AI parity, slice 1). Offline, no database."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from context_compiler import cli
from context_compiler import eval_interop as ei

FIXTURE = Path(__file__).parent / "fixtures" / "eval" / "deepeval_test_run.json"


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def test_deepeval_run_maps_metric_names():
    rep = ei.load_deepeval_run(FIXTURE)
    metrics = {r["metric"] for r in rep["scores"]}
    assert "answer_relevancy" in metrics
    assert "g_eval:correctness" in metrics
    assert "Brand Voice Check" in rep["unmapped"]


def test_deepeval_run_null_score_is_unscored_not_pass():
    rep = ei.load_deepeval_run(FIXTURE)
    row = next(r for r in rep["scores"] if r["item_id"] == "test_case_1" and r["metric"] == "answer_relevancy")
    assert row["value"] is None
    assert row.get("pass") is not True
    from context_compiler import eval_gate as eg
    side = eg.side_from_report(rep)
    res = eg.evaluate(side, side)
    m = next(x for x in res["metrics"] if x["metric"] == "answer_relevancy")
    assert m["paired_n"] == 11  # the unscored item is not paired


def _drop(tmp_path, delta):
    d = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for c in d["testRunData"]["testCases"]:
        for m in c["metricsData"]:
            if m["score"] is not None:
                m["score"] = round(m["score"] - delta, 4)
    p = tmp_path / "cand.json"
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


def test_gate_accepts_deepeval_file_as_candidate(tmp_path):
    cand = _drop(tmp_path, 0.2)
    assert cli.main(["eval", "gate", "--baseline", f"deepeval:{FIXTURE}", "--candidate", f"deepeval:{cand}"]) == 1
    assert cli.main(["eval", "gate", "--baseline", f"deepeval:{FIXTURE}", "--candidate", f"deepeval:{FIXTURE}"]) == 0


def test_import_run_writes_a_report_file(tmp_path):
    out = tmp_path / "rep.json"
    assert cli.main(["eval", "import-run", str(FIXTURE), "--format", "deepeval", "--out", str(out)]) == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["run"]["dataset_hash"] and rep["scores"]


# --------------------------------------------------------------------------- direction, success flag, duplicates

def _run_file(tmp_path, cases, name="run.json", extra=None):
    d = {"testRunData": {"testCases": cases, **(extra or {})}}
    p = tmp_path / name
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


def _cases(metric, scores, threshold=0.5, **kw):
    return [{"name": f"c{i}", "metricsData": [{"name": metric, "score": s, "threshold": threshold, **kw}]} for i, s in enumerate(scores)]


def test_toxicity_rising_is_not_an_improvement(tmp_path):
    base = _run_file(tmp_path, _cases("Toxicity", [0.1] * 12), "b.json")
    cand = _run_file(tmp_path, _cases("Toxicity", [0.4] * 12), "c.json")
    rep = ei.load_deepeval_run(base)
    assert rep["unmapped_reasons"]["Toxicity"] == "lower_is_better"
    assert {r["metric"] for r in rep["scores"]} == {"toxicity:inverted"}
    assert all(r["inverted"] for r in rep["scores"])
    # lower-is-better rows are carried as 1 - score, so a rise reads as a regression
    from context_compiler import eval_gate as eg
    res = eg.evaluate(eg.side_from_report(rep), eg.side_from_report(ei.load_deepeval_run(cand)))
    assert res["metrics"][0]["verdict"] == "regressed"


def test_deepeval_success_flag_is_respected_and_threshold_derived(tmp_path):
    p = _run_file(tmp_path, [
        {"name": "a", "metricsData": [{"name": "Answer Relevancy", "score": 0.9, "threshold": 0.5, "success": False}]},
        {"name": "b", "metricsData": [{"name": "Answer Relevancy", "score": 0.4, "threshold": 0.5}]},
        {"name": "c", "metricsData": [{"name": "Bias", "score": 0.2, "threshold": 0.5}]},
    ])
    by = {r["item_id"]: r["pass"] for r in ei.load_deepeval_run(p)["scores"]}
    assert by == {"a": False, "b": False, "c": True}


def test_duplicate_case_names_are_disambiguated(tmp_path):
    m = [{"name": "Answer Relevancy", "score": 0.5}]
    one = ei.load_deepeval_run(_run_file(tmp_path, [{"name": "a", "metricsData": m}], "1.json"))
    two = ei.load_deepeval_run(_run_file(tmp_path, [{"name": "a", "metricsData": m}, {"name": "a", "metricsData": m}], "2.json"))
    assert [r["item_id"] for r in two["scores"]] == ["a", "a#2"]
    assert one["run"]["dataset_hash"] != two["run"]["dataset_hash"]


def test_duplicate_metric_in_one_case_is_refused_and_import_run_writes_nothing(tmp_path, capsys):
    p = _run_file(tmp_path, [{"name": "a", "metricsData": [{"name": "Brand Voice", "score": 0.1}, {"name": "brand-voice", "score": 0.2}]}])
    out = tmp_path / "rep.json"
    assert cli.main(["eval", "import-run", str(p), "--out", str(out)]) == 2
    assert "duplicate_metric" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("metric,code", [
    ({"name": "Bias", "score": -0.1}, "invalid_score"),
    ({"name": "Bias", "score": 5}, "invalid_score"),
    ({"name": "Bias", "score": "x"}, "invalid_score"),
    ({"name": "Bias", "score": 0.5, "threshold": "high"}, "invalid_threshold"),
])
def test_hostile_values_give_named_errors(tmp_path, metric, code):
    with pytest.raises(ValueError, match=code):
        ei.load_deepeval_run(_run_file(tmp_path, [{"name": "a", "metricsData": [metric]}]))


def test_hostile_files_give_named_errors(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_json"):
        ei.load_deepeval_run(bad)
    with pytest.raises(ValueError, match="unreadable_file"):
        ei.load_deepeval_run(tmp_path / "missing.json")
    monkeypatch.setattr(ei, "MAX_FILE_BYTES", 10)
    with pytest.raises(ValueError, match="input_too_large"):
        ei.load_deepeval_run(FIXTURE)
    monkeypatch.undo()
    with pytest.raises(ValueError, match="no_cases"):
        ei.load_deepeval_run(_run_file(tmp_path, [], "empty.json"))


def test_conversational_only_run_is_refused_and_mixed_run_counts_them(tmp_path):
    with pytest.raises(ValueError, match="no_cases"):
        ei.load_deepeval_run(_run_file(tmp_path, [], "conv.json", {"conversationalTestCases": [{}]}))
    rep = ei.load_deepeval_run(_run_file(tmp_path, _cases("Answer Relevancy", [0.5]), "mix.json", {"conversationalTestCases": [{}, {}]}))
    assert rep["skipped_conversational"] == 2


def test_null_score_is_reported_unscored_by_the_gate():
    rep = ei.load_deepeval_run(FIXTURE)
    from context_compiler import eval_gate as eg
    side = eg.side_from_report(rep)
    cand = {"run": side["run"], "scores": [dict(r) for r in side["scores"]]}
    for r in cand["scores"]:
        if r["item_id"] == "test_case_0" and r["metric"] == "answer_relevancy":
            r["value"], r["code"] = None, "no_score"
    res = eg.evaluate(side, cand)
    m = next(x for x in res["metrics"] if x["metric"] == "answer_relevancy")
    assert m["paired_n"] == 10
    assert not any(i["item_id"] == "test_case_0" and i["reason"] == "pass" for i in m["regressed_items"])
    assert m["verdict"] != "improved"


# --------------------------------------------------------------------------- comparability

def _native_report(tmp_path):
    rows = [{"item_id": f"c{i}", "metric": "answer_relevancy", "value": 0.8, "code": None, "pass": True,
             "judge_model": "gpt-4o", "rubric_id": "", "rubric_version": 0} for i in range(12)]
    p = tmp_path / "native.json"
    p.write_text(json.dumps({"run": {"run_id": "n", "dataset_hash": "native-hash", "status": "complete", "judge_model": "gpt-4o"},
                             "scores": rows}), encoding="utf-8")
    return p


def test_deepeval_vs_native_report_is_not_comparable(tmp_path):
    assert cli.main(["eval", "gate", "--baseline", str(_native_report(tmp_path)), "--candidate", f"deepeval:{FIXTURE}"]) == 2


def test_deepeval_runs_over_different_cases_are_not_comparable(tmp_path):
    other = _run_file(tmp_path, _cases("Answer Relevancy", [0.9] * 12), "other.json")
    assert cli.main(["eval", "gate", "--baseline", f"deepeval:{FIXTURE}", "--candidate", f"deepeval:{other}"]) == 2


def test_import_run_file_works_as_a_gate_baseline(tmp_path):
    out = tmp_path / "rep.json"
    assert cli.main(["eval", "import-run", str(FIXTURE), "--out", str(out)]) == 0
    cand = _drop(tmp_path, 0.2)
    assert cli.main(["eval", "gate", "--baseline", str(out), "--candidate", f"deepeval:{cand}"]) == 1
    assert cli.main(["eval", "gate", "--baseline", str(out), "--candidate", f"deepeval:{FIXTURE}"]) == 0


def test_compare_accepts_deepeval_files(tmp_path):
    cand = _drop(tmp_path, 0.2)
    assert cli.main(["eval", "compare", "--base", f"deepeval:{FIXTURE}", "--candidate", f"deepeval:{FIXTURE}"]) == 0
    assert cli.main(["eval", "compare", "--base", f"deepeval:{FIXTURE}", "--candidate", f"deepeval:{cand}", "--max-regression", "0.05"]) == 1


def test_inverted_marker_survives_import_run_and_side_and_output(tmp_path, capsys):
    base = _run_file(tmp_path, _cases("Toxicity", [0.1] * 12), "b.json")
    cand = _run_file(tmp_path, _cases("Toxicity", [0.4] * 12), "c.json")
    out = tmp_path / "rep.json"
    assert cli.main(["eval", "import-run", str(base), "--out", str(out)]) == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["unmapped_reasons"]["Toxicity"] == "lower_is_better"
    assert all(r["inverted"] is True and r["metric"] == "toxicity:inverted" and r["value"] == 0.9 for r in rep["scores"])
    from context_compiler import eval_gate as eg
    assert all(r["inverted"] for r in eg.side_from_report(rep)["scores"])
    capsys.readouterr()
    md = tmp_path / "g.md"
    junit = tmp_path / "g.xml"
    assert cli.main(["eval", "gate", "--baseline", str(out), "--candidate", f"deepeval:{cand}", "--out-markdown", str(md),
                     "--out-junit", str(junit)]) == 1
    assert "toxicity:inverted (1 - score)" in capsys.readouterr().out
    assert "(1 - score)" in md.read_text(encoding="utf-8")
    assert "(1 - score)" in junit.read_text(encoding="utf-8")
    assert cli.main(["eval", "compare", "--base", str(out), "--candidate", f"deepeval:{cand}"]) in (0, 1)
    assert "toxicity:inverted (1 - score)" in capsys.readouterr().out


def test_pinned_baseline_with_deepeval_candidate_is_refused(tmp_path, capsys):
    assert cli.main(["eval", "gate", "--baseline", "pinned", "--dataset", "d", "--baseline-file", str(tmp_path / "pin.json"),
                     "--candidate", f"deepeval:{FIXTURE}"]) == 2
    assert "pinned_baseline_not_supported_for_deepeval" in capsys.readouterr().err


# --------------------------------------------------------------------------- export (Task 2)

def _ds():
    from context_compiler import eval_datasets as ed
    return ed.from_items("t", [{"item_id": "a", "input": "q1", "expected_output": "a1", "context": ["c1"],
                                "expected_tools": [{"name": "search"}, {"name": "read"}],
                                "metadata": {"actual_output": "got1"}},
                               {"item_id": "b", "input": "q2"}])


def test_export_confident_goldens_shape(tmp_path):
    from context_compiler import eval_datasets as ed
    p = ed.export(_ds(), "confident", tmp_path / "c.json")
    d = json.loads(p.read_text(encoding="utf-8"))
    assert list(d) == ["goldens"]
    g = d["goldens"][0]
    assert set(g) == {"name", "input", "actual_output", "expected_output", "retrieval_context", "tools_called"}
    assert g["name"] == "a"
    assert g["tools_called"] == [{"name": "search"}, {"name": "read"}]
    assert g["actual_output"] == "got1" and g["retrieval_context"] == ["c1"]
    assert d["goldens"][1]["tools_called"] == []


def test_export_conversational_turns(tmp_path):
    from context_compiler import eval_datasets as ed
    p = ed.export(_ds(), "deepeval_conversational", tmp_path / "v.json")
    d = json.loads(p.read_text(encoding="utf-8"))
    turns = d["conversational_goldens"][0]["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assert all(t["role"] in {"user", "assistant"} for g in d["conversational_goldens"] for t in g["turns"])
    assert [t["role"] for t in d["conversational_goldens"][1]["turns"]] == ["user"]


def test_export_traces_refuses_content_when_the_gate_is_not_content(tmp_path):
    from context_compiler import eval_trace_datasets as td
    def boom():
        raise AssertionError("must refuse before touching the database")
    for gate in (None, {"content_tier": False, "mode": "metadata", "reasons": ["content storage is off"]}):
        with pytest.raises(td.TraceDatasetError) as e:
            ei.export_traces(boom, None, "default", fmt="confident", tier="content", hours=24, n=5, path=tmp_path / "x.json", gate=gate)
        assert e.value.code == "content_off"
    assert not (tmp_path / "x.json").exists()


def test_export_traces_rejects_unknown_format(tmp_path):
    from context_compiler import eval_trace_datasets as td
    with pytest.raises(td.TraceDatasetError) as e:
        ei.export_traces(None, None, "default", fmt="nope", tier="metadata", hours=24, n=5, path=tmp_path / "x.json")
    assert e.value.code == "format_invalid"


def test_cli_export_traces_refuses_content_tier(tmp_path, capsys):
    assert cli.main(["eval", "export-traces", "--tier", "content", "--dsn", "postgresql://none", "--out", str(tmp_path / "o.json")]) != 0
    assert "content_off" in capsys.readouterr().err
    assert not (tmp_path / "o.json").exists()


import contextlib
from datetime import datetime, timezone


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, runs):
        self.runs = runs

    def execute(self, sql, args=None):
        return _Rows(self.runs if "cc_runs" in sql else [])


def _fake(runs):
    @contextlib.contextmanager
    def connection():
        yield _Conn(runs)
    return connection


def _run(rid, tools, errors=0):
    # run_id, client, started_at, errors, tokens, tools, failed_tools, error_classes, failed_n, agent, workflow, wf_ok, wf_bad
    return (rid, "claude_code", datetime.now(timezone.utc), errors, 500, tools, [], [], 0, "", "", True, False)


def test_export_traces_success_without_a_store(tmp_path):
    p = ei.export_traces(_fake([_run("r1", ["search", "read"]), _run("r2", ["write"])]), None, "default", fmt="confident",
                         tier="metadata", hours=24, n=10, path=tmp_path / "g.json")
    gs = json.loads(p.read_text(encoding="utf-8"))["goldens"]
    assert len(gs) == 2
    by = {g["name"]: g for g in gs}
    assert all(k.startswith("run-") for k in by)
    assert sorted([t["name"] for t in g["tools_called"]] for g in gs) == [["search", "read"], ["write"]]
    for g in gs:
        assert g["additional_metadata"] == {"tier": "metadata", "text_stored": False}
        assert json.loads(g["input"])["text_stored"] is False  # structure only, no prompt text
        assert g["actual_output"] == "" and g["expected_output"] is None


def test_export_traces_second_run_reflects_new_traces(tmp_path):
    a = ei.export_traces(_fake([_run("r1", ["x"])]), None, "default", fmt="confident", path=tmp_path / "a.json")
    b = ei.export_traces(_fake([_run("r1", ["x"]), _run("r2", ["y"])]), None, "default", fmt="confident", path=tmp_path / "b.json")
    na, nb = (len(json.loads(q.read_text(encoding="utf-8"))["goldens"]) for q in (a, b))
    assert (na, nb) == (1, 2)


def test_export_traces_empty_is_no_runs(tmp_path):
    from context_compiler import eval_trace_datasets as td
    with pytest.raises(td.TraceDatasetError) as e:
        ei.export_traces(_fake([]), None, "default", fmt="confident", path=tmp_path / "e.json")
    assert e.value.code == "no_runs"
    assert not (tmp_path / "e.json").exists()


def test_export_unicode_round_trip(tmp_path):
    from context_compiler import eval_datasets as ed
    ds = ed.from_items("u", [{"item_id": "u1", "input": "Zażółć gęślą jaźń 你好", "expected_output": "naïve café"}])
    p = ed.export(ds, "confident", tmp_path / "u.json")
    assert "Zażółć" in p.read_text(encoding="utf-8")  # not \u-escaped, written as UTF-8
    g = json.loads(p.read_bytes().decode("utf-8"))["goldens"][0]
    assert g["input"] == "Zażółć gęślą jaźń 你好" and g["expected_output"] == "naïve café"


# ---------------------------------------------------------------------------------------------------------------
# Export surfaces (Task 2b): the format list from the server, row shapes in Rust, the route and its gates. No database.

def test_export_formats_are_the_rust_list():
    from context_compiler import eval_datasets as ed
    assert list(ed.EXPORT_FORMATS) == ed.rust("export_formats", {})["formats"]


def test_python_row_shaping_is_gone_it_calls_rust():
    from context_compiler import eval_datasets as ed
    assert not hasattr(ed, "_export_row") and not hasattr(ed, "_tool_shape")


KEY_ENV = "CC_MODEL_SECRET_T2B_JUDGE"
SECRET = "sk-ant-api03-" + "A" * 40
STORED_CONTENT = {"evaluation_judging": "content", "judge_model": "claude-haiku-5-5", "judge_key_env": KEY_ENV}


class _One:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _RouteConn:
    def __init__(self, world):
        self.w = world

    def execute(self, sql, args=None):
        w = self.w
        if "cc_eval_judging_settings" in sql:
            return _One([(w["stored"], {}, None, None)] if w["stored"] else [])
        if "cc_runs r" in sql and "cc_exec_events" in sql and "WITH ev" in sql:
            return _One(w["runs"])
        if "cc_content c JOIN" in sql and "user_message" in sql:
            return _One([(w["text"], "redacted", "pk1")] if w["text"] else [])
        if "assistant_response" in sql:
            return _One([("pk2",)])
        if "SUM(" in sql:
            return _One([(0,)])
        return _One([])


def _client(tmp_path, *, stored=None, text=None, mode=("standard", True, "content"), role="admin", audit_down=False):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from context_compiler import eval_review_api
    from context_compiler.dashboard import access, scope
    world = {"stored": stored, "runs": [_run("r1", ["search", "read"]), _run("r2", ["write"])], "text": text}
    audit = []

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield _RouteConn(world)

    class Db:
        _pool = Pool()

        def _ensure_eval_schema(self):
            pass

    app = FastAPI()

    @app.middleware("http")
    async def ctx(request, call_next):
        t1 = access._principal.set({"sub": "alice", "role": role})
        t2 = scope._scope.set({"workspace": "ws_a"})
        try:
            return await call_next(request)
        finally:
            access._principal.reset(t1)
            scope._scope.reset(t2)

    async def strict(actor, action, resource, request, detail=""):
        if audit_down:
            raise RuntimeError("down")
        audit.append((actor, action, resource, detail))

    eval_review_api.register_routes(app, lambda: Db(), strict, lambda ws: mode, lambda: [], environ={KEY_ENV: "k"})
    return TestClient(app), audit


def test_options_carry_the_export_format_list(tmp_path):
    from context_compiler import eval_datasets as ed
    c, _ = _client(tmp_path)
    r = c.get("/api/eval/review/options")
    assert r.status_code == 200, r.text
    assert r.json()["export_formats"] == list(ed.EXPORT_FORMATS)


def test_export_route_metadata_tier_returns_the_file_and_audits_first(tmp_path):
    c, audit = _client(tmp_path)
    r = c.post("/api/eval/export-traces", json={"format": "confident", "tier": "metadata", "hours": 24, "n": 10})
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers["content-disposition"] and ".json" in r.headers["content-disposition"]
    gs = r.json()["goldens"]
    assert len(gs) == 2 and all(g["additional_metadata"] == {"tier": "metadata", "text_stored": False} for g in gs)
    assert [a[1] for a in audit] == ["eval_export_traces"]
    assert "search" not in audit[0][3] and "goldens" not in audit[0][3]  # ids and counts only


def test_export_route_rejects_an_unknown_format_and_a_missing_audit_writes_nothing(tmp_path):
    c, audit = _client(tmp_path)
    r = c.post("/api/eval/export-traces", json={"format": "free text", "tier": "metadata"})
    assert r.status_code == 422 and r.json()["error"] == "format_invalid" and audit == []
    c, audit = _client(tmp_path, audit_down=True)
    assert c.post("/api/eval/export-traces", json={"format": "confident"}).status_code == 503


def test_export_route_content_tier_is_refused_with_content_off_and_the_body_cannot_open_the_gate(tmp_path):
    c, audit = _client(tmp_path)  # judging switch is metadata (the default)
    body = {"format": "confident", "tier": "content", "gate": {"content_tier": True, "mode": "content"}, "content_tier": True, "mode": "content"}
    r = c.post("/api/eval/export-traces", json=body)
    assert r.status_code == 403 and r.json()["error"] == "content_off" and audit == []
    c, audit = _client(tmp_path, stored=STORED_CONTENT, mode=("standard", False, "content"))  # content storage is off
    r = c.post("/api/eval/export-traces", json={"format": "confident", "tier": "content"})
    assert r.status_code == 403 and r.json()["error"] == "content_off" and audit == []
    c, audit = _client(tmp_path, stored=STORED_CONTENT, mode=("sealed", True, "content"))
    assert c.post("/api/eval/export-traces", json={"format": "confident", "tier": "content"}).json()["error"] == "content_off"


def test_export_route_content_tier_is_scrubbed_and_per_client_store_content(tmp_path, monkeypatch):
    from context_compiler import eval_traces as et
    c, audit = _client(tmp_path, stored=STORED_CONTENT, text=f"please rotate {SECRET} for me")
    monkeypatch.setattr(et, "client_limits_from_profiles", lambda: {"claude_code": {"store_content": True}})
    r = c.post("/api/eval/export-traces", json={"format": "confident", "tier": "content"})
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and "REDACTED" in r.text
    assert all(g["input"].startswith("please rotate") for g in r.json()["goldens"])
    assert "additional_metadata" not in r.json()["goldens"][0]
    monkeypatch.setattr(et, "client_limits_from_profiles", lambda: {"claude_code": {"store_content": False}})
    r = c.post("/api/eval/export-traces", json={"format": "confident", "tier": "content"})
    assert r.status_code == 404 and r.json()["error"] == "no_runs"  # a client that keeps no content is never exported


def test_export_and_import_routes_are_in_both_tables():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("POST", "/api/eval/export-traces")] == "config"  # the same as dataset-from-traces
    assert access.ROUTE_PERMISSIONS[("POST", "/api/eval/datasets/from-traces")] == "config"
    assert access.ROUTE_PERMISSIONS[("POST", "/api/eval/import-run")] == "read"
    for k in (("POST", "/api/eval/export-traces"), ("POST", "/api/eval/import-run")):
        assert scope.ROUTE_SCOPES[k] == scope.WORKSPACE


def test_import_run_route_summarises_without_reasons(tmp_path):
    c, audit = _client(tmp_path)
    d = json.loads(FIXTURE.read_text(encoding="utf-8"))
    d["testRunData"]["testCases"][0]["metricsData"][0]["reason"] = "JUDGE-REASON-TEXT"
    r = c.post("/api/eval/import-run", json=d)
    assert r.status_code == 200, r.text
    out = r.json()
    assert "JUDGE-REASON-TEXT" not in r.text and "rows" not in out
    assert any(m["metric"] == "answer_relevancy" for m in out["metrics"]) and "Brand Voice Check" in out["unmapped"]
    bad = c.post("/api/eval/import-run", json={"x": 1})
    assert bad.status_code == 422 and bad.json()["error"] == "no_cases"


def test_export_audit_records_the_clamped_hours_not_the_raw_request(tmp_path):
    from context_compiler import eval_trace_datasets as td
    c, audit = _client(tmp_path)
    r = c.post("/api/eval/export-traces", json={"format": "confident", "tier": "metadata", "hours": 99999999, "n": 10})
    assert r.status_code == 200, r.text
    assert "99999999" not in str(audit[0][3]) and f"{td.MAX_HOURS}" in str(audit[0][3])


def test_import_run_422_answers_a_code_only_never_parser_text(tmp_path):
    c, _ = _client(tmp_path)
    bad = c.post("/api/eval/import-run", json={"x": 1})
    assert bad.status_code == 422 and bad.json() == {"error": "no_cases"}
