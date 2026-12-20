"""agentqila pytest entry point: a LIGHT shim, registered through the `pytest11` entry point.

It imports nothing from `context_compiler` at load, so a missing, stale or incompatible native core (or any other import
failure in the package) can never abort pytest startup for a project that does not use agentqila, and it triggers no
import side effect (for example the AQ_* to CC_* environment aliasing). The real implementation
(`context_compiler.pytest_plugin`) is imported the first time a test requests `aq_eval` or calls `assert_eval` /
`eval_dataset` from this module; if that import fails, THAT test fails with `aq_eval_unavailable: <reason>`.

The entry point (name `agentqila`) is what `-p no:agentqila` disables; that works only for an installed package. The
fixture and hooks exist only while this plugin is loaded (`-p agentqila_pytest` loads it by module name).
"""
import sys

import pytest


def _impl():
    try:
        from context_compiler import pytest_plugin
    except BaseException as e:  # noqa: BLE001: any failure to import (SystemExit from a hook included) is this test's failure
        if isinstance(e, KeyboardInterrupt):
            raise
        raise AssertionError(f"aq_eval_unavailable: {type(e).__name__}: {e}") from None
    return pytest_plugin


def assert_eval(case, metrics, thresholds=None, *, judge=None):
    """`context_compiler.pytest_plugin.assert_eval`, imported lazily."""
    return _impl().assert_eval(case, metrics, thresholds, judge=judge)


def eval_dataset(path):
    """`context_compiler.pytest_plugin.eval_dataset`, imported lazily."""
    return _impl().eval_dataset(path)


@pytest.fixture
def aq_eval():
    """The session recorder of `assert_eval` results (fails with aq_eval_unavailable if agentqila cannot be imported)."""
    return _impl().Recorder()


_STATE = {"lines": [], "remote": [], "lost": False}


def pytest_addoption(parser):
    g = parser.getgroup("agentqila", "agentqila eval gate")
    g.addoption("--aq-gate", dest="aq_gate", default=None, metavar="POLICY",
                help="gate this session's assert_eval scores against --aq-baseline; POLICY is a gate policy file or 'default'")
    g.addoption("--aq-baseline", dest="aq_baseline", default=None, metavar="FILE",
                help="baseline for --aq-gate: an earlier --aq-report JSON file or an `agentqila eval baseline` pin file")
    g.addoption("--aq-require-baseline", dest="aq_require_baseline", action="store_true", default=False,
                help="with --aq-gate: fail (baseline_required) when no --aq-baseline is given instead of skipping the gate")
    g.addoption("--aq-report", dest="aq_report", default=None, metavar="FILE",
                help="write this session's eval report: JUnit XML when FILE ends in .xml, else JSON (usable as a baseline)")


def pytest_sessionstart(session):
    _STATE["lines"], _STATE["remote"], _STATE["lost"] = [], [], False
    mod = sys.modules.get("context_compiler.pytest_plugin")
    if mod is not None:
        mod._RECORDS.clear()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    # pytest-xdist controller: a worker hands over its records here (only called when xdist is installed)
    out = getattr(node, "workeroutput", None) or {}
    if error is not None or "aq_records" not in out and not out.get("aq_done"):
        _STATE["lost"] = True  # the worker crashed or was replaced: its records are gone
    _STATE["remote"].extend(out.get("aq_records") or [])


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    mod = sys.modules.get("context_compiler.pytest_plugin")
    if hasattr(config, "workeroutput"):  # an xdist worker: the controller gates, so hand the records over and stop
        if mod is not None and mod._RECORDS:
            config.workeroutput["aq_records"] = list(mod._RECORDS)
        config.workeroutput["aq_done"] = True
        return
    opts = {k: config.getoption(k, None) for k in ("aq_gate", "aq_baseline", "aq_report", "aq_require_baseline")}
    opts["aq_dist"] = config.getoption("dist", None)
    opts["aq_reruns"] = config.getoption("reruns", 0)
    opts["aq_collect_only"] = bool(config.getoption("collectonly", False))
    if not (opts["aq_gate"] or opts["aq_report"]):
        return
    try:
        mod = _impl()
    except AssertionError as e:  # a requested gate that cannot run fails closed, named
        _STATE["lines"] = [f"agentqila gate: {e}"]
        session.exitstatus = 1
        return
    records = list(mod._RECORDS) + list(_STATE["remote"])
    lines, code = mod.session_finish(opts, records, int(exitstatus), _STATE["lost"])
    _STATE["lines"] = lines
    if code:
        session.exitstatus = code


def pytest_terminal_summary(terminalreporter):
    if _STATE["lines"]:
        terminalreporter.section("agentqila gate")
        for line in _STATE["lines"]:
            terminalreporter.write_line(line)
    mod = sys.modules.get("context_compiler.pytest_plugin")
    records = getattr(mod, "_RECORDS", None)
    if not records:
        return
    n_pass = sum(1 for r in records if r["passed"])
    terminalreporter.section("agentqila eval")
    terminalreporter.write_line(f"agentqila eval: {len(records)} case(s), {n_pass} passed, {len(records) - n_pass} failed")
