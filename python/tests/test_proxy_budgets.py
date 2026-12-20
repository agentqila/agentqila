"""Slice 4 proxy (spec 6): workspace budgets are checked right after the tool filter and before anything else works on
the request, every reply's usage is charged, and a refusal answers in the client's own shape. Within budget and for
every warning the bytes equal slice 2's; count_tokens is never refused or charged; local mode builds nothing. Two
proxy modules with their own BudgetSync on one database are two replicas. Database tests run on scratch Postgres
databases (never ccdb)."""
from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import budget_sync, budgets, identity, spend, tool_access
from context_compiler import catalog_store as store
from context_compiler import cost_store as cs
from context_compiler import workspace_store as ws
from context_compiler.llm_usage import usage_row
from context_compiler.runs import SESSION_HEADERS
from context_compiler.trace import TraceWriter

USERS = [("alice", "admin", True), ("fin", "viewer", True), ("sup", "viewer", True)]
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
OPUS = "claude-opus-5-5"
USAGE = {"input_tokens": 20000, "output_tokens": 1000}  # $0.10 at the Opus price
MARK = "contentmark8841"  # in every prompt: must never reach a budget record or log line
SESSION = SESSION_HEADERS[0]
BASELINE_COMMIT = "9264400"  # proxy/cc_proxy.py before the budget step
BEARER = {"Authorization": "Bearer sk-ant-oat01-subscription"}
_N = [0]


def _price(model, usage):
    """The Rust price (cc_rules::spend, the dashboard's) of one usage row, in micro-dollars."""
    row = usage_row(model, usage)
    group = {"key": "x", "model": model, "miss": False, "requests": 1, "billed": 1, "approx": 0,
             **{k: int(row.get(k, 0)) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                                                "cache_write_1h_tokens", "output_tokens")}}
    return round(spend.price([group])["x"]["cost_usd"] * 1e6)


COST = _price(OPUS, USAGE)


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_budgets_test")


@pytest.fixture(scope="module")
def proxy_b():
    return ps.load_proxy("cc_proxy_budgets_test_b")


# ── requests ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _anth(stream=False, text=None):
    _N[0] += 1
    return {"model": OPUS, "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": text or f"{MARK} request {_N[0]}"}]}


def _oai(stream=False):
    _N[0] += 1
    body = {"model": "gpt-5", "messages": [{"role": "user", "content": f"{MARK} request {_N[0]}"}]}
    if stream:
        body["stream"] = True
    return body


def _post(s, who, env, family="anthropic", stream=False, path=None, payload=None):
    payload = payload or (_oai(stream) if family == "openai" else _anth(stream))
    path = path or ("/v1/chat/completions" if family == "openai" else "/v1/messages")
    return s.post(payload, headers={**env["headers"][who], SESSION: str(uuid.uuid4())}, path=path, full=True)


def _steps(sink, component="budget"):
    return [{**r, "detail": json.loads(r["detail"]) if r.get("detail") else {}}
            for r in sink.rows if r["component"] == component]


def _wait(pred, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _fresh(sync, after=None, timeout=5.0):
    """A sync that started after `after` completed (it read every write made before `after`)."""
    after = time.time() if after is None else after
    assert _wait(lambda: sync.synced_at is not None and sync.synced_at >= after, timeout), "sync not fresh"


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn):
    """Finance (member fin) and Support (member sup), each with a token; unattributed requests flagged
    (charged to ws_default)."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        wf = ws.create_workspace(c, "Finance", "", [], None, ["fin"], [], False, "alice")
        wsup = ws.create_workspace(c, "Support", "", [], None, ["sup"], [], False, "alice")
        ws.put_settings(c, {"unattributed_requests": "flag", "allow_client_provider_keys": False}, "alice")
        tf = ws.create_token(c, wf, "fin", "t", 30, None, actor="fin")["token"]
        ts = ws.create_token(c, wsup, "sup", "t", 30, None, actor="sup")["token"]
        return {"fin": wf, "sup": wsup, "headers": {"fin": {"x-api-key": tf}, "sup": {"x-api-key": ts},
                                                    "unattributed": BEARER}}
    return _write(dsn, build)


def _budget(dsn, wid, limit, enforce="block", warn_pct=80):
    _write(dsn, lambda c: cs.put_budget(c, wid, limit, warn_pct, enforce, "alice"))


def _fail_mode(dsn, mode):
    _write(dsn, lambda c: cs.put_settings(c, mode, "alice"))


def _reset(dsn):
    def go(c):
        for t in ("cc_workspace_budgets", "cc_budget_ledger", "cc_budget_events"):
            c.execute(f"DELETE FROM {t}")
        c.execute("UPDATE cc_cost_settings SET cost_rules_fail = 'open'")
    _write(dsn, go)


class DownablePool:
    """The budget counters' database: checkouts fail like an unreachable server while `down` is set."""

    def __init__(self, pool):
        self._pool, self.down, self.conninfo = pool, False, pool.conninfo

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        with self._pool.connection(timeout=timeout) as conn:
            yield conn


class Clock:
    """Wall time plus an offset a test moves forward (the book's staleness without waiting)."""

    def __init__(self):
        self.off = 0.0

    def __call__(self):
        return time.time() + self.off


class BrokenCore:
    """A budget binding whose check fails like an engine error; everything else is the real one."""

    def __init__(self, core):
        self._core = core

    def check(self, *a):
        raise RuntimeError("engine_error")

    def __getattr__(self, name):
        return getattr(self._core, name)


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    from psycopg_pool import ConnectionPool
    with scratch_dsn("cc_pxbg") as dsn:
        info = _world(dsn)
        pool = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
        r = identity.WorkspaceTokenResolver(pool, mode="shared", dsn=dsn)
        assert r.listener.wait_healthy(10)
        ident = identity.Identifier([r], pool)
        ta = tool_access.ToolAccess(pool, r.listener, mode="shared")
        try:
            yield {"dsn": dsn, "pool": pool, "ident": ident, "ta": ta, **info}
        finally:
            ta.close()
            ident.close()
            pool.close()


@contextlib.contextmanager
def _sync(db, clock=None, start=True):
    """One replica's BudgetSync on its own pool (a DownablePool), started (or driven by hand)."""
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(db["dsn"], min_size=1, max_size=2, open=True)
    down = DownablePool(pool)
    kw = {"clock": clock} if clock is not None else {}
    sync = budget_sync.BudgetSync(down, "px_" + uuid.uuid4().hex[:12], **kw)
    sync.down = down
    if start:
        sync.start()
    try:
        yield sync
    finally:
        sync.stop()
        pool.close()


def _session(proxy, monkeypatch, db, sync, sink=None, pg=None, writer=None, clear=True):
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    sink = sink if sink is not None else ps.Sink()
    pg = pg if pg is not None else ps.FakePg()
    s = ps.start(proxy, monkeypatch, writer or TraceWriter(sink), pg=pg, identity=db["ident"], tool_access=db["ta"],
                 budgets=sync, clear=clear)
    s.sink, s.pg = sink, pg
    return s


@pytest.fixture
def env(proxy, db, monkeypatch):
    """A shared-mode proxy over the module database with a started BudgetSync (fresh book, no budgets)."""
    _reset(db["dsn"])
    with _sync(db) as sync:
        _fresh(sync)
        s = _session(proxy, monkeypatch, db, sync)
        try:
            yield s, sync, db
        finally:
            s.close()


def _period():
    p = budgets.period_of(time.time())
    return p["key"], time.strftime("%Y-%m-%d", time.gmtime(p["end_s"]))


def _exhausted_message(name, spent, limit):
    key, reset = _period()
    return (f'AgentQila: budget_exhausted — workspace "{name}" has spent ${spent / 1e6:.2f} of its '
            f"${limit / 1e6:.2f} budget for {key}; it resets {reset} 00:00 UTC. An org admin can raise it in "
            f"Account › Cost.")


# ── local mode ───────────────────────────────────────────────────────────────────────────────────────────────────

def _load_from(path: Path, name: str):
    import importlib.util
    import os
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _local_traffic(mod, monkeypatch):
    sink = ps.Sink()
    s = ps.start(mod, monkeypatch, TraceWriter(sink))
    monkeypatch.setattr(mod, "INSTALL_MODE", "local")
    monkeypatch.setattr(mod, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(mod, "run_identity", mod.RunIdentity())
    try:
        ps.Upstream.usage = USAGE
        replies = []
        cases = [("/v1/messages", _anth(text="local one")), ("/v1/messages", _anth(stream=True, text="local two")),
                 ("/v1/messages/count_tokens", _anth(text="local three")),
                 ("/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "local"}]})]
        for i, (path, payload) in enumerate(cases):
            status, body = s.post(payload, path=path, headers={SESSION: f"3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c0{i}"})
            assert status == 200
            replies.append(body)
        assert s.settle(len(cases))
        return list(ps.Upstream.bodies), replies, sink
    finally:
        s.close()
        monkeypatch.undo()


def test_local_mode_has_no_book_and_is_byte_identical(proxy, monkeypatch, tmp_path):
    assert proxy.BUDGETS is None  # built only by main(), in shared mode with a database
    assert proxy._start_budgets(object(), "local", object()) is None
    assert proxy._start_budgets(None, "shared", None) is None
    assert proxy._start_budgets(object(), "shared", None) is None
    assert not [t for t in threading.enumerate() if t.name == "cc-budget-sync"]
    sent, replies, sink = _local_traffic(proxy, monkeypatch)
    assert not _steps(sink)  # no budget step in local mode
    assert not [t for t in threading.enumerate() if t.name == "cc-budget-sync"]
    try:
        old_src = subprocess.run(["git", "show", f"{BASELINE_COMMIT}:demo/cc_proxy.py"], cwd=ps.DEMO, check=True,
                                 capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the baseline proxy is not available from git")
    (tmp_path / "proxy").mkdir()
    old_path = tmp_path / "proxy" / "cc_proxy.py"
    old_path.write_text(old_src)
    old = _load_from(old_path, "cc_proxy_baseline_budgets")
    assert not hasattr(old, "BUDGETS")
    old_sent, old_replies, _ = _local_traffic(old, monkeypatch)
    sent = [ps.modulo_stream_usage(b) for b in sent]  # the one accepted delta: the stream-usage ask (2a09f376)
    # the other accepted delta: the compiler's trailing newline on the OpenAI user string (ledger concern 1)
    sent = [ps.modulo_compiler_newline(b) if b'"gpt-5"' in b else b for b in sent]
    # and the Anthropic body's whitespace (as test_proxy_gateway_outbound): the baseline re-serialised it compactly,
    # the current proxy forwards the client's bytes; proved client-serialised, then compared compact
    assert all(ps.is_client_serialisation(b) for b in sent if b'"claude' in b)
    assert [ps.modulo_json_whitespace(b) for b in old_sent] == [ps.modulo_json_whitespace(b) for b in sent]
    assert old_replies == replies


# ── what the client sees ─────────────────────────────────────────────────────────────────────────────────────────

def _same_as_slice2(proxy, monkeypatch, s, db, who, family, stream, sync):
    """One request with the budget step and the same request without it (slice 2): the same bytes upstream and to
    the client."""
    payload = _oai(stream) if family == "openai" else _anth(stream)
    path = "/v1/chat/completions" if family == "openai" else "/v1/messages"
    out = []
    for budgets_on in (sync, None):
        monkeypatch.setattr(proxy, "BUDGETS", budgets_on)
        status, body, headers = s.post(json.loads(json.dumps(payload)), path=path, full=True,
                                       headers={**db["headers"][who], SESSION: str(uuid.uuid4())})
        out.append((status, body, ps.Upstream.bodies[-1], headers.get("x-should-retry")))
    monkeypatch.setattr(proxy, "BUDGETS", sync)
    assert out[0][0] == 200, out[0][1]
    assert out[0] == out[1], (who, family, stream)


def test_within_budget_is_byte_identical(proxy, env, monkeypatch):
    s, sync, db = env
    _budget(db["dsn"], db["fin"], "100.00", "block")
    _budget(db["dsn"], db["sup"], "100.00", "warn")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    n = len(s.handled)
    for who in ("fin", "sup", "unattributed"):
        for family, stream in (("anthropic", False), ("anthropic", True), ("openai", False)):
            _same_as_slice2(proxy, monkeypatch, s, db, who, family, stream, sync)
    assert s.settle(n + 18)
    steps = _steps(s.sink)
    assert len(steps) == 9 and {r["action"] for r in steps} == {"passed"}
    assert {r["detail"]["reason"] for r in steps} == {"within", "no_budget"}  # ws_default has no budget
    assert not [e for e in s.pg.guard_events if e["kind"] == "budget"]


def test_warning_once_per_replica_per_period(proxy, env, monkeypatch, db):
    s, sync, _ = env
    _budget(db["dsn"], db["sup"], "2.00", "warn", 80)
    _fresh(sync)
    ps.Upstream.usage = {"input_tokens": 40000, "output_tokens": 2000}  # $0.20
    for _ in range(8):  # $1.60 = 80%
        assert _post(s, "sup", db)[0] == 200
    # warned: the same bytes as slice 2, one event for this replica and period
    _same_as_slice2(proxy, monkeypatch, s, db, "sup", "anthropic", False, sync)
    assert s.settle(10)
    events = [e for e in s.pg.guard_events if e["kind"] == "budget"]
    assert len(events) == 1 and events[0]["action"] == "warn"
    assert events[0]["message"].startswith('AgentQila: budget_warning — workspace "Support" has spent $1.60')
    assert [r["action"] for r in _steps(s.sink)][-1] == "warned"
    assert sync.status()["outcomes"].get("warned") == 1
    # a second replica (its own book) reports once more for itself, once. It only sees this replica's spend once
    # that is flushed: wait for a sync of this replica that took every charge so far (else the second replica could
    # read the ledger first, stay under 80% and never warn: the old flake)
    _fresh(sync)
    with _sync(db) as sync_b:
        _fresh(sync_b)
        monkeypatch.setattr(proxy, "BUDGETS", sync_b)
        assert _post(s, "sup", db)[0] == 200  # $1.80: warned
        assert _post(s, "fin", db)[0] == 200
        monkeypatch.setattr(proxy, "BUDGETS", sync)
        assert s.settle(12)
        events = [e for e in s.pg.guard_events if e["kind"] == "budget"]
        assert len(events) == 2 and {e["action"] for e in events} == {"warn"}
        assert sync_b.status()["outcomes"] == {"warned": 1}


def test_block_shapes_anthropic_and_openai_streamed_and_not(env):
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200  # $0.10: the limit
    sent = len(ps.Upstream.requests)
    msg = _exhausted_message("Support", COST, 100_000)
    for family in ("anthropic", "openai"):
        for stream in (False, True):
            status, body, headers = _post(s, "sup", db, family=family, stream=stream)
            assert status == 400, body
            assert headers.get("x-should-retry") == "false"
            if family == "anthropic":
                got = json.loads(body)
                assert got["error"].pop("request_id") and got["error"].pop("code") == "budget_exhausted"
                assert got == {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
            else:
                got = json.loads(body)
                assert got["error"].pop("request_id")
                assert got == {"error": {"message": msg, "type": "invalid_request_error", "code": "budget_exhausted"}}
    assert len(ps.Upstream.requests) == sent  # nothing forwarded
    assert s.settle(5)
    steps = _steps(s.sink)
    assert [r["action"] for r in steps] == ["passed", "blocked", "blocked", "blocked", "blocked"]
    d = steps[-1]["detail"]
    assert d["reason"] == "budget_exhausted" and d["workspace"] == db["sup"] and d["limit_usd"] == 0.1
    events = [e for e in s.pg.guard_events if e["kind"] == "budget"]
    assert len(events) == 1 and events[0]["action"] == "block" and events[0]["message"] == msg
    assert sync.status()["outcomes"] == {"blocked": 4}


def test_a_budget_refusal_belongs_to_its_run(env):
    """A messages request refused before compression (the budget here; the tool filter alike) is linked to the run
    it was resolved to, as a guard or moderation refusal is: its trace rows name the run and the run is attributed to
    the workspace (C3 R3 embedded SDK Task 12: an embedded refusal is a run too)."""
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200
    assert _post(s, "sup", db)[0] == 400
    assert s.settle(2)
    refused = [r for r in s.sink.rows if r["component"] == "budget" and r["action"] == "blocked"]
    assert len(refused) == 1
    rows = [r for r in s.sink.rows if r["request_id"] == refused[0]["request_id"]]
    assert rows and all(r["run_id"] for r in rows), rows
    attributed = {str(w["run_id"]): w["workspace"] for w in s.sink.run_workspaces}
    assert attributed.get(str(refused[0]["run_id"])) == db["sup"], attributed


def test_count_tokens_is_never_refused_or_charged(env):
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _budget(db["dsn"], db["fin"], "100.00", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200
    assert _post(s, "sup", db)[0] == 400
    before = {w: sync.check(db[w])["spent_micros"] for w in ("sup", "fin")}
    for who in ("sup", "fin"):
        for _ in range(3):
            status, body, _ = _post(s, who, db, path="/v1/messages/count_tokens")
            assert status == 200, body  # forwarded, though Support is exhausted
    assert s.settle(8)
    assert {w: sync.check(db[w])["spent_micros"] for w in ("sup", "fin")} == before
    steps = _steps(s.sink)
    assert [r["action"] for r in steps][-6:] == ["skipped"] * 6
    assert sync.status()["outcomes"] == {"blocked": 1}


def test_only_count_tokens_itself_skips_the_budget(env):
    # The exemption is judged on the normalised path: a path an upstream routes elsewhere (dot segments, encoding,
    # batches, other case or slashes) is budgeted; spellings of count_tokens itself are not.
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200
    sent = len(ps.Upstream.requests)
    for path in ("/v1/messages/count_tokens/..", "/v1/messages/count_tokens/%2e%2e", "/v1/messages/batches",
                 "/v1/messages/count_tokens/../", "/v1/messages/x/../", "//v1//messages/", "/V1/Messages",
                 "/v1/messages%2Fcount_tokens%2F..", "/v1/messages?/count_tokens", "/v1/chat/completions/"):
        status, body, _ = _post(s, "sup", db, path=path)
        assert status == 400 and b"budget_exhausted" in body, path
    assert len(ps.Upstream.requests) == sent  # nothing forwarded
    spent = sync.check(db["sup"])["spent_micros"]
    for path in ("/v1/messages/count_tokens/", "/v1/messages/count_tokens?beta=true", "/v1/messages/COUNT_TOKENS",
                 "/v1/messages/count%5Ftokens", "/v1/messages//count_tokens"):
        assert _post(s, "sup", db, path=path)[0] == 200, path
    assert len(ps.Upstream.requests) == sent + 5
    assert s.settle(16)
    assert sync.check(db["sup"])["spent_micros"] == spent  # never charged


def test_interrupted_stream_charges_what_was_streamed_once(proxy, env):
    # A stream that breaks after message_start is billed by the provider for its input: the budget is charged the
    # usage seen so far, once (a later finish or a second interrupt charges nothing more).
    s, sync, db = env
    before = sync.check(db["fin"])["spent_micros"]
    raw = ps.sse_with(USAGE)
    head = raw[:raw.index(b"event: content_block_delta")]
    obs = proxy.StreamObserver(t0=time.monotonic(), usage_meta={"budget_workspace": db["fin"], "model": OPUS})
    obs.feed(head)
    obs.interrupted()
    obs.interrupted()
    obs.finish()
    partial = _price(OPUS, {"input_tokens": USAGE["input_tokens"], "output_tokens": 1})
    assert partial > 0
    assert sync.check(db["fin"])["spent_micros"] == before + partial


def test_charge_equals_rust_price_of_the_usage(env):
    s, sync, db = env
    _budget(db["dsn"], db["fin"], "1000.00", "warn")
    _fresh(sync)
    cases = [
        ("anthropic", False, {"input_tokens": 1234, "cache_read_input_tokens": 50000,
                              "cache_creation_input_tokens": 7000, "output_tokens": 321}),
        ("anthropic", True, {"input_tokens": 999, "cache_read_input_tokens": 12345, "output_tokens": 777}),
        ("anthropic", False, {"input_tokens": 10, "cache_creation_input_tokens": 3000, "output_tokens": 5,
                              "cache_creation": {"ephemeral_1h_input_tokens": 3000}}),
    ]
    spent = sync.check(db["fin"])["spent_micros"]
    for i, (family, stream, usage) in enumerate(cases):
        ps.Upstream.usage = usage
        assert _post(s, "fin", db, family=family, stream=stream)[0] == 200
        assert s.settle(i + 1)
        expected = _price(OPUS, usage)
        assert _wait(lambda: sync.check(db["fin"])["spent_micros"] == spent + expected), (usage, expected)
        spent += expected
    # OpenAI shape and model
    ps.Upstream.next_json.append({"id": "c", "object": "chat.completion", "model": "gpt-5", "choices": [{
        "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 4000, "completion_tokens": 600, "total_tokens": 4600,
                  "prompt_tokens_details": {"cached_tokens": 1000}}})
    assert _post(s, "fin", db, family="openai", payload={**_oai(), "model": "gpt-4.1"})[0] == 200
    assert s.settle(len(cases) + 1)
    expected = _price("gpt-4.1", {"prompt_tokens": 4000, "completion_tokens": 600, "total_tokens": 4600,
                                "prompt_tokens_details": {"cached_tokens": 1000}})
    assert expected > 0
    assert _wait(lambda: sync.check(db["fin"])["spent_micros"] == spent + expected)


OAI_USAGE = {"prompt_tokens": 3000, "completion_tokens": 400, "total_tokens": 3400,
             "prompt_tokens_details": {"cached_tokens": 500}}


def _oai_sse(with_usage):
    """An OpenAI chat-completions stream: a text chunk, the finish chunk, the usage-only chunk (when the request
    asked for usage, as OpenAI does) and [DONE]."""
    base = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4.1"}
    text = {"role": "assistant", "content": "ok"}
    chunks = [dict(base, choices=[{"index": 0, "delta": text, "finish_reason": None}]),
              dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])]
    if with_usage:
        chunks.append(dict(base, choices=[], usage=OAI_USAGE))
    return ("".join("data: %s\n\n" % json.dumps(c) for c in chunks) + "data: [DONE]\n\n").encode()


@pytest.mark.parametrize("client_asks", [False, True])
def test_an_openai_stream_is_charged_whether_or_not_the_client_asked_for_usage(env, client_asks):
    """The proxy asks the provider for a stream's usage (stream_options.include_usage) when the client did not, so
    the stream is charged; the usage-only chunk reaches the client only when the client asked for it."""
    s, sync, db = env
    _budget(db["dsn"], db["fin"], "1000.00", "warn")
    _fresh(sync)
    spent = sync.check(db["fin"])["spent_micros"]
    payload = {**_oai(stream=True), "model": "gpt-4.1"}
    if client_asks:
        payload["stream_options"] = {"include_usage": True}
    ps.Upstream.next_sse.append(_oai_sse(with_usage=True))
    status, body, _ = _post(s, "fin", db, family="openai", payload=payload)
    assert status == 200 and s.settle(1)
    sent = ps.Upstream.parsed[-1]
    assert sent["stream_options"] == {"include_usage": True}
    others = {k: v for k, v in payload.items() if k not in ("stream_options", "messages")}
    assert {k: v for k, v in sent.items() if k not in ("stream_options", "messages")} == others
    # the compiler's trailing newline on the user string is the accepted delta (ledger concern 1)
    assert [(m["role"], m["content"].removesuffix("\n")) for m in sent["messages"]] == \
        [(m["role"], m["content"]) for m in payload["messages"]]
    assert (b'"usage"' in body) is client_asks
    assert body.endswith(b"data: [DONE]\n\n") and b'"content": "ok"' in body
    if not client_asks:
        assert body == _oai_sse(with_usage=False)  # the bytes the client saw before the proxy asked for usage
    expected = _price("gpt-4.1", OAI_USAGE)
    assert expected > 0
    assert _wait(lambda: sync.check(db["fin"])["spent_micros"] == spent + expected)


def test_a_local_mode_openai_stream_asks_for_usage_and_is_recorded(proxy, monkeypatch):
    """Local mode too: the stream's usage is asked for and recorded (a usage row), the client's bytes unchanged."""
    pg = ps.FakePg()
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), pg=pg)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        ps.Upstream.next_sse.append(_oai_sse(with_usage=True))
        payload = {**_oai(stream=True), "model": "gpt-4.1"}
        status, body = s.post(payload, path="/v1/chat/completions", headers={SESSION: str(uuid.uuid4())})
        assert status == 200 and s.settle(1)
        assert ps.Upstream.parsed[-1]["stream_options"] == {"include_usage": True}
        assert body == _oai_sse(with_usage=False)
        assert _wait(lambda: pg.usage)
        row = pg.usage[-1]
        assert (row["model"], row["output_tokens"]) == ("gpt-4.1", OAI_USAGE["completion_tokens"]), row
    finally:
        s.close()


def test_stream_in_flight_completes_and_is_charged(env):
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.30", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    gate = threading.Event()
    ps.Upstream.hold.append(gate)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=_post(s, "sup", db, stream=True)))
    t.start()
    try:
        assert _wait(lambda: ps.Upstream.held, 10)  # the stream is open, its reply half sent
        for _ in range(3):  # $0.30 while the stream is in flight
            assert _post(s, "sup", db)[0] == 200
        status, body, _ = _post(s, "sup", db)
        assert status == 400 and b"budget_exhausted" in body
    finally:
        gate.set()
        t.join(30)
    status, body, _ = out["r"]
    assert status == 200 and b"message_stop" in body and b"Done." in body  # completed normally
    assert s.settle(5)
    assert _wait(lambda: sync.check(db["sup"])["spent_micros"] == 4 * COST)  # and charged


# ── two replicas ─────────────────────────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _two(proxy, proxy_b, db, monkeypatch):
    _reset(db["dsn"])
    with _sync(db) as a, _sync(db) as b:
        _fresh(a), _fresh(b)
        sa = _session(proxy, monkeypatch, db, a)
        sb = _session(proxy_b, monkeypatch, db, b, clear=False)
        try:
            yield (sa, a), (sb, b)
        finally:
            sa.close()
            sb.close()


def test_exhaustion_two_replicas(proxy, proxy_b, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with _two(proxy, proxy_b, db, monkeypatch) as ((sa, a), (sb, b)):
        _budget(db["dsn"], db["sup"], "1.00", "block")
        _budget(db["dsn"], db["fin"], "100.00", "block")
        _fresh(a), _fresh(b)
        ps.Upstream.usage = USAGE
        others = []
        for _ in range(10):  # $1.00 on replica A
            assert _post(sa, "sup", db)[0] == 200
        reached = time.monotonic()
        assert _post(sa, "sup", db)[0] == 400  # A refuses at once (its own delta)
        took = None
        while time.monotonic() - reached < 5:
            for s in (sa, sb):
                others.append(_post(s, "fin", db)[0])
                others.append(_post(s, "unattributed", db)[0])
            if _post(sb, "sup", db)[0] == 400:
                took = time.monotonic() - reached
                break
            time.sleep(0.05)
        assert took is not None and took <= 2.0, took
        assert _post(sa, "sup", db)[0] == 400 and _post(sb, "sup", db)[0] == 400
        for s in (sa, sb):
            others.append(_post(s, "fin", db)[0])
        assert others and set(others) == {200}  # other workspaces: 0 refusals


def test_overshoot_within_the_bound(proxy, proxy_b, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    threads_per_replica, limit = 3, 2_000_000
    with _two(proxy, proxy_b, db, monkeypatch) as ((sa, a), (sb, b)):
        _budget(db["dsn"], db["sup"], "2.00", "block")
        _fresh(a), _fresh(b)
        ps.Upstream.usage = USAGE
        admitted, lock, errors = [], threading.Lock(), []

        def run(s):
            for _ in range(2000):
                status = _post(s, "sup", db)[0]
                if status == 400:
                    return
                if status != 200:
                    errors.append(status)
                    return
                with lock:
                    admitted.append(time.monotonic())
                time.sleep(0.02)

        workers = [threading.Thread(target=run, args=(s,)) for s in (sa, sb) for _ in range(threads_per_replica)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
        assert not errors and not any(w.is_alive() for w in workers)
        assert sa.settle(0) and sb.settle(0)
        a.sync_once(), b.sync_once()
        import psycopg
        with psycopg.connect(db["dsn"]) as c:
            ledger = cs.ledger_totals(c, _period()[0])[db["sup"]]["micros"]
    charged = len(admitted) * COST
    assert ledger == charged  # every admitted request charged once, nothing lost
    assert charged >= limit
    rate = len(admitted) / max(admitted[-1] - admitted[0], 1e-3)  # the workspace's requests per second
    in_flight = 2 * threads_per_replica * COST
    bound = in_flight + rate * 2.0 * COST
    assert charged - limit <= bound, (charged, limit, bound)


def test_budget_change_applies_on_both_replicas(proxy, proxy_b, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with _two(proxy, proxy_b, db, monkeypatch) as ((sa, a), (sb, b)):
        sup, dsn = db["sup"], db["dsn"]
        _budget(dsn, sup, "10.00", "block")
        for _ in range(5):
            assert a.charge(sup, OPUS, USAGE)["ok"]  # $0.50 on A
        assert _wait(lambda: a.check(sup)["spent_micros"] == b.check(sup)["spent_micros"] == 5 * COST, 5)
        changes = [
            (lambda: _budget(dsn, sup, "0.40", "block"), "budget_exhausted"),
            (lambda: _budget(dsn, sup, "10.00", "block"), "within"),
            (lambda: _budget(dsn, sup, "0.40", "warn"), "budget_exceeded"),
            (lambda: _budget(dsn, sup, "0.60", "warn", 80), "budget_warning"),
            (lambda: _write(dsn, lambda c: cs.delete_budget(c, sup, "alice")), "no_budget"),
        ] * 4
        took = []
        for change, reason in changes:
            change()
            t0 = time.monotonic()
            seen = {}
            while time.monotonic() - t0 < 5 and len(seen) < 2:
                for name, sync in (("a", a), ("b", b)):
                    if name not in seen and sync.check(sup)["reason"] == reason:
                        seen[name] = time.monotonic() - t0
                time.sleep(0.01)
            assert len(seen) == 2, (reason, seen)
            took.append(max(seen.values()))
        took.sort()
        p95 = took[int(0.95 * len(took)) - 1]
        assert len(took) == 20 and p95 <= 2.0, took
        # and the proxies act on it: block on both
        _budget(dsn, sup, "0.40", "block")
        _fresh(a), _fresh(b)
        assert _post(sa, "sup", db)[0] == 400 and _post(sb, "sup", db)[0] == 400


# ── fail mode and known exhaustion ───────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _manual(proxy, db, monkeypatch):
    """A proxy whose BudgetSync is driven by hand (`sync_once`) on a clock the test moves forward."""
    _reset(db["dsn"])
    clock = Clock()
    with _sync(db, clock=clock, start=False) as sync:
        s = _session(proxy, monkeypatch, db, sync)
        try:
            yield s, sync, clock
        finally:
            s.close()


def _stale(sync, clock):
    sync.down.down = True
    clock.off += 6.0  # past STALE_S = 5
    assert sync.sync_once() is False


def _recover(sync):
    sync.down.down = False
    assert sync.sync_once() is True


def test_fail_open_default_and_closed_switch(proxy, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with _manual(proxy, db, monkeypatch) as (s, sync, clock):
        _budget(db["dsn"], db["fin"], "100.00", "block")
        assert sync.sync_once() and sync.status()["synced_age_s"] is not None
        ps.Upstream.usage = USAGE
        assert _post(s, "fin", db)[0] == 200
        assert sync.workspace_name(db["fin"]) == "Finance"  # read by the sync, held in memory for a refusal
        # open (the default): the counters cannot be read -> forwarded, budget_unknown recorded, one event
        _stale(sync, clock)
        assert sync.book.fail == "open"
        sent = len(ps.Upstream.requests)
        assert _post(s, "fin", db)[0] == 200 and _post(s, "fin", db, family="openai")[0] == 200
        assert len(ps.Upstream.requests) == sent + 2
        assert s.settle(3)
        steps = _steps(s.sink)
        assert [(r["action"], r["detail"]["reason"]) for r in steps[-2:]] == [("warned", "budget_unknown")] * 2
        events = [e for e in s.pg.guard_events if e["kind"] == "budget"]
        assert len(events) == 1 and events[0]["action"] == "warn"
        assert sync.status()["outcomes"] == {"unknown": 2}
        # an engine error answers like stale counters (open: forwarded), step `error`; budget_unknown was reported
        # already, so no second event (once per replica and period, also across the engine error and the rebuild)
        _recover(sync)
        sync.book._core = BrokenCore(sync.book._core)
        assert _post(s, "fin", db)[0] == 200
        assert s.settle(4)
        assert _steps(s.sink)[-1]["action"] == "error"
        assert sync.sync_once() and sync.rebuilds == 1
        _stale(sync, clock)
        assert _post(s, "fin", db)[0] == 200  # the rebuilt book's core: budget_unknown, not first again
        assert s.settle(5)
        assert len([e for e in s.pg.guard_events if e["kind"] == "budget"]) == 1
        # closed: 503 budget_unavailable, Retry-After 5, nothing forwarded
        n_events = len([e for e in s.pg.guard_events if e["kind"] == "budget"])
        _fail_mode(db["dsn"], "closed")
        _recover(sync)
        assert sync.book.fail == "closed"
        assert _post(s, "fin", db)[0] == 200  # fresh: within
        _stale(sync, clock)
        sent = len(ps.Upstream.requests)
        status, body, headers = _post(s, "fin", db)
        assert status == 503 and headers.get("Retry-After") == "5"
        err = json.loads(body)["error"]
        assert err["type"] == "api_error" and err["message"].startswith("AgentQila: budget_unavailable")
        assert 'workspace "Finance"' in err["message"]
        status, body, headers = _post(s, "fin", db, family="openai", stream=True)
        assert status == 503 and headers.get("Retry-After") == "5"
        err = json.loads(body)["error"]
        assert err["type"] == "server_error" and err["code"] == "budget_unavailable"
        assert len(ps.Upstream.requests) == sent
        # count_tokens is never refused, closed or not
        assert _post(s, "fin", db, path="/v1/messages/count_tokens")[0] == 200
        # an engine error under closed: 503 too
        _recover(sync)
        sync.book._core = BrokenCore(sync.book._core)
        assert _post(s, "fin", db)[0] == 503
        assert s.settle(10)
        steps = _steps(s.sink)
        assert steps[-1]["action"] == "error" and steps[-1]["detail"]["reason"] == "budget_unavailable"
        assert [r["action"] for r in steps[-4:-2]] == ["blocked", "blocked"]
        assert sync.status()["outcomes"].get("unavailable") == 3
        # unavailable: counted, no event
        assert len([e for e in s.pg.guard_events if e["kind"] == "budget"]) == n_events


def test_known_exhaustion_stays_blocked_with_the_database_down(proxy, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with _manual(proxy, db, monkeypatch) as (s, sync, clock):
        _budget(db["dsn"], db["sup"], "0.10", "block")
        _budget(db["dsn"], db["fin"], "100.00", "block")
        assert sync.sync_once()
        ps.Upstream.usage = USAGE
        assert _post(s, "sup", db)[0] == 200
        assert _post(s, "sup", db)[0] == 400
        assert sync.sync_once()  # the spend reached the ledger
        # open, database down, counters stale: Support stays blocked, Finance forwards
        _stale(sync, clock)
        assert _post(s, "sup", db)[0] == 400
        assert _post(s, "fin", db)[0] == 200
        # an engine error too: the core's last block answer stands
        sync.book._core = BrokenCore(sync.book._core)
        assert _post(s, "sup", db)[0] == 400
        assert _post(s, "fin", db)[0] == 200
        # closed, database down again: Support still 400 (exhausted), Finance 503 (unavailable)
        _fail_mode(db["dsn"], "closed")
        _recover(sync)
        _stale(sync, clock)
        status, body, _ = _post(s, "sup", db)
        assert status == 400 and json.loads(body)["error"]["message"] == _exhausted_message("Support", COST, 100_000)
        assert _post(s, "fin", db)[0] == 503
        assert s.settle(8)
        assert [(r["action"], r["detail"]["reason"]) for r in _steps(s.sink) if r["detail"]["workspace"] == db["sup"]
                ][1:] == [("blocked", "budget_exhausted")] * 2 + [("error", "budget_exhausted"), ("blocked", "budget_exhausted")]


def test_other_workspaces_unaffected(env):
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _budget(db["dsn"], db["fin"], "100.00", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200
    results = {"sup": [], "fin": [], "unattributed": []}
    for _ in range(10):
        for who in results:
            for family in ("anthropic", "openai"):
                results[who].append(_post(s, who, db, family=family)[0])
    assert set(results["sup"]) == {400}
    assert set(results["fin"]) == {200} and set(results["unattributed"]) == {200}
    assert sync.status()["outcomes"] == {"blocked": 20}


# ── records, status ──────────────────────────────────────────────────────────────────────────────────────────────

def test_ledger_reconciles_with_usage(proxy, db, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    _reset(db["dsn"])
    with psycopg.connect(db["dsn"]) as c:
        since = c.execute("SELECT NOW()").fetchone()[0]
    pg = PostgresSink(db["dsn"])
    try:
        with _sync(db) as sync:
            _fresh(sync)
            s = _session(proxy, monkeypatch, db, sync, pg=pg, writer=TraceWriter(pg))
            try:
                n = 0
                for who in ("fin", "sup", "unattributed"):
                    for i, usage in enumerate((USAGE, {"input_tokens": 5000, "cache_read_input_tokens": 90000,
                                                       "cache_creation_input_tokens": 4000, "output_tokens": 700})):
                        ps.Upstream.usage = usage
                        assert _post(s, who, db, stream=bool(i))[0] == 200
                        n += 1
                assert s.settle(n, timeout=15)
                with psycopg.connect(db["dsn"]) as c:
                    assert _wait(lambda: c.execute("SELECT COUNT(*) FROM cc_llm_usage WHERE created_at >= %s",
                                                   (since,)).fetchone()[0] == n, 10)
            finally:
                s.close()
        assert pg.flush(10)
        with psycopg.connect(db["dsn"]) as c:
            ledger = cs.ledger_totals(c, _period()[0])
            priced = cs.workspace_spend(c, since)
    finally:
        pg.close()
    for wid in (db["fin"], db["sup"], "ws_default"):
        usd = priced[wid]["cost_usd"] * 1e6
        assert ledger[wid]["requests"] == 2
        assert abs(ledger[wid]["micros"] - usd) <= max(0.01 * usd, 2), (wid, ledger[wid], usd)


def test_no_content_in_budget_records_or_logs(proxy, db, monkeypatch, caplog):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    import psycopg
    caplog.set_level(logging.DEBUG)
    with _manual(proxy, db, monkeypatch) as (s, sync, clock):
        _budget(db["dsn"], db["sup"], "0.10", "block")
        _budget(db["dsn"], db["fin"], "0.25", "warn")
        assert sync.sync_once()
        ps.Upstream.usage = USAGE
        for who in ("sup", "sup", "fin", "fin", "fin"):  # within, blocked, within, within, warned
            _post(s, who, db)
        _stale(sync, clock)
        _post(s, "unattributed", db)
        _post(s, "fin", db, family="openai")
        _recover(sync)
        assert sync.flush_events()
        assert s.settle(7)
        records = json.dumps([_steps(s.sink), [e for e in s.pg.guard_events if e["kind"] == "budget"],
                              sync.status()], default=str)
        assert "budget_exhausted" in records and "budget_warning" in records
        assert MARK not in records and "request " not in records
        with psycopg.connect(db["dsn"]) as c:
            for table in ("cc_budget_ledger", "cc_budget_events", "cc_workspace_budgets"):
                rows = json.dumps(c.execute(f"SELECT * FROM {table}").fetchall(), default=str)
                assert MARK not in rows, table
            assert c.execute("SELECT COALESCE(SUM(count), 0) FROM cc_budget_events").fetchone()[0] > 0
    lines = [r.getMessage() for r in caplog.records
             if "budget" in r.getMessage().lower() or "budget" in r.name]
    assert all(MARK not in line for line in lines)


def test_status_reports_budgets(proxy, env, monkeypatch):
    s, sync, db = env
    _budget(db["dsn"], db["sup"], "0.10", "block")
    _fresh(sync)
    ps.Upstream.usage = USAGE
    assert _post(s, "sup", db)[0] == 200
    assert _post(s, "sup", db)[0] == 400
    status, body = s.get("/__cc_status")
    assert status == 200
    st = json.loads(body)["budgets"]
    assert st["enabled"] is True and st["fail"] == "open" and st["sync_errors"] == 0
    assert isinstance(st["synced_age_s"], (int, float))
    assert st["outcomes"] == {"blocked": 1}
    assert st["unflushed_usd"] >= 0
    row = next(b for b in st["budgets"] if b["workspace"] == db["sup"])
    assert row["limit_micros"] == 100_000 and row["enforce"] == "block"
    monkeypatch.setattr(proxy, "BUDGETS", None)
    status, body = s.get("/__cc_status")
    assert json.loads(body)["budgets"] == {"enabled": False}


def test_shared_mode_refuses_to_start_without_tool_access_or_budgets(proxy, monkeypatch, caplog):
    """Shared mode never fails open: when the tool filter or the budget book does not start, the proxy exits with a
    message that names the part and nothing else (no DSN, no exception text)."""
    secret = "postgresql://u:hunter2@db/cc"

    class Boom(Exception):
        pass

    class Ident:
        resolvers = []

    class Sink:
        @property
        def _pool(self):
            raise Boom(secret)

    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "IDENTITY", Ident())
    monkeypatch.setattr(proxy, "pg_sink", Sink())
    monkeypatch.setattr(proxy, "TOOL_ACCESS", proxy._start_tool_access(Ident(), "shared", Sink()))
    assert proxy.TOOL_ACCESS is None
    with pytest.raises(SystemExit) as e:
        proxy.main()
    assert "could not start tool access" in str(e.value) and "hunter2" not in str(e.value)
    monkeypatch.setattr(proxy, "TOOL_ACCESS", object())
    with caplog.at_level(logging.WARNING), pytest.raises(SystemExit) as e:
        proxy.main()
    assert "could not start workspace budgets" in str(e.value) and "hunter2" not in str(e.value)
    assert "hunter2" not in caplog.text and "workspace budgets not started: Boom" in caplog.text
    assert proxy.BUDGETS is None
    assert not [t for t in __import__("threading").enumerate() if t.name == "cc-budget-sync"]
