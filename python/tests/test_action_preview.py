"""Preview before acting: the thin wrapper (row shaping, the core call, the saved row) and the route
POST /api/actions/{key}/preview with a fake database and the real core. The simulation, its edge states and every number are
Rust's (`cc_analytics::preview`, tested there); tests marked `needs_core` run it through `_core.preview_op`."""
from __future__ import annotations

import json

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import action_preview as ap  # noqa: E402
from context_compiler.dashboard import access, actions_api, scope  # noqa: E402

try:
    from context_compiler import _core
    HAS_CORE = hasattr(_core, "preview_op")
except Exception:  # pragma: no cover
    _core, HAS_CORE = None, False
needs_core = pytest.mark.skipif(not HAS_CORE, reason="rebuild the core: _core.preview_op is not in this build")

KEY = "advisor:cache_write_heavy:session"
NOW = 1_764_460_800.0  # 2025-11-30T00:00:00Z


def _row(k, conv="c1", agent="payments", manifest=True, keyed=True, referenced=("rk-other",)):
    """One query row: a 20k-token request ($ from the install's price table) with a 10k-token tool result seen at request 0."""
    units = [{"unit_id": "big", "kind": "tool", "ref_key": "rk-big", "tokens_after": 10000},
             {"unit_id": f"s{k}", "kind": "tool", "ref_key": None, "tokens_after": 20}]
    return (NOW - 86400 + k * 60.0, agent, "claude-sonnet-4-5", 2000, 17000, 1000, 0, False, manifest, conv if manifest else None,
            keyed, False, 0, json.dumps(list(referenced)), json.dumps(units))


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return (1,)


class _Conn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.db.sql.append((sql, params))
        if sql.startswith("INSERT INTO cc_action_previews"):
            self.db.saved.append(params)
            return _Result([])
        return _Result(self.db.rows)

    def rollback(self):
        pass

    def transaction(self):
        return self


class _Pool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        return _Conn(self.db)


class FakeDB:
    read_only = False

    def __init__(self, rows):
        self.rows, self.sql, self.saved = rows, [], []
        self._pool = _Pool(self)


def _client(db):
    async def audit(*a, **k):
        return None
    app = fastapi.FastAPI()
    actions_api.register_routes(app, lambda: db, audit, advisor_scan=lambda: {"runs": []}, clock=lambda: NOW)
    return TestClient(app, raise_server_exceptions=False)


def test_route_is_registered_as_a_workspace_scoped_read():
    assert access.ROUTE_PERMISSIONS[("POST", "/api/actions/{key}/preview")] == "read"
    assert scope.ROUTE_SCOPES[("POST", "/api/actions/{key}/preview")] == scope.WORKSPACE


def test_shape_rows_prices_the_input_side_and_keeps_manifest_metadata_only():
    reqs = ap.shape_rows([_row(0), _row(1, manifest=False)])
    a, b = reqs
    assert a["input_usd"] > 0 and a["cache_read_usd_per_token"] > 0 and a["has_usage"] is True
    assert a["conversation_id"] == "c1" and a["manifest"]["keyed"] is True
    assert [u["unit_id"] for u in a["manifest"]["units"]] == ["big", "s0"]
    assert "manifest" not in b                                   # no manifest row: Rust counts it as a gap, Python does not guess


def test_gather_reads_local_by_usage_and_shared_by_manifest_workspace_and_flags_a_cut():
    db = FakeDB([_row(k) for k in range(3)])
    with db._pool.connection() as conn:
        reqs, cut = ap.gather(conn, 7, NOW, None, cap=5)
        assert len(reqs) == 3 and cut is False
        reqs, cut = ap.gather(conn, 7, NOW, "ws1", cap=2)
        assert len(reqs) == 2 and cut is True
    local, shared = db.sql
    assert "LEFT JOIN cc_context_manifest" in local[0] and local[1][0] == NOW - 7 * 86400
    assert "m.workspace_id = %s" in shared[0] and shared[1][0] == "ws1"


@needs_core
def test_route_previews_saves_with_the_action_and_returns_rust_numbers():
    db = FakeDB([_row(k) for k in range(300)])
    r = _client(db).post(f"/api/actions/{KEY}/preview", json={"window_days": 7, "scope": "workspace"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["state"] == "ok" and p["replayed"] == 300 and p["changed"] == 250 and p["saved"] is True
    assert 0 <= p["saves"]["low_usd_week"] <= p["saves"]["high_usd_week"] and p["apply"]["allowed"] is True
    assert p["quality"].startswith("Not measured") and p["confidence"]["value"] <= 0.9
    assert [o["value"] for o in p["scope_options"]] == ["workspace", "agent:payments"]
    (ws, key, fix, window, sc, state, *_rest, result, _actor) = db.saved[0]
    assert (ws, key, fix, window, sc, state) == ("ws_default", KEY, "stub_old_tool_results", 7, "workspace", "ok")
    assert json.loads(result)["saves"] == p["saves"]


@needs_core
def test_route_edge_states_come_from_rust_and_never_invent_a_number():
    few = _client(FakeDB([_row(k) for k in range(50)])).post(f"/api/actions/{KEY}/preview", json={"window_days": 7}).json()
    assert few["state"] == "not_enough_data" and few["saves"] is None and few["apply"]["allowed"] is False
    none = _client(FakeDB([_row(k, manifest=False) for k in range(300)])).post(f"/api/actions/{KEY}/preview", json={"window_days": 30}).json()
    assert none["state"] == "cannot_replay" and none["saves"] is None and none["gaps"]["no_manifest"] == 300
    unkeyed = _client(FakeDB([_row(k, keyed=False) for k in range(300)])).post(f"/api/actions/{KEY}/preview", json={}).json()
    assert unkeyed["state"] == "cannot_replay" and unkeyed["gaps"]["unkeyed"] == 300


@needs_core
def test_route_refuses_bad_input_and_actions_with_no_preview():
    c = _client(FakeDB([]))
    assert c.post(f"/api/actions/{KEY}/preview", json={"window_days": 14}).status_code == 400   # Rust: bad_window
    assert c.post(f"/api/actions/{KEY}/preview", json={"window_days": "7"}).status_code == 400
    assert c.post(f"/api/actions/{KEY}/preview", json={"scope": "agent:"}).status_code == 400
    assert c.post(f"/api/actions/{KEY}/preview", content=b"[1]").status_code == 400
    assert c.post("/api/actions/advisor:cache_loss:cache/preview", json={}).status_code == 404
    assert c.post("/api/actions/x/preview", json={}).status_code == 400


@needs_core
def test_a_read_only_install_still_previews_but_saves_nothing():
    db = FakeDB([_row(k) for k in range(300)])
    db.read_only = True
    p = _client(db).post(f"/api/actions/{KEY}/preview", json={"window_days": 7}).json()
    assert p["state"] == "ok" and p["saved"] is False and db.saved == []


def test_without_the_core_op_the_route_says_unavailable():
    class Old:
        pass
    assert ap.op({"op": "fixes"}, Old())["refusal"]["code"] == "no_core"
    assert ap.fix_for_action(KEY, Old()) is None
