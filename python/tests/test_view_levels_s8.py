"""View levels S8 (docs/superpowers/specs/2026-11-23-view-granularity-audit.md): the User level ("my runs"). A run carries the
person the proxy attributed it to at creation (`cc_run_workspaces.principal_id`, from the token's own principal); the
User level narrows the run set to that person, only where the workspace stores the person (Standard privacy) and only on
the routes whose rows are root runs. No backfill and no guessing from client names: a run with no recorded person is
nobody's. Same world as test_view_levels (`member` belongs to ws_f1; `depadm` to no workspace; `admin` is the org admin)."""
from __future__ import annotations

import psycopg
import pytest

from _scratch_pg import requires_postgres
from test_view_levels import _get, _lvl, levels_world  # noqa: F401 - the fixture and helpers of the S1 to S4 tests


@pytest.fixture
def mine(levels_world):
    """Two of ws_f1's three runs are the member's own; the third was recorded under another person; ws_f2's runs have no
    recorded person at all (an unattributed client)."""
    w = levels_world
    me = w.users["member"].name
    with psycopg.connect(w.dsn, autocommit=True) as conn:
        conn.execute("UPDATE cc_run_workspaces SET principal_id = %s WHERE run_id = ANY(%s::uuid[])", (me, w.runs["f1"][:2]))
        conn.execute("UPDATE cc_run_workspaces SET principal_id = 'someone-else' WHERE run_id = %s::uuid", (w.runs["f1"][2],))
        conn.execute("UPDATE cc_run_workspaces SET principal_id = NULL, unattributed = TRUE WHERE run_id = ANY(%s::uuid[])", (w.runs["f2"],))
    w.mine = set(w.runs["f1"][:2])
    return w


def _user():
    return {"X-CC-Level": "user"}


@requires_postgres
def test_the_user_level_is_offered_where_the_person_is_recorded_and_says_why_not_elsewhere(mine):
    w = mine
    mem = _get(w, "member", "/api/me/view-scopes?page=runs").json()
    assert mem["levels"] == ["workspace", "user"] and mem["user"] == {"offered": True, "why": ""}
    # a department admin belongs to no workspace: no run of theirs can exist, so the level is not offered, and says why
    dep = _get(w, "depadm", "/api/me/view-scopes?page=runs").json()
    assert dep["levels"] == ["department", "workspace"] and dep["user"] == {"offered": False, "why": "not_attributed"}
    # a page whose rows are not runs never offers it
    assert "user" not in _get(w, "member", "/api/me/view-scopes?page=guard").json()["levels"]


@requires_postgres
def test_my_runs_are_only_the_runs_recorded_under_my_name(mine):
    w = mine
    r = _get(w, "member", "/api/runs", **_user())
    assert r.status_code == 200, r.text
    body = r.json()
    assert {x["run_id"] for x in body["runs"]} == w.mine and body["level"] == "user"
    # the answer says what attribution there is: 3 runs here carry a person (2 mine), 2 carry none
    assert body["attribution"] == {"recorded": 3, "mine": 2}
    ov = _get(w, "member", "/api/overview", **_user()).json()
    assert ov["runs"]["count"] == 2 and ov["level"] == "user"
    # no header: exactly today's workspace read, all three of the workspace's runs
    plain = _get(w, "member", "/api/runs", **{"X-CC-Workspace": w.ws["f1"]}).json()
    assert {x["run_id"] for x in plain["runs"]} == set(w.runs["f1"]) and "attribution" not in plain


@requires_postgres
def test_another_person_never_sees_my_runs_and_the_cache_does_not_mix_them(mine):
    w = mine
    first = {x["run_id"] for x in _get(w, "member", "/api/runs", **_user()).json()["runs"]}
    # the org admin is a member of every workspace, so the level is theirs too: but nothing is recorded under their name
    adm = _get(w, "admin", "/api/runs", **_user())
    assert adm.status_code == 200 and adm.json()["runs"] == [] and adm.json()["attribution"]["mine"] == 0
    assert adm.json()["attribution"]["recorded"] >= 3  # attribution works: "no runs of yours", not "not attributed"
    assert _get(w, "admin", "/api/overview", **_user()).json()["runs"]["count"] == 0
    assert {x["run_id"] for x in _get(w, "member", "/api/runs", **_user()).json()["runs"]} == first == w.mine


@requires_postgres
def test_a_person_with_no_recorded_workspace_is_refused_the_level_never_shown_an_empty_list(mine):
    w = mine
    r = _get(w, "depadm", "/api/runs", **_user())
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"


@requires_postgres
def test_the_user_level_is_refused_on_routes_whose_rows_are_not_runs(mine):
    w = mine
    for path in ("/api/llm-usage", "/api/guard/summary", "/api/series?metric=spend&range=7d", "/api/safety", "/api/alerts/stuck",
                 "/api/tool-decisions/summary"):
        r = _get(w, "member", path, **_user())
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", (path, r.status_code, r.text)


@requires_postgres
def test_a_workspace_that_stores_pseudonyms_cannot_list_by_person(mine, monkeypatch):
    from context_compiler import view_level
    w = mine
    monkeypatch.setattr(view_level, "_stores_person", lambda *_a: False)  # every workspace is pseudonymous or aggregate-only
    mem = _get(w, "member", "/api/me/view-scopes?page=runs").json()
    assert mem["levels"] == ["workspace"] and mem["user"]["why"] == "not_attributed"
    assert _get(w, "member", "/api/runs", **_user()).status_code == 403
