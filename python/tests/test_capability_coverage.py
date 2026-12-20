"""Capability coverage gateway: the Rust matrix op round trip and the subject roster (agents and registered tools)."""
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401  (the `w` fixture)
from context_compiler import capability_coverage as cc

ANGLES = ["observability", "data_guard", "tool_governance", "compression", "evaluation", "finops", "audit", "identity",
          "reliability"]


def test_matrix_round_trips_the_rust_op():
    out = cc.matrix([
        {"id": "a1", "kind": "agent", "application_id": "app1", "mode": "proxy", "facts": {"observability": {"runs": 2}}},
        {"id": "a2", "kind": "agent", "application_id": "app1", "mode": "embedded", "facts": {}},
    ])
    assert sorted(out["totals"]) == sorted(ANGLES)
    assert out["subjects"] == 2


def test_matrix_normalises_mode_and_rejects_bad_kind():
    out = cc.matrix([{"id": "a", "kind": "agent", "application_id": "x", "mode": "both", "facts": {}}])
    assert out["subjects"] == 1
    with pytest.raises(ValueError):
        cc.matrix([{"id": "a", "kind": "robot", "application_id": "x", "mode": "proxy", "facts": {}}])
    with pytest.raises(ValueError):
        cc.matrix([{"id": "a", "kind": "agent", "application_id": "x", "mode": "weird", "facts": {}}])


def test_window_is_inclusive_utc_days():
    import datetime as dt
    d_from, d_to = cc.window(7, 1_700_000_000_000)
    assert d_to == dt.date(2023, 11, 14) and d_from == dt.date(2023, 11, 8)
    assert cc.window(0, 1_700_000_000_000)[0] == d_to
    assert (cc.window(9999, 1_700_000_000_000)[1] - cc.window(9999, 1_700_000_000_000)[0]).days == 89


@requires_postgres
def test_roster_lists_agents_and_tools(w):
    import psycopg
    from context_compiler import tool_access_store as tstore
    r = w.c.post(f'/api/w/{w.ws}/applications', headers=_h(w, 'wsadm'),
                 json={'name': 'app-r', 'environment': 'embedded-lab', 'integration_mode': 'embedded',
                       'agents': {'alpha': {}, 'beta': {}}})
    assert r.status_code == 201, r.text
    app_id = r.json()['application_id']
    with psycopg.connect(w.dsn) as conn:
        ns = conn.execute("SELECT namespace_id FROM cc_namespaces LIMIT 1").fetchone()[0]
        tstore.register_tool(conn, ns, 'mcp_server', 'files', '', 'test')
        conn.commit()
        rows = cc.roster(conn, w.ws)
    assert [x['kind'] for x in rows] == ['agent', 'agent', 'tool']
    assert {x['application_id'] for x in rows if x['kind'] == 'agent'} == {app_id}
    assert {x['mode'] for x in rows if x['kind'] == 'agent'} == {'embedded'}
    assert {x['id'] for x in rows if x['kind'] == 'agent'} == {'alpha', 'beta'}


class _Conn:
    """No agents, no workspace row; nothing else is touched."""
    rolled_back = False

    def execute(self, *_a, **_k):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def rollback(self):
        self.rolled_back = True


def test_roster_not_ready_tool_store_gives_no_tools(monkeypatch):
    from context_compiler import tool_access_store as ts

    def not_ready(*_a, **_k):
        raise ts.ToolAccessWriteError("the tool tables are not ready")
    monkeypatch.setattr(ts, "read_registry", not_ready)
    conn = _Conn()
    assert cc.roster(conn, "ws") == []
    assert not conn.rolled_back


def test_roster_unrelated_tool_store_error_propagates(monkeypatch):
    from context_compiler import tool_access_store as ts

    def boom(*_a, **_k):
        raise RuntimeError("connection dropped")
    monkeypatch.setattr(ts, "read_registry", boom)
    conn = _Conn()
    with pytest.raises(RuntimeError):
        cc.roster(conn, "ws")
    assert not conn.rolled_back


def test_no_provider_is_unsupported_for_compression():
    # Converse is compressed now (docs/superpowers/specs/2026-12-03-converse-compression-design.md R9): the set is kept, empty
    assert cc.UNSUPPORTED_COMPRESSION == set()
    assert not ({"bedrock"} <= cc.UNSUPPORTED_COMPRESSION)
