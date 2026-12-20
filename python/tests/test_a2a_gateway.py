"""The A2A gateway core (C3 R4 Task 6): a2a_gateway.Gateway over the fake agent (tests/fake_a2a.py), the policy from a
fixture catalog snapshot (agents, grants, bindings as dicts) with the agent rows read from a scratch Postgres, which
also holds the tasks, contexts, runs, single-use rows and decision records."""
from __future__ import annotations

import contextlib
import json
import logging
import secrets
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import _core, a2a_gateway as gw, a2a_store as a2s, catalog_store as store, scale
from context_compiler import tool_access_store as tas, workspace_store
from context_compiler.handoff_governance import HandoffGovernance
from context_compiler.identity import Identity
from context_compiler.tool_access import Policy

from fake_a2a import FakeA2A

pytestmark = requires_postgres

MARK = "ZQXMARKERQZ"
AWS = "AKIAIOSFODNN7EXAMPLE"
CARD_NUMBER = "4111 1111 1111 1111"
HANDOFF_KEY = bytes(range(32))
SINGLE_USE_KEY = "ab" * 32
PACKAGE_TYPE = "application/vnd.contextcompiler.governed-package+json"
USERS = [("alice", "admin", True)]
H = {"A2A-Version": "1.0"}


# --- the world ----------------------------------------------------------------------------------------------------

class Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            yield c


def _user(sub, grants=()):
    return {"sub": sub, "kind": "user", "role": "operator", "groups": [],
            "grants": [{"scope": g, "privilege": "read", "via": None} for g in grants],
            "memberships": [{"workspace": "ws_default", "ws_role": "user", "via": None}]}


def _agent_principal(asset, grants=()):
    return {**_user(asset, grants), "kind": "agent"}


class FakePolicy:
    def __init__(self, access):
        self.access = access

    def get(self):
        with self.access.pool.connection() as c:
            agents = a2s.read_agents(c)
        return Policy(self.access.snapshot, 7, 0, "allow", 0.0, 0, (), (7, 0, 0), agents)


class FakeAccess:
    """ToolAccess's surface the gateway uses; decision rows go to Postgres like the trace writer's."""

    def __init__(self, pool, world, principals):
        self.pool, self.principals_by_sub = pool, principals
        self.snapshot = _core.CatalogSnapshot(
            "shared", json.dumps(world["nodes"]), 1,
            json.dumps({"workspaces": world["workspaces"], "bindings": world["bindings"]}), None, None,
            json.dumps({"assets": world["assets"]}))
        self.policy = FakePolicy(self)
        self.recorded: list = []
        self.counted: list = []

    def principals(self, chain, role):
        # final review I3(b): the real principal2 knows only the roles with a ceiling (cc-catalog role_ceiling); a fake
        # that accepted any role hid an invalid "user" role once
        if role not in ("admin", "operator", "viewer"):
            raise AssertionError(f"principals() called with a role that has no ceiling: {role!r}")
        return [self.principals_by_sub[s] for s in chain if s in self.principals_by_sub]

    def record(self, trace, rows):
        rows = [{**r, "request_id": str(uuid.uuid4())} for r in rows]
        self.recorded.extend(rows)
        with self.pool.connection() as c:
            tas.insert_decisions(c, rows)
        return len(rows)

    def count(self, workspace, pairs):
        self.counted.extend((workspace, t, o) for t, o in pairs)


class HandoffSink:
    """The proxy sink's handoff decision writer (PostgresSink.emit_handoff_decision) over the test pool."""

    def __init__(self, pool):
        self._pool = pool

    def emit_handoff_decision(self, record):
        from context_compiler.metrics.postgres import PostgresSink
        PostgresSink.emit_handoff_decision(self, record)


class World:
    def __init__(self, dsn, fakes, *, windows=None, on_secrets="redact"):
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        self.dsn, self.pool, self.fakes = dsn, Pool(dsn), fakes
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, USERS)
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_default', 'B')")
            self.assets = {name: store.add_asset(c, "ns_default", "agent", name, "", "alice") for name in fakes}
            c.commit()
            self.agents = {name: a2s.create_agent(c, self.assets[name], fake.card_url, actor="alice")
                           for name, fake in fakes.items()}
            c.commit()
        support, ops = self.assets.get("support"), self.assets.get("ops")
        world = {"nodes": [{"id": "org_default", "name": "Acme"}, {"id": "cat_ops", "parent": "org_default",
                                                                   "name": "Ops"},
                           {"id": "ns_agents", "parent": "cat_ops", "name": "Agents"},
                           {"id": "ns_finance", "parent": "cat_ops", "name": "Finance"}],
                 "workspaces": [{"id": "ws_default", "name": "Default", "status": "active"},
                                {"id": "ws_b", "name": "B", "status": "active"}],
                 "bindings": [{"workspace": "ws_default", "catalog": "cat_ops", "access": "read_write"}],
                 "assets": [{"id": a, "namespace": "ns_agents"} for a in self.assets.values()]}
        granted = [a for a in (support, ops) if a]
        principals = {"alice": _user("alice", granted), "bob": _user("bob", granted), "mallory": _user("mallory")}
        if support:
            principals[support] = _agent_principal(support, ["ns_finance"])  # the handoff target may read Finance
        if ops:
            principals[ops] = _agent_principal(ops)
        self.access = FakeAccess(self.pool, world, principals)
        self.store = gw.GatewayStore(self.pool)
        self.single_use = scale.PostgresSingleUse(self.pool, SINGLE_USE_KEY)
        self.governor = HandoffGovernance("ns_finance", key=HANDOFF_KEY, deployment="shared",
                                          sink=HandoffSink(self.pool),
                                          replay=lambda pid: self.single_use.insert("handoff", pid))
        self.gateway = gw.Gateway(self.access, self.store, replica="r1", windows=windows,
                                  handoff=lambda project: self.governor if project == "ns_finance" else None,
                                  settings=lambda ws: {"on_secrets": on_secrets})
        for name in fakes:
            self.approve(name)

    def conn(self):
        import psycopg
        return psycopg.connect(self.dsn)

    def row(self, name):
        with self.conn() as c:
            return next(r for r in a2s.read_agents(c) if r["name"] == name)

    def approve(self, name):
        probe = self.gateway.prober.get(self.row(name))
        with self.conn() as c:
            a2s.approve(c, self.agents[name], probe.digest, "alice")
            c.commit()

    def update(self, name, **changes):
        with self.conn() as c:
            a2s.update_agent(c, self.agents[name], changes)
            c.commit()

    def task_row(self, task_id, workspace="ws_default"):
        with self.conn() as c:
            r = c.execute("""SELECT upstream_task_id, context_id, messages, bytes, state, ended_at IS NOT NULL,
                             caller_run_id::text, task_run_id::text, last_refusal, origin_principal
                             FROM cc_a2a_tasks WHERE workspace_id = %s AND task_id = %s""",
                          (workspace, task_id)).fetchone()
        keys = ("upstream", "context", "messages", "bytes", "state", "ended", "caller_run", "task_run",
                "last_refusal", "origin")
        return None if r is None else dict(zip(keys, r))

    def call(self, rpc, params, *, sub="alice", agent="support", headers=None, workspace="ws_default"):
        ident = Identity(org="org_default", workspace=workspace, principal={"sub": sub}, chain=(sub,),
                         credential_id="0123456789abcdef", kind="workspace_token", role="operator")
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": rpc, "params": params}).encode()
        resp = self.gateway.handle("POST", "ws_default", agent, ident, {**H, **(headers or {})}, body)
        try:
            chunks = [bytes(c) for c in resp.body]
        finally:
            resp.close()
        if resp.streaming or dict(resp.headers).get("Content-Type") == "text/event-stream":
            events = []
            for chunk in chunks:
                data = "\n".join(line[6:] for line in chunk.decode().split("\n") if line.startswith("data: "))
                events.append(json.loads(data))
            return resp.status, events, resp.headers
        return resp.status, json.loads(b"".join(chunks) or b"null"), resp.headers

    def send(self, text, *, task=None, context=None, parts=None, rpc="SendMessage", metadata=None, **kw):
        message = {"messageId": "m-" + secrets.token_hex(4), "role": "ROLE_USER",
                   "parts": parts if parts is not None else [{"text": text}]}
        if task:
            message["taskId"] = task
        if context:
            message["contextId"] = context
        if metadata is not None:
            message["metadata"] = metadata
        return self.call(rpc, {"message": message}, **kw)


def _reason(answer):
    return answer["error"]["data"][0]["reason"]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_SECRETS_DIR", "CC_A2A_PUBLIC_URL", "CC_A2A_FILE_URL_HOSTS", "CC_AGENT_CLIENT_PROFILES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")


@pytest.fixture
def fake():
    with FakeA2A("echo") as a:
        yield a


@pytest.fixture
def world(fake):
    with scratch_dsn("cc_a2ag") as dsn:
        yield World(dsn, {"support": fake})


def _posts(fake, rpc=None):
    return [r for r in fake.requests if r["http"] == "POST" and (rpc is None or r.get("rpc") == rpc)]


# --- forwarding and access -------------------------------------------------------------------------------------

def test_client_agent_restriction_refuses_before_probe(world, fake, monkeypatch, tmp_path):
    from context_compiler import client_profiles
    config = tmp_path / "clients.json"
    config.write_text(json.dumps({"default_client":{"agents":{"reach":"none"}}}), encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(config)); client_profiles.reset()
    try:
        before = len(fake.requests)
        status, _, _ = world.send("must never reach the agent")
        assert status == 403 and len(fake.requests) == before
    finally:
        client_profiles.reset()


def test_target_profile_binding_uses_verified_caller_before_probe(world, fake, monkeypatch, tmp_path):
    from context_compiler import client_profiles
    config = tmp_path / "clients.json"
    config.write_text(json.dumps({"clients":{"target":{"agents":{"may_be_called_by":["someone-else"]}}}}), encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(config)); client_profiles.reset()
    # The binding is trusted deployment configuration, never a request field.
    row = next(r for r in world.access.policy.get().a2a if r["name"] == "support")
    monkeypatch.setenv("CC_AGENT_CLIENT_PROFILES", json.dumps({row["asset_id"]:"target"}))
    try:
        before = len(fake.requests)
        status, _, _ = world.send("must never reach the agent", metadata={"caller":"someone-else","target_profile":"target"})
        assert status == 403 and len(fake.requests) == before
    finally:
        client_profiles.reset()


def test_agent_profile_allowlist_cannot_override_catalog_denial(world, fake, monkeypatch, tmp_path):
    from context_compiler import client_profiles
    config = tmp_path / "clients.json"
    config.write_text(json.dumps({"default_client":{"agents":{"reach":"listed","may_call":["support"],"max_depth":2}}}), encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(config)); client_profiles.reset()
    try:
        status, result, _ = world.send("allowed caller")
        assert status == 200 and "result" in result
        before = len(_posts(fake))
        status, result, _ = world.send("ungranted caller",sub="mallory")
        assert status == 200 and _reason(result) == "no_grant"
        assert len(_posts(fake)) == before
    finally:
        client_profiles.reset()

def test_a_granted_call_is_forwarded_and_a_refused_call_never_reaches_the_agent(world, fake):
    status, out, _ = world.send("hello there")
    assert status == 200 and out["id"] == 7
    task = out["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"][0]["parts"][0]["text"] == "echo: hello there"
    assert [r["texts"] for r in _posts(fake, "SendMessage")] == [["hello there"]]
    # the upstream saw AQ's JSON-RPC id, not the caller's, and none of the caller's headers
    assert _posts(fake, "SendMessage")[0]["id"] == "cc-a2a-1"
    before = len(_posts(fake))
    status, out, _ = world.send("mallory was here", sub="mallory")
    assert status == 200 and out["error"]["code"] == -32000 and _reason(out) == "no_grant"
    assert len(_posts(fake)) == before and "mallory was here" not in fake.texts()
    refused = [r for r in world.access.recorded if r["principal_id"] == "mallory"]
    assert refused and refused[0]["phase"] == "a2a_call" and refused[0]["reason"] == "no_grant"
    assert refused[0]["tool"] == "a2a__" + world.agents["support"]
    with world.conn() as c:
        n = c.execute("SELECT count(*) FROM cc_tool_access_decisions WHERE reason = 'no_grant'").fetchone()[0]
    assert n == 1
    # an unknown agent and another workspace's path are refused before anything is read
    assert world.call("GetTask", {"id": task["id"]}, agent="nobody")[0] == 404
    assert world.call("GetTask", {"id": task["id"]}, workspace="ws_b")[0] == 403


def test_ids_are_the_gateways_and_the_mapping_is_stored_before_the_answer(world, fake):
    status, out, _ = world.send("one")
    task = out["result"]["task"]
    up_task, = fake.tasks
    up_ctx = fake.tasks[up_task]["contextId"]
    assert task["id"].startswith("a2at_") and task["contextId"].startswith("a2ac_")
    text = json.dumps(out)
    assert up_task not in text and up_ctx not in text
    row = world.task_row(task["id"])
    assert row["upstream"] == up_task and row["context"] == task["contextId"]
    assert row["state"] == "TASK_STATE_COMPLETED" and row["ended"] is True and row["messages"] == 1
    assert row["bytes"] > 0 and row["origin"] == "alice"
    # GetTask goes upstream with the upstream's id and comes back with the gateway's
    status, got, _ = world.call("GetTask", {"id": task["id"]})
    assert got["result"]["id"] == task["id"] and got["result"]["contextId"] == task["contextId"]
    assert _posts(fake, "GetTask")[-1]["task_id"] == up_task
    # a continuation in the same context reaches the upstream's context
    fake.set("input_required")
    _, out2, _ = world.send("again", context=task["contextId"])
    t2 = out2["result"]["task"]
    assert t2["contextId"] == task["contextId"] and t2["id"] != task["id"]
    assert _posts(fake, "SendMessage")[-1]["context_id"] == up_ctx
    assert world.task_row(t2["id"])["context"] == task["contextId"]
    # the open task continued by its id: its row carries the context mapping the gate needs
    _, out3, _ = world.send("done now", task=t2["id"])
    assert out3["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert out3["result"]["task"]["contextId"] == task["contextId"]


def test_another_callers_task_id_is_task_not_found_and_spends_nothing(world, fake):
    fake.set("working")
    _, out, _ = world.send("alice's task")
    tid = out["result"]["task"]["id"]
    before = len(_posts(fake))
    for rpc, params in (("GetTask", {"id": tid}), ("CancelTask", {"id": tid}),
                        ("SendMessage", {"message": {"messageId": "m1", "role": "ROLE_USER", "taskId": tid,
                                                     "parts": [{"text": "bob writes"}]}})):
        status, ans, _ = world.call(rpc, params, sub="bob")
        assert status == 200 and ans["error"]["code"] == -32001, rpc
    # an unknown id gets the same answer
    _, ans, _ = world.call("GetTask", {"id": "a2at_" + "A" * 22}, sub="bob")
    assert ans["error"]["code"] == -32001
    assert len(_posts(fake)) == before
    row = world.task_row(tid)
    assert row["messages"] == 1 and row["last_refusal"] is None  # bob's message never touched alice's task


def test_list_tasks_shows_only_the_callers_own_tasks(world, fake):
    mine = [world.send(f"a{i}")[1]["result"]["task"]["id"] for i in range(2)]
    theirs = world.send("b", sub="bob")[1]["result"]["task"]["id"]
    before = len(_posts(fake))
    _, out, _ = world.call("ListTasks", {})
    ids = [t["id"] for t in out["result"]["tasks"]]
    assert sorted(ids) == sorted(mine) and theirs not in ids
    assert all(t["status"]["state"] == "TASK_STATE_COMPLETED" for t in out["result"]["tasks"])
    assert "history" not in json.dumps(out) and "artifacts" not in json.dumps(out)
    _, out, _ = world.call("ListTasks", {}, sub="bob")
    assert [t["id"] for t in out["result"]["tasks"]] == [theirs]
    assert len(_posts(fake)) == before  # answered from the rows, never upstream


# --- streams ----------------------------------------------------------------------------------------------------

def test_a_stream_is_relayed_event_by_event_and_a_secret_split_across_chunks_is_redacted(world, fake):
    lead = "a long first chunk that the scanner can release before the carry window " * 5
    text = f"{lead}the deploy key is {AWS} keep it safe"
    cut = text.index(AWS) + 8
    fake.set("stream", text=text, chunks=[text[:cut], text[cut:]])
    status, events, headers = world.send("stream it", rpc="SendStreamingMessage")
    assert status == 200 and dict(headers)["Content-Type"] == "text/event-stream"
    assert len(events) >= 3
    joined = json.dumps(events)
    assert AWS not in joined and AWS[:8] not in joined and "AKIA" not in joined
    assert all(e["id"] == 7 and "result" in e for e in events)
    kinds = [next(iter(e["result"])) for e in events]
    assert kinds[0] == "statusUpdate" and kinds.count("artifactUpdate") == 2 and kinds[-1] == "statusUpdate"
    texts = "".join(p.get("text", "") for e in events if "artifactUpdate" in e["result"]
                    for p in e["result"]["artifactUpdate"]["artifact"]["parts"])
    assert "the deploy key is" in texts and "keep it safe" in texts
    tid = events[0]["result"]["statusUpdate"]["taskId"]
    assert tid.startswith("a2at_") and all(fake_id not in joined for fake_id in fake.tasks)
    row = world.task_row(tid)
    assert row["upstream"] in fake.tasks and row["state"] == "TASK_STATE_COMPLETED" and row["ended"] is True
    assert "[REDACTED_SECRET_1]" in texts and texts.startswith(lead)
    assert any(r["reason"] == "secret_redacted" for r in world.access.recorded)
    assert world.gateway.status()["findings"] == {"secret_redacted": 1} and world.gateway.status()["refusals"] == {}


def test_a_refused_event_ends_the_stream_and_its_ids_are_not_stored(world, fake):
    fake.set("stream", text="first second", chunks=["first ", "second"])
    with world.conn() as c:  # the upstream's id already belongs to another task of this agent
        a2s.create_task(c, workspace_id="ws_default", task_id="a2at_" + "Z" * 22, agent_id=world.agents["support"],
                        origin_principal="bob", chain=["bob"], chain_digest=a2s.chain_digest(["bob"]), depth=1,
                        limits=None, open_limit=8, upstream_task_id="up-task-1")
        c.commit()
    status, events, _ = world.send("stream it", rpc="SendStreamingMessage")
    assert status == 200 and len(events) == 1 and _reason(events[0]) == "upstream_id_conflict"
    with world.conn() as c:
        rows = c.execute("SELECT task_id, upstream_task_id, ended_at IS NOT NULL FROM cc_a2a_tasks "
                         "WHERE origin_principal = 'alice'").fetchall()
        ctx = c.execute("SELECT count(*) FROM cc_a2a_contexts").fetchone()[0]
    assert len(rows) == 1 and rows[0][1] is None and rows[0][2] is True  # ended, never mapped
    assert ctx == 0


def test_an_upstream_id_already_mapped_to_another_caller_is_never_relayed(world, fake):
    fake.set("working", task_id="shared-upstream-id")
    _, first, _ = world.send("alice first")
    assert first["result"]["task"]["id"].startswith("a2at_")
    status, second, _ = world.send("bob second", sub="bob")
    assert status == 200 and _reason(second) == "upstream_id_conflict"
    assert "result" not in second
    with world.conn() as c:
        n = c.execute("SELECT count(*) FROM cc_a2a_tasks WHERE upstream_task_id = 'shared-upstream-id'").fetchone()[0]
    assert n == 1


# --- governed packages (AG25) -------------------------------------------------------------------------------------

def _package(recipients):
    sender = HandoffGovernance("ns_finance", key=HANDOFF_KEY, deployment="shared")
    item = {"id": "i1", "source_type": "tool", "source_name": "ledger",
            "content": f"Refund to card {CARD_NUMBER} approved", "restrictions": {"labels": []}}
    return json.loads(sender.seal("alice", recipients, [item]))


def test_a_governed_package_reaches_a_granted_agent_redacted_and_an_ungranted_one_not_at_all():
    with FakeA2A("echo", name="Support") as support, FakeA2A("echo", name="Ops") as ops, \
            scratch_dsn("cc_a2ag") as dsn:
        w = World(dsn, {"support": support, "ops": ops})
        pkg = _package([w.assets["support"], w.assets["ops"]])
        parts = [{"text": "please refund"}, {"data": pkg, "mediaType": PACKAGE_TYPE}]
        status, out, _ = w.send(None, parts=parts)
        assert status == 200 and "result" in out, out
        got = support.texts()
        assert got[0] == "please refund" and "[CREDIT_CARD_1]" in got[1]
        assert CARD_NUMBER not in json.dumps(support.requests)
        # the same package again: the shared single-use store has it (a replay), nothing forwarded
        before = len(_posts(support))
        _, again, _ = w.send(None, parts=parts)
        assert _reason(again) == "handoff_blocked" and len(_posts(support)) == before
        # the ops agent may not read Finance: refused, and it receives no request at all
        _, refused, _ = w.send(None, parts=[{"text": "please refund"},
                                            {"data": _package([w.assets["support"], w.assets["ops"]]),
                                             "mediaType": PACKAGE_TYPE}], agent="ops")
        assert _reason(refused) == "handoff_blocked"
        assert _posts(ops) == []
        with w.conn() as c:
            stored = [r for (r,) in c.execute("SELECT record FROM cc_handoff_decisions ORDER BY created_at")]
            su = c.execute("SELECT count(*) FROM cc_single_use WHERE kind = 'handoff'").fetchone()[0]
        assert su == 1  # one package id, imported once
        assert [r["verdict"] for r in stored] == ["redact", "block"]
        assert stored[1]["reasons"][0]["code"] == "replayed"
        tid = out["result"]["task"]["id"]
        assert stored[0]["a2a_task"] == tid and stored[0]["recipient"] == w.assets["support"]
        assert CARD_NUMBER not in json.dumps(stored)


# --- budgets, rate, runs ----------------------------------------------------------------------------------------

def test_the_51st_message_is_refused_and_the_upstream_task_cancelled_once(world, fake):
    fake.set("working")
    _, out, _ = world.send("message 1")
    tid = out["result"]["task"]["id"]
    for i in range(2, 51):
        status, ans, _ = world.send(f"message {i}", task=tid)
        assert status == 200 and "result" in ans, (i, ans)
    status, ans, _ = world.send("message 51", task=tid)
    assert _reason(ans) == "task_budget_exhausted"
    assert "message 51" not in fake.texts()
    assert len(_posts(fake, "CancelTask")) == 1
    up = world.task_row(tid)["upstream"]
    assert _posts(fake, "CancelTask")[0]["task_id"] == up
    _, ans, _ = world.send("message 52", task=tid)
    assert _reason(ans) == "task_closed" and len(_posts(fake, "CancelTask")) == 1
    row = world.task_row(tid)
    assert row["ended"] is True and row["state"] == "TASK_STATE_CANCELED"
    assert row["last_refusal"] == "task_closed" and row["messages"] == 52


def test_the_open_task_limit_refuses_a_new_task(world, fake):
    fake.set("working")
    world.update("support", caller_open_tasks=2)
    for _ in range(2):
        assert "result" in world.send("open")[1]
    status, ans, _ = world.send("one too many")
    assert _reason(ans) == "too_many_open_tasks" and "one too many" not in fake.texts()


def test_the_caller_rate_is_limited_with_retry_after(fake):
    with scratch_dsn("cc_a2ag") as dsn:
        w = World(dsn, {"support": fake}, windows=scale.window_book())
        w.update("support", caller_rpm=2)
        assert [w.send(f"r{i}")[0] for i in range(2)] == [200, 200]
        status, body, headers = w.send("r3")
        assert status == 429 and body == {"error": "rate_limited"} and int(dict(headers)["Retry-After"]) >= 1
        assert "r3" not in fake.texts()
        assert w.send("bob is counted apart", sub="bob")[0] == 200


def _run(world, workspace):
    run = str(uuid.uuid4())
    with world.conn() as c:
        workspace_store.attribute_run(c, {"run_id": run, "workspace": workspace, "principal": "alice",
                                          "credential": None, "chain": ["alice"]})
        c.commit()
    return run


def test_a_task_is_linked_to_the_callers_run_and_a_foreign_run_is_refused(world, fake):
    own, foreign = _run(world, "ws_default"), _run(world, "ws_b")
    _, out, _ = world.send("linked", headers={"X-CC-Run": own})
    row = world.task_row(out["result"]["task"]["id"])
    assert row["caller_run"] == own
    assert row["task_run"] == a2s.task_run_id("ws_default", out["result"]["task"]["id"])
    with world.conn() as c:
        parent, client = c.execute("SELECT parent_run_id::text, client FROM cc_runs WHERE run_id = %s::uuid",
                                   (row["task_run"],)).fetchone()
        owner = c.execute("SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s::uuid",
                          (row["task_run"],)).fetchone()[0]
    assert parent == own and client == "a2a" and owner == "ws_default"
    before = len(_posts(fake))
    status, body, _ = world.send("foreign", headers={"X-CC-Run": foreign})
    assert status == 403 and body == {"error": "run_not_in_workspace"} and len(_posts(fake)) == before
    # a run no one has attributed yet: the task is unlinked and counted
    _, out, _ = world.send("unknown run", headers={"X-CC-Run": str(uuid.uuid4())})
    assert world.task_row(out["result"]["task"]["id"])["caller_run"] is None
    assert world.gateway.counts["run_link_unknown"] == 1
    assert world.send("bad", headers={"X-CC-Run": "not-a-uuid"})[0] == 400


# --- fail closed --------------------------------------------------------------------------------------------------

def test_an_unreachable_store_refuses_and_forwards_nothing(world, fake):
    class Down:
        def __getattr__(self, name):
            def fail(*a, **kw):
                raise gw.StoreUnavailable()
            return fail
    _, out, _ = world.send("first")
    world.gateway._store = Down()
    before = len(_posts(fake))
    status, body, _ = world.send("store down")
    assert status == 503 and body == {"error": "a2a_store_unavailable"}
    status, body, _ = world.call("GetTask", {"id": out["result"]["task"]["id"]})
    assert status == 503 and len(_posts(fake)) == before


def test_quarantine_and_unscannable_parts_refuse_before_anything_is_sent(world, fake):
    before = len(_posts(fake))
    _, ans, _ = world.send(None, parts=[{"raw": "AAEC", "mediaType": "application/octet-stream"}])
    assert _reason(ans) == "unscanned_part"
    _, ans, _ = world.send(None, parts=[{"url": "https://files.example.com/a.pdf", "mediaType": "application/pdf"}])
    assert _reason(ans) == "file_url_not_permitted"
    fake.change_card(description="a different promise")
    world.gateway.prober.mark_stale(world.agents["support"])
    _, ans, _ = world.send("after the card moved")
    assert _reason(ans) == "agent_quarantined"
    assert len([r for r in _posts(fake)]) == before
    assert world.row("support")["status"] == "quarantined"


# --- content-free records -----------------------------------------------------------------------------------------

def test_a_marker_in_every_part_reaches_no_row_and_no_log_line(world, fake, caplog):
    fake.set("artifact", text=f"answer {MARK}")
    parts = [{"text": f"text {MARK}"}, {"data": {"note": MARK}, "mediaType": "application/json"},
             {"raw": "VGhpcyBpcyAiWlFYTUFSS0VSUVoi", "mediaType": "text/plain"}]
    with caplog.at_level(logging.DEBUG):
        _, out, _ = world.send(None, parts=parts, metadata={"m": MARK})
        assert "result" in out
        world.send(None, parts=parts, sub="mallory")  # refused
        world.send(None, parts=parts + [{"text": AWS + MARK}], rpc="SendStreamingMessage")
        world.call("GetTask", {"id": out["result"]["task"]["id"]})
        world.call("ListTasks", {})
    assert MARK in json.dumps(fake.requests)  # the honest check: the marker did travel
    assert not [r for r in caplog.records if MARK in r.getMessage()]
    with world.conn() as c:
        tables = [t for (t,) in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")]
        found = {t: c.execute(f'SELECT count(*) FROM "{t}" x WHERE x::text LIKE %s', (f"%{MARK}%",)).fetchone()[0]
                 for t in tables}
    assert {t: n for t, n in found.items() if n} == {}
    assert len(tables) > 40 and "cc_a2a_tasks" in tables


# --- the a2a snapshot kind reaches the policy (carried from Task 5) -----------------------------------------------

def test_agent_rows_are_in_the_policy_snapshot_and_an_a2a_push_rebuilds_it(world):
    from context_compiler import tool_access
    hub = scale.SnapshotHub()
    ta = tool_access.ToolAccess(world.pool, None, mode="shared", hub=hub)
    try:
        p1 = ta.policy.get()
        assert [r["name"] for r in p1.a2a] == ["support"] and p1.a2a[0]["status"] == "approved"
        assert len(p1.versions) == 3 and p1.versions[2] > 0  # (catalog, mcp, a2a)
        assert not {"card", "canonical", "snapshot"} & set(p1.a2a[0])  # no card bodies in the snapshot
        assert ta.policy.invalidate in hub._callbacks["a2a"]
        with world.conn() as c:
            a2s.set_disabled(c, world.agents["support"], True, "alice")
            c.commit()
        hub.notify(f"a2a:{p1.versions[2] + 1}")
        p2 = ta.policy.get()
        assert p2.a2a[0]["status"] == "disabled" and p2.versions[2] > p1.versions[2]
        local = tool_access.PolicyCache(world.pool, None, mode="local").get()
        assert local.a2a == () and local.versions[1:] == (0, 0)
    finally:
        ta.close()


def test_an_install_whose_single_use_check_predates_handoff_is_migrated(world):
    with world.conn() as c:
        c.execute("ALTER TABLE cc_single_use DROP CONSTRAINT cc_single_use_kind_check")
        c.execute("ALTER TABLE cc_single_use ADD CONSTRAINT cc_single_use_kind_check CHECK (kind IN ('nonce', 'hop'))")
        c.commit()
    assert world.single_use.insert("handoff", "pkg-1") == "error"  # refused by the old CHECK: never admitted
    with world.conn() as c:
        store.ensure_schema(c)
        c.commit()
        store.ensure_schema(c)  # idempotent
        c.commit()
    assert world.single_use.insert("handoff", "pkg-1") == "inserted"
    assert world.single_use.insert("handoff", "pkg-1") == "conflict"
    assert world.single_use.insert("nonce", "pkg-1") == "inserted"  # kinds are digested apart
    assert world.single_use.insert("other", "pkg-1") == "error"
