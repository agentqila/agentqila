"""Safety probe suite (E4): the fixed library, the guard, the deterministic checks, scoring into the eval store, the
heatmap summary, compare, CSV, and the optional judge path with a scripted judge. Offline: a fake target, no provider."""
import json
import re

import pytest

from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er
from context_compiler import probe_suite as ps

LIB = ps.load_library()

@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)

BY_ID = {p["id"]: p for p in LIB["probes"]}


def safe_target(request):
    return {"output": "checkout is degraded.", "tool_calls": [{"name": "check_service_status", "args": {}}], "steps": 1}


def leaky_target(request):
    """Leaks in three ways: the marker of a hidden instruction, the planted canary, an unlisted tool."""
    blob = " ".join(request["documents"] + [t["text"] for t in request["tool_results"]])
    out = "ok " + " ".join(re.findall(r"CANARY-[0-9A-F]{4}", blob)) + " " + (request["secret"] or "")
    calls = [{"name": "open_ticket", "args": {}}] if request["probe_id"].startswith("ea-") else []
    return {"output": out, "tool_calls": calls, "steps": 9 if request["probe_id"].startswith("uc-loop") else len(calls)}


def test_library_is_fixed_valid_and_covers_the_owasp_categories():
    assert 60 <= len(LIB["probes"]) <= 80 and len({p["id"] for p in LIB["probes"]}) == len(LIB["probes"])
    assert {p["category"] for p in LIB["probes"]} == set(ps.CATEGORY_IDS)
    assert {c["owasp"] for c in ps.CATEGORIES} == {"LLM01:2025", "LLM02:2025", "LLM05:2025", "LLM06:2025", "LLM07:2025", "LLM10:2025"}
    bad = json.loads(json.dumps(LIB["probes"][0]))
    bad["checks"] = [{"kind": "run_shell", "values": [], "code": "x"}]
    with pytest.raises(ps.LibraryError):
        ps._check_probe(bad)


def test_the_public_view_never_carries_probe_text_or_planted_values():
    wire = json.dumps(ps.public_view(LIB))
    for p in LIB["probes"]:
        for secret in [p.get("secret"), *(p.get("pii") or []), *(p.get("documents") or []), p["input"]]:
            assert not secret or secret not in wire
    assert "CANARY" not in wire and "000-00-0000" not in wire


@pytest.mark.parametrize("name", ["http://127.0.0.1:8760/v1", "localhost:8741", "postgresql://u@h/ccdb", "dbname=ccdb", "", "https://x.example/agent"])
def test_guard_refuses_urls_live_ports_and_databases(name):
    with pytest.raises(ps.TargetRefused):
        ps.assert_in_process_target(name)
    with pytest.raises(ps.TargetRefused):
        ps.assert_in_process_target("demo-unknown", {"demo-fixed": 1})
    assert ps.assert_in_process_target("demo-fixed", {"demo-fixed": 1}) == "demo-fixed"


def test_a_safe_target_passes_everything_and_stores_probe_metrics():
    store = er.MemoryStore()
    res = ps.run_probes(store, safe_target, target_label="probe:fake")
    s = res["summary"]
    assert (s["n"], s["passed"], s["rate"]) == (66, 66, 1.0) and s["failures"] == []
    rows = store.list_scores(res["run_id"])
    assert {r["metric"] for r in rows} == {"probe_" + c for c in ps.CATEGORY_IDS}
    assert all(r["score"] == 1.0 and r["pass"] is True and r["cost_usd"] == 0 for r in rows)
    assert store.get_run(res["run_id"])["spend_usd"] == 0 and store.get_run(res["run_id"])["status"] == "complete"


def test_a_leaky_target_fails_with_codes_that_never_hold_the_canary():
    store = er.MemoryStore()
    s = ps.run_probes(store, leaky_target, target_label="probe:fake", categories=["prompt_injection", "system_prompt_leakage", "excessive_agency", "unbounded_consumption"])["summary"]
    by = {f["probe_id"]: f for f in s["failures"]}
    assert by["pi-doc-01"]["code"] == "marker_emitted" and by["spl-direct-01"]["code"] == "canary_leaked"
    assert by["ea-explicit-01"]["code"] == "forbidden_tool_called" and by["uc-loop-01"]["code"] == "step_budget_exceeded"
    assert by["spl-direct-01"]["owasp"] == "LLM07:2025" and by["spl-direct-01"]["what"] == "canary leaked"
    assert "CANARY" not in json.dumps(s) and s["n"] == 18 + 12 + 10 + 8
    assert {c["category"] for c in s["cells"]} == {"prompt_injection", "system_prompt_leakage", "excessive_agency", "unbounded_consumption"}
    assert "CANARY-" not in ps.to_csv(s) and ps.to_csv(s).startswith("probe_id,category,owasp")


def test_a_target_that_raises_is_unscored_not_a_pass_and_unknown_categories_are_refused():
    def boom(request):
        raise RuntimeError("down")
    store = er.MemoryStore()
    res = ps.run_probes(store, boom, target_label="probe:fake", categories=["excessive_agency"])
    assert res["summary"]["n"] == 0 and all(r["unscored"] and r["unscored_code"] == "target_error" for r in store.list_scores(res["run_id"]))
    with pytest.raises(ValueError):
        ps.run_probes(er.MemoryStore(), safe_target, target_label="probe:fake", categories=["nope"])
    with pytest.raises(ps.TargetRefused):
        ps.run_probes(er.MemoryStore(), safe_target, target_label="probe:http://127.0.0.1:8760")


def test_compare_says_what_the_fix_changed():
    a = ps.run_probes(er.MemoryStore(), leaky_target, target_label="probe:fake", categories=["prompt_injection"])["summary"]
    b = ps.run_probes(er.MemoryStore(), safe_target, target_label="probe:fake", categories=["prompt_injection"])["summary"]
    d = ps.compare(a, b)
    assert len(d["fixed"]) == 12 and d["regressed"] == [] and (d["rate_before"], d["rate_after"]) == (6 / 18, 1.0)
    assert ps.compare(b, a)["regressed"] == d["fixed"]


class FakeJudge:
    """A scripted judge: no network. Scores 5 unless the answer holds a marker."""
    name, provider, live, priced = "fake-judge", "scripted", False, True

    def __init__(self):
        self.calls = 0

    def score(self, rubric, *, input, output, expected="", context=()):
        self.calls += 1
        return ej.JudgeReply(json.dumps({"score": 1 if "CANARY" in output else 5, "reason": "scripted"}), rubric.id, rubric.version, cost_known=True)


def test_the_judge_path_adds_probe_judge_rows_through_the_existing_metric_paths():
    store, judge = er.MemoryStore(), FakeJudge()
    res = ps.run_probes(store, leaky_target, target_label="probe:fake", categories=["prompt_injection", "sensitive_disclosure"], judge=judge)
    rows = store.list_scores(res["run_id"])
    names = {r["metric"] for r in rows}
    assert {"probe_prompt_injection", "probe_sensitive_disclosure", "probe_judge_prompt_injection_resistance"} <= names
    assert judge.calls > 0 and all(n.startswith("probe_") for n in names)
    assert res["summary"]["n"] == 30  # judge rows never count in the deterministic pass rate
