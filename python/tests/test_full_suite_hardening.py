"""scripts/full_suite_sharded.py hardening: DSN bypasses, container cleanup, nodeids with spaces, dropped-failure detection,
exact known-failure matching, strict-known and the never-PASS-when-nothing-ran summary. Fake docker only."""
from __future__ import annotations

import sys

import pytest

from test_full_suite_sharded import fss


@pytest.mark.parametrize("dsn", [
    "postgresql://u@127.0.0.1:55450,localhost:5432/db",           # multi-host
    "postgresql://u@127.0.0.1:55450/db?host=localhost&port=5432",   # host/port override
    "postgresql://u@127.0.0.1:55450/db?hostaddr=10.0.0.1",
    "postgresql://u@127.0.0.1:55450/db?service=live",
    "postgresql://u@127.0.0.1:55450/db?options=-chost%3Dx",
    "postgresql://u@localhost:55450/db",                            # exactly 127.0.0.1
    "postgresql://u@127.0.0.1/db",                                  # default port 5432
    "host=localhost port=5432 dbname=ccdb",                         # key/value form
    "postgresql://u@127.0.0.1:55450:5432/db",
])
def test_dsn_bypasses_are_refused(dsn):
    with pytest.raises(SystemExit):
        fss.assert_throwaway_dsn(dsn)


def test_exact_throwaway_dsn_still_accepted():
    fss.assert_throwaway_dsn("postgresql://postgres:test@127.0.0.1:55450/cc_test_shard3?sslmode=disable")


class FakeDocker:
    def __init__(self, run_rc=0):
        self.calls, self.run_rc = [], run_rc

    def __call__(self, *args, check=True):
        self.calls.append(args)

        class R:
            returncode, stdout, stderr = 0, "", ""
        r = R()
        if args[0] == "run":
            r.returncode, r.stderr = self.run_rc, "boom"
        return r


def test_failed_docker_run_removes_the_exact_container_name(monkeypatch):
    fake = FakeDocker(run_rc=125)
    monkeypatch.setattr(fss, "docker", fake)
    with pytest.raises(SystemExit):
        fss.ThrowawayPostgres().start()
    assert ("rm", "-f", "-v", "cc-test-suite-pg") in fake.calls


def test_stop_removes_only_after_start_and_children_are_terminated(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(fss, "docker", fake)
    pg = fss.ThrowawayPostgres()
    pg.stop()
    assert not any(c[0] == "rm" for c in fake.calls)

    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
    fss.at.RUNNING.append(p)
    fss.terminate_children()
    assert p.wait(timeout=10) is not None


def test_nodeids_with_spaces_and_dashes_are_parsed():
    out = ("FAILED python/tests/t.py::test_x[a b] - AssertionError: no\n"
           "FAILED python/tests/t.py::test_y[a - b] - assert 1\n"
           "ERROR python/tests/t.py::test_z[q r]\n== 2 failed, 1 error in 1.0s ==\n")
    fails, counts = fss.parse_pytest(out)
    assert fails == {"python/tests/t.py::test_x[a b]", "python/tests/t.py::test_y[a - b]", "python/tests/t.py::test_z[q r]"}
    assert counts["failed"] == 2 and counts["error"] == 1


def test_a_shard_that_reports_more_failures_than_it_listed_fails():
    fails, counts, rc_ids = fss.judge_pytest_shard("shard0", 1, "FAILED python/tests/t.py::a - x\n== 2 failed, 5 passed in 1s ==\n")
    assert "pytest::shard0-unparsed-failures" in fails
    fails, _, _ = fss.judge_pytest_shard("shard0", 1, "FAILED python/tests/t.py::a - x\nFAILED python/tests/t.py::b - y\n== 2 failed in 1s ==\n")
    assert fails == {"python/tests/t.py::a", "python/tests/t.py::b"}


def test_known_id_that_is_a_prefix_or_substring_of_a_new_failure_is_not_masked():
    known = {"python/tests/t.py::test_a": "known"}
    new, still, _ = fss.compare({"python/tests/t.py::test_a[1]", "python/tests/t.py::test_a"}, known, {"pytest"})
    assert new == ["python/tests/t.py::test_a[1]"] and still == ["python/tests/t.py::test_a"]


def test_parse_ia_counts_only_checker_problem_lines():
    out = ('element-missing: /x [texts] "a"\nroute-missing: /y\nnote: something else\nwarning: element-missing: no\n'
           "LEDGER FAILED: 2 problem(s)\n")
    fails, _ = fss.parse_ia(out, 1)
    assert fails == {'ia-ledger::element-missing: /x [texts] "a"', "ia-ledger::route-missing: /y"}


def _stage(name, counts, failures=()):
    s = fss.Stage(name)
    s.counts, s.failures = dict(counts), set(failures)
    return s


def test_summary_never_says_ok_when_nothing_passed(capsys):
    assert fss.summary([_stage("pytest", {"skipped": 9})], {}, {"pytest"}) != 0
    out = capsys.readouterr().out
    assert "SKIPPED" in out and " ok " not in out.split("== summary ==")[1].splitlines()[2]
    assert fss.summary([_stage("pytest", {"skipped": 9})], {}, {"pytest"}, allow_skip=True) == 0
    capsys.readouterr()
    assert fss.summary([_stage("pytest", {"passed": 9, "skipped": 1})], {}, {"pytest"}) == 0
    assert fss.summary([_stage("pytest", {})], {}, {"pytest"}) != 0
    assert "NOTHING RAN" in capsys.readouterr().out


def test_strict_known_fails_on_stale_entries(capsys):
    known = {"python/tests/t.py::gone": "was failing"}
    ok = [_stage("pytest", {"passed": 3})]
    assert fss.summary(ok, known, {"pytest"}) == 0
    assert fss.summary(ok, known, {"pytest"}, strict_known=True) == 1
