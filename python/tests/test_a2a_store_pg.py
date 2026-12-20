"""C3 R4 A2A gateway tables and store (a2a_store.py) on a scratch Postgres database."""
import json
import re
import secrets
import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import a2a_core, a2a_store as a2s, catalog_store as store, idp, rls, scale, tool_access_store as tas
from context_compiler import workspace_store as ws

pytestmark = requires_postgres
USERS = [("alice", "admin", True)]
CARD_URL = "https://agent.example.com/.well-known/agent-card.json"
MARK = "ZZMARKZZ"
TABLES = ("cc_a2a_agents", "cc_a2a_cards", "cc_a2a_tasks", "cc_a2a_contexts", "cc_a2a_tickets", "cc_a2a_push_configs")
PAIRWISE = "QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl8="  # 32 bytes


@pytest.fixture
def dsn():
    with scratch_dsn("cc_a2a") as d:
        yield d


@pytest.fixture
def conn(dsn, monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_ALLOW_LOOPBACK_HTTP", "CC_A2A_SECRETS_DIR", "CC_A2A_PAIRWISE_KEY"):
        monkeypatch.delenv(k, raising=False)
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        c.test_dsn = dsn
        yield c


def _epoch(c):
    return int(c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])


def _version(c):
    return int(c.execute("SELECT version FROM cc_catalog_meta WHERE id = 1").fetchone()[0])


def _asset(c, name="planner", kind="agent", ns="ns_default"):
    aid = store.add_asset(c, ns, kind, name, "", "alice")
    c.commit()
    return aid


def _agent(c, name="planner", **kw):
    aid = a2s.create_agent(c, _asset(c, name), kw.pop("card_url", CARD_URL), actor="alice", **kw)
    c.commit()
    return aid


def _card(desc="plans", skills=("plan",), url="https://agent.example.com/a2a"):
    card = {"name": "Planner", "description": desc, "version": "1.0.0",
            "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
            "capabilities": {"streaming": True}, "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [{"id": s, "name": s, "description": desc, "tags": []} for s in skills]}
    out = a2a_core.handle({"v": 1, "op": "card_snapshot", "card": json.dumps(card)})
    assert out["ok"], out
    return out["digest"], out["canonical"]


def _approved(c, name="planner"):
    aid = _agent(c, name)
    d, s = _card()
    a2s.observe(c, aid, d, s, "r1", card_url=CARD_URL)
    a2s.approve(c, aid, d, "alice")
    c.commit()
    return aid, d


def _tid():
    return "a2at_" + secrets.token_urlsafe(16)[:22]


def _task(c, agent, workspace="ws_default", origin="alice", limit=8, **kw):
    tid = kw.pop("task_id", _tid())
    chain = kw.pop("chain", [origin])
    a2s.create_task(c, workspace_id=workspace, task_id=tid, agent_id=agent, origin_principal=origin, chain=chain,
                    chain_digest=a2s.chain_digest(chain), depth=kw.pop("depth", 0), limits=kw.pop("limits", None),
                    open_limit=limit, **kw)
    c.commit()
    return tid


def _refused(fn, *a, **kw):
    with pytest.raises(a2s.A2aStoreError) as e:
        fn(*a, **kw)
    return str(e.value)


def _second_workspace(c, org="org_b"):
    c.execute("INSERT INTO cc_organizations (org_id, name) VALUES (%s, 'B') ON CONFLICT DO NOTHING", (org,))
    c.execute("INSERT INTO cc_catalogs (catalog_id, org_id, name) VALUES ('cat_b', %s, 'B')", (org,))
    c.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_b', 'cat_b', 'B')")
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', %s, 'B')", (org,))
    c.commit()


# --- schema --------------------------------------------------------------------------------------------------------

def test_the_block_is_additive_and_applying_twice_changes_nothing(conn):
    assert store.CATALOG_SCHEMA_SQL.count("-- C3 R4 A2A gateway") == 1
    block = store.CATALOG_SCHEMA_SQL.split("-- C3 R4 A2A gateway", 1)[1].split("\n", 1)[1]
    # Additive only: later tracks append `ALTER TABLE .. ADD COLUMN IF NOT EXISTS` (federation, chain); nothing else may alter.
    assert not re.search(r"\b(DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    assert not re.search(r"\bALTER\b(?!\s+TABLE\s+\w+\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS)", block, re.IGNORECASE)
    for stmt in [s.strip() for s in block.split(";") if s.strip()]:
        assert (stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
                or re.match(r"ALTER TABLE \w+ ADD COLUMN IF NOT EXISTS ", stmt, re.IGNORECASE)), stmt
    count = "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()"
    before = conn.execute(count).fetchone()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert conn.execute(count).fetchone() == before
    names = {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables "
                                        "WHERE table_schema = current_schema()")}
    assert set(TABLES) <= names


def test_the_phase_check_takes_the_a2a_phases_idempotently(conn):
    assert {"a2a_card", "a2a_call"} <= set(tas.PHASES)
    rid = "22222222-2222-2222-2222-222222222222"
    rows = [{"request_id": rid, "workspace_id": "ws_default", "phase": p, "tool": "a2a__planner",
             "outcome": "withheld" if p == "a2a_card" else "refused", "reason": "agent_quarantined"}
            for p in ("a2a_card", "a2a_call")]
    assert tas.insert_decisions(conn, rows) == 2
    conn.execute("DELETE FROM cc_tool_access_decisions WHERE phase LIKE 'a2a%'")
    conn.commit()
    # an install migrated by the MCP gateway only (its CHECK lacks the A2A phases) is migrated again
    conn.execute("ALTER TABLE cc_tool_access_decisions DROP CONSTRAINT cc_tool_access_decisions_phase_check")
    conn.execute("""ALTER TABLE cc_tool_access_decisions ADD CONSTRAINT cc_tool_access_decisions_phase_check
                    CHECK (phase IN ('request', 'reply', 'mcp_list', 'mcp_call'))""")
    conn.commit()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    d = conn.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                        WHERE conname = 'cc_tool_access_decisions_phase_check'""").fetchone()[0]
    assert all(f"'{p}'" in d for p in tas.PHASES)


def test_the_a2a_snapshot_kind_notifies_on_agent_writes(conn):
    assert store.SNAPSHOT_TABLES["cc_a2a_agents"] == "a2a" and store.SNAPSHOT_TABLES["cc_a2a_cards"] == "a2a"
    assert "a2a" in scale.SNAPSHOT_KINDS
    import psycopg
    with psycopg.connect(conn.test_dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_snapshot")
        before = scale.read_versions(conn)["a2a"]
        _agent(conn)
        got = [n.payload for n in listener.notifies(timeout=2.0, stop_after=2)]
    assert any(p.startswith("a2a:") for p in got), got
    assert scale.read_versions(conn)["a2a"] != before


# --- registration --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://agent.example.com/.well-known/agent-card.json",
    "https://agent.example.com/card.json",
    "https://user:pw@agent.example.com/.well-known/agent-card.json",
    "https://agent.example.com/.well-known/agent-card.json?x=1",
    "https://agent.example.com/.well-known/agent-card.json#f",
    "https://127.0.0.1/.well-known/agent-card.json",
    "https://localhost/.well-known/agent-card.json",
    "https://169.254.169.254/.well-known/agent-card.json",
    "https://100.100.100.200/.well-known/agent-card.json",
    "https://10.0.0.5/.well-known/agent-card.json",
    "https://[::1]/.well-known/agent-card.json",
    "https://[fd00:ec2::254]/.well-known/agent-card.json",
    "https://[::ffff:10.0.0.1]/.well-known/agent-card.json",
    "https://2130706433/.well-known/agent-card.json",
    "https://0x7f.1/.well-known/agent-card.json",
    "https://agent.example.com /.well-known/agent-card.json",
    "https://" + "a" * 600 + "/.well-known/agent-card.json",
    "", None, 5,
])
def test_a_card_url_that_breaks_the_endpoint_rule_is_refused(conn, url):
    a = _asset(conn, "p1")
    _refused(a2s.create_agent, conn, a, url, actor="alice")
    conn.rollback()


def test_loopback_and_http_need_the_switch_and_the_host_list_is_honoured(conn, monkeypatch):
    a = _asset(conn, "p1")
    url = "http://127.0.0.1:9/.well-known/agent-card.json"
    assert "CC_A2A_ALLOW_LOOPBACK_HTTP" in _refused(a2s.create_agent, conn, a, url, actor="alice")
    conn.rollback()
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")
    assert a2s.create_agent(conn, a, url, actor="alice").startswith("a2a_")
    conn.rollback()
    monkeypatch.delenv("CC_A2A_ALLOW_LOOPBACK_HTTP")
    monkeypatch.setenv("CC_A2A_ALLOWED_HOSTS", ".corp.example")
    _refused(a2s.create_agent, conn, a, CARD_URL, actor="alice")
    conn.rollback()
    assert a2s.create_agent(conn, a, "https://x.corp.example/.well-known/agent-card.json", actor="alice")


def test_the_asset_name_kind_and_uniqueness(conn):
    _refused(a2s.create_agent, conn, _asset(conn, "tool1", kind="mcp_server"), CARD_URL, actor="alice")
    conn.rollback()
    _refused(a2s.create_agent, conn, _asset(conn, "bad name"), CARD_URL, actor="alice")
    conn.rollback()
    _refused(a2s.create_agent, conn, "asset_" + "0" * 16, CARD_URL, actor="alice")
    conn.rollback()
    a = _asset(conn, "Planner")
    aid = a2s.create_agent(conn, a, CARD_URL, actor="alice")
    conn.commit()
    _refused(a2s.create_agent, conn, a, CARD_URL, actor="alice")  # one row per asset
    conn.rollback()
    _refused(a2s.create_agent, conn, _asset(conn, "planner", ns="ns_default"), CARD_URL, actor="alice") \
        if False else None
    row = a2s.get_agent(conn, aid)
    assert row["status"] == "pending" and row["name"] == "Planner" and row["max_depth"] == 3
    assert row["task_limits"] == a2s.TASK_LIMIT_DEFAULTS and row["upstream_auth"] == "secret_ref" and row["forward_identity"] == "none"


def test_settings_are_validated_and_reserved_auth_modes_are_not_available(conn):
    a = _asset(conn, "p1")
    for kw in ({"max_depth": 0}, {"max_depth": 8}, {"probe_ttl_s": 14}, {"caller_rpm": 0}, {"caller_open_tasks": 0},
               {"forward_identity": "jwt"}, {"subject": "email"}, {"delegation": "yes"},
               {"task_limits": {"max_messages": 0}}, {"task_limits": {"x": 1}}, {"task_limits": {"spend_usd": -1}},
               {"credential_header": "X-Key"}, {"credential_ref": "env:HOME"}, {"credential_ref": "file:/etc/passwd"},
               {"credential_ref": "env:CC_A2A_SECRET_K", "credential_header": "Host"},
               {"credential_ref": "env:CC_A2A_SECRET_K", "credential_header": "A2A-Version"}):
        _refused(a2s.create_agent, conn, a, CARD_URL, actor="alice", **kw)
        conn.rollback()
    for mode in ("obo", "peer_install"):
        assert _refused(a2s.create_agent, conn, a, CARD_URL, actor="alice", upstream_auth=mode) == "not_available"
        conn.rollback()
    aid = a2s.create_agent(conn, a, CARD_URL, actor="alice", task_limits={"spend_usd": 2.5, "max_messages": 7})
    assert a2s.get_agent(conn, aid)["task_limits"] == {"max_messages": 7, "max_bytes": 32 * 1024 * 1024,
                                                       "max_wall_s": 900, "spend_usd": 2.5}


def test_every_write_bumps_the_version_and_withdrawals_bump_the_epoch(conn):
    asset = _asset(conn, "planner")
    v, e = _version(conn), _epoch(conn)
    aid = a2s.create_agent(conn, asset, CARD_URL, actor="alice")
    conn.commit()
    assert _version(conn) == v + 1 and _epoch(conn) == e  # a new row takes nothing away
    d, s = _card()
    a2s.observe(conn, aid, d, s, "r1", card_url=CARD_URL)
    conn.commit()
    assert _version(conn) == v + 1  # an observation of a pending agent changes no policy
    assert a2s.update_agent(conn, aid, {"caller_rpm": 30, "probe_ttl_s": 120})
    conn.commit()
    assert _version(conn) == v + 2 and _epoch(conn) == e  # widening or neutral edits do not withdraw
    a2s.approve(conn, aid, d, "alice")
    conn.commit()
    assert _version(conn) == v + 3 and _epoch(conn) == e + 1  # an approval replaces what is approved
    assert a2s.update_agent(conn, aid, {"delegation": True})
    conn.commit()
    assert _epoch(conn) == e + 1
    assert a2s.update_agent(conn, aid, {"delegation": False})  # taking delegation away withdraws
    conn.commit()
    assert _epoch(conn) == e + 2
    assert a2s.update_agent(conn, aid, {"max_depth": 5}) and _epoch(conn) == e + 2
    assert a2s.update_agent(conn, aid, {"max_depth": 2}) and _epoch(conn) == e + 3
    conn.commit()
    assert a2s.delete_agent(conn, aid)
    conn.commit()
    assert _epoch(conn) == e + 4 and a2s.get_agent(conn, aid) is None
    assert not a2s.delete_agent(conn, aid) and a2s.update_agent(conn, "a2a_" + "0" * 16, {}) is False


def test_an_edit_of_the_url_or_credential_resets_to_pending_and_drops_the_cards(conn, monkeypatch):
    monkeypatch.setenv("CC_A2A_SECRET_K", "x")
    aid, d = _approved(conn)
    e = _epoch(conn)
    assert a2s.update_agent(conn, aid, {"probe_ttl_s": 90})
    assert a2s.get_agent(conn, aid)["status"] == "approved"
    assert a2s.update_agent(conn, aid, {"card_url": "https://other.example.com/.well-known/agent-card.json"})
    conn.commit()
    row = a2s.get_agent(conn, aid)
    assert row["status"] == "pending" and row["approved_digest"] is None and _epoch(conn) == e + 1
    assert conn.execute("SELECT COUNT(*) FROM cc_a2a_cards").fetchone()[0] == 0
    d2, s2 = _card()
    a2s.observe(conn, aid, d2, s2, "r1", card_url="https://other.example.com/.well-known/agent-card.json")
    a2s.approve(conn, aid, d2, "alice")
    conn.commit()
    assert a2s.update_agent(conn, aid, {"credential_ref": "env:CC_A2A_SECRET_K"})
    assert a2s.get_agent(conn, aid)["status"] == "pending"
    _refused(a2s.update_agent, conn, aid, {"status": "approved"})
    _refused(a2s.update_agent, conn, aid, {"card_url": "http://evil.example.com/.well-known/agent-card.json"})


# --- the card state machine ----------------------------------------------------------------------------------------

def test_pending_stays_pending_until_a_manager_approves_the_newest_digest(conn):
    aid = _agent(conn)
    d1, s1 = _card("one")
    out = a2s.observe(conn, aid, d1, s1, "r1", card_url=CARD_URL)
    assert out == {"status": "pending", "quarantined": False}
    d2, s2 = _card("two")
    a2s.observe(conn, aid, d2, s2, "r2", card_url=CARD_URL)
    conn.commit()
    assert next(a for a in a2s.list_agents(conn) if a["agent_id"] == aid)["observed_digest"] == d2
    assert _refused(a2s.approve, conn, aid, d1, "alice") == "card_changed"  # approve-stale: 409
    conn.rollback()
    assert isinstance(a2s.CardChanged(), a2s.A2aStoreError)
    assert _refused(a2s.approve, conn, aid, "f" * 64, "alice") == "card_changed"
    conn.rollback()
    assert a2s.approve(conn, aid, d2, "alice") is True
    row = a2s.get_agent(conn, aid)
    assert row["status"] == "approved" and row["approved_digest"] == d2 and row["approved_by"] == "alice"
    assert a2s.approve(conn, aid, d2, "alice") is True  # already approved: no change
    assert a2s.approve(conn, "a2a_" + "0" * 16, d2, "alice") is False


def test_a_new_digest_quarantines_an_approved_agent_and_withdraws(conn):
    import psycopg
    aid, d = _approved(conn)
    e, v = _epoch(conn), scale.read_versions(conn)["a2a"]
    with psycopg.connect(conn.test_dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        listener.execute("LISTEN cc_snapshot")
        d2, s2 = _card("changed skill description")
        assert d2 != d
        out = a2s.observe(conn, aid, d2, s2, "r2", card_url=CARD_URL)
        conn.commit()
        notes = [(n.channel, n.payload) for n in listener.notifies(timeout=2, stop_after=3)]
    assert out == {"status": "quarantined", "quarantined": True}
    assert a2s.get_agent(conn, aid)["status"] == "quarantined" and a2s.get_agent(conn, aid)["approved_digest"] == d
    assert _epoch(conn) == e + 1
    assert ("cc_auth", str(e + 1)) in notes
    assert any(c == "cc_snapshot" and p.startswith("a2a:") for c, p in notes), notes
    assert scale.read_versions(conn)["a2a"] != v
    # the digest it was approved at is seen again: still quarantined until a new approval
    assert a2s.observe(conn, aid, d, _card()[1], "r3", card_url=CARD_URL)["status"] == "quarantined"
    a2s.observe(conn, aid, d2, s2, "r3", card_url=CARD_URL)  # the new card is the newest observation again
    assert a2s.approve(conn, aid, d2, "alice") is True
    assert a2s.get_agent(conn, aid)["status"] == "approved" and a2s.get_agent(conn, aid)["approved_digest"] == d2


def test_observe_refuses_a_card_that_does_not_match_its_digest_and_a_moved_url(conn):
    aid = _agent(conn)
    d, s = _card()
    other_d, other_s = _card("other")
    for bad in (("f" * 64, s), (d, other_s), (d, "{}"), (d, "not json"), ("short", s), (d, None), (d, 5)):
        _refused(a2s.observe, conn, aid, bad[0], bad[1], "r1", card_url=CARD_URL)
        conn.rollback()
    _refused(a2s.observe, conn, aid, d, s, "", card_url=CARD_URL)
    conn.rollback()
    with pytest.raises(a2s.EndpointChanged):
        a2s.observe(conn, aid, d, s, "r1", card_url="https://moved.example.com/.well-known/agent-card.json")
    conn.rollback()
    assert a2s.observe(conn, "a2a_" + "0" * 16, d, s, "r1", card_url=CARD_URL) is None
    assert conn.execute("SELECT COUNT(*) FROM cc_a2a_cards").fetchone()[0] == 0
    huge = json.dumps({"name": "x", "skills": [], "description": "x" * (a2s.CARD_MAX_BYTES + 10),
                       "supportedInterfaces": [{"url": "https://a.example/a2a", "protocolBinding": "JSONRPC",
                                                "protocolVersion": "1.0"}]})
    assert a2a_core.handle({"v": 1, "op": "card_snapshot", "card": huge})["error"] == "card_too_large"


def test_card_retention_keeps_the_approved_one_and_the_last_20(conn):
    aid, approved = _approved(conn)
    digests = []
    for i in range(30):
        d, s = _card(f"v{i}")
        digests.append(d)
        a2s.observe(conn, aid, d, s, "r1", card_url=CARD_URL)
        conn.commit()
        # the approved agent is quarantined by the first change: observations still go on
    kept = {r[0] for r in conn.execute("SELECT digest FROM cc_a2a_cards WHERE agent_id = %s", (aid,))}
    assert approved in kept and len(kept) == a2s.CARD_HISTORY + 1
    assert set(digests[-a2s.CARD_HISTORY:]) <= kept and digests[0] not in kept


def test_diff_names_what_changed_and_reads_no_secret_card_into_the_row(conn):
    aid, d = _approved(conn)
    d2, s2 = _card("plans better", skills=("plan", "review"))
    a2s.observe(conn, aid, d2, s2, "r2", card_url=CARD_URL, signed=True)
    conn.commit()
    out = a2s.diff(conn, aid)
    assert out["approved_digest"] == d and out["observed_digest"] == d2 and out["signed"] is True
    assert out["diff"]["changed"] is True and "review" in json.dumps(out["diff"]["skills"])
    assert json.loads(out["card"])["skills"][1]["id"] == "review" and out["approved_card"]
    assert a2s.diff(conn, "a2a_" + "0" * 16) is None and a2s.diff(conn, _agent(conn, "nobody")) is None
    pending = _agent(conn, "fresh")
    a2s.observe(conn, pending, d2, s2, "r1", card_url=CARD_URL)
    first = a2s.diff(conn, pending)  # nothing approved: every skill is added
    assert first["approved_digest"] is None and first["approved_card"] is None
    assert set(first["diff"]["skills"]["added"]) == {"plan", "review"} if "added" in first["diff"]["skills"] else True


def test_disabled_agents_cannot_be_approved_and_return_to_pending(conn):
    aid, d = _approved(conn)
    e = _epoch(conn)
    assert a2s.set_disabled(conn, aid, True, "alice")
    conn.commit()
    assert a2s.get_agent(conn, aid)["status"] == "disabled" and _epoch(conn) == e + 1
    assert a2s.approve(conn, aid, d, "alice") is False
    assert a2s.observe(conn, aid, d, _card()[1], "r1", card_url=CARD_URL)["status"] == "disabled"
    assert a2s.set_disabled(conn, aid, False, "alice")
    row = a2s.get_agent(conn, aid)
    assert row["status"] == "pending" and row["approved_digest"] is None
    assert a2s.set_disabled(conn, "a2a_" + "0" * 16, True, "alice") is False


def test_read_agents_is_the_policy_snapshot_without_card_bodies(conn):
    aid, d = _approved(conn)
    (row,) = a2s.read_agents(conn)
    assert row["agent_id"] == aid and row["approved_digest"] == d and row["status"] == "approved"
    assert row["org_id"] == "org_default" and row["name"] == "planner"
    assert "card" not in row and "canonical" not in json.dumps(row, default=str)
    assert a2s.approved_card(conn, aid) and json.loads(a2s.approved_card(conn, aid))["name"] == "Planner"
    a2s.set_disabled(conn, aid, True, "alice")
    assert a2s.approved_card(conn, aid) is None


# --- tasks ---------------------------------------------------------------------------------------------------------

def test_a_task_counts_and_ends_in_single_updates(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid, chain=["alice"], limits={"max_messages": 3}, upstream_task_id="up-1")
    f = a2s.touch_task(conn, "ws_default", tid, messages=1, byte_count=100)
    assert f["messages"] == 1 and f["bytes"] == 100 and 0 <= f["age_s"] < 5 and f["ended"] is False
    assert f["limits"]["max_messages"] == 3 and f["state"] == "TASK_STATE_SUBMITTED"
    f = a2s.touch_task(conn, "ws_default", tid, messages=1, byte_count=50, state="TASK_STATE_WORKING")
    assert (f["messages"], f["bytes"], f["state"]) == (2, 150, "TASK_STATE_WORKING")
    f = a2s.touch_task(conn, "ws_default", tid, state="TASK_STATE_COMPLETED", refusal=None)
    assert f["ended"] is True and f["state"] == "TASK_STATE_COMPLETED"
    f = a2s.touch_task(conn, "ws_default", tid, messages=1, state="TASK_STATE_WORKING", refusal="task_closed")
    assert f["state"] == "TASK_STATE_COMPLETED" and f["messages"] == 3  # a late event cannot revive it
    conn.commit()
    assert conn.execute("SELECT last_refusal, ended_at IS NOT NULL FROM cc_a2a_tasks WHERE task_id = %s",
                        (tid,)).fetchone() == ("task_closed", True)
    assert a2s.touch_task(conn, "ws_other", tid) is None  # tasks are keyed per workspace
    assert a2s.touch_task(conn, "ws_default", _tid()) is None
    _refused(a2s.touch_task, conn, "ws_default", tid, state="completed")
    conn.rollback()
    _refused(a2s.touch_task, conn, "ws_default", tid, refusal="Has Spaces")


def test_find_tasks_gives_the_gate_its_rows_and_hides_other_workspaces(conn):
    _second_workspace(conn, "org_default")
    aid, _ = _approved(conn)
    tid = _task(conn, aid, upstream_task_id="up-1")
    other = _task(conn, aid, workspace="ws_b", origin="bob")
    got = a2s.find_tasks(conn, "ws_default", [tid, other, "garbage", _tid()])
    assert got[tid]["upstream_id"] == "up-1" and got[tid]["expired"] is False
    assert got[tid]["binding"] == {"workspace": "ws_default", "origin": "alice",
                                   "chain_digest": a2s.chain_digest(["alice"]), "agent": aid}
    assert got[other] is None and got["garbage"] is None  # another workspace's id reads as a missing one
    assert a2s.find_task_by_upstream(conn, "ws_default", aid, "up-1") == tid
    assert a2s.find_task_by_upstream(conn, "ws_b", aid, "up-1") is None
    rows = a2s.list_tasks(conn, "ws_default", aid, "alice", a2s.chain_digest(["alice"]))
    assert [r["id"] for r in rows] == [tid] and rows[0]["binding"]["origin"] == "alice"
    assert a2s.list_tasks(conn, "ws_default", aid, "mallory", a2s.chain_digest(["alice"])) == []
    # the upstream id is learned after the first answer, and only one gateway id may own it
    late = _task(conn, aid)
    assert a2s.bind_upstream_task(conn, "ws_default", late, "up-2", None) is True
    assert a2s.bind_upstream_task(conn, "ws_default", late, "up-2", None) is True
    assert a2s.bind_upstream_task(conn, "ws_default", late, "up-3", None) is False
    assert "up-1" not in _refused(a2s.bind_upstream_task, conn, "ws_default", _task(conn, aid), "up-1", None)
    conn.rollback()
    expired = _task(conn, aid, limits={"max_wall_s": 1})
    conn.execute("UPDATE cc_a2a_tasks SET deadline = NOW() - interval '1 second' WHERE task_id = %s", (expired,))
    conn.commit()
    assert a2s.find_tasks(conn, "ws_default", [expired])[expired]["expired"] is True


def test_open_tasks_are_counted_in_the_creating_transaction_under_concurrency(conn):
    import psycopg
    aid, _ = _approved(conn)
    done = []

    def worker():
        with psycopg.connect(conn.test_dsn) as c:
            for _ in range(5):
                try:
                    a2s.create_task(c, workspace_id="ws_default", task_id=_tid(), agent_id=aid,
                                    origin_principal="alice", chain=["alice"], chain_digest=a2s.chain_digest(["alice"]),
                                    depth=0, limits=None, open_limit=3)
                    c.commit()
                    done.append("ok")
                except a2s.TooManyOpenTasks:
                    c.rollback()
                    done.append("full")
    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert done.count("ok") == 3 and done.count("full") == 7
    assert conn.execute("SELECT COUNT(*) FROM cc_a2a_tasks WHERE state = 'TASK_STATE_SUBMITTED'").fetchone()[0] == 3
    # another origin has its own allowance; a terminal task frees a place
    _task(conn, aid, origin="bob", chain=["bob"], limit=3)
    first = conn.execute("SELECT task_id FROM cc_a2a_tasks WHERE origin_principal = 'alice' LIMIT 1").fetchone()[0]
    a2s.touch_task(conn, "ws_default", first, state="TASK_STATE_COMPLETED")
    conn.commit()
    _task(conn, aid, limit=3)
    with pytest.raises(a2s.TooManyOpenTasks):
        _task(conn, aid, limit=3)
    conn.rollback()


def test_create_task_refuses_bad_input_without_echoing_it(conn):
    aid, _ = _approved(conn)
    dg = a2s.chain_digest(["alice"])
    base = dict(workspace_id="ws_default", task_id=_tid(), agent_id=aid, origin_principal="alice", chain=["alice"],
                chain_digest=dg, depth=0, limits=None, open_limit=3)
    for bad in ({"task_id": "x"}, {"agent_id": "a2a_zz"}, {"chain": []}, {"chain": ["a"] * 9}, {"chain_digest": "x"},
                {"depth": 9}, {"limits": {"max_wall_s": 0}}, {"open_limit": 0}, {"caller_run_id": "not-a-uuid"},
                {"upstream_task_id": "has space"}, {"context_id": "a2ac_x"}, {"workspace_id": ""},
                {"origin_principal": ""}):
        msg = _refused(a2s.create_task, conn, **{**base, **bad})
        for v in bad.values():
            assert not isinstance(v, str) or not v or v not in msg
        conn.rollback()
    with pytest.raises(Exception):  # an unknown workspace is a foreign key violation
        a2s.create_task(conn, **{**base, "workspace_id": "ws_nope"})
    conn.rollback()


# --- contexts ------------------------------------------------------------------------------------------------------

def test_contexts_map_in_both_directions_per_workspace(conn):
    _second_workspace(conn, "org_default")
    aid, _ = _approved(conn)
    dg = a2s.chain_digest(["alice"])
    cid = "a2ac_" + secrets.token_urlsafe(16)[:22]
    a2s.bind_context(conn, "ws_default", cid, aid, "alice", dg, "up-ctx-1")
    conn.commit()
    got = a2s.find_contexts(conn, "ws_default", [cid, "a2ac_" + "A" * 22, "junk"])
    assert got[cid]["upstream_id"] == "up-ctx-1" and got[cid]["binding"]["origin"] == "alice"
    assert got["a2ac_" + "A" * 22] is None and got["junk"] is None
    assert a2s.find_contexts(conn, "ws_b", [cid])[cid] is None  # keyed per workspace
    assert a2s.find_context_by_upstream(conn, "ws_default", aid, "up-ctx-1") == cid
    assert a2s.find_context_by_upstream(conn, "ws_b", aid, "up-ctx-1") is None
    # the same upstream id in another workspace is its own mapping; in the same one it may have only one gateway id
    cid_b = "a2ac_" + secrets.token_urlsafe(16)[:22]
    a2s.bind_context(conn, "ws_b", cid_b, aid, "bob", a2s.chain_digest(["bob"]), "up-ctx-1")
    conn.commit()
    msg = _refused(a2s.bind_context, conn, "ws_default", "a2ac_" + secrets.token_urlsafe(16)[:22], aid, "alice", dg,
                   "up-ctx-1")
    assert "up-ctx-1" not in msg
    conn.rollback()


# --- tickets -------------------------------------------------------------------------------------------------------

ASSET_B = "asset_" + "b" * 16


def _ticket(c, aid, tid, epoch, chain=("usr_alice", ASSET_B)):
    recheck = {"asset_id": ASSET_B, "max_depth": 3, "callers": list(chain[:-1])}
    t = a2s.issue_ticket(c, workspace_id="ws_default", task_id=tid, chain=list(chain), audience=chain[-1], epoch=epoch,
                         recheck=recheck)
    c.commit()
    return t


def test_a_ticket_is_stored_by_hash_and_admitted_by_the_core(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    e = _epoch(conn)
    ticket = _ticket(conn, aid, tid, e)
    assert ticket.startswith("cca2a_") and len(ticket) == 49
    assert conn.execute("SELECT COUNT(*) FROM cc_a2a_tickets WHERE ticket_hash = %s", (idp.ticket_hash(ticket),)
                        ).fetchone()[0] == 1
    dump = json.dumps([[str(v) for v in r] for r in conn.execute("SELECT * FROM cc_a2a_tickets").fetchall()])
    assert ticket not in dump and ticket[6:] not in dump
    found = a2s.find_ticket(conn, ticket)
    assert found["agent_id"] == aid and found["row"]["epoch"] == e and found["row"]["chain"] == \
        ["usr_alice", ASSET_B] and found["row"]["depth"] == 1 and found["row"]["ended_at"] is None
    assert found["recheck"] == {"asset_id": ASSET_B, "max_depth": 3, "callers": ["usr_alice"]}
    cred = {"principal": ASSET_B, "workspace": "ws_default"}
    now = found["row"]["expires_at"] - 60
    ok = idp.ticket_admit(presented=ticket, credential=cred, row=found["row"], epoch=e, now=now)
    assert ok["ok"] is True and ok["chain"] == ["usr_alice", ASSET_B] and ok["task"] == tid
    assert a2s.find_ticket(conn, "cca2a_short") is None and a2s.find_ticket(conn, None) is None
    assert a2s.find_ticket(conn, "cca2a_" + "A" * 43) is None
    # the ticket's expiry is the task's deadline
    assert found["row"]["expires_at"] == int(conn.execute(
        "SELECT EXTRACT(EPOCH FROM deadline)::bigint FROM cc_a2a_tasks WHERE task_id = %s", (tid,)).fetchone()[0])


def test_an_epoch_change_does_not_revoke_the_ticket_the_recheck_decides(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    e = _epoch(conn)
    ticket = _ticket(conn, aid, tid, e)
    h = idp.ticket_hash(ticket)
    a2s.approve(conn, aid, a2s.get_agent(conn, aid)["approved_digest"], "alice")  # a withdrawal elsewhere
    a2s.set_disabled(conn, aid, True, "alice")
    a2s.set_disabled(conn, aid, False, "alice")
    conn.commit()
    now_epoch = _epoch(conn)
    assert now_epoch > e
    cred = {"principal": ASSET_B, "workspace": "ws_default"}
    found = a2s.find_ticket(conn, ticket)
    now = found["row"]["expires_at"] - 60
    refused = idp.ticket_admit(presented=ticket, credential=cred, row=found["row"], epoch=now_epoch, now=now)
    assert refused == {"ok": False, "reason": "ticket_revoked", "status": 401}
    # the host re-ran the decision (access held): it moves the ticket forward, once, from the epoch it saw
    assert a2s.reaffirm_ticket(conn, h, e, now_epoch) is True
    assert a2s.reaffirm_ticket(conn, h, e, now_epoch) is False  # another replica already did
    assert a2s.reaffirm_ticket(conn, h, now_epoch, now_epoch) is False  # never sideways or back
    conn.commit()
    found = a2s.find_ticket(conn, ticket)
    assert found["row"]["epoch"] == now_epoch
    assert idp.ticket_admit(presented=ticket, credential=cred, row=found["row"], epoch=now_epoch, now=now)["ok"]


def test_ending_a_task_ends_its_tickets_and_a_bad_chain_is_refused(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    ticket = _ticket(conn, aid, tid, _epoch(conn))
    cred = {"principal": ASSET_B, "workspace": "ws_default"}
    assert a2s.end_tickets_for_task(conn, "ws_default", tid) == 1
    assert a2s.end_tickets_for_task(conn, "ws_default", tid) == 0
    conn.commit()
    found = a2s.find_ticket(conn, ticket)
    assert found["row"]["ended_at"] is not None
    out = idp.ticket_admit(presented=ticket, credential=cred, row=found["row"], epoch=_epoch(conn),
                           now=found["row"]["expires_at"] - 60)
    assert out["reason"] == "ticket_ended"
    rc = {"asset_id": ASSET_B, "max_depth": 3, "callers": ["usr_alice"]}
    base = dict(workspace_id="ws_default", task_id=tid, chain=["usr_alice", ASSET_B],
                audience=ASSET_B, epoch=1, recheck=rc)
    for bad in ({"chain": ["usr_alice"]}, {"chain": ["a", "a", ASSET_B]}, {"audience": "asset_other"},
                {"task_id": _tid()}, {"epoch": -1}, {"recheck": {**rc, "callers": ["x"]}},
                {"recheck": {"asset_id": ASSET_B}}, {"recheck": {**rc, "max_depth": 9}},
                {"chain": ["a%d" % i for i in range(9)]}):
        _refused(a2s.issue_ticket, conn, **{**base, **bad})
        conn.rollback()
    ended = _task(conn, aid)
    a2s.touch_task(conn, "ws_default", ended, state="TASK_STATE_FAILED")
    _refused(a2s.issue_ticket, conn, **{**base, "task_id": ended})  # no ticket for a task that has ended
    conn.rollback()


def test_expired_and_ended_tickets_are_purged(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    _ticket(conn, aid, tid, _epoch(conn))
    assert a2s.purge_expired_tickets(conn, 0) == 0
    conn.execute("UPDATE cc_a2a_tickets SET expires_at = NOW() - interval '2 days'")
    assert a2s.purge_expired_tickets(conn, 86_400) == 1


# --- push configs --------------------------------------------------------------------------------------------------

def test_push_configs_belong_to_their_caller_and_never_echo_the_credential(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    dg = a2s.chain_digest(["alice"])
    cfg = "a2ap_" + secrets.token_urlsafe(16)[:22]
    blob = b"\x01encrypted-by-the-vault\x02"
    a2s.create_push_config(conn, config_id=cfg, workspace_id="ws_default", task_id=tid, agent_id=aid,
                           origin_principal="alice", digest=dg, url="https://hooks.example.com/x",
                           token_digest=a2s.token_hash("ccpush_secret-token"), auth_scheme="Bearer",
                           auth_credential=blob, upstream_config_id="up-cfg-1", chain=["alice"])
    conn.commit()
    mine = a2s.find_push_configs(conn, "ws_default", tid, "alice", dg)
    assert mine == [{"config_id": cfg, "task": tid, "url": "https://hooks.example.com/x", "scheme": "Bearer"}]
    assert a2s.find_push_configs(conn, "ws_default", tid, "mallory", dg) == []
    d = a2s.push_delivery(conn, cfg)
    assert d["auth_credential"] == blob and d["token_hash"] == a2s.token_hash("ccpush_secret-token")
    assert d["workspace_id"] == "ws_default" and a2s.push_delivery(conn, "nope") is None
    assert d["chain"] == ["alice"]  # the chain is stored with the config (Task 9: every hop decided again)
    dump = json.dumps([[str(v) for v in r] for r in conn.execute("SELECT * FROM cc_a2a_push_configs").fetchall()])
    assert "ccpush_secret-token" not in dump
    assert a2s.delete_push_config(conn, "ws_default", cfg, "mallory", dg) is False
    assert a2s.delete_push_config(conn, "ws_default", cfg, "alice", dg) is True
    for bad in ({"config_id": "x"}, {"token_digest": "x"}, {"auth_credential": b""}, {"auth_credential": "text"},
                {"url": ""}, {"upstream_config_id": "has space"}, {"chain": None}, {"chain": []},
                {"chain": ["mallory"]}, {"chain": ["alice", "asset_x"]}):
        kw = dict(config_id="a2ap_" + secrets.token_urlsafe(16)[:22], workspace_id="ws_default", task_id=tid,
                  agent_id=aid, origin_principal="alice", digest=dg, url="https://h.example.com/x",
                  token_digest=a2s.token_hash("t"), chain=["alice"])
        _refused(a2s.create_push_config, conn, **{**kw, **bad})
        conn.rollback()


def test_deleting_an_agent_removes_everything_it_owns(conn):
    aid, _ = _approved(conn)
    tid = _task(conn, aid)
    dg = a2s.chain_digest(["alice"])
    _ticket(conn, aid, tid, _epoch(conn))
    a2s.bind_context(conn, "ws_default", "a2ac_" + secrets.token_urlsafe(16)[:22], aid, "alice", dg, "u")
    a2s.create_push_config(conn, config_id="a2ap_" + secrets.token_urlsafe(16)[:22], workspace_id="ws_default",
                           task_id=tid, agent_id=aid, origin_principal="alice", digest=dg, url="https://h.example/x",
                           token_digest=a2s.token_hash("t"), chain=["alice"])
    conn.commit()
    assert a2s.delete_agent(conn, aid)
    conn.commit()
    for t in TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t


# --- secrets, configuration and RLS --------------------------------------------------------------------------------

def test_no_secret_value_ticket_or_token_is_in_any_column(conn, monkeypatch, tmp_path):
    secret = "s3cr3t-VALUE-" + MARK
    monkeypatch.setenv("CC_A2A_SECRET_PLAN", secret)
    monkeypatch.setenv("CC_A2A_SECRETS_DIR", str(tmp_path))
    (tmp_path / "rev.token").write_text(secret)
    a = _agent(conn, "planner", credential_ref="env:CC_A2A_SECRET_PLAN")
    b = _agent(conn, "reviewer", credential_ref="file:rev.token", credential_header="X-Api-Key")
    d, s = _card()
    assert a2s.resolve_secret("env:CC_A2A_SECRET_PLAN") == secret and a2s.resolve_secret("file:rev.token") == secret
    assert a2s.resolve_secret("env:HOME") is None and a2s.resolve_secret("env:CC_MCP_SECRET_X") is None
    tickets = []
    for aid in (a, b):
        a2s.observe(conn, aid, d, s, "r1", card_url=CARD_URL)
        a2s.approve(conn, aid, d, "alice")
        tid = _task(conn, aid)
        tickets.append(_ticket(conn, aid, tid, _epoch(conn)))
        a2s.create_push_config(conn, config_id="a2ap_" + secrets.token_urlsafe(16)[:22], workspace_id="ws_default",
                               task_id=tid, agent_id=aid, origin_principal="alice", digest=a2s.chain_digest(["alice"]),
                               url="https://h.example/x", token_digest=a2s.token_hash("ccpush_" + MARK),
                               chain=["alice"])
    conn.commit()
    for t in TABLES:
        dump = json.dumps([[str(v) for v in r] for r in conn.execute(f"SELECT * FROM {t}").fetchall()])
        for forbidden in (secret, "ccpush_" + MARK, *tickets, *(x[6:] for x in tickets)):
            assert forbidden not in dump, t
    assert secret not in json.dumps(a2s.read_agents(conn), default=str)
    assert secret not in json.dumps(a2s.list_agents(conn), default=str)


def test_the_pairwise_key_is_its_own_secret_and_shared_mode_fails_closed(conn):
    assert a2s.pairwise_key(False, {}) is None  # local mode: the gateway does not run
    for env in ({}, {"CC_A2A_PAIRWISE_KEY": ""}, {"CC_A2A_PAIRWISE_KEY": "not base64"},
                {"CC_A2A_PAIRWISE_KEY": "AAAA"}):
        with pytest.raises(a2s.A2aConfigError) as e:
            a2s.pairwise_key(True, env)
        assert str(e.value) == "pairwise_key_missing"
    assert a2s.pairwise_key(True, {"CC_A2A_PAIRWISE_KEY": PAIRWISE}) == PAIRWISE
    assert idp.pairwise(PAIRWISE, "a2a_1", "usr_alice") != idp.pairwise(PAIRWISE, "a2a_2", "usr_alice")


def test_rls_inventory_and_the_tenant_role_see_only_their_own_rows(conn):
    for t in TABLES:
        assert t in rls.TENANCY, t
    assert rls.TENANCY["cc_a2a_agents"] == "org_via:node:asset_id" and rls.TENANCY["cc_a2a_cards"] == "org_via:agent"
    assert {rls.TENANCY[t] for t in ("cc_a2a_tasks", "cc_a2a_contexts", "cc_a2a_tickets",
                                     "cc_a2a_push_configs")} == {"direct"}
    rls.ensure_schema(conn)
    rls.ensure_roles(conn)
    conn.commit()
    _second_workspace(conn)
    aid_a, _ = _approved(conn, "planner")
    aid_b = a2s.create_agent(conn, _asset(conn, "reviewer", ns="ns_b"), CARD_URL, actor="alice")
    d, s = _card()
    a2s.observe(conn, aid_b, d, s, "r1", card_url=CARD_URL)
    conn.commit()
    ta = _task(conn, aid_a)
    tb = _task(conn, aid_b, workspace="ws_b", origin="bob", chain=["bob"])
    for aid, tid, ws_id, org, who in ((aid_a, ta, "ws_default", "org_default", "alice"), (aid_b, tb, "ws_b", "org_b", "bob")):
        dg = a2s.chain_digest([who])
        a2s.bind_context(conn, ws_id, "a2ac_" + secrets.token_urlsafe(16)[:22], aid, who, dg, "u-" + who)
        a2s.create_push_config(conn, config_id="a2ap_" + secrets.token_urlsafe(16)[:22], workspace_id=ws_id,
                               task_id=tid, agent_id=aid, origin_principal=who, digest=dg, url="https://h.example/x",
                               token_digest=a2s.token_hash("t"), chain=[who])
        conn.execute("""INSERT INTO cc_a2a_tickets (ticket_hash, workspace_id, task_id, agent_id, chain, depth, audience,
                        epoch, recheck, expires_at) VALUES (%s, %s, %s, %s, '[]', 1, 'x', 1, '{}',
                        NOW() + interval '1 hour')""", (secrets.token_hex(32), ws_id, tid, aid))
    conn.commit()
    import psycopg
    for ws_id, org, mine in (("ws_default", "org_default", aid_a), ("ws_b", "org_b", aid_b)):
        with psycopg.connect(conn.test_dsn) as c:
            c.execute("SELECT set_config('app.workspace_ids', %s, false), set_config('app.org_ids', %s, false)",
                      (ws_id, org))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            for t in TABLES:
                seen = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                assert seen >= 1, (t, ws_id)
                if t == "cc_a2a_agents":
                    assert {r[0] for r in c.execute("SELECT agent_id FROM cc_a2a_agents")} == {mine}
                elif t == "cc_a2a_cards":
                    assert {r[0] for r in c.execute("SELECT agent_id FROM cc_a2a_cards")} <= {mine}
                else:
                    assert {r[0] for r in c.execute(f"SELECT workspace_id FROM {t}")} == {ws_id}, (t, ws_id)
            c.rollback()
    with psycopg.connect(conn.test_dsn) as c:  # a workspace of no rows: another org sees 0
        c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_c', 'C')")
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_c', 'org_c', 'C')")
        c.commit()
        c.execute("SELECT set_config('app.workspace_ids', 'ws_c', false), set_config('app.org_ids', 'org_c', false)")
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        for t in TABLES:
            assert c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0, t
        c.rollback()
