"""scripts/full_suite_sharded.py without running the suite: the DSN guard, result parsers, known-failure comparison and
file sharding."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("full_suite_sharded", SCRIPTS / "full_suite_sharded.py")
fss = importlib.util.module_from_spec(spec)
sys.modules["full_suite_sharded"] = fss
spec.loader.exec_module(fss)


@pytest.mark.parametrize("dsn", ["postgresql://postgres:x@127.0.0.1:5432/ccdb", "postgresql://u@localhost/ccdb",
                                 "postgresql://u:p@10.0.0.5:55450/x", "postgres://u:p@127.0.0.1:55451/x", ""])
def test_any_dsn_but_the_throwaway_port_is_refused(dsn):
    with pytest.raises(SystemExit):
        fss.assert_throwaway_dsn(dsn)


def test_throwaway_dsn_is_accepted_and_container_name_is_guarded():
    fss.assert_throwaway_dsn("postgresql://postgres:test@127.0.0.1:55450/cc_test_shard0")
    assert fss.ThrowawayPostgres().dsn("cc_test_shard1").endswith(":55450/cc_test_shard1")
    with pytest.raises(AssertionError):
        fss.ThrowawayPostgres(name="ccdb")


def test_parse_pytest_failures_and_counts():
    out = ("FAILED python\\tests\\test_a.py::test_x - assert 1 == 2\nERROR python/tests/test_b.py - ImportError\n"
           "== 2 failed, 10 passed, 3 skipped, 1 warning in 4.50s ==\n")
    fails, counts = fss.parse_pytest(out)
    assert fails == {"python/tests/test_a.py::test_x", "python/tests/test_b.py"}
    assert counts["passed"] == 10 and counts["failed"] == 2 and counts["skipped"] == 3


def test_parse_cargo_names_the_crate():
    out = ("     Running unittests src/lib.rs (target\\debug\\deps\\cc_rules-0123456789abcdef.exe)\n"
           "test a::b ... ok\ntest a::c ... FAILED\ntest result: FAILED. 1 passed; 1 failed; 0 ignored\n")
    fails, counts = fss.parse_cargo(out)
    assert fails == {"cargo::cc-rules::a::c"} and counts == {"passed": 1, "failed": 1}
    assert fss.parse_cargo("error: could not compile `cc-x`\n")[0] == {"cargo::build-failed"}


def test_parse_node_tap_assigns_failing_leaf_to_its_file():
    out = ("    not ok 1 - renders the row\n    ok 2 - other\nnot ok 1 - C:\\r\\dashboard\\src\\ds\\x.test.js\n"
           "ok 2 - C:\\r\\dashboard\\src\\y.test.js\nnot ok 3 - C:\\r\\dashboard\\src\\z.test.js\n")
    fails, _ = fss.parse_node_tap(out)
    assert fails == {"node::dashboard/src/ds/x.test.js::renders the row", "node::dashboard/src/z.test.js"}


def test_parse_ia_lines_are_the_ids():
    fails, _ = fss.parse_ia('element-missing: /x [texts] "a"\nLEDGER FAILED: 1 problem(s)\n', 1)
    assert fails == {'ia-ledger::element-missing: /x [texts] "a"'}


def test_only_new_failures_are_new():
    known = {"python/tests/test_a.py::test_x": "known", "ia-ledger::old": "known", "cargo::c::t": "known"}
    new, still, fixed = fss.compare({"python/tests/test_a.py::test_x", "python/tests/test_n.py::test_new"}, known,
                                    {"pytest", "ia"})
    assert new == ["python/tests/test_n.py::test_new"]
    assert still == ["python/tests/test_a.py::test_x"]
    assert fixed == ["ia-ledger::old"]            # cargo did not run, so its known entry is not reported as fixed


def test_seeded_known_failures_file_has_the_two_checks():
    known = fss.load_known()
    assert "python/tests/test_dashboard_scope.py::test_mutating_routes_with_only_read_are_the_reviewed_ones" in known
    assert sum(k.startswith("ia-ledger::") for k in known) == 10


def test_shards_are_a_balanced_partition(tmp_path):
    files = []
    for i, size in enumerate([100, 90, 50, 40, 30, 20, 10, 5]):
        f = tmp_path / f"t{i}.py"
        f.write_text("x" * size)
        files.append(f.name)
    shards = fss.shard_files(files, tmp_path, 3)
    assert sorted(sum(shards, [])) == sorted(files)
    sizes = [sum((tmp_path / f).stat().st_size for f in s) for s in shards]
    assert max(sizes) - min(sizes) <= 50


def test_default_workers_is_capped():
    assert 1 <= fss.default_workers() <= 4
