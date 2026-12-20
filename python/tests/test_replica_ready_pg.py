"""C3 R3 scale-out Task 5 (SO27-SO29): replica readiness (`/__cc_ready`), drain on SIGTERM and key agreement, plus
the quota ruling (SO9: every counted request with a workspace is checked, whether or not the guard checks it).

The helpers (`scale.key_fingerprint`, `key_mismatch`, `Readiness`, `InFlight`, the counters' `closing()`) run
without a database. The replica tests start real proxy processes (`proxy/cc_proxy.py`, shared mode) on a scratch
Postgres (never ccdb) over an in-process fake provider (proxy_session.Upstream): a replica started with another vault
key is not ready and refuses proxied requests 503 `replica_misconfigured` while the first serves; a replica drained
under load (SIGTERM; CTRL_BREAK on Windows) loses no request and no budget micro-dollar, counted against the fake
provider, and exits 0."""
from __future__ import annotations

import http.client
import json
from _refusal import Refusal
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import cost_store as cs
from context_compiler import scale, shared_sync, spend
from context_compiler import workspace_store as ws
from context_compiler.guard import RunawayGuard
from context_compiler.llm_usage import usage_row
from context_compiler.runs import SESSION_HEADERS

KEY_A, KEY_B = "a1" * 32, "b2" * 32
OPUS = "claude-opus-5-5"
USAGE = {"input_tokens": 20000, "output_tokens": 1000}
SESSION = SESSION_HEADERS[0]
PROVIDER_KEY = "sk-ant-provider-key-0001"


def _price(model, usage):
    """The Rust price (cc_rules::spend) of one usage row, in micro-dollars."""
    row = usage_row(model, usage)
    group = {"key": "x", "model": model, "miss": False, "requests": 1, "billed": 1, "approx": 0,
             **{k: int(row.get(k, 0)) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                                                "cache_write_1h_tokens", "output_tokens")}}
    return round(spend.price([group])["x"]["cost_usd"] * 1e6)


def _wait(pred, timeout, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


# ── helpers without a database ──────────────────────────────────────────────────────────────────────────────────

def test_key_fingerprints_are_8_hex_keyed_and_reveal_no_key():
    a, b = scale.key_fingerprint(KEY_A), scale.key_fingerprint(KEY_B)
    assert len(a) == 8 and int(a, 16) >= 0 and a != b
    assert a == scale.key_fingerprint(KEY_A.upper()) == scale.key_fingerprint(" " + KEY_A + " ")
    assert a not in KEY_A and KEY_A[:8] != a
    import hashlib
    for h in (hashlib.sha256, hashlib.blake2b, hashlib.md5):  # not a plain digest of the key either
        assert a not in h(KEY_A.encode()).hexdigest() and a not in h(bytes.fromhex(KEY_A)).hexdigest()
    # a secret that is not 64 hex (the token secret) goes through a personalised digest first
    s = scale.key_fingerprint("a dashboard secret of any length")
    assert len(s) == 8 and s != scale.key_fingerprint("another secret")
    assert scale.key_fingerprint("") is None and scale.key_fingerprint(None) is None
    fps = scale.key_fingerprints({"vault": KEY_A, "checkpoint": None, "single_use": "", "token_secret": "x" * 40,
                                  "other": KEY_B})
    assert set(fps) == {"vault", "token_secret"} and fps["vault"] == a


def test_key_mismatch_compares_with_the_oldest_live_replica_that_published():
    fa, fb = scale.key_fingerprint(KEY_A), scale.key_fingerprint(KEY_B)
    live = [{"replica": "px_new", "kind": "proxy", "key_fps": {}},  # oldest, has not published yet: skipped
            {"replica": "px_old", "kind": "proxy", "key_fps": {"vault": fa}},
            {"replica": "px_me", "kind": "proxy", "key_fps": {"vault": fb}},
            {"replica": "px_young", "kind": "proxy", "key_fps": {"vault": fb}}]
    assert scale.key_mismatch({"vault": fb}, live, "px_me") == ["vault"]
    assert scale.key_mismatch({"vault": fa}, live, "px_me") == []
    # this replica older than every replica that published: it is the reference
    assert scale.key_mismatch({"vault": fb}, live, "px_old") == []
    assert scale.key_mismatch({"vault": fb}, [], "px_me") == []
    # a key set on one side only differs; names outside KEY_NAMES are ignored
    assert scale.key_mismatch({"vault": fa, "checkpoint": fa, "x": "1"}, live, "px_me") == ["checkpoint"]
    other_kind = [{"replica": "gw", "kind": "gateway", "key_fps": {"vault": fa}}, *live[2:]]
    assert scale.key_mismatch({"vault": fb}, other_kind, "px_me") == []


def test_readiness_lists_failing_codes_in_order_and_honours_the_mismatch_switch():
    state = {"listener": True, "policy": True, "tick": True, "mismatch": []}

    def boom():
        raise RuntimeError("x")

    r = scale.Readiness(listener=lambda: state["listener"], policy=lambda: state["policy"],
                        tick=lambda: state["tick"], mismatch=lambda: state["mismatch"], env={})
    assert r.ready() and r.checks() == [] and not r.misconfigured()
    state.update(listener=False, policy=False, tick=False, mismatch=["vault"])
    assert r.checks() == ["listener_unhealthy", "policy_not_loaded", "first_tick_pending", "replica_misconfigured"]
    assert r.misconfigured()
    r.drain()
    assert r.checks()[0] == "draining" and r.draining and set(r.checks()) <= set(scale.READY_CODES)
    st = r.status()
    assert st["ready"] is False and st["key_mismatch"] == ["vault"] and st["allow_key_mismatch"] is False
    allowed = scale.Readiness(listener=lambda: True, policy=lambda: True, tick=lambda: True,
                              mismatch=lambda: ["vault"], env={"CC_ALLOW_KEY_MISMATCH": "1"})
    assert allowed.ready() and not allowed.misconfigured() and allowed.mismatch() == ["vault"]
    failing = scale.Readiness(listener=boom, policy=boom, tick=boom, mismatch=boom, env={})
    assert failing.checks() == ["listener_unhealthy", "policy_not_loaded", "first_tick_pending"]


def test_proxied_requests_are_refused_until_the_first_tick_confirms_key_agreement():
    """Task 6 carry: before the first committed tick has read the live fingerprints a replica refuses proxied
    requests 503 replica_not_ready (even with CC_ALLOW_KEY_MISMATCH: agreement is unknown), then serves, or refuses
    replica_misconfigured while its keys differ."""
    state = {"tick": False, "mismatch": []}
    for env in ({}, {"CC_ALLOW_KEY_MISMATCH": "1"}):
        r = scale.Readiness(listener=lambda: True, policy=lambda: True, tick=lambda: state["tick"],
                            mismatch=lambda: state["mismatch"], env=env)
        state.update(tick=False, mismatch=[])
        assert r.refusal() == "replica_not_ready" and r.checks() == ["first_tick_pending"]
        state["tick"] = True
        assert r.refusal() is None and r.ready()
        state["mismatch"] = ["vault"]
        assert r.refusal() == (None if env else "replica_misconfigured")

    def boom():
        raise RuntimeError("x")
    assert scale.Readiness(listener=boom, policy=boom, tick=boom, mismatch=boom, env={}).refusal() ==         "replica_not_ready"
    # the state participant confirms only on a committed tick that read the live replicas
    p = shared_sync.ReplicaStateParticipant("px_conf")
    assert p.confirmed is False
    p.prepare()
    p.rolled_back("OperationalError")
    p.committed({})
    assert p.confirmed is False  # nothing was read
    p._read = [{"replica": "px_conf", "key_fps": {}}]
    p.committed({})
    assert p.confirmed is True and p.live == [{"replica": "px_conf", "key_fps": {}}]


def test_the_proxy_answers_replica_not_ready_until_the_first_tick(monkeypatch):
    proxy = ps.load_proxy("cc_proxy_ready_tick_test")
    tick = {"ok": False}
    ready = scale.Readiness(listener=lambda: True, policy=lambda: True, tick=lambda: tick["ok"],
                            mismatch=lambda: [], env={})
    s = ps.start(proxy, monkeypatch, _writer())
    monkeypatch.setattr(proxy, "READY", ready)
    try:
        n = len(ps.Upstream.requests)
        status, body, headers = s.post(_payload(1), headers={SESSION: str(uuid.uuid4())}, full=True)
        assert status == 503 and dict(headers).get("Retry-After") == "1"
        assert json.loads(body) == Refusal("anthropic", "replica_not_ready", 503)
        status, body, _ = s.post(_payload(2), headers={SESSION: str(uuid.uuid4())}, path="/v1/chat/completions",
                                 full=True)
        assert status == 503 and json.loads(body)["error"]["code"] == "replica_not_ready"
        assert json.loads(body)["error"]["type"] == "server_error"
        assert len(ps.Upstream.requests) == n  # never forwarded
        status, raw = s.get("/__cc_ready")
        assert status == 503 and json.loads(raw)["checks"] == ["first_tick_pending"]
        tick["ok"] = True
        status, _ = s.post(_payload(3), headers={SESSION: str(uuid.uuid4())})
        assert status == 200 and len(ps.Upstream.requests) == n + 1
    finally:
        s.close()


def _writer():
    from context_compiler.trace import TraceWriter
    return TraceWriter(ps.Sink())


def test_drain_settings_and_in_flight_wait():
    assert scale.drain_s({}) == 10.0 and scale.drain_s({"CC_DRAIN_S": "2.5"}) == 2.5
    assert scale.drain_s({"CC_DRAIN_S": "x"}) == 10.0 and scale.drain_s({"CC_DRAIN_S": "-3"}) == 0.0
    assert scale.drain_s({"CC_DRAIN_S": "9999"}) == scale.DRAIN_MAX_S
    assert scale.connections_per_replica({}) == 19 and scale.connections_per_replica({"CC_PROXY_POOL_MAX": "4"}) == 13
    f = scale.InFlight()
    assert f.wait_idle(0)
    f.enter()
    f.enter()
    assert not f.wait_idle(0.05) and f.count == 2
    threading.Timer(0.2, f.leave).start()
    threading.Timer(0.3, f.leave).start()
    t0 = time.monotonic()
    assert f.wait_idle(5) and time.monotonic() - t0 < 2


class _Store:
    """A counter store that records what the tick wrote."""

    def __init__(self):
        self.levels, self.cleared = [], []

    def flush_windows(self, conn, replica, deltas):
        return 0

    def put_gauges(self, conn, replica, levels):
        self.levels.append(levels)

    def clear_gauges(self, conn, replica):
        self.cleared.append(replica)

    def window_totals(self, conn, held, since):
        return []

    def gauge_rows(self, conn, replica, held):
        return []


class _Pool:
    """A pool whose first `fail` checkouts fail; then a connection that accepts any statement."""

    def __init__(self, fail=0):
        self.fail, self.checkouts = fail, 0

    def connection(self, timeout=None):
        import contextlib

        @contextlib.contextmanager
        def cm():
            self.checkouts += 1
            if self.fail > 0:
                self.fail -= 1
                raise OSError("down")

            class Conn:
                def transaction(self):
                    return contextlib.nullcontext()

                def execute(self, *a):
                    class R:
                        def fetchone(self):
                            return (False,)
                    return R()
            yield Conn()
        return cm()


def test_counters_closing_writes_every_level_as_zero_on_the_last_tick():
    windows, gauges, st = scale.window_book(), scale.gauge_book(), _Store()
    now = time.time()
    assert gauges.enter("ws_streams", "ws_a", None, now) is None
    c = shared_sync.CountersParticipant("px_a", windows, gauges, st)
    sync = shared_sync.SharedSync(_Pool(), "px_a", [c], sweep_s=1e9)
    assert sync.tick()
    assert [lv["value"] for lv in st.levels[-1] if lv["key"] == "ws_a"] == [1] and not st.cleared
    sync.start()
    sync.stop()
    assert [lv["value"] for lv in st.levels[-1] if lv["key"] == "ws_a"] == [0] and st.cleared == ["px_a"]


def test_the_last_tick_of_a_stop_is_retried():
    st = _Store()
    pool = _Pool()
    c = shared_sync.CountersParticipant("px_a", scale.window_book(), scale.gauge_book(), st)
    sync = shared_sync.SharedSync(pool, "px_a", [c], sync_s=60, sweep_s=1e9)
    sync.start()
    assert _wait(lambda: pool.checkouts >= 1, 2)
    pool.fail = 2  # the last tick fails twice, then commits
    sync.stop(timeout=10)
    assert pool.checkouts == 1 + 3 and st.cleared == ["px_a"]


def test_quota_only_runs_the_quota_rule_without_a_run():
    g = RunawayGuard()
    t0 = 1_791_779_400.0
    q = {"workspace": "ws_a", "facts": {"workspace_requests_per_min": 3, "workspace_active_streams": 0},
         "limits": {"rpm": 3, "streams": None}, "streaming": False}
    v = g.quota_only(q, t0 + 10)
    assert v["state"] == "over" and v["retry_after"] == 50 and "its quota is 3 per minute" in v["message"]
    assert g.quota_only({**q, "facts": {**q["facts"], "workspace_requests_per_min": 2}}, t0)["state"] == "allow"
    assert g.quota_only({"workspace": ""}, t0)["state"] == "error"


# ── real replicas on a scratch database ─────────────────────────────────────────────────────────────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(port, method, path, body=None, headers=None, timeout=30):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read(), dict(r.getheaders())
    finally:
        c.close()


class Replica:
    """One proxy process (`proxy/cc_proxy.py`, shared mode) on the scratch database and the fake provider."""

    def __init__(self, dsn, upstream_port, log_dir, rid, vault_key=KEY_A, **env):
        self.rid, self.port = rid, _free_port()
        self.log = Path(log_dir) / f"{rid}.log"
        e = {**os.environ, "CC_INSTALL_MODE": "shared", "CC_PROXY_NO_DB": "0", "CC_PROXY_DSN": dsn,
             "CC_PROXY_HOST": "127.0.0.1", "CC_PROXY_PORT": str(self.port),
             "CC_UPSTREAM": f"http://127.0.0.1:{upstream_port}", "ANTHROPIC_API_KEY": PROVIDER_KEY,
             "CC_VAULT_KEY": vault_key, "CC_REPLICA_ID": rid, "CC_PROXY_PROMPT_SCORING": "0",
             "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1", **env}
        if "CC_ALLOW_KEY_MISMATCH" not in env:
            e.pop("CC_ALLOW_KEY_MISMATCH", None)
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        self._out = open(self.log, "wb")
        self.proc = subprocess.Popen([sys.executable, str(ps.DEMO / "cc_proxy.py")], env=e, stdout=self._out,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)

    def ready(self):
        try:
            status, body, _ = _http(self.port, "GET", "/__cc_ready", timeout=5)
            return status, json.loads(body)
        except OSError:
            return None, None

    def wait_up(self, timeout=90):
        ok = _wait(lambda: self.ready()[0] is not None or self.proc.poll() is not None, timeout, 0.2)
        assert ok and self.proc.poll() is None, self.tail()

    def status(self):
        _, body, _ = _http(self.port, "GET", "/__cc_status")
        return json.loads(body)

    def post(self, payload, headers, timeout=30):
        return _http(self.port, "POST", "/v1/messages", json.dumps(payload).encode(), {
            "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": ps.UA,
            **headers}, timeout=timeout)

    def term(self):
        """SIGTERM (CTRL_BREAK on Windows, where the proxy handles SIGBREAK the same way)."""
        self.proc.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)

    def tail(self, n=40):
        try:
            self._out.flush()
            return "\n".join(self.log.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        self._out.close()


@pytest.fixture
def world(tmp_path):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    up = ThreadingHTTPServer(("127.0.0.1", 0), ps.Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    for lst in (ps.Upstream.bodies, ps.Upstream.requests, ps.Upstream.next_json, ps.Upstream.next_sse,
                ps.Upstream.parsed, ps.Upstream.next_encoding, ps.Upstream.hold, ps.Upstream.held):
        lst.clear()
    ps.Upstream.usage = dict(USAGE)
    replicas = []
    with scratch_dsn("cc_ready") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True), ("fin", "viewer", True)])
            c.commit()
            wid = ws.create_workspace(c, "Finance", "", [], None, ["fin"], [], False, "alice")
            token = ws.create_token(c, wid, "fin", "t", 30, None, actor="fin")["token"]
            cs.put_budget(c, wid, "1000", 80, "block", "alice")  # $1000: charged, never refused
            c.commit()

        def start(rid, **kw):
            r = Replica(dsn, up.server_address[1], tmp_path, rid, **kw)
            replicas.append(r)
            return r

        try:
            yield {"dsn": dsn, "ws": wid, "headers": {"x-api-key": token}, "start": start, "up": ps.Upstream}
        finally:
            for r in replicas:
                r.stop()
            up.shutdown()
            ps.Upstream.usage = None


def _payload(i, stream=False):
    return {"model": OPUS, "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": f"request {i} {uuid.uuid4().hex[:8]}"}]}


def _upstream_posts(up):
    return sum(1 for m, p, _ in list(up.requests) if m == "POST")


@requires_postgres
def test_a_replica_with_another_vault_key_is_not_ready_and_refuses_while_the_first_serves(world):
    a = world["start"]("px_ready_a", vault_key=KEY_A)
    a.wait_up()
    assert _wait(lambda: a.ready() == (200, {"ready": True, "checks": []}), 20), (a.ready(), a.tail())
    b = world["start"]("px_ready_b", vault_key=KEY_B)
    b.wait_up()
    assert b.ready() == (503, {"ready": False, "checks": ["replica_misconfigured"]}), b.tail()
    hdr = {**world["headers"], SESSION: str(uuid.uuid4())}
    status, body, h = b.post(_payload(1), hdr)
    assert status == 503 and h.get("Retry-After") == "5"
    assert json.loads(body) == Refusal("anthropic", "replica_misconfigured", 503)
    assert _upstream_posts(world["up"]) == 0  # never forwarded
    status, _, _ = a.post(_payload(2), hdr)
    assert status == 200 and _upstream_posts(world["up"]) == 1
    assert a.ready()[0] == 200  # the first replica is unaffected
    st = b.status()["readiness"]
    assert st["key_mismatch"] == ["vault"] and st["ready"] is False
    assert st["key_fps"]["vault"] == scale.key_fingerprint(KEY_B)
    # what the replicas published: 8-hex fingerprints, never key material
    import psycopg
    with psycopg.connect(world["dsn"]) as c:
        rows = dict(c.execute("SELECT replica_id, key_fps::text FROM cc_dataplane_replica_state").fetchall())
    assert set(rows) >= {"px_ready_a", "px_ready_b"}
    for raw in rows.values():
        assert KEY_A not in raw and KEY_B not in raw and KEY_A[:8] not in raw and KEY_B[:8] not in raw
        assert all(len(v) == 8 for v in json.loads(raw).values())
    # a rotation drill: the same key difference, allowed
    c3 = world["start"]("px_ready_c", vault_key=KEY_B, CC_ALLOW_KEY_MISMATCH="1")
    c3.wait_up()
    assert _wait(lambda: c3.ready()[0] == 200, 20), (c3.ready(), c3.tail())
    assert c3.post(_payload(3), hdr)[0] == 200
    assert c3.status()["readiness"]["allow_key_mismatch"] is True


@requires_postgres
def test_drain_under_load_loses_no_request_and_no_budget_micro(world):
    cost = _price(OPUS, USAGE)
    a = world["start"]("px_drain_a", CC_DRAIN_S="3")
    a.wait_up()
    assert _wait(lambda: a.ready()[0] == 200, 20), a.tail()
    b = world["start"]("px_drain_b", CC_DRAIN_S="3")
    b.wait_up()
    assert _wait(lambda: b.ready()[0] == 200, 20), b.tail()
    up = world["up"]
    results, lock, stop = [], threading.Lock(), threading.Event()
    ready = {a.port: True, b.port: True}

    def balancer():  # what a load balancer does: probe readiness, route to ready replicas only
        while not stop.is_set():
            for r in (a, b):
                ready[r.port] = r.ready()[0] == 200 if r.proc.poll() is None else False
            time.sleep(0.1)

    def client(k):
        i = 0
        while not stop.is_set():
            ports = [p for p, ok in ready.items() if ok] or [b.port]
            port = ports[(i + k) % len(ports)]
            i += 1
            r = a if port == a.port else b
            try:
                status = r.post(_payload(f"{k}-{i}"), {**world["headers"], SESSION: str(uuid.uuid4())})[0]
            except OSError as e:
                status = type(e).__name__
            with lock:
                results.append((port, status))
            time.sleep(0.05)

    threads = [threading.Thread(target=balancer, daemon=True)] + [
        threading.Thread(target=client, args=(k,), daemon=True) for k in range(3)]
    for t in threads:
        t.start()
    time.sleep(2)
    # a streamed reply in flight on A when it is told to stop: held open past the drain window, then finished
    gate = threading.Event()
    up.hold.append(gate)
    held = []

    def streamer():
        held.append(a.post(_payload("held", stream=True), {**world["headers"], SESSION: str(uuid.uuid4())},
                           timeout=60))
    st = threading.Thread(target=streamer, daemon=True)
    st.start()
    assert _wait(lambda: len(up.held) == 1, 10)
    t_term = time.monotonic()
    a.term()
    # not ready at once, still serving during CC_DRAIN_S
    assert _wait(lambda: a.ready() == (503, {"ready": False, "checks": ["draining"]}), 1.5), a.tail()
    assert a.post(_payload("during-drain"), {**world["headers"], SESSION: str(uuid.uuid4())})[0] == 200
    time.sleep(4)
    gate.set()  # the held stream finishes after the listener has closed (in-flight wait)
    assert a.proc.wait(45) == 0, a.tail()
    took = time.monotonic() - t_term
    assert 3 <= took < 3 + 30 + 15, took
    time.sleep(1)
    stop.set()
    for t in threads:
        t.join(40)
    st.join(10)
    assert held and held[0][0] == 200 and b"message_stop" in held[0][1]
    assert results and all(s == 200 for _, s in results), [r for r in results if r[1] != 200][:5]
    sent = len(results) + 2  # the clients' requests, the held stream and the one sent during the drain
    assert _upstream_posts(up) == sent
    # every request charged exactly once: the drained replica's final tick and the other replica's ticks
    import psycopg

    def ledger():
        with psycopg.connect(world["dsn"]) as c:
            return c.execute("SELECT COALESCE(SUM(usd_micros), 0)::bigint, COALESCE(SUM(requests), 0)::bigint "
                             "FROM cc_budget_ledger WHERE workspace_id = %s", (world["ws"],)).fetchone()
    assert _wait(lambda: tuple(ledger()) == (sent * cost, sent), 5), (ledger(), sent, cost)
    with psycopg.connect(world["dsn"]) as c:
        left = c.execute("SELECT COUNT(*) FROM cc_counter_gauges WHERE replica_id = 'px_drain_a'").fetchone()[0]
    assert left == 0  # its levels went to 0 on its last tick
    assert "Draining" in a.tail(200)
