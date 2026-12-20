"""Shared mode end to end on a scratch Postgres database (never ccdb): Finance and Support see only their own runs on
every scoped route, a foreign run reads as missing, org-wide views are admin-only, and Legacy/Unassigned is
admin-only until assigned."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard.scope import ROUTE_SCOPES, RUN  # noqa: E402
from _c3_world import _get, _listed, world  # noqa: E402,F401
from _dash import auth, remote_client  # noqa: E402

RUN_PATHS = sorted(p for (m, p), cls in ROUTE_SCOPES.items() if cls == RUN)


def test_each_department_lists_only_its_own_runs(world):
    w = world
    assert _listed(w, "fin") == set(w.fin)
    assert _listed(w, "sup") == set(w.sup)
    assert _listed(w, "aud") == set()
    assert _listed(w, "admin") == set(w.fin + w.sup + w.legacy)
    assert _listed(w, "admin", **{"X-CC-Scope": w.fin_cat}) == set(w.fin)
    # another department's catalog and a scope that does not exist look the same: nothing
    assert _listed(w, "fin", **{"X-CC-Scope": "cat_nonexistent"}) == set()
    assert _listed(w, "sup", **{"X-CC-Scope": w.fin_cat}) == set()


def test_a_foreign_run_reads_as_missing_on_every_run_route(world):
    w = world
    for path in RUN_PATHS:
        url = path.replace("{run_id}", w.sup[0]).replace("{component}", "guard")
        r = _get(w, "fin", url)
        assert r.status_code == 404 and r.json() == {"error": "run not found"}, (path, r.status_code, r.text)
        missing = _get(w, "fin", path.replace("{run_id}", str(uuid.uuid4())).replace("{component}", "guard"))
        assert missing.status_code == 404 and missing.json() == r.json(), path


def test_own_runs_and_their_subagents_are_readable(world):
    w = world
    assert _get(w, "fin", f"/api/runs/{w.fin[0]}").status_code == 200
    assert _get(w, "fin", f"/api/runs/{w.child}").status_code == 200  # follows its parent's namespace
    assert _get(w, "admin", f"/api/runs/{w.sup[0]}").status_code == 200
    # a viewer's grant never gives content: the role refuses before the scope is asked
    assert _get(w, "sup", f"/api/runs/{w.sup[0]}/handoffs").status_code == 403


def test_org_wide_views_are_admin_only(world):
    w = world
    for who in ("fin", "sup", "aud"):
        r = _get(w, who, "/api/stats")
        assert r.status_code == 403 and r.json()["error"] == "org_wide_view", who
    assert _get(w, "admin", "/api/stats").status_code != 403
    ctx = {who: _get(w, who, "/api/catalog/context").json()["org_wide"] for who in ("fin", "admin")}
    assert ctx == {"fin": False, "admin": True}


def test_unassigned_runs_appear_once_assigned_and_grants_apply_at_once(world):
    w = world
    c = remote_client(w.app)
    r = c.post(f"/api/admin/catalog/namespaces/{w.fin_ns}/runs", json={"run_ids": [w.legacy[0]]},
               headers=auth(w.users["admin"].token))
    assert r.status_code == 200 and r.json() == {"ok": True, "assigned": 1}
    assert w.legacy[0] in _listed(w, "fin")
    revoke = c.delete("/api/admin/catalog/grants", params={"principal": w.users["fin"].name, "scope": w.fin_cat},
                      headers=auth(w.users["admin"].token))
    body = revoke.json()
    # A revoke withdraws access, so the answer also reports the proxy replicas that acknowledged it (slice 2 spec 7.1).
    assert {k: body[k] for k in ("ok", "revoked")} == {"ok": True, "revoked": True} and "replicas" in body
    assert _listed(w, "fin") == set()


def test_org_wide_websockets_are_admin_only(world):
    # The breakpoint socket holds every department's paused requests: an operator whose grant covers one catalog is
    # refused (4403, as for any forbidden socket); the admin connects.
    from starlette.websockets import WebSocketDisconnect
    w = world
    for who, refused in (("fin", True), ("admin", False)):
        c = remote_client(w.app)
        url = str(c.base_url).replace("http", "ws", 1).rstrip("/") + "/api/breakpoints/ws"
        with c.websocket_connect(url, headers={"origin": "http://dash.example:8741", **auth(w.users[who].token)}) as ws:
            if refused:
                with pytest.raises(WebSocketDisconnect) as e:
                    ws.receive_text()
                assert e.value.code == 4403, who
            else:
                ws.send_json({"type": "noop"})
                ws.close()
    w.app.state.bp_ws_manager._connections.clear()
