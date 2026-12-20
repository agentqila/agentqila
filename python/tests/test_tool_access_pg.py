"""tool_access.py on a scratch Postgres database (never ccdb): the policy snapshot and principal-facts caches tied to
slice 1's cc_auth listener (two ToolAccess objects with a listener each are two proxy replicas), the gate factory,
the batch-path switch and the per-minute counts (slice 2 spec 6.2, 6.4, 6.6)."""
from __future__ import annotations

import contextlib
import uuid

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import identity, tool_access
from context_compiler import tool_access_store as tas
from context_compiler import workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True), ("carol", "viewer", True)]
TOOLS = {"tools": [{"name": "refund_payment", "input_schema": {"type": "object"}},
                   {"name": "get_weather", "input_schema": {"type": "object"}}]}


def _ident(principal, workspace="ws_default"):
    return {"org": "org_default", "workspace": workspace, "principal": principal, "role": "viewer",
            "credential_id": None, "chain": [principal], "unattributed": False}


UNATTRIBUTED = {"org": "org_default", "workspace": "ws_default", "principal": None, "role": None,
                "credential_id": None, "chain": [], "unattributed": True}


class Pool:
    """A pool wrapper: `down = True` makes every checkout fail like an unreachable database."""

    def __init__(self, pool):
        self._pool, self.down, self.checkouts = pool, False, 0

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        self.checkouts += 1
        with self._pool.connection(timeout=timeout) as conn:
            yield conn


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ta") as d:
        def world(c):
            from context_compiler.metrics.postgres import SCHEMA_SQL
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, USERS)
            c.commit()
            tas.register_tool(c, "ns_default", "tool", "refund_payment", "", "alice")
            store.set_grant(c, "bob", "ns_default", "read", "alice")
        _write(d, world)
        yield d


@pytest.fixture
def pool(dsn):
    from psycopg_pool import ConnectionPool
    p = ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    yield Pool(p)
    p.close()


@pytest.fixture
def replicas(dsn):
    made = []

    def make(pool, listen=True, **kw):
        listener = None
        if listen:
            listener = identity.AuthListener(dsn, "px_" + uuid.uuid4().hex[:12], lambda: None)
            assert listener.wait_healthy(10)
        ta = tool_access.ToolAccess(pool, listener, mode=kw.pop("mode", "shared"), **kw)
        made.append((ta, listener))
        return ta

    yield make
    for ta, listener in made:
        ta.close()
        if listener is not None:
            listener.close()


def _withheld(ta, who, shape="anthropic_messages", fields=TOOLS):
    out = ta.gate(who, shape).filter(fields)
    assert out["ok"] is True, out
    return {w["key"]: w["reason"] for w in out["report"]["withheld"]}


def _ack(dsn, epoch):
    import psycopg
    return identity.wait_for_ack(lambda: psycopg.connect(dsn, autocommit=True), epoch, timeout=3.0)


def _epoch(c) -> int:
    return ws.current_epoch(c)


def test_a_member_gets_a_gate_that_allows_granted_tools(pool, replicas):
    ta = replicas(pool)
    h = ta.gate(_ident("bob"), "anthropic_messages")
    assert (h.workspace, h.principal_id, h.chain, h.shape) == ("ws_default", "bob", ["bob"], "anthropic_messages")
    out = h.filter(TOOLS)
    assert out["ok"] is True and out["changed"] is False and out["report"]["withheld"] == []
    assert out["report"]["unregistered"] == ["get_weather"]
    assert _withheld(ta, _ident("carol")) == {"refund_payment": "no_grant"}
    # Records: content-free rows with the trace's ids and the gate's context.
    h = ta.gate(_ident("carol"), "anthropic_messages")
    rows = h.rows("request", h.filter(TOOLS)["report"]["withheld"])

    class Trace:
        request_id, run_id = str(uuid.uuid4()), None
    trace = Trace()
    assert ta.record(trace, rows) == 1
    (row,) = trace.tool_access
    assert set(row) == set(tas.DECISION_COLUMNS)
    assert row["request_id"] == trace.request_id and row["tool"] == "refund_payment" and row["chain"] == ["carol"]
    assert row["policy_version"] == h.policy_version > 0 and row["outcome"] == "withheld"
    assert ta.status()["enabled"] is True and ta.status()["registered"] == 1


def test_warm_caches_answer_without_a_query(pool, replicas):
    ta = replicas(pool)
    ta.gate(_ident("bob"), "openai_chat")
    before = pool.checkouts
    for _ in range(5):
        assert _withheld(ta, _ident("bob")) == {}
    assert pool.checkouts == before and ta.policy.rebuilds == 1 and ta.facts.hits >= 5


def test_a_notification_drops_snapshot_and_facts_on_both_replicas(dsn, pool, replicas):
    a, b = replicas(pool), replicas(pool)
    for r in (a, b):
        assert _withheld(r, _ident("bob")) == {} and r.facts.size() == 1
    writes = [
        ("grant revoke", lambda c: store.revoke_grant(c, "bob", "ns_default"),
         {"refund_payment": "no_grant"}),
        ("policy to withhold", lambda c: tas.put_policy(c, "withhold", "alice"),
         {"refund_payment": "no_grant", "get_weather": "unregistered"}),
    ]
    for label, write, expect in writes:
        epoch = _write(dsn, lambda c, w=write: (w(c), _epoch(c))[1])
        assert _ack(dsn, epoch)["pending"] == 0, label
        for r in (a, b):
            assert r.facts.size() == 0, label
            assert _withheld(r, _ident("bob")) == expect, label
    # A registration (here: of an MCP server) is enforced on the next request too.
    epoch = _write(dsn, lambda c: (tas.register_tool(c, "ns_default", "mcp_server", "github", "", "alice"),
                                   _epoch(c))[1])
    assert _ack(dsn, epoch)["pending"] == 0
    fields = {"tools": [{"name": "mcp__github__create_issue", "input_schema": {"type": "object"}}]}
    for r in (a, b):
        assert _withheld(r, _ident("bob"), fields=fields) == {"mcp__github__create_issue": "no_grant"}


def test_without_a_healthy_listener_the_version_is_checked_every_call(dsn, pool, replicas):
    ta = replicas(pool, listen=False)
    for _ in range(3):
        assert _withheld(ta, _ident("bob")) == {}
    assert ta.policy.rebuilds == 1 and ta.policy.version_checks == 2
    assert ta.facts.lookups == 3 and ta.facts.size() == 0  # facts never cached without a listener
    # A write that withdraws, with nobody listening: the next call sees it.
    _write(dsn, lambda c: store.revoke_grant(c, "bob", "ns_default"))
    assert _withheld(ta, _ident("bob")) == {"refund_payment": "no_grant"}
    assert ta.policy.rebuilds == 2
    assert ta.status()["listener_ok"] is False


def test_the_registry_and_hierarchy_are_read_in_one_snapshot(dsn, pool, replicas, monkeypatch):
    """A schema and its registration committed between the hierarchy read and the registry read: the rebuild sees
    neither, so the snapshot is not refused (`invalid_registry`) until the next rebuild."""
    ta = replicas(pool, listen=False)
    real = ws.read_workspaces
    done = []

    def racing(conn):
        out = real(conn)
        if not done:
            done.append(1)

            def add(c):
                ns = store.create_namespace(c, "cat_default", "late", "alice")
                tas.register_tool(c, ns, "tool", "late_tool", "", "alice")
            _write(dsn, add)
        return out

    monkeypatch.setattr(ws, "read_workspaces", racing)
    assert _withheld(ta, _ident("bob")) == {}
    assert done and ta.status()["registered"] == 1
    # The next call sees the new version and both rows together.
    assert _withheld(ta, _ident("bob"), fields={"tools": [{"name": "late_tool"}]}) == {"late_tool": "no_grant"}
    assert ta.status()["registered"] == 2


def test_database_down_raises_policy_unavailable(pool, replicas):
    ta = replicas(pool, listen=False)
    pool.down = True
    with pytest.raises(tool_access.PolicyUnavailable) as e:
        ta.gate(_ident("bob"), "anthropic_messages")
    assert str(e.value) == "tool_policy_unavailable"
    assert ta.in_force() is True  # fail closed: unfilterable paths are refused
    pool.down = False
    assert ta.in_force() is True  # one registration
    # Snapshot cached but facts unreachable: still unavailable.
    ta.gate(_ident("bob"), "anthropic_messages")
    pool.down = True
    with pytest.raises(tool_access.PolicyUnavailable):
        ta.gate(_ident("bob"), "anthropic_messages")


def test_in_force_is_false_with_nothing_registered_and_policy_allow(dsn, pool, replicas):
    ta = replicas(pool, listen=False)
    asset = _write(dsn, lambda c: c.execute("SELECT asset_id FROM cc_assets WHERE kind = 'tool'").fetchone()[0])
    _write(dsn, lambda c: tas.unregister_tool(c, asset, "alice"))
    assert ta.in_force() is False
    _write(dsn, lambda c: tas.put_policy(c, "withhold", "alice"))
    assert ta.in_force() is True


def test_unattributed_identity_has_an_empty_chain(pool, replicas):
    ta = replicas(pool)
    h = ta.gate(UNATTRIBUTED, "openai_chat")
    assert h.chain == [] and h.principal_id is None and h.unattributed is True
    fields = {"tools": [{"type": "function", "function": {"name": n}} for n in ("refund_payment", "get_weather")]}
    out = h.filter(fields)
    assert {w["key"]: w["reason"] for w in out["report"]["withheld"]} == {"refund_payment": "no_principal"}
    assert out["report"]["unregistered"] == ["get_weather"]
    assert ta.facts.lookups == 0


def test_local_mode_is_not_enabled(pool, replicas):
    ta = replicas(pool, listen=False, mode="local")
    assert ta.enabled() is False
    with pytest.raises(ValueError):
        ta.gate(_ident("bob"), "anthropic_messages")
    ta.count("ws_default", [("get_weather", "allowed")])
    assert ta.status()["enabled"] is False and ta.status()["outcomes"] == {} and pool.checkouts == 0


def test_shape_for_maps_every_path_of_6_2():
    m = tool_access.shape_for
    assert m("/v1/messages") == m("/v1/messages/count_tokens") == m("/v1/messages?beta=true") == "anthropic_messages"
    assert m("/v1/chat/completions") == m("/openai/v1/chat/completions/") == "openai_chat"
    assert m("/v1/responses") == m("/v1/responses/input_tokens") == "openai_responses"  # a count carries the same tools
    for p in ("/v1/messages/batches", "/v1/batches", "/v1/completions", "/v1/embeddings", "/v1/responses/r_1/cancel",
              "/v1/messagesx", "", None, 3):
        assert m(p) is None, p
    assert tool_access.SHAPES == {"anthropic_messages", "openai_chat", "openai_responses"}


def test_counts_flush_to_minutes(dsn, pool, replicas):
    now = [1_800_000_030.0]
    ta = replicas(pool, listen=False, clock=lambda: now[0], flush_s=3600)
    ta.count("ws_default", [("get_weather", "unregistered"), ("lookup", "allowed"), ("x", "bogus"), "bad"])
    ta.count("ws_default", [("get_weather", "unregistered")])
    now[0] += 60
    ta.count("ws_default", [("refund_payment", "withheld")])
    ta.flush()
    ta.count("ws_default", [("refund_payment", "withheld")])
    ta.flush()
    rows = _write(dsn, lambda c: c.execute("""SELECT EXTRACT(EPOCH FROM minute)::bigint, workspace_id, tool, outcome,
                                              count FROM cc_tool_access_minutes ORDER BY 1, 3""").fetchall())
    assert rows == [(1_800_000_000, "ws_default", "get_weather", "unregistered", 2),
                    (1_800_000_000, "ws_default", "lookup", "allowed", 1),
                    (1_800_000_060, "ws_default", "refund_payment", "withheld", 2)]
    assert ta.status()["outcomes"] == {"unregistered": 2, "allowed": 1, "withheld": 2}


def test_long_names_are_kept_truncated_and_a_workspaceless_identity_is_unavailable(pool, replicas):
    ta = replicas(pool, listen=False, flush_s=3600)
    ta.count("ws_default", [("x" * 5000, "unregistered"), ("x" * 6000, "unregistered")])
    assert [k[2] for k in ta._counts._pending] == ["x" * tool_access.TOOL_MAX]
    with pytest.raises(tool_access.PolicyUnavailable):
        ta.gate({"workspace": None, "chain": ["bob"], "role": "viewer"}, "anthropic_messages")
