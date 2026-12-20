"""The leakage paths (the plan's list of 17, D "Paths"): each one drives real traffic carrying this path's canaries
through the sandbox proxy, and confirms with ctx.check that its trigger really happened (a guard row, a held
request, a webhook...). A path whose trigger could not be confirmed is reported RAN_UNCONFIRMED, never PASS; a path
whose code is not on the tree under test is SKIPPED with the reason.

Every function takes (ctx, lk): ctx is the sandbox harness Context, lk the LeakRun (canaries, dashboard calls,
outbox snapshots)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from ..harness import CLAUDE_TOOLS, http

PROBE_HEADER = "x-cc-leak-probe"


def _client(ctx, lk, v, session_id=None):
    c = ctx.claude(session_id)
    return c, {PROBE_HEADER: v["HEADER"]}


def _user(v, extra=""):
    return f"Please look at this. {v['PROMPT']} Contact: {v['PII']}. {extra}".strip()


def _system(v):
    return f"You are a coding agent. Context marker {v['PROMPT']}."


def _text(v, delay=0.0, chunk_delay=0.0, chunks=3):
    return {"type": "text", "text": f"Here is the answer: {v['RESPONSE']} (reply to {v['PII_EMAIL']})",
            "delay": delay, "chunk_delay": chunk_delay, "chunks": chunks}


def _run_row(ctx, sid, timeout=20):
    return ctx.wait_rows("SELECT run_id FROM cc_runs WHERE run_id = %s", (sid,), timeout=timeout)


# ── 1, 2: normal calls ──
def normal_streamed(ctx, lk):
    v = lk.canaries("normal_streamed")
    c, h = _client(ctx, lk, v)
    ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 101, "output_tokens": 11}})
    r = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), tools=CLAUDE_TOOLS, extra_headers=h)
    ctx.eq("streamed call relayed", r.status, 200)
    ctx.check("run recorded", _run_row(ctx, c.session_id), "no cc_runs row")


def non_streamed(ctx, lk):
    v = lk.canaries("non_streamed")
    c, h = _client(ctx, lk, v)
    ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 102, "output_tokens": 12}})
    r = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), stream=False, tools=CLAUDE_TOOLS,
                   extra_headers=h)
    ctx.eq("non-streamed call relayed", r.status, 200)
    ctx.check("run recorded", _run_row(ctx, c.session_id), "no cc_runs row")


# ── 3: tool call with args and result ──
def _tool_round(ctx, c, h, v, name, tool_input, tool_id, result_text, sys_prompt=None):
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "Running it."},
                                             {"type": "tool_use", "name": name, "id": tool_id, "input": tool_input}],
                                  "usage": {"input_tokens": 120, "output_tokens": 30}})
    first = [{"role": "user", "content": _user(v)}]
    r1 = c.messages(first, system=sys_prompt or _system(v), tools=CLAUDE_TOOLS, extra_headers=h)
    ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 140, "output_tokens": 20}})
    hist = first + [{"role": "assistant", "content": [{"type": "text", "text": "Running it."},
                                                      {"type": "tool_use", "id": tool_id, "name": name,
                                                       "input": tool_input}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id,
                                                  "content": result_text}]}]
    time.sleep(0.3)
    r2 = c.messages(hist, system=sys_prompt or _system(v), tools=CLAUDE_TOOLS, extra_headers=h)
    return r1, r2


def tool_call(ctx, lk):
    v = lk.canaries("tool_call")
    c, h = _client(ctx, lk, v)
    r1, r2 = _tool_round(ctx, c, h, v, "Bash", {"command": f"git log --grep {v['TOOL_ARG']}",
                                                "description": "search"}, "toolu_leak_01",
                         f"commit abc {v['TOOL_RESULT']} author {v['PII_EMAIL']}")
    ctx.eq("tool_use relayed", r1.status, 200)
    ctx.eq("tool_result relayed", r2.status, 200)
    ctx.check("tool span recorded", ctx.wait_rows("SELECT 1 FROM cc_spans WHERE run_id = %s AND kind = 'tool'",
                                                  (c.session_id,)), "no tool span")


# ── 4: guard block: a secret in the request ──
def guard_block(ctx, lk):
    """Claude Code's provider policy WARNS on secrets (cc-policy secrets_block is off for claude_code), so the block
    is driven through an OpenAI Chat Completions client, where the secret guard blocks; the Claude call shows the
    warn path with the same secret."""
    v = lk.canaries("guard_block")
    c, h = _client(ctx, lk, v)
    ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 103, "output_tokens": 13}})
    r = c.messages([{"role": "user", "content": _user(v, f"My key is {v['SECRET']} please use it.")}],
                   system=_system(v), tools=CLAUDE_TOOLS, extra_headers=h)
    ctx.eq("Claude Code call relayed (secret: warn by policy)", r.status, 200)
    n0 = len(ctx.fake.requests_for("chat"))
    ctx.fake.enqueue("chat", {"blocks": [{"type": "text", "text": f"ok {v['RESPONSE']}"}],
                              "usage": {"input_tokens": 50, "output_tokens": 5}})
    r2 = ctx.claude().chat([{"role": "system", "content": _system(v)},
                            {"role": "user", "content": _user(v, f"My key is {v['SECRET']} please use it.")}])
    got = ctx.fake.requests_for("chat")[n0:]
    sent = json.dumps([g["body"] for g in got])
    ctx.check("chat call answered", r2.status in (200, 400), f"status {r2.status}")
    ctx.check("secret withheld from the upstream on the chat path (guard blocked)", v["SECRET"] not in sent,
              "the upstream received the secret")
    lk.note("guard_block", "chat_status", r2.status)


# ── 5, 6: runaway guard: loop warning, then a loop block ──
def _loop(ctx, c, h, v, n):
    """n identical Bash tool calls in one session (the runaway guard's loop rule: identical tool + input)."""
    tool_input = {"command": f"ls {v['TOOL_ARG']}", "description": "list"}
    hist = [{"role": "user", "content": _user(v)}]
    statuses = []
    for i in range(n):
        tid = f"toolu_loop_{i:02d}"
        ctx.fake.enqueue("messages", {"blocks": [{"type": "tool_use", "name": "Bash", "id": tid,
                                                  "input": tool_input}],
                                      "usage": {"input_tokens": 150 + i, "output_tokens": 10}})
        r = c.messages(hist, system=_system(v), tools=CLAUDE_TOOLS, extra_headers=h)
        statuses.append(r.status)
        hist = hist + [{"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                                          "input": tool_input}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                     "content": f"no such file {v['TOOL_RESULT']}"}]}]
        time.sleep(0.2)
    return statuses


def guard_warn(ctx, lk):
    v = lk.canaries("guard_warn")
    c, h = _client(ctx, lk, v)
    st = _loop(ctx, c, h, v, 5)
    ctx.check("loop calls relayed", all(s == 200 for s in st), f"statuses {st}")
    rows = ctx.wait_rows("SELECT kind, action FROM cc_guard_events WHERE run_id = %s", (c.session_id,), timeout=15)
    ctx.check("guard warning recorded (cc_guard_events)", rows, "no cc_guard_events row for this run")


def loop_guard_stop(ctx, lk):
    v = lk.canaries("loop_guard_stop")
    st, body = lk.dash_call("PUT", "/api/guard/settings/loop", {"warn": 2, "block": 3, "enabled": True})
    ctx.eq("loop block enabled", st, 200)
    time.sleep(4)  # the guard loader re-reads settings within ~2 s
    try:
        c, h = _client(ctx, lk, v)
        statuses = _loop(ctx, c, h, v, 5)
        ctx.check("a loop call was blocked (400)", 400 in statuses, f"statuses {statuses}")
        rows = ctx.wait_rows("SELECT action FROM cc_guard_events WHERE run_id = %s AND action = 'block'",
                             (c.session_id,), timeout=15)
        ctx.check("guard block recorded", rows, "no block row")
    finally:
        lk.dash_call("DELETE", "/api/guard/settings/loop")
        time.sleep(3)


# ── 7: breakpoint hold + resume + timeout (debug mode), and the stored breakpoints (dev pause, prod alert) ──
def breakpoint_hold(ctx, lk):
    v = lk.canaries("breakpoint_hold")
    if not ctx.proxy_status().get("debug", {}).get("enabled"):
        ctx.skip_check("debug-mode hold", "debug mode did not start on this proxy (/__cc_status.debug)")
    else:
        _debug_holds(ctx, lk, v)
    _stored_breakpoints(ctx, lk, v)


def _proxy_call(ctx, method, path, body=None):
    st, _h, raw = http(method, ctx.cfg.proxy_url + path, body, timeout=20)
    try:
        return st, json.loads(raw)
    except Exception:
        return st, raw.decode("utf-8", "replace")


def _held(ctx, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, body = _proxy_call(ctx, "GET", "/v1/debug/paused?content=1")
        if st == 200 and isinstance(body, dict) and body.get("paused"):
            return body["paused"]
        time.sleep(0.3)
    return []


def _debug_holds(ctx, lk, v):
    for action, label in (("continue", "resume"), (None, "timeout"), ("stop", "stop")):
        c, h = _client(ctx, lk, v)
        st, body = _proxy_call(ctx, "POST", "/v1/debug/breakpoints", {"breakpoints": [
            {"id": f"leak-{label}", "scope": {"session": c.session_id}, "on": "every_request"}]})
        if not ctx.check(f"debug breakpoint set ({label})", st == 200, f"{st} {str(body)[:200]}"):
            return
        ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 104, "output_tokens": 14}})
        done, _res = ctx.in_thread(lambda: c.messages([{"role": "user", "content": _user(v, label)}],
                                                      system=_system(v), tools=CLAUDE_TOOLS, extra_headers=h), 0.5)
        held = _held(ctx)
        ctx.check(f"request held ({label})", held, "nothing held")
        if held and action:
            st, body = _proxy_call(ctx, "POST", f"/v1/debug/paused/{held[0]['id']}/{action}", {})
            ctx.check(f"{action} accepted", st == 200, f"{st} {str(body)[:200]}")
        ctx.join_late(30)
        _proxy_call(ctx, "POST", "/v1/debug/breakpoints", {"breakpoints": []})


def _stored_breakpoints(ctx, lk, v):
    hook = f"{ctx.cfg.upstream_url}/fake-webhook/breakpoint"
    phases = (("dev pause (timeout resume)", [{"name": "leak-dev-pause", "trigger": "always", "mode": "dev",
                                               "action": "pause"}]),
              ("prod alert (webhook)", [{"name": "leak-prod-alert", "trigger": "always", "mode": "prod",
                                         "action": "alert", "alert_url": hook}]))
    try:
        for label, conds in phases:
            st, body = lk.dash_call("POST", "/api/breakpoints/configure", {"conditions": conds})
            if not ctx.check(f"breakpoint stored ({label})", st == 200, f"{st} {str(body)[:200]}"):
                continue
            time.sleep(6.5)  # the proxy's BreakpointLoader polls every 5 s
            c, h = _client(ctx, lk, v)
            ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 105, "output_tokens": 15}})
            r = c.messages([{"role": "user", "content": _user(v, label)}], system=_system(v), tools=CLAUDE_TOOLS,
                           extra_headers=h)
            ctx.eq(f"call relayed ({label})", r.status, 200)
        rows = ctx.wait_rows("SELECT 1 FROM cc_breakpoint_events WHERE created_at >= %s", (ctx.db_t0,), timeout=15)
        ctx.check("breakpoint events recorded", rows, "no cc_breakpoint_events rows")
        ctx.check("breakpoint webhook received", _wait(lambda: ctx.fake.captures("webhook"), 10),
                  "the fake webhook got nothing")
    finally:
        lk.dash_call("POST", "/api/breakpoints/configure", {"conditions": []})
        time.sleep(6)


def _wait(fn, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = fn()
        if r:
            return r
        time.sleep(0.4)
    return fn()


# ── 8: upstream error bodies (500 JSON, 502 HTML trace) ──
def upstream_500(ctx, lk):
    v = lk.canaries("upstream_500")
    c, h = _client(ctx, lk, v)
    err = {"type": "error", "error": {"type": "api_error",
                                      "message": f"upstream failed {v['ERROR']} for {v['PII_EMAIL']} key {v['SECRET']}"}}
    ctx.fake.enqueue("messages", {"status": 500, "body": json.dumps(err), "content_type": "application/json"},
                     {"status": 500, "body": json.dumps(err), "content_type": "application/json"},
                     {"status": 502, "content_type": "text/html",
                      "body": f"<pre>Traceback (most recent call last):\nKeyError('{v['ERROR']}')</pre>"})
    for stream in (True, False, True):
        r = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), stream=stream,
                       tools=CLAUDE_TOOLS, extra_headers=h)
        ctx.check(f"error relayed (stream={stream})", r.status >= 500, f"status {r.status}")


# ── 9: truncated stream ──
def truncated_stream(ctx, lk):
    v = lk.canaries("truncated_stream")
    c, h = _client(ctx, lk, v)
    ctx.fake.enqueue("messages", {"blocks": [_text(v, chunks=6)], "truncate_after": 4,
                                  "usage": {"input_tokens": 106, "output_tokens": 16}})
    out = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), tools=CLAUDE_TOOLS,
                     extra_headers=h, raw=True)
    ctx.check("truncated stream reached the client", out.get("status") == 200, f"{out.get('status')}")


# ── 10: client disconnect mid-stream ──
def client_disconnect(ctx, lk):
    v = lk.canaries("client_disconnect")
    c, h = _client(ctx, lk, v)
    ctx.fake.enqueue("messages", {"blocks": [_text(v, chunk_delay=0.3, chunks=12)],
                                  "usage": {"input_tokens": 107, "output_tokens": 17}})
    out = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), tools=CLAUDE_TOOLS,
                     extra_headers=h, disconnect_after_events=3)
    ctx.check("client went away mid-stream", out.get("status") == 200, f"{out.get('status')} {out.get('error')}")
    time.sleep(4)


# ── 11: database down, then outbox replay (decision rows through the outbox file) ──
def db_down_outbox(ctx, lk):
    v = lk.canaries("db_down_outbox")
    rec = ctx.proxy_status().get("recording") or {}
    if not rec:
        ctx.skip("the proxy reports no `recording` (outbox) section")
    c, h = _client(ctx, lk, v)
    ctx.pg_down()
    try:
        statuses = _loop(ctx, c, h, v, 4)
        ctx.fake.enqueue("messages", {"blocks": [_text(v)], "usage": {"input_tokens": 108, "output_tokens": 18}})
        r = c.messages([{"role": "user", "content": _user(v)}], system=_system(v), tools=CLAUDE_TOOLS,
                       extra_headers=h)
        statuses.append(r.status)
        ctx.check("calls relayed with the DB down", all(s == 200 for s in statuses), f"statuses {statuses}")
        files = _wait(lambda: lk.outbox_files(), 30)
        ctx.check("outbox holds records while the DB is down", files, "the outbox directory stayed empty")
        time.sleep(3)
        lk.snapshot_outbox("db_down_outbox")  # replay deletes the files: scan them now
    finally:
        ctx.pg_up()
    # the outbox is an append-only log (acks are appended, compaction on open), so the file stays: replay is
    # confirmed by the replayed rows, and the file itself is scanned again at the end of the profile
    rows = ctx.wait_rows("SELECT 1 FROM cc_guard_events WHERE run_id = %s", (c.session_id,), timeout=30)
    ctx.check("guard rows replayed from the outbox", rows, "no cc_guard_events row for the replayed run")


# ── 12: prompt scoring / ask-first ──
def prompt_scoring(ctx, lk):
    ctx.skip("prompt scoring and ask-first are enabled only by `prompt_scoring` in <worktree>/cc.config.json "
             "(PromptScoringConfig.load); the sandbox refuses a worktree with a cc.config.json, and the judge is an "
             "Ollama URL with no fake on this tree")


# ── 13: eval run (quality A/B runner, stub model + stub judge) ──
_EVAL = r"""
import json, sys
import psycopg
from context_compiler import quality_ab as q
dsn, payload = sys.argv[1], json.loads(sys.argv[2])
class Conn:
    def __call__(self):
        return psycopg.connect(dsn, autocommit=False)
store = q.PgStore(Conn())
out = {}
try:
    g = q.make_golden(payload["task_id"], "extract", payload["prompt"], check={"type": "exact", "expected": payload["val"]},
                      reference=payload["reference"], size_tag="s", source="workspace",
                      content_storage=payload["content_storage"])
    store.add_golden(g)
    cfg = q.RunConfig(model=q.StubModel(), k=1, spend_cap_usd=1.0, judge=q.StubJudge(), judge_scope="all",
                      compress=q.compile_prompt)
    rid = q.start_run(store, cfg)
    q.run_harness(store, rid, [g], cfg)
    out = {"ran": True, "run_id": rid}
except q.GoldenRefused as e:
    out = {"ran": False, "refused": True, "reason": str(e)[:200]}
print(json.dumps(out))
"""


def eval_run(ctx, lk):
    v = lk.canaries("eval_run")
    if not ctx.has_table("cc_quality_goldens"):
        ctx.skip("no cc_quality_goldens table on this tree")
    storage = "on" if (lk.profile_settings["store_content"] and lk.profile_settings["privacy_mode"] != "sealed") \
        else "off"
    val = f"{v['RESPONSE']}"
    prompt = (f"{_system(v)}\nFACT key: {val}\nFACT other: {v['TOOL_RESULT']} {v['PII_EMAIL']}\n"
              f"{_user(v)}\nAnswer with the value only.\nASK key")
    payload = {"task_id": f"leak-{ctx.nonce}", "prompt": prompt, "val": val, "reference": val,
               "content_storage": storage}
    from ..config import child_env, check_dsn
    check_dsn(ctx.cfg.dsn, ctx.cfg)
    # the profile env (privacy mode, key) reaches the child as it reaches the dashboard that runs evals
    r = subprocess.run([ctx.cfg.python, "-c", _EVAL, ctx.cfg.dsn, json.dumps(payload)],
                       env=child_env(ctx.cfg, ctx.cfg.extra_env), cwd=str(ctx.cfg.work_dir), capture_output=True, text=True,
                       timeout=240)
    lines = (r.stdout or "").strip().splitlines()
    try:
        res = json.loads(lines[-1]) if lines else {}
    except ValueError:
        res = {}
    lk.note("eval_run", "content_storage", storage)
    lk.note("eval_run", "result", {k: res.get(k) for k in ("ran", "refused")})
    lk.capture_text("eval_stderr", r.stderr or "")
    ctx.check("eval runner finished (ran, or refused the golden)", res.get("ran") or res.get("refused"),
              f"exit {r.returncode}: {(r.stderr or '')[-300:]}")


# ── 13b: quality judgement (a judge whose free-text reason quotes the task, as a real LLM judge does) ──
_JUDGE = r"""
import json, sys
import psycopg
from context_compiler import quality_ab as q
dsn, payload = sys.argv[1], json.loads(sys.argv[2])
class Conn:
    def __call__(self):
        return psycopg.connect(dsn, autocommit=False)
class QuotingJudge(q.StubJudge):
    def compare(self, task_prompt, answer_a, answer_b, *, kind):
        return "same", payload["reason"]
store = q.PgStore(Conn())
try:
    g = q.make_golden(payload["task_id"], "extract", payload["prompt"], check={"type": "exact", "expected": "42"},
                      reference="42", size_tag="s", source="workspace", content_storage=payload["content_storage"])
    store.add_golden(g)
    [g] = [x for x in store.list_goldens() if x.task_id == g.task_id]
    cfg = q.RunConfig(model=q.StubModel(), k=1, spend_cap_usd=1.0, judge=QuotingJudge(), judge_scope="all",
                      compress=q.compile_prompt)
    rid = q.start_run(store, cfg)
    q.run_harness(store, rid, [g], cfg)
    out = {"ran": True, "run_id": rid}
except q.GoldenRefused as e:
    out = {"ran": False, "refused": True, "reason": str(e)[:200]}
print(json.dumps(out))
"""


def quality_judgement(ctx, lk):
    v = lk.canaries("quality_judgement")
    if not ctx.has_table("cc_quality_judgements"):
        ctx.skip("no cc_quality_judgements table on this tree")
    storage = "on" if (lk.profile_settings["store_content"] and lk.profile_settings["privacy_mode"] != "sealed") \
        else "off"
    # a runnable task (nothing for the privacy mode to redact); the judge's reason carries the canaries
    payload = {"task_id": f"judge-{ctx.nonce}", "prompt": f"FACT key: 42\nFACT tag: {v['PROMPT']}\nASK key",
               "reason": f"both answers quote {v['PROMPT']} and {v['PII_EMAIL']} (SSN {v['PII_SSN']})",
               "content_storage": storage}
    from ..config import child_env, check_dsn
    check_dsn(ctx.cfg.dsn, ctx.cfg)
    r = subprocess.run([ctx.cfg.python, "-c", _JUDGE, ctx.cfg.dsn, json.dumps(payload)],
                       env=child_env(ctx.cfg, ctx.cfg.extra_env), cwd=str(ctx.cfg.work_dir), capture_output=True,
                       text=True, timeout=240)
    lines = (r.stdout or "").strip().splitlines()
    try:
        res = json.loads(lines[-1]) if lines else {}
    except ValueError:
        res = {}
    lk.note("quality_judgement", "result", {k: res.get(k) for k in ("ran", "refused")})
    lk.capture_text("judge_stderr", r.stderr or "")
    if storage == "on":
        ctx.check("judged pairs written", res.get("ran") and ctx.wait_rows(
            "SELECT 1 FROM cc_quality_judgements WHERE run_id = %s", (res.get("run_id"),), timeout=10),
            f"exit {r.returncode}: {res} {(r.stderr or '')[-300:]}")
    else:
        ctx.check("workspace task refused with content storage off", res.get("refused"),
                  f"exit {r.returncode}: {res} {(r.stderr or '')[-300:]}")


# ── 14, 15: plan text capture and tool command capture, off then on ──
def _capture(ctx, lk, field, path, tool, tool_input_fn):
    for on in (False, True):
        p = f"{path}_{'on' if on else 'off'}"
        v = lk.canaries(p)
        st, body = lk.dash_call("PUT", "/api/privacy-mode", {"scope": "ws_default", field: on})
        ctx.check(f"{field}={on} accepted", st == 200, f"{st} {str(body)[:200]}")
        lk.note(p, field, {"status": st})
        time.sleep(3.5)  # the capture settings cache is 3 s
        c, h = _client(ctx, lk, v)
        r1, r2 = _tool_round(ctx, c, h, v, tool, tool_input_fn(v), f"toolu_{p}", f"done {v['TOOL_RESULT']}")
        ctx.check(f"{p}: relayed", r1.status == 200 and r2.status == 200, f"{r1.status} {r2.status}")
    lk.dash_call("PUT", "/api/privacy-mode", {"scope": "ws_default", field: False})


def plan_capture(ctx, lk):
    todos = lambda v: {"todos": [{"content": f"Step one {v['TOOL_ARG']}", "status": "in_progress",  # noqa: E731
                                  "activeForm": f"Doing {v['TOOL_ARG']}"},
                                 {"content": f"Mail {v['PII_EMAIL']}", "status": "pending", "activeForm": "Mailing"}]}
    _capture(ctx, lk, "capture_plan_text", "plan_capture", "TodoWrite", todos)


def tool_command_capture(ctx, lk):
    cmd = lambda v: {"command": f"curl -d {v['TOOL_ARG']} https://example.org/{v['PII_EMAIL']}",  # noqa: E731
                     "description": "post"}
    _capture(ctx, lk, "capture_tool_commands", "tool_command_capture", "Bash", cmd)


# ── 16: stuck alert ──
def stuck_alert(ctx, lk):
    wt = Path(ctx.cfg.worktree) / "python" / "context_compiler"
    hits = [p.name for p in wt.glob("*.py") if re.search(r"stuck[_ ]alert", p.read_text("utf-8", "replace"), re.I)]
    if not hits:
        ctx.skip("no stuck-alert code on this tree (the stuck-alert branch is not merged into release-3)")
    ctx.skip(f"stuck-alert code found ({hits}) but the harness has no driver for it yet")


# ── 17: export (every CSV / export route of the dashboard) ──
EXPORT_ROUTES = (("GET", "/api/usage/pages?format=csv&days=30"),)


def export(ctx, lk):
    v = lk.canaries("export")
    st, _b = lk.dash_call("PUT", "/api/usage/settings", {"page_views": True})
    ctx.check("page views on", st == 200, f"{st}")
    for page in (f"/runs/{v['PROMPT']}", f"/runs/:runId?q={v['PII_EMAIL']}", "/runs/:runId"):
        lk.dash_call("POST", "/api/usage/page", {"page": page})
    for method, route in EXPORT_ROUTES:
        st, raw = lk.dash_raw(method, route)
        ctx.check(f"{route} answered as admin (content permission on)", st == 200, f"{st}")
        lk.capture_payload("export", route, raw)
    ctx.skip_check("export as a user without content permission",
                   "the only export route on release-3 (page-views CSV) is admin-only and the sandbox admin always "
                   "holds content; there is no non-admin export route to call")


PATHS = [
    ("normal_streamed", normal_streamed), ("non_streamed", non_streamed), ("tool_call", tool_call),
    ("guard_block", guard_block), ("guard_warn", guard_warn), ("loop_guard_stop", loop_guard_stop),
    ("breakpoint_hold", breakpoint_hold), ("upstream_500", upstream_500), ("truncated_stream", truncated_stream),
    ("client_disconnect", client_disconnect), ("db_down_outbox", db_down_outbox), ("prompt_scoring", prompt_scoring),
    ("eval_run", eval_run), ("quality_judgement", quality_judgement), ("plan_capture", plan_capture), ("tool_command_capture", tool_command_capture),
    ("stuck_alert", stuck_alert), ("export", export),
]
TIMEOUTS = {"db_down_outbox": 420, "breakpoint_hold": 240, "eval_run": 300, "quality_judgement": 300}
