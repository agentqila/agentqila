"""Record and notify actions of the rule engine on the host: channels (webhook slack/teams/json, desktop, statusline),
retries, the rate guard, the bounded queue, tags, advisor notes and firing persistence. Webhooks go to a local HTTP
server; desktop notifications are mocked. Postgres tests use the throwaway CC_TEST_POSTGRES_DSN."""
import importlib.util
import json
import logging
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from context_compiler import rule_actions
from context_compiler.rule_actions import (RuleActionRunner, config_channels, mask_url, notify_message,
                                            sanitize_channel, send_webhook)

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
SECRET = "X" * 20
_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"


class Hook:
    """A local webhook receiver: records requests, answers with `status` (a list is consumed one per request)."""

    def __init__(self, status=200, location=None, gate=None):
        self.status, self.got, self.location, self.gate = status, [], location, gate
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.got.append({"path": self.path, "headers": dict(self.headers), "body": json.loads(body)})
                if outer.gate is not None:
                    outer.gate.wait(10)
                st = outer.status.pop(0) if isinstance(outer.status, list) else outer.status
                self.send_response(st)
                if outer.location:
                    self.send_header("Location", outer.location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook/" + SECRET
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hook():
    h = Hook()
    yield h
    h.close()


def _firing(rule="r1", actions=None, mode="enforce", scope_key="s1", matched=None, outcomes=None):
    actions = actions if actions is not None else [{"action": "notify", "channel": "c1"}]
    return {"rule_id": rule, "rule_version": 1, "mode": mode, "trigger": "before_request", "scope_key": scope_key,
            "matched": matched or {"session.cost_usd": 12.5, "session.turns": 40}, "actions": actions,
            "action_outcomes": outcomes or ["done"] * len(actions), "outcome": "done"}


RUN, ROOT = str(uuid.uuid4()), str(uuid.uuid4())
CTX = {"run_id": RUN, "root_run_id": ROOT, "request_id": "req_1", "messages": {"r1": "session over budget"}}


def _runner(channels, **kw):
    kw.setdefault("rule_lookup", lambda rid: {"id": rid, "name": "Budget watch", "scope": "session"})
    kw.setdefault("sleep", lambda s: None)
    return RuleActionRunner(kw.pop("pool", None), lambda: channels, **kw)


def _ch(url, fmt="json", headers=None):
    return {"c1": sanitize_channel("c1", "webhook", {"url": url, "format": fmt, "headers": headers or {}})}


class FakeDB:
    """A pool whose connections record firing inserts / updates (no Postgres needed)."""

    def __init__(self):
        self.rows, self.tags, self.lock = {}, [], threading.Lock()

    def connection(self, timeout=None):
        return _FakeCtx(self)

    def actions(self, i=0):
        with self.lock:
            ids = sorted(self.rows)
            return json.loads(self.rows[ids[i]][8]) if len(ids) > i else None

    def count(self):
        with self.lock:
            return len(self.rows)


class _FakeCtx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def transaction(self):
        return self

    def commit(self):
        pass

    def rollback(self):
        pass

    def execute(self, sql, params=None):
        db = self.db
        cur = type("Cur", (), {"rowcount": 1, "fetchone": lambda self: (1,)})()
        with db.lock:
            if sql.startswith("INSERT INTO cc_rule_firings"):
                i = len(db.rows) + 1
                db.rows[i] = params
                cur.fetchone = lambda: (i,)
            elif sql.startswith("UPDATE cc_rule_firings"):
                row = list(db.rows[params[1]])
                row[8] = params[0]
                db.rows[params[1]] = tuple(row)
            elif sql.startswith("UPDATE cc_runs"):
                db.tags.append(params)
        return cur


# ── helpers ──

def test_mask_url_keeps_only_scheme_and_host():
    assert mask_url("https://hooks." "slack.com/services/T0/B0/" + SECRET) == "https://hooks.slack.com/…"
    assert mask_url("http://user:pw@host:8080/p?q=1") == "http://host/…"
    assert mask_url("not a url") == "…"


def test_channel_sanitize_and_config_forms():
    assert sanitize_channel("a", "webhook", {"url": "ftp://x"}) is None
    assert sanitize_channel("a", "pager", {}) is None
    assert sanitize_channel("a", "webhook", {"url": "https://h.example/x", "format": "weird"})["config"]["format"] == "json"
    assert sanitize_channel("d", "desktop", {"junk": 1})["config"] == {}
    as_list = config_channels([{"id": "s", "kind": "webhook", "url": "https://h.example/x", "format": "slack"},
                               {"id": "d", "kind": "desktop"}, {"id": "bad", "kind": "webhook"}])
    as_dict = config_channels({"s": {"kind": "webhook", "config": {"url": "https://h.example/x", "format": "slack"}}})
    assert set(as_list) == {"s", "d"} and as_dict["s"]["config"]["format"] == "slack"


def test_notify_message_shapes():
    firing = {"matched": {"session.cost_usd": 5.5, "session.turns": 3}}
    ctx = {"run_id": "c", "root_run_id": "root"}
    text, slack = notify_message("r1", "Rule one", firing, ctx, "over budget", None, "slack", at=1.0)
    assert slack == {"text": text}
    assert text == "AgentQila: Rule one — over budget (session root, $5.50)"
    _, teams = notify_message("r1", "Rule one", firing, ctx, "m", None, "teams", at=1.0)
    assert teams["@type"] == "MessageCard" and teams["summary"] == "Rule one" and teams["text"].startswith("AgentQila:")
    _, j = notify_message("r1", "Rule one", firing, ctx, "m", "{turns} turns", "json", at=1.0)
    assert (j["rule_id"], j["turns"], j["text"], j["session"], j["at"]) == ("r1", 3, "3 turns", "root", 1.0)
    assert j["run_url"] == "http://localhost:8741/runs/root"


def test_notify_message_matches_the_recorded_python_vectors():
    """The Python entry point (json.dumps -> _core -> cc_rules::notify) reproduces the vectors recorded from the old
    Python formatting (tests/fixtures/notify_vectors.json)."""
    cases = json.loads((Path(__file__).parent / "fixtures" / "notify_vectors.json").read_text(encoding="utf-8"))["cases"]
    for c in cases:
        i = c["input"]
        text, payload = notify_message(i["rule_id"], i["rule_name"], {"matched": i["matched"]},
                                       {"run_id": i["run_id"], "root_run_id": i["root_run_id"]}, i["message"],
                                       i["template"], i["format"], i["run_url"], at=i["at"])
        assert {"text": text, "payload": payload} == c["expect"]


def test_notify_message_survives_non_finite_values():
    text, j = notify_message("r", "R", {"matched": {"x.cost_usd": float("nan"), "y": [float("inf")]}}, {"run_id": "s"},
                             "m", "{metric_values}", "json", at=1.0)
    assert text.startswith("x.cost_usd=nan, y=") and j["cost_usd"] == "0.00"


# ── webhooks through the runner ──

@pytest.mark.parametrize("fmt", ["slack", "teams", "json"])
def test_webhook_formats_over_http(hook, fmt):
    r = _runner(_ch(hook.url, fmt, {"X-Token": "t1"}))
    r.submit([], [_firing()], CTX)
    assert r.flush()
    assert len(hook.got) == 1
    g = hook.got[0]
    assert g["path"].startswith("/hook/") and g["headers"]["X-Token"] == "t1"
    body = g["body"]
    assert "Budget watch" in body["text"] and "session over budget" in body["text"] and ROOT in body["text"]
    assert "$12.50" in body["text"]
    if fmt == "teams":
        assert body["@type"] == "MessageCard"
    if fmt == "json":
        assert body["turns"] == 40 and body["cost_usd"] == "12.50" and body["rule_id"] == "r1"
        assert body["run_url"].endswith(ROOT)
    r.stop()


def test_custom_template(hook):
    r = _runner(_ch(hook.url, "slack"))
    f = _firing(actions=[{"action": "notify", "channel": "c1", "template": "{rule} hit {turns} turns"}])
    r.submit([], [f], CTX)
    assert r.flush()
    assert hook.got[0]["body"] == {"text": "Budget watch hit 40 turns"}
    r.stop()


def test_retries_then_failed_http_status(hook):
    hook.status = 500
    sleeps = []
    cfg = _ch(hook.url)["c1"]["config"]
    out = send_webhook(cfg, {"a": 1}, sleep=sleeps.append)
    assert out == "failed: HTTP 500" and len(hook.got) == 3 and sleeps == [1.0, 3.0]


def test_retry_succeeds_on_second_try(hook):
    hook.status = [503, 200]
    out = send_webhook(_ch(hook.url)["c1"]["config"], {}, sleep=lambda s: None)
    assert out == "done" and len(hook.got) == 2


def test_client_error_is_not_retried(hook):
    hook.status = 404
    assert send_webhook(_ch(hook.url)["c1"]["config"], {}, sleep=lambda s: None) == "failed: HTTP 404"
    assert len(hook.got) == 1


def test_connection_failure_reports_type_only_and_never_the_url(caplog):
    url = "http://127.0.0.1:9/hook/" + SECRET  # nothing listens on the discard port
    with caplog.at_level(logging.DEBUG):
        out = send_webhook(sanitize_channel("c", "webhook", {"url": url})["config"], {}, sleep=lambda s: None,
                           timeout=1)
    assert out.startswith("failed: ") and SECRET not in out and "127.0.0.1" not in out


# ── firings: outcomes, rate guard, channels ──

def test_notify_outcome_lands_on_the_firing_row():
    db = FakeDB()
    r = _runner(_ch("http://127.0.0.1:9/h/" + SECRET), pool=db, backoff=(0, 0))
    r.submit([], [_firing()], CTX)
    assert r.flush(20)
    (act,) = db.actions()
    assert act["outcome"].startswith("failed: ")
    assert SECRET not in json.dumps(db.rows, default=str) and "127.0.0.1" not in json.dumps(db.rows, default=str)
    r.stop()


def test_row_is_inserted_before_the_send_completes_and_updated_after():
    gate = threading.Event()
    h = Hook(gate=gate)
    try:
        db = FakeDB()
        r = _runner(_ch(h.url), pool=db)
        r.submit([], [_firing()], CTX)
        deadline = time.time() + 5
        while time.time() < deadline and db.count() < 1:
            time.sleep(0.02)
        assert db.count() == 1 and db.actions()[0]["outcome"] == "pending"  # the audit row exists, send still held
        gate.set()
        assert r.flush(10)
        assert db.actions()[0]["outcome"] == "done" and db.count() == 1
        r.stop()
    finally:
        gate.set()
        h.close()


def test_redirects_are_not_followed_and_headers_do_not_travel():
    target = Hook()
    h = Hook(status=302, location=target.url)
    try:
        out = send_webhook(_ch(h.url, headers={"Authorization": "Bearer t"})["c1"]["config"], {}, sleep=lambda s: None)
        assert out == "failed: HTTP 302" and len(h.got) == 1 and target.got == []
    finally:
        h.close()
        target.close()


def test_failed_send_keeps_a_short_cooldown(hook):
    hook.status = [500, 500, 500, 200, 200]
    now = [1000.0]
    db = FakeDB()
    r = _runner(_ch(hook.url), pool=db, backoff=(0, 0), clock=lambda: now[0])
    r.submit([], [_firing()], CTX)
    assert r.flush(10)
    r.submit([], [_firing()], CTX)  # 1 s later: a dead webhook is not retried on every firing
    assert r.flush(10)
    now[0] += 11
    r.submit([], [_firing()], CTX)
    assert r.flush(10)
    assert [db.actions(i)[0]["outcome"] for i in range(3)] == ["failed: HTTP 500", "skipped: rate", "done"]
    r.stop()


@requires_postgres
def test_non_finite_numbers_do_not_cost_the_batch(pg):
    import psycopg
    rule = "t7.nan." + uuid.uuid4().hex[:8]
    r = RuleActionRunner(pg, lambda: {})
    bad = _firing(rule=rule, actions=[{"action": "audit"}], matched={"x": float("nan"), "y": [float("inf")]})
    good = _firing(rule=rule, actions=[{"action": "audit"}])
    r.submit([], [bad, good], {"run_id": RUN, "root_run_id": ROOT})
    assert r.flush(10)
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = conn.execute("SELECT matched FROM cc_rule_firings WHERE rule_id = %s ORDER BY id", (rule,)).fetchall()
    assert len(rows) == 2 and rows[0][0] == {"x": "nan", "y": ["inf"]}
    r.stop()


def test_flush_waits_for_queued_writes():
    db = FakeDB()
    r = _runner({}, pool=db)
    for i in range(50):
        r.submit([], [_firing(rule=f"r{i}", actions=[{"action": "audit"}])], CTX)
    assert r.flush(10) and db.count() == 50
    r.stop()


def test_rate_guard_one_notification_per_rule_channel_scope_per_minute(hook):
    now = [1000.0]
    db = FakeDB()
    r = _runner(_ch(hook.url), clock=lambda: now[0], pool=db)
    for _ in range(3):
        r.submit([], [_firing()], CTX)
        assert r.flush()
    outs = [db.actions(i)[0]["outcome"] for i in range(3)]
    assert outs == ["done", "skipped: rate", "skipped: rate"] and len(hook.got) == 1
    r.submit([], [_firing(scope_key="other")], CTX)  # another scope instance is its own key
    assert r.flush() and len(hook.got) == 2
    now[0] += 61
    r.submit([], [_firing()], CTX)
    assert r.flush() and len(hook.got) == 3
    r.stop()


def test_statusline_keeps_the_latest_five_notices():
    ch = {"c1": sanitize_channel("c1", "statusline", {})}
    r = _runner(ch)
    for i in range(7):
        r.submit([], [_firing(scope_key=f"s{i}")], CTX)
        assert r.flush()
    n = r.notices()
    assert len(n) == 5 and set(n[0]) == {"rule", "message", "at"} and n[0]["rule"] == "Budget watch"
    assert "session over budget" in n[0]["message"]
    r.stop()


def test_desktop_channel_uses_the_injected_sender_and_unknown_channels_are_skipped():
    calls = []
    db = FakeDB()
    r = _runner({"d": sanitize_channel("d", "desktop", {})}, pool=db,
                desktop=lambda t, b: calls.append((t, b)) or "done")
    r.submit([], [_firing(actions=[{"action": "notify", "channel": "d"}, {"action": "notify", "channel": "nope"}])], CTX)
    assert r.flush()
    assert len(calls) == 1 and "Budget watch" in calls[0][1]
    assert [a["outcome"] for a in db.actions()] == ["done", "skipped: unknown channel"]
    r.stop()


def test_desktop_toast_never_puts_message_text_in_the_command(monkeypatch):
    seen = {}
    monkeypatch.setattr(rule_actions.sys, "platform", "win32")
    monkeypatch.setattr(rule_actions.subprocess, "run", lambda args, **kw: seen.update(args=args, env=kw["env"]))
    nasty = "x'; Remove-Item C:\\ -Recurse; $(calc) `n"
    assert rule_actions.desktop_toast("T", nasty) == "done"
    assert "-EncodedCommand" in seen["args"] and nasty not in " ".join(seen["args"])
    assert seen["env"]["CC_NOTIFY_BODY"] == nasty
    monkeypatch.setattr(rule_actions.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert rule_actions.desktop_toast("T", "b") == "failed: OSError"


def test_shadow_and_overridden_actions_do_not_run(hook):
    r = _runner(_ch(hook.url))
    r.submit([], [_firing(mode="shadow", outcomes=["shadow"]), _firing(outcomes=["overridden"])], CTX)
    assert r.flush() and hook.got == []
    r.stop()


def test_queue_full_drops_the_oldest_and_counts():
    r = _runner({}, queue_max=3, start=False)
    for i in range(5):
        r.submit([], [_firing(rule=f"r{i}")], CTX)
    assert r.dropped == 2 and len(r._q) == 3
    assert [j[1][0]["rule_id"] for j in r._q] == ["r2", "r3", "r4"]


def test_submit_never_raises_or_blocks():
    r = _runner({}, start=False)
    r.submit(None, None, None)
    r.submit([], [{"rule_id": "x"}], {"bad": object()})
    t0 = time.perf_counter()
    for _ in range(2000):
        r.submit([], [_firing()], CTX)
    assert time.perf_counter() - t0 < 1.0 and r.dropped == 2000 + 1 - 1000


# ── Postgres ──

class _Pool:
    def __init__(self):
        from psycopg_pool import ConnectionPool
        self.p = ConnectionPool(POSTGRES_DSN, min_size=1, max_size=3, open=True)

    def connection(self, timeout=None):
        return self.p.connection(timeout=timeout)

    def close(self):
        self.p.close()


@pytest.fixture
def pg():
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    p = _Pool()
    yield p
    p.close()


def _run_row(run_id, parent=None):
    import psycopg
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title, model, started_at) "
                     "VALUES (%s, %s, 't', 'claude-opus-5-5', now()) ON CONFLICT DO NOTHING", (run_id, parent))
        conn.commit()


def _tags(run_id):
    import psycopg
    with psycopg.connect(POSTGRES_DSN) as conn:
        row = conn.execute("SELECT tags FROM cc_runs WHERE run_id = %s", (run_id,)).fetchone()
    return list(row[0]) if row else None


@requires_postgres
def test_tag_appended_once_to_the_root_run_for_session_scope(pg):
    root, run = str(uuid.uuid4()), str(uuid.uuid4())
    _run_row(root)
    r = RuleActionRunner(pg, lambda: {}, rule_lookup=lambda rid: {"scope": "session"})
    f = _firing(actions=[{"action": "tag", "label": "expensive"}])
    for _ in range(2):
        r.submit([], [f], {"run_id": run, "root_run_id": root, "request_id": "q"})
        assert r.flush()
    assert _tags(root) == ["expensive"]
    r.stop()


@requires_postgres
def test_tag_on_the_run_for_other_scopes_cap_and_length(pg):
    run = str(uuid.uuid4())
    _run_row(run)
    r = RuleActionRunner(pg, lambda: {}, rule_lookup=lambda rid: {"scope": "request"})
    labels = [f"t{i}" for i in range(40)] + ["L" * 100]
    for lab in labels:
        r.submit([], [_firing(actions=[{"action": "tag", "label": lab}])], {"run_id": run, "root_run_id": run})
    assert r.flush(20)
    tags = _tags(run)
    assert len(tags) == 32 and "L" * 64 not in tags and all(len(t) <= 64 for t in tags)
    r.stop()


@requires_postgres
def test_tag_waits_for_a_run_row_that_is_written_late(pg, monkeypatch):
    monkeypatch.setattr(rule_actions, "_TAG_RETRY_S", 0.2)
    run = str(uuid.uuid4())
    r = RuleActionRunner(pg, lambda: {}, rule_lookup=lambda rid: {"scope": "request"})
    r.submit([], [_firing(actions=[{"action": "tag", "label": "late"}])], {"run_id": run, "root_run_id": run})
    assert r.flush()
    _run_row(run)
    deadline = time.time() + 5
    while time.time() < deadline and _tags(run) != ["late"]:
        time.sleep(0.1)
    assert _tags(run) == ["late"]
    r.stop()


@requires_postgres
def test_firings_persisted_with_mode_and_outcomes_and_no_secrets(pg, hook, caplog):
    import psycopg
    root, run = str(uuid.uuid4()), str(uuid.uuid4())
    rule = "t7." + uuid.uuid4().hex[:8]
    hook.status = 500
    r = RuleActionRunner(pg, lambda: _ch(hook.url), rule_lookup=lambda rid: {"name": "N"}, sleep=lambda s: None)
    shadow = _firing(rule=rule, mode="shadow", outcomes=["shadow"], matched={"k": "sk-ant-" "api03-" + "a" * 40})
    applied = {**_firing(rule=rule, actions=[{"action": "block", "message": "m"}], outcomes=["applied"]),
               "outcome": "applied"}
    with caplog.at_level(logging.DEBUG):
        r.submit([], [shadow, applied, _firing(rule=rule)], {"run_id": run, "root_run_id": root, "request_id": "q9"})
        assert r.flush(20)
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = conn.execute("SELECT mode, outcome, matched, actions, root_run_id::text, run_id::text, request_id "
                            "FROM cc_rule_firings WHERE rule_id = %s ORDER BY id", (rule,)).fetchall()
    assert [(m, o) for m, o, *_ in rows] == [("shadow", "done"), ("enforce", "applied"), ("enforce", "done")]
    assert rows[0][4] == root and rows[0][5] == run and rows[0][6] == "q9"
    assert "sk-ant-" not in json.dumps(rows[0][2])  # matched values are redacted
    assert rows[2][3][0]["outcome"] == "failed: HTTP 500"
    assert SECRET not in json.dumps(rows, default=str) and SECRET not in caplog.text
    r.stop()


@requires_postgres
def test_advisor_note_shows_in_the_run_advisor(pg):
    from context_compiler.dashboard.server import _DashboardDB
    root = str(uuid.uuid4())
    _run_row(root)
    rule = "t7.note." + uuid.uuid4().hex[:8]
    r = RuleActionRunner(pg, lambda: {})
    f = _firing(rule=rule, actions=[{"action": "advisor_note", "text": "Split this session before it gets costly"}])
    for _ in range(2):
        r.submit([], [f], {"run_id": root, "root_run_id": root})
    assert r.flush()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_advisor(root)
    finally:
        db._pool.close()
    notes = [x for x in d["findings"] if x["rule"] == "rule_note"]
    assert len(notes) == 1 and notes[0]["severity"] == "info" and notes[0]["title"] == rule
    assert notes[0]["occurrences"] == 2 and "Split this session" in notes[0]["fix"]
    r.stop()


@requires_postgres
def test_loader_reads_channels_and_the_database_wins_over_config(pg):
    import psycopg
    from context_compiler.guard import RunawayGuard
    from context_compiler.guard_store import GuardLoader
    cid = "t7c" + uuid.uuid4().hex[:6]
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_rule_channels (id, kind, config) VALUES (%s, 'webhook', %s::jsonb)",
                     (cid, json.dumps({"url": "https://db.example/h", "format": "slack"})))
        conn.execute("INSERT INTO cc_rule_channels (id, kind, config) VALUES (%s, 'webhook', %s::jsonb)",
                     (cid + "bad", json.dumps({"format": "slack"})))
        conn.commit()
    try:
        cfg = [{"id": cid, "kind": "webhook", "url": "https://cfg.example/h"},
               {"id": "only-cfg", "kind": "statusline"}]
        ld = GuardLoader(RunawayGuard(), pg.connection, boot=time.time(), config_channels=cfg)
        assert set(ld.channels()) == {cid, "only-cfg"}  # before any load: config only
        ld.load_once()
        ch = ld.channels()
        assert ch[cid]["config"]["url"] == "https://db.example/h" and "only-cfg" in ch and cid + "bad" not in ch
    finally:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("DELETE FROM cc_rule_channels WHERE id LIKE %s", (cid + "%",))
            conn.commit()


# ── the proxy: tick thread, shutdown, root run ids, status ──

@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_rule_actions_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Recorder:
    def __init__(self):
        self.calls, self.submitted = [], []

    def submit(self, actions, firings, ctx=None):
        self.submitted.append((actions, firings, ctx))

    def flush(self, timeout=10.0):
        self.calls.append(("flush", timeout))
        return True

    def stop(self):
        self.calls.append(("stop",))

    def status(self):
        return {"queued": 0, "dropped": 3, "write_failures": 1}


def test_tick_thread_submits_outcomes_survives_errors_and_stops(proxy, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(proxy, "_rule_runner", rec)
    outs = [RuntimeError("boom"), {"actions": [], "firings": [_firing()]}]

    def tick():
        o = outs.pop(0) if outs else {"actions": [], "firings": []}
        if isinstance(o, Exception):
            raise o
        return o
    monkeypatch.setattr(proxy.guard, "tick", tick)
    stop = proxy._start_guard_tick(0.05)
    deadline = time.time() + 5
    while time.time() < deadline and not rec.submitted:
        time.sleep(0.02)
    stop.set()
    assert len(rec.submitted) >= 1 and rec.submitted[0][1][0]["rule_id"] == "r1"
    assert proxy.GUARD_TICK_S == 30.0


def test_shutdown_flushes_then_stops_the_runner(proxy, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(proxy, "_rule_runner", rec)
    ev = threading.Event()
    monkeypatch.setattr(proxy, "_tick_stop", ev)
    proxy._shutdown_rule_actions()
    assert rec.calls == [("flush", 3.0), ("stop",)] and ev.is_set()


def test_tool_events_carry_the_root_run_id(proxy, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(proxy, "_rule_runner", rec)
    out = {"actions": [], "firings": [_firing()]}
    monkeypatch.setattr(proxy.guard, "note_tool_call", lambda *a: out)
    monkeypatch.setattr(proxy.guard, "note_result", lambda *a: out)
    proxy._guard_tool("child", "t1", "Bash", {}, "root")
    proxy._guard_result("child", "t1", False, "root")
    proxy._guard_results("child", {"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": False}]}]}, "root")
    ctxs = [c for _, _, c in rec.submitted]
    assert len(ctxs) == 3 and all(c["run_id"] == "child" and c["root_run_id"] == "root" for c in ctxs)


def test_tool_policy_events_keep_request_and_keyed_call_identity(proxy, monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(proxy, "_rule_runner", rec)
    monkeypatch.setattr(proxy, "_identity_ids", lambda: {"workspace_id":"ws_test"})
    monkeypatch.setattr(proxy.guard, "_revision_key", bytes([9])*32)
    out = {"actions": [], "firings": [_firing()]}
    monkeypatch.setattr(proxy.guard, "note_tool_call", lambda *a: out)
    monkeypatch.setattr(proxy.guard, "note_result", lambda *a: out)
    run, request, result_request = (str(uuid.uuid4()) for _ in range(3))
    call = "private_tool_call_123"
    proxy._guard_tool(run, call, "Bash", {}, run, request)
    proxy._guard_result(run, call, False, run, result_request)
    contexts = [ctx for _, _, ctx in rec.submitted]
    assert [ctx["request_id"] for ctx in contexts] == [request, result_request]
    assert contexts[0]["tool_call_ref"] and contexts[0]["tool_call_ref"] == contexts[1]["tool_call_ref"]
    assert call not in json.dumps(contexts)


def test_status_exposes_the_runner_counters(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_rule_runner", _Recorder())
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    sent = []
    h._loopback = lambda: True
    h._send_json = lambda status, obj: sent.append(obj)
    h._handle_status({})
    assert sent[0]["rules"]["actions"] == {"queued": 0, "dropped": 3, "write_failures": 1}


@requires_postgres
def test_tick_firings_find_their_session_from_the_scope_key(pg, hook):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    root = str(uuid.uuid4())
    _run_row(root)
    rule = "t7.tick." + uuid.uuid4().hex[:8]
    day = _firing(rule=rule, scope_key="2026-10-13", actions=[{"action": "tag", "label": "daytag"}])
    f = _firing(rule=rule, scope_key=root, actions=[
        {"action": "tag", "label": "tick-tag"}, {"action": "advisor_note", "text": "Tick-found note"},
        {"action": "notify", "channel": "c1"}])
    r = RuleActionRunner(pg, lambda: _ch(hook.url, "slack"),
                         rule_lookup=lambda rid: {"name": "Tick rule", "scope": "session"})
    r.submit([], [f, day], {})  # a tick: no run ids
    assert r.flush(10)
    assert _tags(root) == ["tick-tag"]
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = conn.execute("SELECT scope_key_probe FROM (SELECT root_run_id::text AS scope_key_probe, rule_id FROM "
                            "cc_rule_firings WHERE rule_id = %s ORDER BY id) t", (rule,)).fetchall()
    assert [x[0] for x in rows] == [root, None]  # the day-keyed firing stays NULL
    assert root in hook.got[0]["body"]["text"] and "(session ," not in hook.got[0]["body"]["text"]
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_advisor(root)
    finally:
        db._pool.close()
    assert any(x["rule"] == "rule_note" and "Tick-found note" in x["fix"] for x in d["findings"])
    r.stop()


def test_stored_actions_carry_their_outcome_and_the_reported_text():
    """Every stored action has its outcome; an acted-on warn/block (and a throttle's over) also the guard's text
    and USD from the ctx (keyed by rule id: guard.finding_rule_id), which /api/guard/events shows."""
    from context_compiler.guard import Finding, finding_rule_id
    db = FakeDB()
    r = _runner({}, pool=db)
    ctx = {**CTX, "messages": {"r1": "spend over"}, "usd": {"r1": 12.5}}
    r.submit([], [_firing(actions=[{"action": "warn"}, {"action": "tag", "label": "x"}]),
                  _firing(actions=[{"action": "block"}], outcomes=["applied"]),
                  _firing(actions=[{"action": "rate_limit", "per_min": 1}], outcomes=["over: block"])], ctx)
    assert r.flush()
    assert db.actions(0) == [{"action": "warn", "outcome": "done", "text": "spend over", "usd": 12.5},
                             {"action": "tag", "label": "x", "outcome": "done"}]
    assert db.actions(1) == [{"action": "block", "outcome": "applied"}]  # a replayed block is not reported again
    assert db.actions(2)[0]["outcome"] == "over: block" and db.actions(2)[0]["text"] == "spend over"
    r.stop()
    assert finding_rule_id(Finding("session_usd", "warn", "m")) == "builtin.session_usd"
    assert finding_rule_id(Finding("session_usd", "block", "m")) == "builtin.session_usd.block"
    assert finding_rule_id(Finding("stopped", "block", "m")) == "builtin.stopped"
    assert finding_rule_id(Finding("my-rule", "warn", "m")) == "my-rule"
