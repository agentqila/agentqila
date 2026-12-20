"""The timed acceptance harness: budgets match the design, an over-budget or failing step exits 1, other modes exit 2.
No wheel, no network: the steps are injected."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ten_minute_acceptance", ROOT / "scripts" / "ten_minute_acceptance.py")
tma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tma)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _steps(clock, spend):
    def mk(name):
        def fn():
            if spend.get(name) == "raise":
                raise RuntimeError("boom")
            clock.t += spend.get(name, 1.0)
        return fn
    return [(n, mk(n)) for n in tma.STEP_ORDER]


def _main(tmp_path, spend, mode="proxy"):
    clock, lines = Clock(), []
    out = tmp_path / "times.json"
    rc = tma.main(["--mode", mode, "--out", str(out)], steps_factory=lambda: _steps(clock, spend), clock=clock, out=lines.append)
    return rc, (json.loads(out.read_text(encoding="utf-8")) if out.exists() else None), lines


def test_within_budget_exits_0_and_records_every_step(tmp_path):
    rc, rows, _ = _main(tmp_path, {})
    assert rc == 0
    assert [r["step"] for r in rows] == [*tma.STEP_ORDER, "total"]
    assert all(set(r) >= {"step", "seconds", "budget", "ok"} and r["ok"] for r in rows)


def test_a_deliberately_over_budget_step_fails_the_run(tmp_path):
    rc, rows, lines = _main(tmp_path, {"start": tma.BUDGETS["start"] + 5})
    assert rc == 1
    start = next(r for r in rows if r["step"] == "start")
    assert not start["ok"] and "over budget" in start["detail"]
    assert any(l.startswith("FAIL start") for l in lines)


def test_every_step_in_budget_but_total_over_still_fails(tmp_path):
    clock = Clock()
    rows = tma.run_steps(_steps(clock, {n: tma.BUDGETS[n] for n in tma.STEP_ORDER}), total_budget=tma.TOTAL_BUDGET - 1, clock=clock)
    assert all(r["ok"] for r in rows[:-1]) and not rows[-1]["ok"]


def test_a_failing_step_stops_the_run_and_skips_the_rest(tmp_path):
    rc, rows, _ = _main(tmp_path, {"wire": "raise"})
    assert rc == 1
    by = {r["step"]: r for r in rows}
    assert not by["wire"]["ok"] and "boom" in by["wire"]["detail"] and "skipped" in by["proof"]["detail"] and not by["total"]["ok"]


def test_every_mode_runs_and_none_exits_2_for_being_unimplemented(tmp_path):
    for mode in tma.MODES:
        rc, rows, lines = _main(tmp_path, {}, mode=mode)
        assert rc == 0 and rows is not None and rows[-1]["ok"], (mode, lines)


def test_a_deliberately_over_budget_step_fails_embedded_and_hybrid_too(tmp_path):
    for mode in ("embedded", "hybrid"):
        rc, rows, lines = _main(tmp_path, {"start": tma.MODE_BUDGETS[mode]["start"] + 5}, mode=mode)
        assert rc == 1 and not next(r for r in rows if r["step"] == "start")["ok"], mode


def test_embedded_has_its_own_tighter_wire_budget(tmp_path):
    over_embedded = tma.MODE_BUDGETS["proxy"]["wire"] - 1  # inside the proxy row (120 s), outside the embedded row (60 s)
    assert tma.MODE_BUDGETS["embedded"]["wire"] < over_embedded
    assert _main(tmp_path, {"wire": over_embedded}, mode="proxy")[0] == 0
    rc, rows, _ = _main(tmp_path, {"wire": over_embedded}, mode="embedded")
    assert rc == 1 and next(r for r in rows if r["step"] == "wire")["budget"] == 60


def test_embedded_proof_without_runtime_embedded_is_a_failure():
    proxy_only = "governed: yes  mode: observe  run: http://127.0.0.1:1/runs/a\nSee it: http://127.0.0.1:1/auth/signin-link?t=x&next=/runs/a"
    with pytest.raises(tma.StepFailed, match="runtime: embedded"):
        tma.parse_proof("embedded", proxy_only)
    ok = ("governed: yes  mode: observe  runtime: embedded  run: http://127.0.0.1:1/runs/e\n"
          "See it: http://127.0.0.1:1/auth/signin-link?t=x&next=/runs/e")
    got = tma.parse_proof("embedded", ok)
    assert got["run_urls"] == ["http://127.0.0.1:1/runs/e"] and got["link"].startswith("http://127.0.0.1:1/auth/signin-link")


def test_the_proxy_proof_rejects_an_embedded_only_line():
    with pytest.raises(tma.StepFailed):
        tma.parse_proof("proxy", "governed: yes  mode: observe  runtime: embedded  run: http://x/runs/e\nSee it: http://x/auth/signin-link?t=1")


def test_hybrid_needs_two_runs_and_the_application_line():
    p = "governed: yes  mode: observe  run: http://127.0.0.1:1/runs/p"
    e = "governed: yes  mode: observe  runtime: embedded  run: http://127.0.0.1:1/runs/e"
    h = "hybrid: yes  application: app_1  (the proxy run and the embedded run belong to it)"
    link = "See it: http://127.0.0.1:1/auth/signin-link?t=x&next=/runs/p"
    for missing in ([e, h, link], [p, h, link], [p, e, link], [p, e, h]):
        with pytest.raises(tma.StepFailed):
            tma.parse_proof("hybrid", "\n".join(missing))
    got = tma.parse_proof("hybrid", "\n".join([p, e, h, link]))
    assert got["run_urls"] == ["http://127.0.0.1:1/runs/p", "http://127.0.0.1:1/runs/e"] and got["application"] == "app_1"


def test_the_embedded_run_must_not_have_started_a_proxy(tmp_path):
    state = tmp_path / "stack.json"
    state.write_text(json.dumps({"dashboard": {"port": 1}, "proxy": {"port": 2}}), encoding="utf-8")
    with pytest.raises(tma.StepFailed, match="proxy"):
        tma.assert_no_proxy(state, proxy_port=_free())
    state.write_text(json.dumps({"dashboard": {"port": 1}}), encoding="utf-8")
    tma.assert_no_proxy(state, proxy_port=_free())  # nothing recorded, nothing listening
    import socket
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        with pytest.raises(tma.StepFailed, match="listening"):
            tma.assert_no_proxy(state, proxy_port=srv.getsockname()[1])


def _free():
    return tma._free_port()


def _design_spec() -> str:
    # The design table lives in the maintainers' internal notes, which the public repository does not carry.
    path = ROOT / "docs" / "superpowers" / "specs" / "2026-12-16-ten-minute-setup-design.md"
    if not path.is_file():
        pytest.skip("internal design spec not present (public checkout)")
    return path.read_text(encoding="utf-8")


def test_budgets_match_the_design_table():
    spec = _design_spec()
    want = {}
    for key, label in (("install", "Install"), ("start", "Start"), ("wire", "Wire agent"), ("proof", "First governed request"), ("dashboard", "See it in the dashboard")):
        m = re.search(rf"^\| {re.escape(label)}.*?\| ≤ (\d+) min \|", spec, re.M)
        assert m, label
        want[key] = int(m.group(1)) * 60
    assert want == tma.BUDGETS
    assert int(re.search(r"\*\*Total\*\* \| \*\*≤ (\d+) min\*\*", spec).group(1)) * 60 == tma.TOTAL_BUDGET


def test_every_mode_budget_row_matches_the_design_table_11_4():
    spec = _design_spec()
    section = spec[spec.index("### 11.4"):]
    rows = {}
    for key, label in (("install", "Install"), ("start", "Start"), ("wire", "Wire"), ("proof", "Proof"), ("dashboard", "Dashboard")):
        m = re.search(rf"^\| {label} \| (\d+)[^|]*\| (\d+)[^|]*\| (\d+)[^|]*\|", section, re.M)
        assert m, label
        rows[key] = [int(x) * 60 for x in m.groups()]
    for i, mode in enumerate(("proxy", "embedded", "hybrid")):
        assert {k: v[i] for k, v in rows.items()} == tma.MODE_BUDGETS[mode], mode
        assert sum(tma.MODE_BUDGETS[mode].values()) <= tma.TOTAL_BUDGET, mode


@pytest.mark.parametrize("mode,sdk", [("proxy", False), ("embedded", True), ("hybrid", True)])
def test_the_install_step_gives_an_embedded_project_its_own_provider_sdk(tmp_path, mode, sdk):
    """The embedded fixture is a project WITH a provider SDK (design 11.4): `agentqila[local]` ships none, and without one the
    embedded proof has nothing to govern. It is installed before the timed part of the install step (scope decided 2026-12-19) and reported separately."""
    run = tma.ModeRun(tmp_path, tmp_path / "w", mode=mode)
    calls = []
    run.run = lambda argv, timeout, ok_codes=(0,): calls.append([str(a) for a in argv]) or "aq 0.0.0"
    run.install()
    pip = next(c for c in calls if "pip" in c and "install" in c and "agentqila[local]" in c)
    assert pip[-1] == "agentqila[local]" or "agentqila[local]" in pip
    assert "openai" not in pip  # the app's own SDK is not part of the AgentQila install command
    sdk_calls = [c for c in calls if "pip" in c and "install" in c and "openai" in c]
    assert bool(sdk_calls) is sdk
    assert ("app_sdk_install_seconds" in run.facts) is sdk
    if sdk:  # and it runs BEFORE the measured install
        assert calls.index(sdk_calls[0]) < calls.index(pip)


def test_the_app_sdk_install_time_is_reported_separately_and_not_charged_to_the_install_budget():
    t = {"now": 0.0}
    clock = lambda: t["now"]  # noqa: E731

    def install():
        t["now"] += 150.0  # 100 s of it was the app's own SDK

    rows = tma.run_steps([("install", install, lambda: 100.0)], budgets={"install": 120}, clock=clock)
    assert rows[0]["seconds"] == 50.0 and rows[0]["ok"] and rows[0]["app_sdk_install_seconds"] == 100.0
