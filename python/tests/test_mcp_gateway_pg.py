"""mcp_gateway.PgStore over mcp_store on a scratch Postgres database: the gateway's store calls (observe with the
probed endpoint, sessions bound to server, workspace, principal and credential)."""
from contextlib import contextmanager

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, mcp_gateway, mcp_store as ms

pytestmark = requires_postgres
EP = "https://mcp.example.com/mcp"


class Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextmanager
    def connection(self, timeout=None):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            yield c


@pytest.fixture
def setup(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_MCP_ALLOWED_HOSTS", "CC_MCP_ALLOW_LOOPBACK_HTTP", "CC_MCP_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    with scratch_dsn("cc_mcpgw") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            ws = c.execute("SELECT workspace_id FROM cc_workspaces ORDER BY workspace_id LIMIT 1").fetchone()[0]
            aid = store.add_asset(c, "ns_default", "mcp_server", "github", "", "alice")
            sid = ms.create_server(c, aid, EP, actor="alice")
            c.commit()
        yield mcp_gateway.PgStore(Pool(dsn)), sid, ws, dsn


def test_observe_takes_the_probed_endpoint(setup):
    pg, sid, _, dsn = setup
    snap = catalog.mcp_snapshot("hi", [{"name": "a"}], [])
    assert pg.observe(sid, snap["digest"], snap["snapshot"], "replica-a", endpoint=EP) == {
        "status": "pending", "quarantined": False}
    with pytest.raises(ms.EndpointChanged):
        pg.observe(sid, snap["digest"], snap["snapshot"], "replica-a", endpoint="https://other.example.com/mcp")


def test_sessions_are_bound(setup):
    pg, sid, ws, _ = setup
    binding = (sid, ws, "alice", "tok_1")
    cid = pg.open_session(*binding, "up-123")
    assert pg.find_session(cid, *binding) == {"upstream_session": "up-123"}
    assert pg.find_session(cid, sid, ws, "bob", "tok_1") is None
    assert pg.find_session(cid, sid, ws, "alice", "tok_2") is None
    sessions = mcp_gateway.Sessions(pg)
    assert sessions.find(cid, binding) == (True, "up-123")
    assert sessions.find(cid, (sid, ws, "bob", "tok_1")) == (False, None)
    assert sessions.close(cid, binding) == {"upstream_session": "up-123"}
    assert pg.find_session(cid, *binding) is None

