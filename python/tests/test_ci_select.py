"""Tiered CI selection (scripts/ci_select.py, python/tests/ci_map.json): nothing is silently skipped."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_select  # noqa: E402

CFG = ci_select.load_map()
TESTS = ci_select.all_tests()


def _reachable() -> set[str]:
    reach = ci_select.expand(CFG["smoke"], TESTS)
    for r in CFG["rules"]:
        reach |= ci_select.expand(r["tests"], TESTS)
    for p in (ROOT / "python" / "context_compiler").glob("*.py"):
        reach |= ci_select.convention_tests(p.relative_to(ROOT).as_posix(), TESTS)
    return reach


def test_every_test_file_is_reachable_by_a_rule_or_runs_only_in_full():
    reach = _reachable()
    full_only = set(CFG["full_only"])
    orphans = [t for t in TESTS if t not in reach and t not in full_only]
    assert not orphans, f"add a rule (or list in full_only): {orphans}"
    assert not (full_only & reach), f"listed in full_only but a rule reaches them: {sorted(full_only & reach)}"


def test_map_entries_reference_existing_test_files():
    names = [("smoke", g) for g in CFG["smoke"]] + [("full_only", g) for g in CFG["full_only"]]
    names += [(r["name"], g) for r in CFG["rules"] for g in r["tests"]]
    dead = [(n, g) for n, g in names if not ci_select.expand([g], TESTS)]
    assert not dead, f"globs that match no test file: {dead}"
    assert all(g in TESTS for g in CFG["smoke"] + CFG["full_only"]), "smoke/full_only entries are exact file names"


@pytest.mark.parametrize("path,expected", [
    ("scripts/affected_tests.py", "test_affected_tests_sound.py"),
    ("scripts/full_suite_sharded.py", "test_full_suite_hardening.py"),
    ("scripts/backfill_missing_usage.py", "test_backfill_missing_usage_pg.py"),
    ("scripts/sandbox_e2e/leakage/runner.py", "test_leakage_harness.py"),
    ("python/context_compiler/readiness/evaluator.py", "test_readiness_warn.py"),
    ("python/context_compiler/dashboard/server.py", "test_clients_api.py"),
    ("crates/cc-rules/src/output_split.rs", "test_output_split_binding.py"),
    ("crates/cc-rules/src/client_filter.rs", "test_client_filter_api.py"),
    ("crates/cc-embed/src/ingest.rs", "test_ingest_agent_record.py"),
    ("python/context_compiler/trace.py", "test_recording_status.py"),
    ("proxy/cc_runs.py", "test_span_classification_parity.py"),
])
def test_previously_orphaned_tests_run_for_their_implementation_paths(path, expected):
    selected = ci_select.select([path])
    assert not selected["full"], path
    assert "python/tests/" + expected in selected["files"], path


def test_every_rule_with_a_path_glob_has_a_name_and_tests():
    for r in CFG["rules"]:
        assert r["name"] and r["paths"] and "tests" in r


def test_a_changed_path_no_rule_matches_selects_everything():
    for path in ("crates/cc-brand-new/src/lib.rs", "python/context_compiler/never_heard_of_it.py", "newdir/file.txt",
                 "python/tests/_helper_nobody_mapped.py"):
        res = ci_select.select([path])
        assert res["full"] and res["files"] == "ALL" and res["scaling"], path


def test_docs_only_is_a_small_set_without_native_jobs():
    res = ci_select.select(["docs/security.md", "README.md", "docs/superpowers/plans/x.md"])
    assert not res["full"] and res["docs_only"] and not res["native"] and not res["scaling"]
    assert 0 < len(res["files"]) <= 25
    assert "python/tests/test_security_docs.py" in res["files"]


def test_full_paths_select_everything():
    for path in (".github/workflows/ci.yml", "scripts/ci_select.py", "python/tests/conftest.py", "Cargo.lock",
                 "python/pyproject.toml", "python/tests/ci_map.json", "python/context_compiler/metrics/schema.sql"):
        assert ci_select.select([path])["full"], path


def test_smoke_is_always_included_and_nonempty():
    smoke = {"python/tests/" + t for t in ci_select.expand(CFG["smoke"], TESTS)}
    assert smoke
    res = ci_select.select(["docs/a.md"])
    assert smoke <= set(res["files"])


def test_force_full_selects_everything_and_the_scaling_demo():
    res = ci_select.select(["docs/a.md"], force_full=True)
    assert res["full"] and res["scaling"] and res["demos"] and res["native"]


def test_the_scaling_demo_runs_only_for_scale_related_paths():
    assert not ci_select.select(["python/context_compiler/dashboard/server.py"])["scaling"]
    for path in ("python/context_compiler/checkpoint_pg.py", "demo/c3/scaling.py", "crates/cc-scale/src/lib.rs",
                 "python/tests/scale/world.py", "python/tests/test_c3_demos.py"):
        assert ci_select.select([path])["scaling"], path


def test_the_shards_list_names_exactly_the_shards_with_selected_files():
    import ci_shard
    res = ci_select.select(["crates/cc-shape/src/lib.rs"])
    assign = ci_shard.assignment(ci_select.SHARDS)
    assert res["shards"] == sorted({assign[f] for f in res["files"]})


def test_shard_filter_honours_the_selection(monkeypatch, capsys):
    monkeypatch.setenv("CC_SELECTED_FILES", "python/tests/test_security_docs.py python/tests/test_core.py")
    import ci_shard
    seen = []
    for n in range(1, ci_select.SHARDS + 1):
        ci_select.main(["shard", str(n), str(ci_select.SHARDS)])
        seen += capsys.readouterr().out.split()
    assert sorted(seen) == ["python/tests/test_core.py", "python/tests/test_security_docs.py"]
    monkeypatch.setenv("CC_SELECTED_FILES", "ALL")
    ci_select.main(["shard", "2", str(ci_select.SHARDS)])
    assert capsys.readouterr().out.split() == ci_shard.shard_files(2, ci_select.SHARDS)


# (changed files) -> (full, must be selected, must NOT be selected, scaling, native)
GOLDEN = [
    (["docs/telemetry-datasheet.md"], False, ["test_telemetry_datasheet.py", "test_security_docs.py"],
     ["test_dashboard_security.py", "test_c3_demos.py", "test_runs_api.py"], False, False),
    (["crates/cc-embed/src/lib.rs"], False, ["test_embedded_core.py", "test_embedded_golden.py", "test_response_restore.py"],
     ["test_c3_demos.py", "test_cost_browser.py"], False, True),
    (["crates/cc-shape/src/lib.rs"], False, ["test_shape_conformance.py", "test_secret_coverage.py", "test_response_restore.py"],
     ["test_embedded_core.py", "test_c3_demos.py"], False, True),
    (["python/context_compiler/dashboard/access.py"], False,
     ["test_dashboard_access.py", "test_dashboard_scope.py", "test_console_walkthrough_browser.py"],
     ["test_checkpoint_pg.py", "test_c3_demos.py", "test_cost_browser.py"], False, True),
    (["dashboard/src/pages/Runs.jsx"], False, ["test_cost_browser.py", "test_console_walkthrough_browser.py", "test_dashboard.py"],
     ["test_c3_demos.py", "test_checkpoint_pg.py"], False, True),
    (["python/context_compiler/checkpoint_pg.py"], False, ["test_checkpoint_pg.py", "test_scale_gates.py"],
     ["test_cost_browser.py"], True, True),
    (["demo/c3/scaling.py"], False, ["test_scale_gates.py"], ["test_cost_browser.py"], True, True),
    (["demo/c3/pilot.py"], False, ["test_c3_demos.py"], ["test_cost_browser.py"], False, True),
    (["python/tests/test_runs_api.py"], False, ["test_runs_api.py", "test_security_docs.py"], ["test_c3_demos.py"], False, True),
    (["python/context_compiler/tool_access.py", "docs/a.md"], False, ["test_tool_access_pg.py", "test_security_docs.py"],
     ["test_c3_demos.py"], False, True),
    (["Cargo.lock"], True, [], [], True, True),
    (["python/context_compiler/runs.py", "somewhere/unmapped.bin"], True, [], [], True, True),
]


@pytest.mark.parametrize("changed,full,must,must_not,scaling,native", GOLDEN, ids=[g[0][0] for g in GOLDEN])
def test_golden_selection(changed, full, must, must_not, scaling, native):
    res = ci_select.select(changed)
    assert res["full"] is full
    assert res["scaling"] is scaling
    assert res["native"] is native
    if not full:
        names = {f[len("python/tests/"):] for f in res["files"]}
        assert set(must) <= names, set(must) - names
        assert not (set(must_not) & names), set(must_not) & names
        assert len(names) < len(TESTS) / 2


def test_the_emitted_outputs_are_github_output_lines():
    out = ci_select._emit(ci_select.select(["docs/a.md"]))
    assert "full=false" in out and "native=false" in out and "files<<CC_EOF" in out
    assert json.loads(next(ln for ln in out.splitlines() if ln.startswith("shards="))[len("shards="):])


def test_quality_gate_runs_for_compressor_and_harness_paths_only():
    on = ["crates/cc-compiler/src/lib.rs", "crates/cc-jev/src/lib.rs", "crates/cc-observe/src/quality_ab.rs",
          "python/context_compiler/quality_ab.py"]
    for path in on:
        res = ci_select.select([path])
        assert res["quality_gate"] is True, path
        assert "quality_gate=true" in ci_select._emit(res)
    for path in ("crates/cc-budget/src/lib.rs", "python/context_compiler/dashboard/server.py"):
        res = ci_select.select([path])
        assert res["quality_gate"] is False, path
        assert "quality_gate=false" in ci_select._emit(res)
    assert ci_select.select(["docs/a.md"])["quality_gate"] is False
    assert ci_select.select([], force_full=True)["quality_gate"] is True  # nightly / full runs always gate


def test_the_ci_workflow_has_a_gate_job_running_the_offline_gate():
    text = (ci_select.ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "quality_gate: ${{ steps.pick.outputs.quality_gate }}" in text
    job = text.split("  quality-gate:", 1)[1].split("\n  node:", 1)[0]
    assert "needs.select.outputs.quality_gate == 'true'" in job and "python -m context_compiler.quality_ab gate" in job
