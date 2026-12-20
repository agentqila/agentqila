"""run_source.build: what a run does not carry and why. Only facts absent for THIS run are listed."""
from context_compiler import run_source as rs

ALL = {k: True for k in rs.CARRIES}


def _surfaces(d):
    return {e["surface"] for e in d["not_carried"]}


def test_embedded_run_with_nothing_lists_each_absent_fact_with_a_cause():
    d = rs.build("embedded", {})
    assert d["path"] == "embedded" and not any(d["carries"].values())
    assert {"Context", "Heat", "Advisor", "Trace", "Turns", "Timeline", "Spans", "Quality", "Warnings"} <= _surfaces(d)
    assert all(e["what"] and e["why"] and e["reason"] in ("by_design_privacy", "not_uploaded", "not_applicable") for e in d["not_carried"])
    content = [e for e in d["not_carried"] if e["surface"] == "Turns" and e["reason"] == "by_design_privacy"]
    assert content and "content setting" in content[0]["why"]


def test_a_carried_fact_is_not_listed():
    d = rs.build("embedded", {**ALL, "compression_stages": False})
    assert _surfaces(d) == {"Context", "Heat", "Advisor"}
    assert rs.build("embedded", ALL)["not_carried"] == []


def test_hybrid_is_treated_like_embedded():
    assert rs.build("hybrid", {})["not_carried"]


def test_proxy_run_lists_only_the_content_rule_and_never_embedded_causes():
    d = rs.build("proxy", {})
    assert {e["reason"] for e in d["not_carried"]} == {"by_design_privacy"}
    assert not any("embedded" in e["why"] for e in d["not_carried"])
    assert rs.build("proxy", ALL)["not_carried"] == []


def test_unknown_path_invents_nothing():
    d = rs.build(None, {})
    assert d["path"] is None and d["not_carried"] == []
    assert rs.build("weird", {})["path"] is None


# ---- through the route (scratch Postgres) ----
import pytest  # noqa: E402

from _scratch_pg import requires_postgres  # noqa: E402
from _c3_world import world  # noqa: E402,F401


@requires_postgres
def test_noop_guard():
    pytest.importorskip("fastapi")


@requires_postgres
def test_route_answers_run_source(world):  # noqa: F811
    from _c3_world import _get
    r = _get(world, "fin", f"/api/runs/{world.fin[0]}")
    assert r.status_code == 200, r.text
    src = r.json()["run_source"]
    assert set(src["carries"]) == set(rs.CARRIES) and isinstance(src["not_carried"], list)
    assert src["path"] == r.json()["run"].get("path") or src["path"] is None
    assert "execution_summary" in r.json()
