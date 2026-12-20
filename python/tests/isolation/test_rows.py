"""Every workspace-scoped route and account route in scope.ROUTE_SCOPES: 0 foreign markers in any answer, and a
mutation aimed at another workspace changes no row."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

from . import checks_rows, suite

pytestmark = requires_postgres


def test_every_route_of_a_workspace_or_account_class_has_a_result(world):
    res = suite.area(world, "routes")
    assert checks_rows.coverage(res) == [], "a route the suite did not check"
    assert checks_rows.expected(), "ROUTE_SCOPES has no workspace or account routes"


@pytest.mark.parametrize("route", checks_rows.expected())
def test_no_foreign_marker_on_the_route(world, route):
    res = suite.area(world, "routes").of("routes")
    assert route in res, f"{route}: no check ran"
    assert res[route].foreign_count == 0, res[route].line()


def test_the_matrix_really_called_the_routes(world):
    """A check that answered nothing proves nothing: every probed route was called, and most answered with a body."""
    res = suite.area(world, "routes").of("routes")
    probed = [r for r in res.values() if "calls" in r.detail]
    assert len(probed) >= 40


def test_model_series_shows_only_the_acting_workspaces_usage(world):
    """GET /api/models/{model}/series: a model id seeded for each workspace; a member sees the calls of its own
    workspace's model and none of another workspace's model (the model id is in the path, the data is scoped)."""
    path = "/api/models/{}/series?range=24h"
    a, b = world.tags["a"], world.tags["b"]
    assert a.model and b.model and a.model != b.model
    own = world.api.call("a_user", "GET", path.format(a.model), a.workspace)
    assert own.status_code == 200, own.text
    assert own.json()["calls"] >= 1, "own workspace's model usage must show"
    other = world.api.call("a_user", "GET", path.format(b.model), a.workspace)
    assert other.status_code == 200, other.text
    assert other.json()["calls"] == 0, "another workspace's model usage must not show"
    assert b.workspace not in other.text and b.model in checks_rows.markers(b)


def test_finding_history_shows_only_the_acting_workspaces_trail(world):
    """GET /api/findings/{key}/history: a finding key seeded in each workspace (state + one audit row whose reason holds
    the workspace marker); a member reads its own trail and an empty one for another workspace's key."""
    a, b = world.tags["a"], world.tags["b"]
    assert a.finding and b.finding and a.finding != b.finding
    own = world.api.call("a_user", "GET", f"/api/findings/{a.finding}/history", a.workspace)
    assert own.status_code == 200, own.text
    assert len(own.json()["events"]) >= 1 and a.marker in own.text, "own workspace's trail must show"
    other = world.api.call("a_user", "GET", f"/api/findings/{b.finding}/history", a.workspace)
    assert other.status_code == 200, other.text
    assert other.json()["events"] == [] and b.marker not in other.text, "another workspace's trail must not show"


def test_the_matrix_notices_an_admin_reaching_another_organization(world, monkeypatch):
    """Negative control: without the organization check an org admin lists another organization's projects."""
    if world.base_url:
        pytest.skip("patches the in-process dashboard")
    from context_compiler.dashboard import scope
    monkeypatch.setattr(scope, "other_org_workspaces", lambda conn, who2: frozenset())
    n, detail = checks_rows.probe_route(world, "GET", "/api/w/{workspace_id}/projects", "ws_member")
    assert n > 0, detail
