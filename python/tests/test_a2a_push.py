"""The A2A push-notification relay (C3 R4 Task 8): `a2a_push.PushRelay` and the gateway's push-config methods, over the
fake agent (tests/fake_a2a.py) and an in-memory store, so none of it needs Postgres.

The caller's webhook is a local HTTPS server with a certificate for `hooks.example.com`; the relay's DNS and socket
factory are injected (a connect-recording socket factory), so no test makes a connection to a non-public address and
every connection the relay makes is on record. The tests that need the Postgres tables are at the end (skipped without
CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import contextlib
import copy
import datetime
import json
import socket
import ssl
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres
from context_compiler import _core, a2a_core, a2a_gateway as gw, a2a_push, a2a_store as a2s, vault
from context_compiler.identity import Identity
from context_compiler.tool_access import Policy

from fake_a2a import FakeA2A

KEY = "ab" * 32
OTHER_KEY = "cd" * 32
PUBLIC_IP = "93.184.216.34"
HOOK = "https://hooks.example.com/notify"
CALLER_TOKEN = "caller-notification-token-1234"
CALLER_CREDENTIAL = "caller-secret-credential-ZQX9"
AWS = "AKIAIOSFODNN7EXAMPLE"
H = {"A2A-Version": "1.0"}
AGENT_ID = "a2a_0123456789abcdef"
ASSET_ID = "asset_0123456789abcdef"


# --- a receiver with a real certificate, the injected network, an in-memory store ---------------------------------

def _certs(directory: Path, host: str) -> tuple:
    """(CA PEM text, leaf cert file, leaf key file) for `host`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    ca_key, leaf_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = (x509.CertificateBuilder().subject_name(name("test ca")).issuer_name(name("test ca"))
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(name(host)).issuer_name(ca.subject)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    cert_file, key_file = directory / f"{host}.pem", directory / f"{host}.key"
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
    return ca.public_bytes(serialization.Encoding.PEM).decode(), cert_file, key_file


class Receiver:
    """The caller's webhook: HTTPS on loopback, certificate for `host`. `status` is what it answers; with `redirect` a
    302 to that URL. Every request is kept in `requests` (path, lower-case headers, JSON body)."""

    def __init__(self, host: str = "hooks.example.com", status: int = 200, redirect: str = ""):
        self.dir = tempfile.TemporaryDirectory()
        self.ca_pem, cert, key = _certs(Path(self.dir.name), host)
        self.requests: list = []
        self.sni: list = []
        self.status, self.redirect = status, redirect
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": body, "raw": raw.decode("utf-8", "replace")})
                if outer.redirect:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect)
                else:
                    self.send_response(outer.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):  # a refused handshake is the test's point
                pass
        self.server = Server(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        ctx.sni_callback = lambda sock, name, c: self.sni.append(name)
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client_context(self) -> ssl.SSLContext:
        return ssl.create_default_context(cadata=self.ca_pem)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()


class Net:
    """The injected network: `answers[host]` is a list of IPs (or a callable giving one per lookup); the socket factory
    records every address it is asked to connect to and connects to the receiver instead."""

    def __init__(self, receiver: Receiver, answers: dict):
        self.receiver, self.answers = receiver, answers
        self.lookups: list = []
        self.connects: list = []

    def resolve(self, host, port, timeout):
        self.lookups.append(host)
        ips = self.answers[host]
        ips = ips() if callable(ips) else ips
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, (ip, port, 0, 0) if ":" in ip else (ip, port))
                for ip in ips]

    def factory(self, family, sockaddr, timeout):
        self.connects.append(sockaddr[0])
        return socket.create_connection(("127.0.0.1", self.receiver.port), timeout)


class MemStore:
    """The gateway store's surface in memory (rows in the shapes `a2a_store` returns)."""

    def __init__(self):
        self.tasks: dict = {}
        self.contexts: dict = {}
        self.configs: dict = {}
        self.deleted: list = []

    # prober / lookups
    def observe(self, *a, **k):
        return {"observed": True}

    def find_tasks(self, ws, ids):
        return {i: copy.deepcopy(self.tasks.get((ws, i))) for i in ids}

    def find_contexts(self, ws, ids):
        return {i: None for i in ids}

    def list_tasks(self, *a):
        return []

    def run_owners(self, ids):
        return {}

    # writes
    def touch(self, ws, task, **kw):
        return {"messages": 1, "bytes": 1, "age_s": 0.0, "ended": False}

    def states(self, ws, states):
        ended = []
        for s in states:
            row = self.tasks.get((ws, s["task"]))
            if row is not None:
                row["state"] = s["state"]
                if s["state"] in a2s.TERMINAL_STATES:
                    ended.append(s["task"])
        return ended

    def end_task(self, *a):
        return True

    def end_tickets(self, *a):
        return 0

    def epoch(self):
        return 1

    def create_task(self, *, run_parent, credential, first_bytes, ticket=None, **kw):
        self.tasks[(kw["workspace_id"], kw["task_id"])] = {
            "binding": {"workspace": kw["workspace_id"], "origin": kw["origin_principal"],
                        "chain_digest": kw["chain_digest"], "agent": kw["agent_id"]},
            "upstream_id": None, "state": None, "expired": False, "context_id": None, "context_upstream_id": None}
        return str(uuid.uuid4())

    def bind(self, *, workspace, agent_id, origin, digest, created, new_task, task_context):
        ctx = task_context
        for c in created:
            if c["kind"] == "context":
                self.contexts[(workspace, c["gateway_id"])] = c["upstream_id"]
                ctx = c["gateway_id"]
        for c in created:
            if c["kind"] == "task":
                row = self.tasks[(workspace, new_task)]
                row["upstream_id"] = c["upstream_id"]
                if ctx is not None:
                    row["context_id"], row["context_upstream_id"] = ctx, self.contexts.get((workspace, ctx))
        return True

    # push configs
    def create_push_config(self, **kw):
        self.configs[kw["config_id"]] = kw

    def find_push_configs(self, ws, task_ids, origin, digest):
        return [{"config_id": c["config_id"], "task": c["task_id"], "url": c["url"], "scheme": c.get("auth_scheme")}
                for c in self.configs.values() if c["workspace_id"] == ws and c["task_id"] in task_ids
                and c["origin_principal"] == origin and c["digest"] == digest]

    def delete_push_config(self, ws, config_id, origin, digest):
        self.deleted.append(config_id)
        return self.configs.pop(config_id, None) is not None

    def push_delivery(self, config_id):
        c = self.configs.get(config_id)
        if c is None:
            return None
        return {"workspace_id": c["workspace_id"], "task_id": c["task_id"], "agent_id": c["agent_id"],
                "origin_principal": c["origin_principal"], "chain_digest": c["digest"], "url": c["url"],
                "auth_scheme": c.get("auth_scheme"), "auth_credential": c.get("auth_credential"),
                "token_hash": c["token_digest"], "chain": c.get("chain")}


def _user(sub, grants=()):
    return {"sub": sub, "kind": "user", "role": "operator", "groups": [],
            "grants": [{"scope": g, "privilege": "read", "via": None} for g in grants],
            "memberships": [{"workspace": "ws_default", "ws_role": "user", "via": None}]}


def _snapshot(assets):
    world = {"nodes": [{"id": "org_default", "name": "Acme"}, {"id": "cat_ops", "parent": "org_default",
                                                                "name": "Ops"},
                       {"id": "ns_agents", "parent": "cat_ops", "name": "Agents"}],
             "workspaces": [{"id": "ws_default", "name": "Default", "status": "active"}],
             "bindings": [{"workspace": "ws_default", "catalog": "cat_ops", "access": "read_write"}],
             "assets": [{"id": a, "namespace": "ns_agents"} for a in assets]}
    return _core.CatalogSnapshot(
        "shared", json.dumps(world["nodes"]), 1,
        json.dumps({"workspaces": world["workspaces"], "bindings": world["bindings"]}), None, None,
        json.dumps({"assets": world["assets"]}))


class Access:
    def __init__(self, row):
        self.snapshot = _snapshot([ASSET_ID])
        self.row = row
        self.extra: tuple = ()  # more agent rows in the policy (a middle hop of a delegated chain)
        self.principals_by_sub = {"alice": _user("alice", [ASSET_ID]), "bob": _user("bob", [ASSET_ID])}
        self.recorded: list = []
        self.policy = self

    def get(self):
        return Policy(self.snapshot, 7, 0, "allow", 0.0, 0, (), (7, 0, 0), (self.row, *self.extra))

    def principals(self, chain, role):
        return [self.principals_by_sub[s] for s in chain if s in self.principals_by_sub]

    def record(self, trace, rows):
        self.recorded.extend(rows)
        return len(rows)

    def count(self, workspace, pairs):
        pass


class WebhookServer:
    """The gateway's public `/a2a-push/<id>` route for the fake agent to call: a local HTTP server over
    `Gateway.handle_push`."""

    def __init__(self, gateway):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                resp = gateway.handle_push(self.path.rsplit("/", 1)[-1], dict(self.headers.items()), self.rfile.read(n))
                body = b"".join(resp.body)
                self.send_response(resp.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class World:
    """A gateway over the fake agent with the push relay on (or off), a receiver as the caller's webhook, and the
    injected network."""

    def __init__(self, fake, *, relay=True, hosts=(".example.com",), key=KEY, on_secrets="redact", answers=None,
                 receiver=None, queue_size=64):
        self.fake = fake
        self.receiver = receiver or Receiver()
        self.net = Net(self.receiver, answers or {"hooks.example.com": [PUBLIC_IP]})
        self.store = MemStore()
        row = {"agent_id": AGENT_ID, "asset_id": ASSET_ID, "name": "support", "namespace_id": "ns_agents",
               "card_url": fake.card_url, "credential_ref": None, "credential_header": None, "probe_ttl_s": 60,
               "status": "pending", "approved_digest": None, "max_depth": 3, "delegation": False,
               "forward_identity": "none", "subject": "pairwise", "task_limits": {}, "caller_rpm": 60,
               "caller_open_tasks": 8, "allow_binary_parts": False, "upstream_auth": "secret_ref", "org_id": "org_default"}
        self.web = None
        self.relay = None
        if relay:
            self.relay = a2a_push.PushRelay(
                self.store, public_url="http://127.0.0.1:1", allowed_hosts=list(hosts), key=key, workers=0,
                queue_size=queue_size, resolve=self.net.resolve, socket_factory=self.net.factory,
                tls=self.receiver.client_context())
        self.access = Access(row)
        self.gateway = gw.Gateway(self.access, self.store, replica="r1", settings=lambda ws: {"on_secrets": on_secrets},
                                  signing=None, pairwise_key=None, push=self.relay)
        probe = self.gateway.prober.get(row)
        self.access.row = {**row, "status": "approved", "approved_digest": probe.digest}
        self.gateway.invalidate()
        if self.relay is not None:
            self.web = WebhookServer(self.gateway)
            self.relay.public_url = self.web.url  # the URL the fake agent is told to call

    def close(self):
        if self.web:
            self.web.close()
        self.receiver.close()

    def call(self, rpc, params, *, sub="alice"):
        ident = Identity(org="org_default", workspace="ws_default", principal={"sub": sub}, chain=(sub,),
                         credential_id="0123456789abcdef", kind="workspace_token", role="operator")
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": rpc, "params": params}).encode()
        resp = self.gateway.handle("POST", "ws_default", "support", ident, H, body)
        try:
            chunks = [bytes(c) for c in resp.body]
        finally:
            resp.close()
        return resp.status, json.loads(b"".join(chunks) or b"null")

    def send(self, text="hello", *, push=None, task=None, **kw):
        message = {"messageId": "m-" + uuid.uuid4().hex[:6], "role": "ROLE_USER", "parts": [{"text": text}]}
        if task:
            message["taskId"] = task
        params = {"message": message}
        if push is not None:
            params["configuration"] = {"taskPushNotificationConfig": push}
        return self.call("SendMessage", params, **kw)

    def hook(self, **extra):
        return {"url": HOOK, "token": CALLER_TOKEN,
                "authentication": {"scheme": "Bearer", "credentials": CALLER_CREDENTIAL}, **extra}

    def deliver(self):
        """Run every due delivery in this thread."""
        return self.relay.process_due()


def _reason(answer):
    return answer["error"]["data"][0]["reason"]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_SECRETS_DIR", "CC_A2A_PUBLIC_URL", "CC_A2A_FILE_URL_HOSTS",
              "CC_A2A_PUSH_ALLOWED_HOSTS", "CC_ENCRYPTION_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")


@pytest.fixture
def fake():
    with FakeA2A("push", extended=True, push=True) as a:
        yield a


@pytest.fixture
def world(fake):
    w = World(fake)
    yield w
    w.close()


def _wait(cond, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# --- off unless fully configured ----------------------------------------------------------------------------------

def test_push_is_off_without_the_public_url_the_allow_list_or_the_vault_key(fake, monkeypatch):
    store = MemStore()
    on = dict(public_url="https://cc.example.com", allowed_hosts=[".example.com"], key=KEY, workers=0)
    assert a2a_push.PushRelay(store, **on).enabled
    assert not a2a_push.PushRelay(store, **{**on, "public_url": ""}).enabled
    assert not a2a_push.PushRelay(store, **{**on, "public_url": "ftp://cc.example.com"}).enabled
    assert not a2a_push.PushRelay(store, **{**on, "allowed_hosts": []}).enabled
    assert not a2a_push.PushRelay(store, **{**on, "key": ""}).enabled
    assert not a2a_push.PushRelay(store, **{**on, "key": "abc"}).enabled
    # from the environment: both settings, and the vault key
    monkeypatch.setenv("CC_A2A_PUBLIC_URL", "https://cc.example.com")
    assert not a2a_push.PushRelay(store, workers=0).enabled
    monkeypatch.setenv("CC_A2A_PUSH_ALLOWED_HOSTS", ".example.com, push.example.org")
    assert not a2a_push.PushRelay(store, workers=0).enabled  # no vault key
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY)
    r = a2a_push.PushRelay(store, workers=0)
    assert r.enabled and r.allowed_hosts == [".example.com", "push.example.org"]


@pytest.mark.parametrize("variant", ["no_relay", "no_hosts", "no_vault"])
def test_a_gateway_without_push_answers_32003_and_the_card_says_false(fake, variant):
    kw = {"no_relay": dict(relay=False), "no_hosts": dict(hosts=()), "no_vault": dict(key="")}[variant]
    w = World(fake, **kw)
    try:
        for rpc, params in (("CreateTaskPushNotificationConfig", {"taskId": "a2at_" + "A" * 22, "url": HOOK}),
                            ("ListTaskPushNotificationConfigs", {"taskId": "a2at_" + "A" * 22}),
                            ("GetTaskPushNotificationConfig", {"taskId": "a2at_" + "A" * 22, "id": "x"}),
                            ("DeleteTaskPushNotificationConfig", {"taskId": "a2at_" + "A" * 22, "id": "x"})):
            status, out = w.call(rpc, params)
            assert status == 200 and out["error"]["code"] == -32003, rpc
        status, out = w.send(push=w.hook())  # a config inside SendMessage is refused the same way
        assert out["error"]["code"] == -32003 and not w.store.configs
        assert not w.fake.calls("SendMessage")
        status, out = w.call("GetExtendedAgentCard", {})
        assert out["result"]["capabilities"]["pushNotifications"] is False
        assert w.gateway.handle_push("a2ap_cfg", {}, b"{}").status == 404
    finally:
        w.close()


def test_a_gateway_with_push_says_true_and_the_upstream_gets_only_the_relay_url_and_token(world, fake):
    status, out = world.call("GetExtendedAgentCard", {})
    assert out["result"]["capabilities"]["pushNotifications"] is True
    status, out = world.send(push=world.hook())
    task = out["result"]["task"]
    assert status == 200 and task["id"].startswith("a2at_") and task["status"]["state"] == "TASK_STATE_WORKING"
    (config_id, cfg), = world.store.configs.items()
    # the agent got AQ's URL and AQ's token, and nothing of the caller's
    (up_cfg,) = fake.push_configs.values()
    assert up_cfg["url"] == f"{world.web.url}/a2a-push/{config_id}" and up_cfg["token"].startswith("ccpush_")
    assert "authentication" not in up_cfg and up_cfg.get("id") == config_id
    seen = json.dumps(fake.requests) + json.dumps(fake.push_configs)
    for secret in (HOOK, "hooks.example.com", CALLER_TOKEN, CALLER_CREDENTIAL):
        assert secret not in seen
    # the row holds the token only as a hash, and the credential only as a vault blob
    assert cfg["token_digest"] == a2s.token_hash(up_cfg["token"]) and up_cfg["token"] not in repr(cfg)
    blob = bytes(cfg["auth_credential"])
    assert CALLER_CREDENTIAL.encode() not in blob and CALLER_TOKEN.encode() not in blob
    assert cfg["url"] == HOOK and cfg["auth_scheme"] == "Bearer"
    assert json.loads(vault.decrypt(blob.decode(), KEY)) == {"c": CALLER_CREDENTIAL, "t": CALLER_TOKEN}
    with pytest.raises(Exception):
        vault.decrypt(blob.decode(), OTHER_KEY)


# --- the webhook -------------------------------------------------------------------------------------------------

def test_the_agents_webhook_is_mapped_filtered_and_delivered_with_the_callers_authentication(world, fake):
    _, out = world.send(push=world.hook())
    task = out["result"]["task"]
    assert _wait(lambda: world.relay.depth() == 1)  # the fake agent called AQ's webhook
    assert not world.receiver.requests and not world.net.connects  # queued, nothing delivered yet
    assert world.deliver() == 1
    (got,) = world.receiver.requests
    assert got["path"] == "/notify"
    assert got["headers"]["authorization"] == f"Bearer {CALLER_CREDENTIAL}"
    assert got["headers"]["x-a2a-notification-token"] == CALLER_TOKEN
    assert got["headers"]["content-type"] == "application/json"
    update = got["body"]["statusUpdate"]
    assert update["taskId"] == task["id"] and update["contextId"] == task["contextId"]
    assert update["status"]["state"] == "TASK_STATE_COMPLETED"
    up_task, = fake.tasks
    assert up_task not in got["raw"] and fake.tasks[up_task]["contextId"] not in got["raw"]  # the gateway's ids only
    assert world.receiver.sni == ["hooks.example.com"]  # SNI is the original host name
    assert world.net.connects == [PUBLIC_IP]  # one connection, to the checked address
    assert world.store.tasks[("ws_default", task["id"])]["state"] == "TASK_STATE_COMPLETED"  # AG27 state recorded
    assert world.relay.status()["delivered"] == 1 and world.relay.status()["queue_depth"] == 0


def _config(world):
    world.send(push=world.hook())
    (cid, cfg), = world.store.configs.items()
    return cid, cfg


def _payload(task_id, context_id, text="done"):
    return {"statusUpdate": {"taskId": task_id, "contextId": context_id, "final": True, "status": {
        "state": "TASK_STATE_COMPLETED", "message": {"messageId": "m", "role": "ROLE_AGENT",
                                                      "parts": [{"text": text}]}}}}


def _upstream_ids(world):
    (up_task, t), = world.fake.tasks.items()
    return up_task, t["contextId"]


def test_a_wrong_missing_or_unknown_token_is_401_and_nothing_is_delivered(world, fake, monkeypatch):
    cid, cfg = _config(world)
    world.relay.process_due()  # the fake agent's own push, if it has arrived
    _wait(lambda: world.relay.depth() == 1)
    world.relay.process_due()
    world.receiver.requests.clear()
    world.net.connects.clear()
    up_task, up_ctx = _upstream_ids(world)
    body = json.dumps(_payload(up_task, up_ctx)).encode()
    good = next(iter(fake.push_configs.values()))["token"]
    calls = []
    import hmac
    original = hmac.compare_digest
    monkeypatch.setattr(a2a_push.hmac, "compare_digest", lambda a, b: calls.append(1) or original(a, b))
    before = world.relay.counts["queued"]
    for headers in ({"X-A2A-Notification-Token": "ccpush_wrong"}, {}, {"X-A2A-Notification-Token": ""},
                    {"Authorization": "Bearer nope"}, {"X-A2A-Notification-Token": good + "x"},
                    {"X-A2A-Notification-Token": good[:-1]}):
        r = world.gateway.handle_push(cid, headers, body)
        assert r.status == 401, headers
    r = world.gateway.handle_push("a2ap_unknown", {"X-A2A-Notification-Token": good}, body)  # an unknown config
    assert r.status == 401
    assert len(calls) == 7  # one constant-time comparison per request, whatever the reason
    assert world.relay.counts["queued"] == before and world.relay.depth() == 0
    world.deliver()
    assert not world.receiver.requests and not world.net.connects
    assert world.relay.counts["unauthorized"] == 7
    # the right token, in either header, is accepted
    assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": good}, body).status == 202
    assert world.gateway.handle_push(cid, {"Authorization": f"Bearer {good}"}, body).status == 202
    assert world.relay.depth() == 2
    # a payload that is not a single strict JSON stream response is 400 and queues nothing
    for bad in (b"{", b'{"statusUpdate":{},"statusUpdate":{}}', b"[]", b'{"other":{}}', b'{"task":{},"message":{}}'):
        assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": good}, bad).status == 400
    assert world.relay.depth() == 2
    big = b'{"task":{"x":"' + b"a" * (a2a_push.MAX_WEBHOOK_BYTES + 1) + b'"}}'
    assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": good}, big).status == 413


def test_a_secret_in_a_webhook_is_redacted_with_redact_and_dropped_with_block(fake):
    """AG26 + the Task 8 concern-2 ruling: with `on_secrets` at `redact` a secret in an agent's webhook is replaced by
    the marker before delivery; at `block` the webhook holding it is not delivered at all (recorded `push_secret_blocked`),
    never delivered with a marker."""
    for mode in ("redact", "block"):
        w = World(fake, on_secrets=mode)
        try:
            cid, cfg = _config(w)
            _wait(lambda: w.relay.depth() >= 1)
            w.deliver()
            w.receiver.requests.clear()
            up_task, up_ctx = _upstream_ids(w)
            token = next(iter(fake.push_configs.values()))["token"]
            r = w.gateway.handle_push(cid, {"X-A2A-Notification-Token": token},
                                      json.dumps(_payload(up_task, up_ctx, f"the key is {AWS} ok")).encode())
            assert r.status == 202
            w.deliver()
            if mode == "redact":
                (got,) = w.receiver.requests
                assert AWS not in got["raw"], mode
                assert "REDACTED" in got["raw"] or "secrets/detected" in got["raw"], mode
                assert got["body"]["statusUpdate"]["taskId"].startswith("a2at_")
                assert any(x["reason"] == "secrets_redacted" or "secret" in x["reason"] for x in w.access.recorded)
            else:
                assert w.receiver.requests == [] and w.relay.depth() == 0
                assert any(x["reason"] == "push_secret_blocked" and x["outcome"] == "refused"
                           for x in w.access.recorded)
                assert w.relay.counts["withheld"] >= 1
                assert AWS not in json.dumps(w.access.recorded) and AWS not in json.dumps(w.gateway.status())
            fake.push_configs.clear()
            fake.tasks.clear()
        finally:
            w.close()


def test_every_delivery_attempt_is_rechecked_and_a_lost_grant_drops_the_queued_job(world, fake):
    """Task 9: the relay asks `Gateway.push_recheck` right before EVERY attempt (the webhook's filter ran up to 21 s
    earlier): a grant withdrawn after the webhook was queued drops the job (counted `rechecked_out`, nothing sent)."""
    _config(world)
    assert _wait(lambda: world.relay.depth() == 1)  # queued: the filter allowed it when the webhook came
    world.access.principals_by_sub["alice"] = _user("alice")  # the grant is gone before the attempt
    world.net.connects.clear()
    world.deliver()
    assert world.receiver.requests == [] and world.net.connects == []
    assert world.relay.counts["rechecked_out"] == 1 and world.relay.counts["delivered"] == 0
    assert world.relay.failures.get("push_access_withdrawn") == 1
    assert any(r["reason"] == "push_access_withdrawn" for r in world.access.recorded)


def test_a_recheck_that_cannot_answer_retries_and_the_retry_is_rechecked_again(world, fake):
    """A re-check that raises (store or policy down) is a retry on the normal schedule, never a delivery unchecked;
    the retry asks again and delivers once the answer is yes."""
    _config(world)
    assert _wait(lambda: world.relay.depth() == 1)
    asked = []
    real = world.relay.recheck

    def down(config_id):
        asked.append(config_id)
        raise gw.StoreUnavailable()
    world.relay.recheck = down
    world.relay._delays = (0.0, 0.0, 0.0)
    world.net.connects.clear()
    world.relay.process_due()  # attempt 1: re-check down -> retried; attempt 2 (due now): down again; ...
    assert world.receiver.requests == [] and world.net.connects == []
    assert world.relay.counts["retried"] >= 1 and len(asked) >= 2
    assert world.relay.counts["failed"] == 1 and world.relay.failures.get("recheck_unavailable") == 1
    # a fresh webhook with the re-check back: delivered after one more yes
    world.relay.recheck = lambda cid: (asked.append(cid), real(cid))[1]
    n = len(asked)
    up_task, up_ctx = _upstream_ids(world)
    token = next(iter(fake.push_configs.values()))["token"]
    cid = next(iter(world.store.configs))
    assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": token},
                                     json.dumps(_payload(up_task, up_ctx)).encode()).status == 202
    world.deliver()
    assert len(asked) == n + 1 and len(world.receiver.requests) == 1


def test_a_relay_without_a_recheck_and_a_gateway_wires_its_own(fake):
    relay = a2a_push.PushRelay(MemStore(), public_url="https://cc.example.com", allowed_hosts=[".example.com"],
                               key=KEY, workers=0)
    assert relay.recheck is None
    g = gw.Gateway(Access({"agent_id": AGENT_ID}), MemStore(), replica="r", signing=None, pairwise_key=None,
                   push=relay)
    assert relay.recheck == g.push_recheck and relay.filter == g.push_filter
    assert g.push_recheck("a2ap_" + "A" * 22) == "push_config_gone"


def test_a_relay_with_no_recheck_refuses_to_deliver(world, fake):
    """M3: no re-check configured means access cannot be confirmed: the job is refused, nothing is sent."""
    world.relay.recheck = None
    _config(world)
    assert _wait(lambda: world.relay.depth() == 1)
    world.relay.recheck = None
    world.net.connects.clear()
    world.deliver()
    assert world.receiver.requests == [] and world.net.connects == []
    assert world.relay.counts["delivered"] == 0 and world.relay.failures.get("recheck_unconfigured") == 1


PLANNER_ASSET = "asset_00000000000000aa"
PLANNER_ID = "a2a_00000000000000aa"


def test_every_hop_of_the_stored_chain_is_decided_again_and_a_middle_hop_that_lost_access_withholds(fake):
    """Task 9 (the Task 8 concern-3 ruling): a config made under a delegated chain [alice, planner] stores that chain;
    each webhook and each delivery attempt decides every hop again (cc-catalog `chain_decide`). The planner (the middle
    hop) losing its grant on the target, or alice losing hers on the planner, withholds the delivery; the origin alone
    still holding access is not enough."""
    w = World(fake)
    try:
        w.access.snapshot = _snapshot([ASSET_ID, PLANNER_ASSET])
        w.access.extra = ({**w.access.row, "agent_id": PLANNER_ID, "asset_id": PLANNER_ASSET, "name": "planner",
                           "card_url": "https://planner.example.com/.well-known/agent-card.json"},)
        planner = {**_user(PLANNER_ASSET, [ASSET_ID]), "kind": "agent"}
        w.access.principals_by_sub.update({"alice": _user("alice", [ASSET_ID, PLANNER_ASSET]), PLANNER_ASSET: planner})
        ident = Identity(org="org_default", workspace="ws_default", principal={"sub": PLANNER_ASSET},
                         chain=("alice", PLANNER_ASSET), credential_id="0123456789abcdef", kind="service_token",
                         role="operator")
        msg = {"messageId": "m-chain", "role": "ROLE_USER", "parts": [{"text": "for alice, via the planner"}]}
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "SendMessage", "params": {
            "message": msg, "configuration": {"taskPushNotificationConfig": w.hook()}}}).encode()
        resp = w.gateway.handle("POST", "ws_default", "support", ident, H, body)
        out = json.loads(b"".join(resp.body))
        resp.close()
        assert "result" in out, out
        (cid, cfg), = w.store.configs.items()
        assert cfg["chain"] == ["alice", PLANNER_ASSET]  # stored with the config (its digest is the binding's)
        assert _wait(lambda: w.relay.depth() == 1)
        w.deliver()
        assert len(w.receiver.requests) == 1  # every hop holds: delivered
        up_task, up_ctx = _upstream_ids(w)
        token = next(iter(fake.push_configs.values()))["token"]
        hook = json.dumps(_payload(up_task, up_ctx)).encode()

        # the middle hop loses its grant on the target: the webhook is withheld, the origin's access notwithstanding
        w.access.principals_by_sub[PLANNER_ASSET] = {**_user(PLANNER_ASSET), "kind": "agent"}
        assert w.gateway.handle_push(cid, {"X-A2A-Notification-Token": token}, hook).status == 202
        w.deliver()
        assert len(w.receiver.requests) == 1 and w.relay.depth() == 0
        assert any(r["reason"] == "push_access_withdrawn" and r["chain"] == ["alice", PLANNER_ASSET]
                   for r in w.access.recorded)

        # the grant back, then alice loses hers on the planner (hop 1) after the webhook was queued: the attempt's
        # re-check drops it
        w.access.principals_by_sub[PLANNER_ASSET] = planner
        assert w.gateway.handle_push(cid, {"X-A2A-Notification-Token": token}, hook).status == 202
        assert w.relay.depth() == 1
        w.access.principals_by_sub["alice"] = _user("alice", [ASSET_ID])
        w.deliver()
        assert len(w.receiver.requests) == 1 and w.relay.counts["rechecked_out"] == 1

        # a config whose stored chain does not match its binding is never delivered (fail closed)
        w.access.principals_by_sub["alice"] = _user("alice", [ASSET_ID, PLANNER_ASSET])
        w.store.configs[cid] = {**cfg, "chain": ["alice"]}
        assert w.gateway.push_recheck(cid) == "push_chain_unknown"
        w.store.configs[cid] = {**cfg, "chain": None}
        assert w.gateway.push_recheck(cid) == "push_chain_unknown"
    finally:
        w.close()


def test_a_webhook_for_an_agent_that_is_no_longer_approved_or_a_caller_without_access_is_withheld(world, fake):
    cid, cfg = _config(world)
    _wait(lambda: world.relay.depth() == 1)
    world.deliver()
    world.receiver.requests.clear()
    up_task, up_ctx = _upstream_ids(world)
    token = next(iter(fake.push_configs.values()))["token"]
    body = json.dumps(_payload(up_task, up_ctx)).encode()
    world.access.row = {**world.access.row, "status": "quarantined"}
    assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": token}, body).status == 202
    world.access.row = {**world.access.row, "status": "approved"}
    world.access.principals_by_sub["alice"] = _user("alice")  # the grant is gone
    assert world.gateway.handle_push(cid, {"X-A2A-Notification-Token": token}, body).status == 202
    world.deliver()
    assert not world.receiver.requests and world.relay.counts["withheld"] == 2


# --- the push-config methods ------------------------------------------------------------------------------------

def test_create_get_list_and_delete_a_config_mirror_upstream_and_never_echo_the_credential(world, fake):
    fake.set("working")
    _, out = world.send("start")
    task = out["result"]["task"]["id"]
    assert not world.store.configs
    status, out = world.call("CreateTaskPushNotificationConfig", {"taskId": task, **world.hook()})
    created = out["result"]
    assert created["taskId"] == task and created["url"] == HOOK and created["authentication"] == {"scheme": "Bearer"}
    assert CALLER_CREDENTIAL not in json.dumps(out) and CALLER_TOKEN not in json.dumps(out)
    cid = created["id"]
    up = [r for r in fake.requests if r.get("rpc") == "CreateTaskPushNotificationConfig"]
    assert len(up) == 1 and fake.push_configs  # mirrored upstream
    assert CALLER_CREDENTIAL not in json.dumps(fake.requests) and HOOK not in json.dumps(fake.requests)
    assert world.store.configs[cid]["auth_credential"] is not None
    _, got = world.call("GetTaskPushNotificationConfig", {"taskId": task, "id": cid})
    assert got["result"]["url"] == HOOK and "credentials" not in json.dumps(got) and CALLER_TOKEN not in json.dumps(got)
    _, listed = world.call("ListTaskPushNotificationConfigs", {"taskId": task})
    assert [c["id"] for c in listed["result"]["configs"]] == [cid]
    # another caller sees nothing of it and cannot delete it
    _, other = world.call("ListTaskPushNotificationConfigs", {"taskId": task}, sub="bob")
    assert other["error"]["code"] == -32001
    _, bobs = world.call("DeleteTaskPushNotificationConfig", {"taskId": task, "id": cid}, sub="bob")
    assert bobs["error"]["code"] == -32001 and cid in world.store.configs
    _, gone = world.call("DeleteTaskPushNotificationConfig", {"taskId": task, "id": cid})
    assert "error" not in gone and cid not in world.store.configs
    assert [r for r in fake.requests if r.get("rpc") == "DeleteTaskPushNotificationConfig"]


def test_a_vault_that_cannot_encrypt_refuses_the_config_and_nothing_is_stored_or_forwarded(world, fake):
    def broken(*a, **k):
        raise a2a_push.PushUnavailable("vault_unavailable")
    real_seal = world.relay.seal
    world.relay.seal = broken
    status, out = world.send(push=world.hook())
    assert out["error"]["code"] == -32003 and _reason(out) == "push_unavailable"
    assert not world.store.configs and not fake.calls("SendMessage") and not world.store.tasks
    fake.set("working")
    world.relay.seal = real_seal
    _, ok = world.send("start")
    task = ok["result"]["task"]["id"]
    world.relay.seal = broken
    before = len(fake.requests)
    _, out = world.call("CreateTaskPushNotificationConfig", {"taskId": task, **world.hook()})
    assert out["error"]["code"] == -32003 and not world.store.configs
    assert not [r for r in fake.requests[before:] if r.get("rpc") == "CreateTaskPushNotificationConfig"]


def test_a_config_whose_url_breaks_the_rule_is_refused_before_anything_is_stored(world, fake):
    fake.set("working")
    _, ok = world.send("start")
    task = ok["result"]["task"]["id"]
    before = len(fake.requests)
    for url in ("http://hooks.example.com/x", "https://user:pw@hooks.example.com/x", "https://hooks.example.com/x#f",
                "https://127.0.0.1/x", "https://[::1]/x", "https://2130706433/x", "https://0x7f000001/x",
                "https://169.254.169.254/latest", "https://[::ffff:127.0.0.1]/x", "https://evil.com/hooks.example.com",
                "https://hooks.example.com.evil.com/x", "https://localhost/x", "https://metadata.google.internal/x",
                "ftp://hooks.example.com/x", "https://hooks.example.com:0/x", "javascript:alert(1)"):
        _, out = world.call("CreateTaskPushNotificationConfig", {"taskId": task, "url": url})
        assert "error" in out, url
        _, out = world.send(push={"url": url}, task=task)
        assert "error" in out, url
    assert not world.store.configs
    assert [r["rpc"] for r in fake.requests[before:] if r.get("rpc")] == []  # nothing reached the agent


# --- the SSRF corpus: no connection to a non-public address ----------------------------------------------------

NON_PUBLIC = ["127.0.0.1", "127.1.2.3", "10.0.0.1", "172.16.5.4", "172.31.255.255", "192.168.1.1", "169.254.169.254",
              "100.64.0.1", "100.127.255.255", "0.0.0.0", "255.255.255.255", "224.0.0.1", "192.0.0.1", "198.18.0.1",
              "198.51.100.7", "203.0.113.9", "240.0.0.1", "::1", "::", "fe80::1", "fc00::1", "fd00:ec2::254",
              "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:a00:1", "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe",
              "2001:db8::1", "ff02::1", "100::1"]


def _relay(receiver, net, **kw):
    return a2a_push.PushRelay(MemStore(), public_url="https://cc.example.com", allowed_hosts=[".example.com"], key=KEY,
                              workers=0, resolve=net.resolve, socket_factory=net.factory,
                              tls=receiver.client_context(), **{"recheck": lambda cid: None, **kw})


def _job(url=HOOK, body=b'{"statusUpdate":{}}'):
    return a2a_push.Delivery("a2ap_cfg", url, None, None, body)


def test_ssrf_corpus_no_connection_is_ever_made_to_a_non_public_address():
    r = Receiver()
    try:
        for ip in NON_PUBLIC:
            net = Net(r, {"hooks.example.com": [ip]})
            relay = _relay(r, net)
            relay.enqueue(_job())
            relay.process_due()
            assert net.connects == [] and not r.requests, ip
            assert relay.failures == {"address_refused": 1}, ip
            assert relay.depth() == 0  # a refusal is final: not retried
        # one non-public answer among public ones refuses the whole delivery
        net = Net(r, {"hooks.example.com": [PUBLIC_IP, "10.1.2.3"]})
        relay = _relay(r, net)
        relay.enqueue(_job())
        relay.process_due()
        assert net.connects == [] and relay.failures == {"address_refused": 1}
        # the connect-time check refuses on its own too: a private address handed straight to the connector
        net = Net(r, {})
        relay = _relay(r, net)
        for ip in NON_PUBLIC:
            with pytest.raises(a2a_push._Refused):
                relay._connect_pinned([(socket.AF_INET6 if ":" in ip else socket.AF_INET, (ip, 443))], 1.0)
        assert net.connects == []
        # and only the checked public address is ever connected to
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = _relay(r, net)
        relay.enqueue(_job())
        relay.process_due()
        assert net.connects == [PUBLIC_IP] and len(r.requests) == 1
    finally:
        r.close()


def test_ssrf_corpus_a_url_that_breaks_the_rule_is_refused_at_delivery_too_and_never_resolved():
    r = Receiver()
    try:
        net = Net(r, {"hooks.example.com": [PUBLIC_IP], "evil.com": [PUBLIC_IP]})
        relay = _relay(r, net)
        for url in ("http://hooks.example.com/x", "https://u:p@hooks.example.com/x", "https://127.0.0.1/x",
                    "https://evil.com/x", "https://hooks.example.com/#f", "https://[::1]/"):
            relay.enqueue(_job(url))
        relay.process_due()
        assert net.lookups == [] and net.connects == [] and relay.failures == {"url_refused": 6}
        # an allow-list that no longer has the host refuses a config stored earlier
        gone = a2a_push.PushRelay(MemStore(), public_url="https://cc.example.com", allowed_hosts=[".other.org"], key=KEY,
                                  workers=0, resolve=net.resolve, socket_factory=net.factory,
                                  tls=r.client_context(), recheck=lambda cid: None)
        gone.enqueue(_job())
        gone.process_due()
        assert net.connects == [] and gone.failures == {"url_refused": 1}
    finally:
        r.close()


def test_dns_rebinding_an_answer_that_flips_from_public_to_private_is_refused_at_connect():
    r = Receiver()
    try:
        answers = iter([[PUBLIC_IP], ["10.0.0.5"], ["169.254.169.254"], [PUBLIC_IP, "127.0.0.1"], [PUBLIC_IP]])
        net = Net(r, {"hooks.example.com": lambda: next(answers)})
        relay = _relay(r, net)
        for _ in range(5):
            relay.enqueue(_job())
            relay.process_due()
        assert net.connects == [PUBLIC_IP, PUBLIC_IP]  # only the two all-public answers were connected to
        assert len(r.requests) == 2 and relay.failures == {"address_refused": 3}
        assert net.lookups == ["hooks.example.com"] * 5  # every attempt resolves anew and is checked anew
    finally:
        r.close()


def test_the_default_connector_checks_the_connected_peer_and_refuses_loopback():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        with pytest.raises(a2a_push._Refused):
            a2a_push._default_socket(socket.AF_INET, ("127.0.0.1", srv.getsockname()[1]), 2.0)
    finally:
        srv.close()


def test_a_redirect_is_never_followed_and_is_not_retried():
    target = Receiver()
    first = Receiver(redirect="https://hooks.example.com/internal")
    try:
        net = Net(first, {"hooks.example.com": [PUBLIC_IP]})
        relay = _relay(first, net)
        relay.enqueue(_job())
        relay.process_due()
        assert len(first.requests) == 1 and [x["path"] for x in first.requests] == ["/notify"]
        assert net.connects == [PUBLIC_IP] and net.lookups == ["hooks.example.com"]
        assert relay.failures == {"redirect_refused": 1} and relay.depth() == 0
        assert not target.requests
    finally:
        target.close()
        first.close()


def test_tls_is_verified_against_the_original_host_name():
    r = Receiver(host="other.example.com")  # a certificate for another name
    try:
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = _relay(r, net, retry_delays=())
        relay.enqueue(_job())
        relay.process_due()
        assert not r.requests and relay.failures == {"tls_failed": 1}
    finally:
        r.close()
    ctx = a2a_push.tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


# --- retries, the bounded queue --------------------------------------------------------------------------------

def test_a_failing_delivery_is_retried_after_1_4_and_16_seconds_then_given_up():
    r = Receiver(status=503)
    try:
        now = [1000.0]
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = a2a_push.PushRelay(MemStore(), public_url="https://cc.example.com", allowed_hosts=[".example.com"],
                                   key=KEY, workers=0, resolve=net.resolve, socket_factory=net.factory,
                                   tls=r.client_context(), clock=lambda: now[0], recheck=lambda cid: None)
        relay.enqueue(_job())
        due = []
        for step in range(4):
            assert relay.process_due() == 1
            assert len(r.requests) == step + 1
            if relay.depth():
                due.append(round(relay._jobs[max(relay._jobs)].due - now[0]))
                assert relay.process_due() == 0  # not before it is due
                now[0] += due[-1]
        assert due == [1, 4, 16] and relay.depth() == 0
        assert relay.failures == {"http_503": 1} and relay.counts["retried"] == 3 and relay.counts["delivered"] == 0
        assert len(r.requests) == 4  # the first attempt and three retries
    finally:
        r.close()


def test_a_4xx_answer_is_final_and_a_2xx_answer_is_delivered():
    r = Receiver(status=400)
    try:
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = _relay(r, net)
        relay.enqueue(_job())
        relay.process_due()
        assert relay.failures == {"rejected": 1} and relay.depth() == 0 and len(r.requests) == 1
    finally:
        r.close()


def test_the_queue_is_bounded_and_drops_the_oldest_and_counts_it():
    r = Receiver()
    try:
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = _relay(r, net, queue_size=3)
        for i in range(5):
            relay.enqueue(_job(body=json.dumps({"statusUpdate": {"n": i}}).encode()))
        assert relay.depth() == 3 and relay.status()["drops"] == 2
        assert relay.status()["queue_size"] == 3
        relay.process_due()
        assert [x["body"]["statusUpdate"]["n"] for x in r.requests] == [2, 3, 4]  # the oldest two were dropped
    finally:
        r.close()


def test_workers_deliver_in_the_background_and_stop():
    r = Receiver()
    try:
        net = Net(r, {"hooks.example.com": [PUBLIC_IP]})
        relay = a2a_push.PushRelay(MemStore(), public_url="https://cc.example.com", allowed_hosts=[".example.com"],
                                   key=KEY, workers=2, resolve=net.resolve, socket_factory=net.factory,
                                   tls=r.client_context(), recheck=lambda cid: None)
        for i in range(4):
            relay.enqueue(_job(body=json.dumps({"statusUpdate": {"n": i}}).encode()))
        assert _wait(lambda: len(r.requests) == 4)
        relay.stop()
        assert relay.counts["delivered"] == 4 and relay.depth() == 0
    finally:
        r.close()


def test_the_callers_credential_is_not_logged(world, fake, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _config(world)
    _wait(lambda: world.relay.depth() == 1)
    world.net.answers["hooks.example.com"] = ["10.0.0.1"]
    world.deliver()
    world.net.answers["hooks.example.com"] = [PUBLIC_IP]
    world.relay.status()
    text = caplog.text + json.dumps(world.relay.status()) + json.dumps(world.gateway.status(), default=str)
    for secret in (CALLER_CREDENTIAL, CALLER_TOKEN, KEY):
        assert secret not in text


# --- the credential at rest (Postgres) --------------------------------------------------------------------------

@requires_postgres
def test_the_callers_credential_is_not_readable_in_the_table_without_the_vault_key():
    from _scratch_pg import scratch_dsn
    from test_a2a_gateway import World as PgWorld
    import psycopg
    with FakeA2A("push", push=True) as agent, scratch_dsn("cc_a2ap") as dsn:
        pw = PgWorld(dsn, {"support": agent})
        pw.gateway._push = relay = a2a_push.PushRelay(
            pw.store, public_url="http://127.0.0.1:1", allowed_hosts=[".example.com"], key=KEY, workers=0)
        relay.filter = pw.gateway.push_filter
        status, out, _ = pw.call(
            "SendMessage", {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}]},
                            "configuration": {"taskPushNotificationConfig": {
                                "url": HOOK, "token": CALLER_TOKEN,
                                "authentication": {"scheme": "Bearer", "credentials": CALLER_CREDENTIAL}}}})
        assert "result" in out, out
        with psycopg.connect(dsn) as c:
            rows = c.execute("SELECT config_id, url, auth_scheme, auth_credential, token_hash, "
                             "row_to_json(p)::text FROM cc_a2a_push_configs p").fetchall()
        (cid, url, scheme, blob, token_hash, whole), = rows
        assert url == HOOK and scheme == "Bearer" and len(token_hash) == 64
        for needle in (CALLER_CREDENTIAL, CALLER_TOKEN):
            assert needle.encode() not in bytes(blob) and needle not in whole
        assert json.loads(vault.decrypt(bytes(blob).decode(), KEY))["c"] == CALLER_CREDENTIAL
        with pytest.raises(Exception):
            vault.decrypt(bytes(blob).decode(), OTHER_KEY)
