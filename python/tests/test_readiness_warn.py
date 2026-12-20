"""Task readiness R3: Warn async evaluation (readiness/evaluator.py, the proxy's shadow path).

Privacy gate first (Sealed sends nothing), the shared breaker, the daily budget, supersession (obsolete without a
call), tokens/cost and the 'agent had already acted' flag. The HTTP evaluator is eval_judge.HttpJudge against a fake
upstream on a spare loopback port: nothing reaches a real provider."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import proxy_session as ps
from context_compiler import eval_judge as ej
from context_compiler.prompt_scoring.ask_first import AskFirst
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.readiness.evaluator import Breaker, DailyBudget, Evaluator, Supersession
from context_compiler.trace import TraceWriter


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ── breaker, budget, supersession ──

def test_breaker_opens_doubles_caps_and_resets():
    c = Clock()
    b = Breaker(clock=c, base_s=600, max_s=2000)
    assert b.allow()
    assert b.failure() == 600 and not b.allow()
    c.t += 600
    assert b.allow()
    assert b.failure() == 1200
    c.t += 1200
    assert b.failure() == 2000  # capped
    c.t += 2000
    b.success()
    assert b.failure() == 600


def test_daily_budget_per_workspace_and_day():
    day = ["2026-11-09"]
    bud = DailyBudget(1.0, today=lambda: day[0])
    assert bud.reserve("ws_a", 0.6)
    assert not bud.reserve("ws_a", 0.5) and bud.reserve("ws_b", 0.5)
    day[0] = "2026-11-10"
    assert bud.reserve("ws_a", 0.5)


def test_supersession_keeps_only_the_latest_instruction():
    s = Supersession()
    s.note("c", ("k1", "v1"))
    assert s.is_current("c", ("k1", "v1"))
    s.note("c", ("k1", "v2"))  # an edit
    assert not s.is_current("c", ("k1", "v1"))
    assert s.is_current("other", ("x", "y"))  # nothing noted: current


# ── the evaluator, local path ──

class Gate:
    def __init__(self, p=0.9, fail=False):
        self.p, self.fail, self.calls = p, fail, 0

    def p_ambiguous(self, user, prev, timeout=1.0):
        from context_compiler.prompt_scoring.judges import JudgeUnavailable
        self.calls += 1
        if self.fail:
            raise JudgeUnavailable("down")
        return self.p


class Judge:
    model = "fake-judge"

    def questions(self, user, prev, timeout=4.0):
        return {"clarity": 10, "questions": ["Which database?"]}


def _local(gate=None, **cfg):
    c = PromptScoringConfig(enabled=True, ask_first="shadow", **cfg)
    g = gate or Gate()
    return Evaluator(c, AskFirst(c, g, Judge())), g


def test_sealed_or_unknown_mode_sends_nothing():
    for mode in ("sealed", "metadata", ""):
        ev, g = _local()
        a = ev.assess("drop the tables", privacy_mode=mode)
        assert a.verdict == "unavailable" and a.reason_codes == ["privacy_profile"] and g.calls == 0, mode


def test_local_path_maps_the_verdict_with_zero_cost():
    ev, g = _local()
    a = ev.assess("drop the tables", privacy_mode="standard")
    assert (a.verdict, a.destination, a.tokens_in, a.cost_usd) == ("needs_clarification", "local", 0, 0.0)
    assert a.questions == ["Which database?"] and a.model == "fake-judge" and len(a.config_id) == 16
    assert a.ask_verdict.action == "would_ask"


def test_judge_failure_opens_the_breaker_and_later_jobs_skip_the_call():
    ev, g = _local(Gate(fail=True))
    a = ev.assess("x", privacy_mode="standard")
    assert a.verdict == "unavailable" and a.error == "judge_unavailable" and g.calls == 1
    b = ev.assess("y", privacy_mode="standard")
    assert b.status == "skipped_breaker" and g.calls == 1


def test_a_remote_decider_url_needs_the_opt_in():
    ev, g = _local(judge_url="http://judge.example.com:11434")
    assert ev.destination == "remote:judge.example.com"
    a = ev.assess("x", privacy_mode="standard")
    assert a.reason_codes == ["privacy_profile"] and a.error == "judge_content_off" and g.calls == 0


# ── the evaluator, HttpJudge path (fake upstream on loopback) ──

class FakeJudgeUpstream(BaseHTTPRequestHandler):
    bodies: list = []
    reply = {"verdict": "needs_clarification", "reason_codes": ["target_unspecified"],
             "questions": ["Which database?"], "material": True}

    def do_POST(self):
        FakeJudgeUpstream.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        out = json.dumps({"content": [{"type": "text", "text": json.dumps(FakeJudgeUpstream.reply)}],
                          "usage": {"input_tokens": 120, "output_tokens": 30}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def upstream():
    FakeJudgeUpstream.bodies = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeJudgeUpstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def _http(url, content="on", cap=1.0):
    c = PromptScoringConfig(enabled=True, ask_first="shadow", readiness_daily_cap_usd=cap,
                            readiness_judge={"judge_content": content})
    judge = ej.HttpJudge(api="anthropic", base_url=url, model="judge-model", policy=ej.JudgePolicy(),
                         price_in=0.001, price_out=0.002, max_tokens=100, sleep=lambda s: None)
    return Evaluator(c, None, judge)


def test_http_judge_records_tokens_cost_and_parsed_verdict(upstream):
    ev = _http(upstream)
    secret = "sk-ant-api03-" + "A" * 40
    a = ev.assess(f"clean up the tables, key {secret}", "", ["Read", "Bash"], privacy_mode="standard",
                  client_limits={"store_content": True}, workspace="ws_a")
    assert (a.verdict, a.reason_codes, a.questions) == ("needs_clarification", ["target_unspecified"],
                                                        ["Which database?"])
    assert (a.tokens_in, a.tokens_out, a.destination, a.model) == (120, 30, "proxy", "judge-model")
    assert a.cost_usd == pytest.approx(120 * 0.001 + 30 * 0.002)
    sent = FakeJudgeUpstream.bodies[0]["messages"][0]["content"]
    assert "<instruction_data>" in sent and '["Read", "Bash"]' in sent and secret not in sent  # scrubbed


def test_http_judge_refused_without_opt_in_or_under_sealed(upstream):
    a = _http(upstream, content="off").assess("x", privacy_mode="standard")
    assert a.reason_codes == ["privacy_profile"] and a.error == "judge_content_off"
    b = _http(upstream).assess("x", privacy_mode="sealed")
    assert b.verdict == "unavailable" and b.reason_codes == ["privacy_profile"]
    c = _http(upstream).assess("x", privacy_mode="standard", client_limits={"store_content": False})
    assert c.error == "client_store_content_off"
    assert FakeJudgeUpstream.bodies == []


def test_http_judge_budget_cap_skips_the_call(upstream):
    ev = _http(upstream, cap=0.7)  # one call is estimated at about 0.65 and costs 0.18
    ev.assess("x", privacy_mode="standard", workspace="ws_a")
    a = ev.assess("y", privacy_mode="standard", workspace="ws_a")
    assert a.status == "skipped_budget" and len(FakeJudgeUpstream.bodies) == 1


def test_a_bad_reply_is_unavailable(upstream):
    FakeJudgeUpstream.reply = {"verdict": "go ahead"}
    try:
        a = _http(upstream).assess("x", privacy_mode="standard")
    finally:
        FakeJudgeUpstream.reply = {"verdict": "needs_clarification", "reason_codes": ["target_unspecified"],
                                   "questions": ["Which database?"], "material": True}
    assert a.verdict == "unavailable" and a.error == "bad_verdict" and a.tokens_in == 120


# ── the proxy's shadow path ──

TOOLS = [{"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]
U1 = {"role": "user", "content": "add a retry"}


class HeldScoring:
    """A worker that holds jobs until released, so a later instruction can supersede a queued one."""

    def __init__(self):
        self.jobs = []

    def observe(self, *a, **k):
        pass

    def submit(self, fn):
        self.jobs.append(fn)
        return True

    def run(self):
        for fn in self.jobs:
            fn()


class Rows:
    def __init__(self):
        self.rows, self.asks = [], []

    def record(self, row):
        self.rows.append(row)
        return 1, "new_task"

    def record_ask_first(self, row):
        self.asks.append(row)


def _proxy(monkeypatch, name):
    proxy = ps.load_proxy(name)
    session = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    store, worker, gate = Rows(), HeldScoring(), Gate()
    monkeypatch.setattr(proxy.PROMPT_CFG, "enabled", True)
    monkeypatch.setattr(proxy.PROMPT_CFG, "ask_first", "shadow")
    monkeypatch.setattr(proxy, "prompt_scoring", worker)
    monkeypatch.setattr(proxy, "prompt_store", store)
    monkeypatch.setattr(proxy, "readiness_store", store)
    monkeypatch.setattr(proxy, "ask_first", AskFirst(proxy.PROMPT_CFG, gate, Judge()))
    return proxy, session, store, worker, gate


def _post(session, msgs):
    status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64, "tools": TOOLS, "messages": msgs})
    assert status == 200


def test_a_superseded_queued_instruction_is_obsolete_without_a_call(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_obsolete")
    try:
        a1 = {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
        _post(session, [U1, a1, {"role": "user", "content": "now a test"}])
        # an edit of that same (second) turn: same conversation (keyed by its first message), same key, new version
        _post(session, [U1, a1, {"role": "user", "content": "now a test for the retry"}])
        shadow_jobs = [j for j in worker.jobs if j.__qualname__.startswith("_shadow_check")]
        assert len(shadow_jobs) == 2 and gate.calls == 0  # nothing ran on the request path
        worker.run()
    finally:
        session.close()
    first, second = store.rows
    assert first["status"] == "obsolete" and first["agent_acted_before_result"] is None
    assert first["instruction_key"] == second["instruction_key"]
    assert first["instruction_version"] != second["instruction_version"]
    assert gate.calls == 1  # only the current one was assessed
    assert second["status"] == "done" and second["agent_acted_before_result"] is None  # no later agent request
    assert second["verdict"] == "needs_clarification" and second["input_tokens"] == 0
    assert second["cost_usd"] == 0.0 and len(second["evaluator_config_id"]) == 16
    assert len(store.asks) == 1  # history row only for the assessed one


def test_sealed_workspace_records_unavailable_and_calls_nothing(monkeypatch):
    from context_compiler import privacy_mode
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_sealed")
    monkeypatch.setattr(privacy_mode, "current_mode", lambda workspace=None: "sealed")
    try:
        _post(session, [U1])
        worker.run()
    finally:
        session.close()
    assert gate.calls == 0
    assert store.rows[0]["verdict"] == "unavailable" and store.rows[0]["reason_codes"] == ["privacy_profile"]


from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402


@requires_postgres
def test_warn_columns_are_stored():
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.readiness.store import ReadinessStore
    with scratch_dsn("cc_rdy") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        with ConnectionPool(dsn, min_size=1, max_size=1, open=True) as pool:
            ReadinessStore(pool).record({
                "workspace_id": "ws_a", "instruction_key": "k" * 16, "instruction_version": "v" * 16, "mode": "warn",
                "status": "late", "verdict": "needs_clarification", "reason_codes": ["target_unspecified"],
                "evaluator_config_id": "c" * 16, "input_tokens": 120, "output_tokens": 30, "cost_usd": 0.18,
                "agent_acted_before_result": True, "questions": ["Which database?"]})
        with psycopg.connect(dsn) as conn:
            got = conn.execute("SELECT status, reason_codes, evaluator_config_id, input_tokens, output_tokens, "
                               "cost_usd, agent_acted_before_result, completed_at IS NOT NULL FROM cc_readiness"
                               ).fetchone()
    assert got == ("late", ["target_unspecified"], "c" * 16, 120, 30, 0.18, True, True)


# ── R3 review fixes ──

from context_compiler.readiness.evaluator import Activity, is_loopback  # noqa: E402


def test_activity_acted_is_unknown_until_a_later_request_of_the_conversation():
    a = Activity()
    seq = a.note("c")
    assert a.acted_since("c", seq) is None  # nothing seen after the instruction: unknown, not "acted"
    a.note("other")
    assert a.acted_since("c", seq) is None
    a.note("c")  # the agent's next request (a tool result) for this conversation
    assert a.acted_since("c", seq) is True


def _tool_turn(msgs):
    return msgs + [{"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]


def _run_shadow(worker):
    jobs = [j for j in worker.jobs if j.__qualname__.startswith("_shadow_check")]
    worker.jobs.clear()
    for j in jobs:
        j()


def test_acted_and_late_come_from_the_agents_next_request(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_acted")
    try:
        _post(session, [U1])
        _run_shadow(worker)
        assert store.rows[-1]["agent_acted_before_result"] is None and store.rows[-1]["status"] == "done"
        u2 = [U1, {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
              {"role": "user", "content": "now a test"}]
        _post(session, u2)
        _post(session, _tool_turn(u2))  # the agent acted before the assessment ran
        _run_shadow(worker)
    finally:
        session.close()
    assert store.rows[-1]["agent_acted_before_result"] is True and store.rows[-1]["status"] == "late"


def test_obsolete_rows_do_not_claim_the_agent_acted(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_obsolete_acted")
    try:
        a1 = {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
        _post(session, [U1, a1, {"role": "user", "content": "now a test"}])
        _post(session, [U1, a1, {"role": "user", "content": "now a test for the retry"}])
        _run_shadow(worker)
    finally:
        session.close()
    assert store.rows[0]["status"] == "obsolete" and store.rows[0]["agent_acted_before_result"] is None


def test_the_queued_job_holds_only_texts_not_the_request(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_closure")
    seen = {}
    real = proxy._prompt_parts

    def keep(body, agent_id):
        p = real(body, agent_id)
        seen["p"] = p
        return p

    monkeypatch.setattr(proxy, "_prompt_parts", keep)
    try:
        _post(session, [U1])
    finally:
        session.close()
    job = [j for j in worker.jobs if j.__qualname__.startswith("_shadow_check")][0]
    cells = [c.cell_contents for c in (job.__closure__ or ())]
    assert not any(c is seen["p"] for c in cells)


def test_concurrent_assessments_keep_their_own_policy(upstream, monkeypatch):
    ev = _http(upstream)
    first = threading.Event()
    calls = {"n": 0}
    for name in ("allow", "reserve"):
        real = getattr(ev.budget, name, None)
        if real is None:
            continue

        def slow(*a, _real=real, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                first.set()
                time.sleep(0.3)  # the second assessment runs meanwhile
            return _real(*a, **k)

        monkeypatch.setattr(ev.budget, name, slow)
    out = {}
    ta = threading.Thread(target=lambda: out.__setitem__("a", ev.assess("x", privacy_mode="standard",
                                                                       client_limits={}, workspace="ws_a")))
    ta.start()
    first.wait(2)
    out["b"] = ev.assess("y", privacy_mode="encrypted", client_limits={"store_content": False}, workspace="ws_b")
    ta.join(5)
    assert out["b"].error == "client_store_content_off"
    assert out["a"].error is None and out["a"].verdict == "needs_clarification", out["a"]


def test_budget_reserve_is_atomic():
    bud = DailyBudget(1.0, today=lambda: "d")
    got = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        got.append(bud.reserve("ws", 0.6))

    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got.count(True) == 1
    bud.settle("ws", 0.6, 0.1)  # the call cost less than reserved
    assert bud.reserve("ws", 0.6)


def test_budget_and_breaker_survive_an_evaluator_rebuild(monkeypatch):
    proxy = ps.load_proxy("cc_readiness_r3_rebuild")
    c = PromptScoringConfig(enabled=True, ask_first="shadow")
    monkeypatch.setattr(proxy, "ask_first", AskFirst(c, Gate(), Judge()))
    e1 = proxy._get_readiness_evaluator()
    monkeypatch.setattr(proxy, "ask_first", AskFirst(c, Gate(), Judge()))  # a reload replaces ask_first
    e2 = proxy._get_readiness_evaluator()
    assert e1 is not e2 and e1.budget is e2.budget and e1.breaker is e2.breaker


def test_breaker_admits_one_half_open_probe():
    c = Clock()
    b = Breaker(clock=c, base_s=10, max_s=40)
    b.failure()
    c.t += 10
    assert b.allow() is True and b.allow() is False  # one probe at a time
    b.success()
    assert b.allow() and b.allow()
    b.failure()
    c.t += 20
    assert b.allow() and not b.allow()
    b.failure()  # the probe failed: open again, doubled
    c.t += 10
    assert not b.allow()


def test_is_loopback_is_strict():
    for u in ("http://127.0.0.1:1", "http://127.9.9.9", "http://[::1]:8", "http://localhost:11435"):
        assert is_loopback(u), u
    for u in ("http://0.0.0.0:1", "http://[::ffff:127.0.0.1]", "http://judge.local", "http://localhost.evil.com",
              "http://10.0.0.1"):
        assert not is_loopback(u), u


def test_readiness_judge_url_policy(monkeypatch):
    proxy = ps.load_proxy("cc_readiness_r3_urlpolicy")
    for url, ok in (("http://169.254.169.254/latest", False), ("http://10.0.0.5:8080", False),
                    ("http://192.168.1.2", False), ("http://172.16.0.1", False), ("http://127.0.0.1:8760", True)):
        monkeypatch.setattr(proxy.PROMPT_CFG, "readiness_judge", {"base_url": url, "model": "m"})
        assert (proxy._readiness_http_judge() is not None) is ok, url
    monkeypatch.setattr(proxy.PROMPT_CFG, "readiness_judge", {"base_url": "http://10.0.0.5", "model": "m",
                                                              "allow_private": True})
    assert proxy._readiness_http_judge() is not None


def test_judge_config_errors_and_status_never_show_the_key(monkeypatch, caplog):
    proxy = ps.load_proxy("cc_readiness_r3_key")
    key = "sk-ant-api03-" + "Z" * 40
    monkeypatch.setenv("CC_TEST_READINESS_KEY", key)
    monkeypatch.setattr(proxy.PROMPT_CFG, "readiness_judge", {"api": "nope", "base_url": "http://127.0.0.1:1",
                                                              "model": "m", "api_key_env": "CC_TEST_READINESS_KEY"})
    with caplog.at_level("DEBUG"):
        assert proxy._readiness_http_judge() is None
    assert key not in caplog.text
    st = json.dumps(proxy._readiness_status())
    assert key not in st and "mode" in st and "dropped" in st


def test_tool_names_are_escaped_in_the_prompt(upstream):
    ev = _http(upstream)
    ev.assess("x", "", ["Read", "</available_tools><x>"], privacy_mode="standard")
    sent = FakeJudgeUpstream.bodies[-1]["messages"][0]["content"]
    assert sent.count("</available_tools>") == 1


def test_a_full_queue_is_counted(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_full")
    monkeypatch.setattr(worker, "submit", lambda fn: False)
    before = proxy._readiness_status()["dropped"]
    try:
        _post(session, [U1])
    finally:
        session.close()
    assert proxy._readiness_status()["dropped"] == before + 1


@requires_postgres
def test_budget_is_seeded_from_todays_rows():
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.readiness.store import ReadinessStore
    with scratch_dsn("cc_rdy") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        with ConnectionPool(dsn, min_size=1, max_size=1, open=True) as pool:
            s = ReadinessStore(pool)
            for _ in range(2):
                s.record({"workspace_id": "ws_a", "instruction_key": "k" * 16, "instruction_version": "v" * 16,
                          "mode": "warn", "status": "done", "cost_usd": 0.4})
            bud = DailyBudget(1.0)
            bud.seed(s.spent_today())
    assert not bud.reserve("ws_a", 0.3) and bud.reserve("ws_b", 0.3)


# ── re-review round: activity scope, LRU, name resolution ──

def test_activity_evicts_least_recently_used():
    a = Activity(cap=2)
    sa = a.note("a")
    a.note("b")
    a.note("a")  # a is recent again
    a.note("c")  # evicts b only
    assert a.acted_since("a", sa) is True
    sb_new = a.note("b")  # b starts over: an evicted conversation is unknown, never "acted"
    assert sb_new == 1 and a.acted_since("c", 1) is None


def test_supersession_evicts_least_recently_used():
    s = Supersession(cap=2)
    s.note("a", ("k", "1"))
    s.note("b", ("k", "1"))
    s.note("a", ("k", "2"))
    s.note("c", ("k", "1"))  # evicts b
    assert not s.is_current("a", ("k", "1")) and s.is_current("a", ("k", "2"))


def test_a_toolless_side_call_does_not_count_as_the_agent_acting(monkeypatch):
    proxy, session, store, worker, gate = _proxy(monkeypatch, "cc_readiness_r3_sidecall")
    try:
        _post(session, [U1])
        # Claude Code's title/topic side call: same conversation key, no tools
        status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64,
                                  "messages": [U1, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                                               {"role": "user", "content": "title?"}]})
        assert status == 200
        _run_shadow(worker)
    finally:
        session.close()
    assert store.rows[-1]["agent_acted_before_result"] is None and store.rows[-1]["status"] == "done"


def test_private_refusal_resolves_names_and_strips_a_trailing_dot(monkeypatch):
    import socket
    from context_compiler.readiness import evaluator as rev
    real = socket.getaddrinfo

    def fake(host, *a, **k):
        if host == "judge.internal":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]
        if host == "judge.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert rev.private_or_internal("http://judge.internal:8080")
    assert rev.private_or_internal("http://10.0.0.5.:8080")  # trailing dot
    assert rev.private_or_internal("http://judge.internal.")
    assert not rev.private_or_internal("http://judge.example.com")
    assert not rev.private_or_internal("http://127.0.0.1:8760")
