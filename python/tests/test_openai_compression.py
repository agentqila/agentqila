"""OpenAI chat compression (C3 R3 wider context types, Task 7; plan docs/superpowers/plans/2026-10-23-c3-r3-context-types.md,
CT20 / CT21, measure M5).

The proxy (proxy/cc_proxy.py) compresses every compression slot of an OpenAI chat request through its interceptor, in
`compress_slots` order, as it compresses Anthropic traffic: a JSON tool message becomes TOON; resent history keeps the
bytes it was first sent with (the per-conversation reuse scope, keyed on the run's conversation key; across a restart,
the checkpoint pins); a body compression does not change is forwarded with its original bytes. Embedded hosts call the
Rust walker (`_core.compress_body`), which forwards the proxy's bytes. M5: a paired corpus of conversations rendered
in both shapes compresses slot for slot to the same text, and the OpenAI savings are at least 99 % of the Anthropic
ones."""
from __future__ import annotations

import http.client
import json
import time

import pytest

import proxy_session as ps
from context_compiler import _core
from context_compiler.interceptor import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace import TraceWriter

if not hasattr(_core, "compress_body"):
    pytest.skip("core built without compress_body", allow_module_level=True)

OAI = "/v1/chat/completions"
ANT = "/v1/messages"
UA = {"User-Agent": "openai-python/1.50.0"}


def oai_reply(text="ok"):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def rows_json(tag, n=40):
    return json.dumps([{"id": j, "name": f"{tag}-item-{j}", "status": "ok" if j % 3 else "late", "count": j * 7,
                        "owner": f"team-{j % 4}"} for j in range(n)], indent=2)


def log_text(tag, n=1500):
    """Tool output well over the 6,000-token selection trigger, about two topics (the task picks one)."""
    lines = []
    for i in range(n):
        if i % 2:
            lines.append(f"{tag} database migration step {i} moved schema rows of table t{i} to the archive.")
        else:
            lines.append(f"{tag} network request {i} to host h{i} timed out and was retried after a backoff.")
    return "\n".join(lines)


@pytest.fixture(autouse=True)
def _fresh_cache():
    _core.process_cache_clear()
    yield
    _core.process_cache_clear()


def _cc():
    """The proxy's interceptor as configured at import, at a fixed O2 and without PII redaction (nothing to redact)."""
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                              redact_pii=False, on_secrets="block", agent_id="claude-code",
                              metrics_sink=InMemorySink(), context_window=0, stable_history=True)


@pytest.fixture
def live(monkeypatch):
    mod = ps.load_proxy("cc_proxy_openai_compression")
    sink = ps.Sink()
    s = ps.start(mod, monkeypatch, TraceWriter(sink), cc=_cc())
    monkeypatch.setattr(mod, "_safety_overrides", lambda policy: (False, None))
    state = {"n": 0}

    def send(payload, path=OAI, raw=None):
        if path == OAI:
            ps.Upstream.next_json.append(oai_reply())
        before = len(ps.Upstream.bodies)
        data = raw if raw is not None else json.dumps(payload).encode()
        c = http.client.HTTPConnection(*s.addr, timeout=60)
        try:
            c.request("POST", path, body=data, headers={"Content-Type": "application/json",
                                                         "anthropic-version": "2023-06-01", **UA})
            r = c.getresponse()
            status = r.status
            r.read()
        finally:
            c.close()
        assert status == 200, status
        state["n"] += 1
        assert s.settle(state["n"])
        assert len(ps.Upstream.bodies) == before + 1
        return ps.Upstream.bodies[-1]

    yield mod, sink, send
    s.close()


def oai_conversation(tag, turns=1, tool=None, task="Which tables did the migration move?"):
    """An OpenAI chat conversation: a system prompt, the user's question, then `turns` tool calls with their results."""
    msgs = [{"role": "system", "content": "You are a careful assistant. Answer from the tool output only."},
            {"role": "user", "content": f"[{tag}] Look at the data files and tell me what changed."}]
    for i in range(turns):
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call_{tag}_{i}", "type": "function",
             "function": {"name": "Bash", "arguments": json.dumps({"command": f"cat data{i}.json"})}}]})
        msgs.append({"role": "tool", "tool_call_id": f"call_{tag}_{i}",
                     "content": tool(i) if tool else rows_json(f"{tag}{i}")})
    msgs.append({"role": "user", "content": task})
    return {"model": "gpt-4o", "messages": msgs}


# ---- the proxy ----

def test_a_json_tool_message_becomes_toon(live):
    _, sink, send = live
    body = oai_conversation("t1")
    fwd = json.loads(send(body))
    sent = fwd["messages"][3]["content"]
    assert sent != body["messages"][3]["content"]
    assert "[40]{" in sent and '"' not in sent, sent[:120]
    assert len(sent) < len(body["messages"][3]["content"]) / 2
    # arguments are scanned, never compressed: their bytes are the client's
    assert fwd["messages"][2]["tool_calls"][0]["function"]["arguments"] == body["messages"][2]["tool_calls"][0][
        "function"]["arguments"]
    comps = {r["component"]: r["action"] for r in sink.rows}
    assert comps.get("json_toon") == "applied" and comps.get("secret_guard") == "passed"


def test_resent_history_keeps_its_bytes_when_the_task_changes(live):
    _, _, send = live
    turn1 = oai_conversation("t2", tool=lambda i: log_text(f"r{i}"), task="Which tables did the migration move?")
    fwd1 = json.loads(send(turn1))
    tool1 = fwd1["messages"][3]["content"]
    assert len(tool1) < len(turn1["messages"][3]["content"]), "the selection must fire on turn 1"
    turn2 = json.loads(json.dumps(turn1))
    turn2["messages"] += [{"role": "assistant", "content": "The migration moved the archive tables."},
                          {"role": "user", "content": "Now: which network hosts timed out?"}]
    fwd2 = json.loads(send(turn2))
    # the same tool output under another task: without the reuse scope its selection would differ
    other = json.loads(_core.compress_body("openai_chat", json.dumps(turn2), json.dumps({"level": "O2",
                                                                                       "reuse_scope": "elsewhere"})))
    assert json.loads(other["body"])["messages"][3]["content"] != tool1, "the test needs the tasks to select differently"
    assert fwd2["messages"][:len(fwd1["messages"])] == fwd1["messages"], "resent history keeps its first bytes"


def test_an_unchanged_body_is_forwarded_with_its_original_bytes(live):
    _, _, send = live
    body = {"model": "gpt-4o", "messages": [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": "{\"command\": \"ls\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "README.md  src  tests"}]}
    raw = json.dumps(body, indent=2).encode()  # spacing the proxy would never write
    assert send(None, raw=raw) == raw


def test_a_failing_compression_forwards_the_guarded_body_uncompressed(live, monkeypatch):
    mod, sink, send = live
    secret = "AKIAIOSFODNN7EXAMPLE"
    body = oai_conversation("t3")
    body["messages"][1]["content"] = f"my key is {secret}"
    real = mod.cc.intercept_value
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("compiler down")
        return real(*a, **kw)

    monkeypatch.setattr(mod.cc, "intercept_value", flaky)
    fwd = send(body)
    assert secret.encode() not in fwd, "a compression failure never forwards unscanned"
    out = json.loads(fwd)
    assert out["messages"][3]["content"] == body["messages"][3]["content"], "forwarded uncompressed"
    assert [r for r in sink.rows if r["component"] == "compiler" and r["action"] == "error"]


def test_the_proxy_and_the_embedded_walker_forward_the_same_bytes(live):
    _, _, send = live
    bodies = [oai_conversation(f"p{k}", turns=k % 3 + 1) for k in range(6)]
    bodies.append({"model": "gpt-4o-mini", "temperature": 0.2, "messages": [
        {"role": "developer", "content": "Reply in English."},
        {"role": "user", "content": [{"type": "text", "text": "Describe the picture."},
                                     {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}]}]})
    for body in bodies:
        fwd = send(body)
        _core.process_cache_clear()
        emb = json.loads(_core.compress_body("openai_chat", json.dumps(body), json.dumps({"level": "O2"})))
        assert emb["error"] is None
        # `body` null: nothing was gained, so the original goes on as the exact bytes the client sent (db07a09eb)
        want = json.dumps(body).encode() if emb["body"] is None else emb["body"].encode("utf-8")
        assert fwd == want, body["messages"][1]
        _core.process_cache_clear()


# ---- M5: paired conversations, both shapes ----

def _paired(k):
    """Conversation k in both shapes: system prompt, user text, assistant text, tool calls with JSON / log / HTML
    results, a final user question."""
    sys_prompt = f"You are agent {k}. Use the tools, then answer briefly and cite the rows you used."
    first = f"[pair {k}] Review the deployment and summarise what failed."
    kinds = [lambda i: rows_json(f"k{k}t{i}", 30 + i),
             lambda i: "\n".join(f"[{t:04d}] INFO step {t} ok" if t % 7 else f"[{t:04d}] ERROR step {t} failed"
                                 for t in range(200 + 10 * i)),
             lambda i: "<html><body>" + "".join(f"<div class='row'><p>Release note {k}-{i}-{n}: fixed bug {n}.</p></div>"
                                                for n in range(60)) + "</body></html>"]
    ant = {"model": "claude-sonnet-4-5", "max_tokens": 256, "system": sys_prompt, "messages": [
        {"role": "user", "content": first}]}
    oai = {"model": "gpt-4o", "messages": [{"role": "system", "content": sys_prompt},
                                           {"role": "user", "content": first}]}
    for i in range(3):
        tid = f"toolu_{k}_{i}"
        out = kinds[(k + i) % 3](i)
        note = f"Checking part {i} of the deployment for pair {k}."
        ant["messages"] += [
            {"role": "assistant", "content": [{"type": "text", "text": note},
                                              {"type": "tool_use", "id": tid, "name": "Bash",
                                               "input": {"command": f"cat part{i}"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": out}]}]
        oai["messages"] += [
            {"role": "assistant", "content": note, "tool_calls": [
                {"id": tid, "type": "function",
                 "function": {"name": "Bash", "arguments": json.dumps({"command": f"cat part{i}"})}}]},
            {"role": "tool", "tool_call_id": tid, "content": out}]
    last = f"So for pair {k}, which steps failed and why?"
    ant["messages"].append({"role": "user", "content": last})
    oai["messages"].append({"role": "user", "content": last})
    return ant, oai


def _ant_slots(b):
    out = [b["system"]]
    for m in b["messages"]:
        c = m["content"]
        if isinstance(c, str):
            out.append(c)
        else:
            out += [x["text"] if x["type"] == "text" else x["content"] for x in c if x["type"] in ("text", "tool_result")]
    return out


def _oai_slots(b):
    out = []
    for m in b["messages"]:
        if isinstance(m.get("content"), str) and m["content"]:
            out.append(m["content"])
    return out


def _tokens(text):
    return len(text.encode("utf-8")) / 4


def test_m5_paired_conversations_save_as_much_on_openai(live):
    _, _, send = live
    pairs = [_paired(k) for k in range(30)]
    ant_fwd = [json.loads(send(a, path=ANT)) for a, _ in pairs]
    _core.process_cache_clear()  # the OpenAI shape compiles on its own, never from the Anthropic results
    oai_fwd = [json.loads(send(o, path=OAI)) for _, o in pairs]
    same = total = 0
    saved = {"anthropic": 0.0, "openai": 0.0}
    for (a, o), af, of in zip(pairs, ant_fwd, oai_fwd):
        sa, so = _ant_slots(af), _oai_slots(of)
        assert len(sa) == len(so)
        total += len(sa)
        same += sum(x == y for x, y in zip(sa, so))
        saved["anthropic"] += sum(map(_tokens, _ant_slots(a))) - sum(map(_tokens, sa))
        saved["openai"] += sum(map(_tokens, _oai_slots(o))) - sum(map(_tokens, so))
    ratio = saved["openai"] / saved["anthropic"]
    print(f"M5: {same}/{total} paired slots byte-identical; tokens saved anthropic={saved['anthropic']:.0f} "
          f"openai={saved['openai']:.0f} ratio={ratio:.4f}")
    assert same == total, "every paired slot compresses to the same text"
    assert saved["anthropic"] > 0 and ratio >= 0.99


# ---- across a restart: the checkpoint pins (docs/cache-recovery.md) ----

KEY = "cd" * 32
PAD_HIGH = 400_000


def _restart_payload(k, pad):
    """Request k of one OpenAI conversation: k tool calls with JSON results; `pad` bytes of tool definition move the
    adaptive level from O0 (request 1) to O2."""
    body = oai_conversation("restart", turns=k)
    body["messages"].pop()  # tool output last, as an agent loop sends it
    # An assistant note per turn with filler openers: the compiler changes only what it gains tokens on (db07a09eb), and
    # dropping filler is a gain from O2 up and none at O0/O1, so the level an item is first met at decides its bytes
    # (a JSON tool result is TOON at every level).
    msgs = []
    for m in body["messages"]:
        if m["role"] == "assistant" and m.get("tool_calls"):
            i = m["tool_calls"][0]["id"].rsplit("_", 1)[1]
            msgs.append({"role": "assistant", "content": f"In order to answer, please note that I will read data{i}.json. "
                         f"It is important to note that the file is small, and in order to be sure I will check it."})
        msgs.append(m)
    body["messages"] = msgs
    body["tools"] = [{"type": "function", "function": {"name": "pad", "description": "x" * pad,
                                                       "parameters": {"type": "object"}}}]
    return body


@pytest.fixture
def ckpt_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "1")
    monkeypatch.setenv("CC_CHECKPOINT_KEY", KEY)
    monkeypatch.delenv("CC_CHECKPOINT_STORE", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    _core.checkpoint_close(int(time.time()))

    def at(name):
        monkeypatch.setenv("CC_CHECKPOINT_DIR", str(tmp_path / name))
    yield at
    _core.checkpoint_close(int(time.time()))


class _Proc:
    """One proxy process: a fresh module with its own cc as configured at import (checkpoint on, adaptive level)."""

    def __init__(self, name, monkeypatch):
        self.mod = ps.load_proxy(name)
        self.s = ps.start(self.mod, monkeypatch, TraceWriter(ps.Sink()), cc=self.mod.cc)
        monkeypatch.setattr(self.mod, "_safety_overrides", lambda policy: (False, None))
        self.n = 0

    def send(self, payload):
        ps.Upstream.next_json.append(oai_reply())
        status, _ = self.s.post(payload, headers=UA, path=OAI)
        assert status == 200
        self.n += 1
        assert self.s.settle(self.n)
        return ps.Upstream.bodies[-1]

    def stop(self):
        self.s.close()
        assert self.mod._shutdown_checkpoint() is True


def test_an_openai_conversation_survives_a_restart(ckpt_env, monkeypatch):
    ckpt_env("control")
    control = _Proc("cc_proxy_oai_ckpt_control", monkeypatch)
    bodies = [control.send(_restart_payload(k, PAD_HIGH if k > 1 else 0)) for k in (1, 2, 3)]
    control.stop()
    _core.process_cache_clear()

    ckpt_env("restarted")
    before = _Proc("cc_proxy_oai_ckpt_before", monkeypatch)
    for k in (1, 2):
        before.send(_restart_payload(k, PAD_HIGH if k > 1 else 0))
    before.stop()
    _core.process_cache_clear()  # an in-process restart: the new process starts with an empty result cache
    after = _Proc("cc_proxy_oai_ckpt_after", monkeypatch)
    assert after.send(_restart_payload(3, PAD_HIGH)) == bodies[-1], "the restarted proxy forwards the same bytes"
    assert after.mod.CHECKPOINT.status()["pins"] > 0
    after.stop()

    # without the checkpoint the restart changes the bytes (the corpus exercises the problem)
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")
    _core.process_cache_clear()
    off = _Proc("cc_proxy_oai_ckpt_off", monkeypatch)
    for k in (1, 2):
        off.send(_restart_payload(k, PAD_HIGH if k > 1 else 0))
    off.s.close()
    _core.process_cache_clear()
    again = _Proc("cc_proxy_oai_ckpt_off_after", monkeypatch)
    assert again.send(_restart_payload(3, PAD_HIGH)) != bodies[-1]
    again.s.close()
