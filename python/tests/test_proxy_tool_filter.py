"""Slice 2 proxy (spec 6): tools a caller is not granted are removed before the provider sees them, a call to a
withheld tool never reaches the client (non-streamed or streamed, truncated or not, four request shapes), every
withheld or refused tool is recorded content-free, a withdrawal holds on the next request on both replicas, and local
mode is byte-identical. Database tests run on scratch Postgres databases (never ccdb)."""
from __future__ import annotations

import contextlib
import json
from _refusal import Refusal
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import _core, catalog, identity, tool_access
from context_compiler import catalog_store as store
from context_compiler import tool_access_store as tas
from context_compiler import workspace_store as ws
from context_compiler.trace import TraceWriter

USERS = [("alice", "admin", True), ("fin", "viewer", True), ("sup", "viewer", True)]
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
ARG = "argvalue7731"           # in every tool call's arguments: must never reach a record, a log or a trace
DESC = "descsecret5512"        # in every tool definition's description: likewise
TOOLS6 = ["refund_payment", "mcp__github__create_issue", "mcp__github__list_repos", "get_weather", "delete_ledger",
          "wire_transfer"]
ALLOWED = {"fin": {"refund_payment", "get_weather"},
           "sup": {"mcp__github__create_issue", "mcp__github__list_repos", "get_weather"},
           "unattributed": {"get_weather"}}
BASELINE_COMMIT = "78403ab"  # proxy/cc_proxy.py before the tool filter
BEARER = {"Authorization": "Bearer sk-ant-oat01-subscription"}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_tool_filter_test")


# ── request and reply shapes ─────────────────────────────────────────────────────────────────────────────────────

KINDS = ("anthropic", "chat", "legacy", "responses")
PATH = {"anthropic": "/v1/messages", "chat": "/v1/chat/completions", "legacy": "/v1/chat/completions",
        "responses": "/v1/responses"}


def _tool_def(kind, name):
    if kind == "anthropic":
        return {"name": name, "description": DESC, "input_schema": {"type": "object"}}
    if kind == "chat":
        return {"type": "function", "function": {"name": name, "description": DESC, "parameters": {"type": "object"}}}
    if kind == "legacy":
        return {"name": name, "description": DESC, "parameters": {"type": "object"}}
    return {"type": "function", "name": name, "description": DESC, "parameters": {"type": "object"}}


def _request(kind, names, stream=False, **extra):
    defs = [_tool_def(kind, n) for n in names]
    if kind == "anthropic":
        body = {"model": "claude-opus-5-5", "max_tokens": 64, "messages": [{"role": "user", "content": "go"}],
                "tools": defs}
    elif kind == "responses":
        body = {"model": "gpt-5", "input": "go", "tools": defs}
    else:
        body = {"model": "gpt-5", "messages": [{"role": "user", "content": "go"}],
                ("functions" if kind == "legacy" else "tools"): defs}
    if stream:
        body["stream"] = True
    body.update(extra)
    return body


def _args():
    return json.dumps({"note": ARG})


def _reply(kind, name):
    if kind == "anthropic":
        return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "Calling."},
                            {"type": "tool_use", "id": "toolu_1", "name": name, "input": {"note": ARG}}],
                "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5}}
    if kind == "chat":
        return {"id": "c1", "object": "chat.completion", "model": "gpt-5", "choices": [{
            "index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                                                                   "tool_calls": [{"id": "call_1", "type": "function",
                                                                                   "function": {"name": name, "arguments": _args()}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
    if kind == "legacy":
        return {"id": "c1", "object": "chat.completion", "model": "gpt-5", "choices": [{
            "index": 0, "finish_reason": "function_call",
            "message": {"role": "assistant", "content": None, "function_call": {"name": name, "arguments": _args()}}}]}
    return {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-5",
            "output": [{"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": name,
                        "arguments": _args(), "status": "completed"}]}


def _sse(events):
    out = []
    for name, data in events:
        out.append((f"event: {name}\n" if name else "") + "data: " + (data if isinstance(data, str) else json.dumps(data)) + "\n\n")
    return "".join(out).encode()


def _stream(kind, name):
    if kind == "anthropic":
        return _sse([
            ("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                                                                    "content": [], "model": "claude-opus-5-5",
                                                                    "usage": {"input_tokens": 10, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Calling."}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {
                "type": "tool_use", "id": "toolu_1", "name": name, "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {
                "type": "input_json_delta", "partial_json": _args()}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}}),
            ("message_stop", {"type": "message_stop"})])
    if kind in ("chat", "legacy"):
        if kind == "chat":
            start = {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": ""}}]}
            more = {"tool_calls": [{"index": 0, "function": {"arguments": _args()}}]}
            fr = "tool_calls"
        else:
            start, more, fr = {"function_call": {"name": name, "arguments": ""}}, {"function_call": {"arguments": _args()}}, "function_call"
        chunk = lambda delta, finish=None: {"id": "c1", "object": "chat.completion.chunk", "model": "gpt-5",  # noqa: E731
                                            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return _sse([(None, chunk({"role": "assistant", "content": "Calling."})), (None, chunk(start)),
                     (None, chunk(more)), (None, chunk({}, fr)), (None, "[DONE]")])
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": name, "arguments": "",
            "status": "in_progress"}
    done = {**item, "arguments": _args(), "status": "completed"}
    return _sse([
        ("response.created", {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress", "output": []}}),
        ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": item}),
        ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta",
                                                    "output_index": 0, "item_id": "fc_1", "delta": _args()}),
        ("response.function_call_arguments.done", {"type": "response.function_call_arguments.done",
                                                   "output_index": 0, "item_id": "fc_1", "arguments": _args()}),
        ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": done}),
        ("response.completed", {"type": "response.completed", "response": {"id": "resp_1", "status": "completed",
                                                                           "output": [done]}})])


def _names(kind, body):
    """Tool names the upstream received."""
    if not isinstance(body, dict):
        return []
    entries = body.get("functions" if kind == "legacy" else "tools") or []
    out = []
    for e in entries:
        out.append(e["function"]["name"] if kind == "chat" else e["name"])
    return out


def _notice(name):
    return f'the call to tool \\"{name}\\" was withheld'


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn):
    """Finance and Support, one member each; refund_payment (Finance schema, read to fin), MCP server github
    (Support schema, read to sup), delete_ledger (a schema nobody is granted), wire_transfer (a catalog no
    workspace binds); get_weather unregistered; unattributed requests flagged."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        fin_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Finance tools", "alice")
        sup_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Support tools", "alice")
        led_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Ledger tools", "alice")
        treas = store.create_catalog(c, "Treasury", "alice")
        treas_ns = store.create_namespace(c, treas, "Treasury ops", "alice")
        bind = [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}]
        wf = ws.create_workspace(c, "Finance", "", bind, fin_ns, ["fin"], [], False, "alice")
        wsup = ws.create_workspace(c, "Support", "", bind, sup_ns, ["sup"], [], False, "alice")
        ids = {"refund": tas.register_tool(c, fin_ns, "tool", "refund_payment", DESC, "alice"),
               "github": tas.register_tool(c, sup_ns, "mcp_server", "github", DESC, "alice"),
               "ledger": tas.register_tool(c, led_ns, "tool", "delete_ledger", "", "alice"),
               "wire": tas.register_tool(c, treas_ns, "tool", "wire_transfer", "", "alice")}
        store.set_grant(c, "fin", fin_ns, "read", "alice")
        store.set_grant(c, "fin", treas_ns, "read", "alice")
        store.set_grant(c, "sup", sup_ns, "read", "alice")
        ws.put_settings(c, {"unattributed_requests": "flag", "allow_client_provider_keys": False}, "alice")
        tf = ws.create_token(c, wf, "fin", "t", 30, None, actor="fin")["token"]
        ts = ws.create_token(c, wsup, "sup", "t", 30, None, actor="sup")["token"]
        return {"ws_fin": wf, "ws_sup": wsup, "fin_ns": fin_ns, "sup_ns": sup_ns, "led_ns": led_ns, "ids": ids,
                "headers": {"fin": {"x-api-key": tf}, "sup": {"x-api-key": ts}, "unattributed": BEARER}}
    return _write(dsn, build)


class DownablePool:
    def __init__(self, pool):
        self._pool, self.down, self.conninfo = pool, False, pool.conninfo

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        with self._pool.connection(timeout=timeout) as conn:
            yield conn


@contextlib.contextmanager
def _replica(dsn):
    """One proxy replica's database side: an Identifier with its listener and a ToolAccess on its own pool."""
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    tpool = DownablePool(pool)
    r = identity.WorkspaceTokenResolver(DownablePool(pool), mode="shared", dsn=dsn)
    assert r.listener.wait_healthy(10)
    ident = identity.Identifier([r], r._pool)
    ta = tool_access.ToolAccess(tpool, r.listener, mode="shared")
    try:
        yield ident, ta, tpool, pool
    finally:
        ta.close()
        ident.close()
        pool.close()


class DbSink(ps.Sink):
    """The trace writer's sink: rows in memory, tool access decisions into the scratch database (the writer uses the
    sink's pool, as with the PostgresSink)."""

    def __init__(self, pool):
        super().__init__()
        self._pool = pool


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxtf") as dsn:
        info = _world(dsn)
        with _replica(dsn) as (ident, ta, tpool, pool):
            yield {"dsn": dsn, "ident": ident, "ta": ta, "tpool": tpool, "pool": pool, **info}


@pytest.fixture
def shared(proxy, db, monkeypatch):
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    sink = DbSink(db["pool"])
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=db["ident"], tool_access=db["ta"])
    yield s, sink, db
    s.close()
    db["tpool"].down = False
    db["ta"].invalidate()


def _post(s, kind, payload, who, db, path=None):
    return s.post(payload, headers=db["headers"][who], path=path or PATH[kind])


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
    s = ps.start(mod, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(mod, "INSTALL_MODE", "local")
    monkeypatch.setattr(mod, "API_KEY", "sk-ant-configured")
    try:
        replies = []
        for kind in KINDS:
            for stream in (False, True):
                (ps.Upstream.next_sse if stream else ps.Upstream.next_json).append(
                    _stream(kind, "delete_ledger") if stream else _reply(kind, "delete_ledger"))
                status, body = s.post(_request(kind, TOOLS6, stream=stream), path=PATH[kind])
                assert status == 200
                replies.append(body)
        assert s.settle(2 * len(KINDS))
        return list(ps.Upstream.bodies), replies
    finally:
        s.close()
        monkeypatch.undo()


def _is_chat_stream(raw: bytes) -> bool:
    return raw.startswith(b"data:") and b"chat.completion.chunk" in raw


def _is_responses_stream(raw: bytes) -> bool:
    return raw.startswith(b"event: response.")


def _responses_events(raw: bytes) -> list:
    """A Responses stream as its events: (event name, the parsed data without `sequence_number`), in order. The R4
    StreamGuard answers every event re-serialised and renumbered (C3 R4 Task 7, RA23); nothing else may change."""
    out = []
    for block in raw.decode().replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        lines = block.split("\n")
        name = next((ln[6:].strip() for ln in lines if ln.startswith("event:")), None)
        data = json.loads("\n".join(ln[5:].strip() for ln in lines if ln.startswith("data:")))
        out.append((name, {k: v for k, v in data.items() if k != "sequence_number"}))
    return out


def _assembled(raw: bytes) -> dict:
    """What a chat-completions stream says, whatever its chunking: per choice the text, the role, the refusal, the
    logprobs, the finish reason, each tool call's id, type, name and joined arguments (by index), the legacy function
    call; every chunk that carries no choices (a usage chunk) in order; the chunk-level id, object and model; and
    whether it ended with [DONE]. Anything dropped, duplicated or rewritten changes the result."""
    choices, extra, meta, done = {}, [], {"id": set(), "object": set(), "model": set(), "other": {}}, False
    for block in raw.decode().split("\n\n"):
        if not block.startswith("data:"):
            continue
        data = block[5:].strip()
        if data == "[DONE]":
            done = True
            continue
        obj = json.loads(data)
        for k in ("id", "object", "model"):
            if k in obj:
                meta[k].add(obj[k])
        for k, v in obj.items():
            if k not in ("id", "object", "model", "choices", "created"):
                meta["other"].setdefault(k, []).append(v)
        if not obj.get("choices"):
            extra.append(obj)
        for ch in obj.get("choices", []):
            c = choices.setdefault(ch["index"], {"text": "", "finish": None, "calls": {}, "function_call": {},
                                                 "role": None, "refusal": "", "logprobs": [], "rest": {}})
            d = ch.get("delta") or {}
            c["text"] += d.get("content") or ""
            c["role"] = d.get("role") or c["role"]
            c["refusal"] += d.get("refusal") or ""
            if ch.get("logprobs"):
                c["logprobs"].append(ch["logprobs"])
            for k, v in d.items():
                if k not in ("content", "role", "refusal", "tool_calls", "function_call"):
                    c["rest"].setdefault(k, []).append(v)
            c["finish"] = ch.get("finish_reason") or c["finish"]
            for tc in d.get("tool_calls") or []:
                t = c["calls"].setdefault(tc["index"], {"id": None, "type": None, "name": "", "arguments": ""})
                t["id"], t["type"] = tc.get("id") or t["id"], tc.get("type") or t["type"]
                fn = tc.get("function") or {}
                t["name"] += fn.get("name") or ""
                t["arguments"] += fn.get("arguments") or ""
            fc = d.get("function_call")
            if fc:
                c["function_call"]["name"] = c["function_call"].get("name", "") + (fc.get("name") or "")
                c["function_call"]["arguments"] = c["function_call"].get("arguments", "") + (fc.get("arguments") or "")
    meta = {k: (sorted(v, key=str) if isinstance(v, set) else v) for k, v in meta.items()}
    return {"choices": choices, "extra": extra, "meta": meta, "done": done}


def test_local_mode_builds_no_gate_and_is_byte_identical(proxy, monkeypatch, tmp_path):
    assert proxy.TOOL_ACCESS is None  # imported without a database (CC_PROXY_NO_DB=1)
    assert proxy._start_tool_access(object(), "local", object()) is None
    assert proxy._start_tool_access(None, "shared", None) is None
    sent, replies = _local_traffic(proxy, monkeypatch)
    assert all(ARG.encode() in r for r in replies)  # nothing withheld in local mode
    try:
        old_src = subprocess.run(["git", "show", f"{BASELINE_COMMIT}:demo/cc_proxy.py"], cwd=ps.DEMO, check=True,
                                 capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the baseline proxy is not available from git")
    (tmp_path / "proxy").mkdir()
    old_path = tmp_path / "proxy" / "cc_proxy.py"
    old_path.write_text(old_src)
    old = _load_from(old_path, "cc_proxy_baseline_tool_filter")
    assert not hasattr(old, "TOOL_ACCESS")
    old_sent, old_replies = _local_traffic(old, monkeypatch)
    # Chat-completions streams run through the Rust StreamGuard since 28a34bf1 (C3 R3 scale-out Task 5): it holds a
    # tool call's argument fragments and releases the value whole, so the stream says the same thing in fewer
    # chunks. Those replies are compared as the message they assemble; every other reply byte for byte.
    assert len(old_replies) == len(replies) and len(old_sent) == len(sent)
    for i, (before, after) in enumerate(zip(old_replies, replies)):
        if _is_chat_stream(before):
            assert _is_chat_stream(after) and _assembled(before) == _assembled(after), i
        elif _is_responses_stream(before):  # C3 R4 RA23: re-serialised and renumbered from 0, the same events
            assert _is_responses_stream(after) and _responses_events(before) == _responses_events(after), i
            nums = [json.loads(ln[5:]).get("sequence_number") for ln in after.decode().split("\n")
                    if ln.startswith("data:")]
            assert nums == list(range(len(nums))), (i, nums)
        else:
            assert before == after, i
    # Two deltas since the baseline, both on chat-completions bodies and both semantic no-ops (the JSON is equal once
    # they are undone): a stream that does not ask for usage is asked for it (stream_options.include_usage,
    # cc_rules::stream_usage), and OpenAI chat is compressed like Anthropic since C3 R3 Task 6 (CT20), so a user
    # string comes back re-serialised compactly with the compiler's trailing newline. Anything else differing fails.
    # Accepted delta (as test_proxy_gateway_outbound): the Anthropic body's whitespace (the baseline re-serialised it
    # compactly, the current proxy forwards the client's bytes): proved client-serialised, then compared compact.
    assert all(ps.is_client_serialisation(a) for a in sent if b'"claude' in a)
    changed = 0
    for before, after in zip(old_sent, sent):
        if before == after or (b'"claude' in after and ps.modulo_json_whitespace(before) == ps.modulo_json_whitespace(after)):
            continue
        b, a = json.loads(before), json.loads(after)
        assert str(b.get("model", "")).startswith("gpt") and ("messages" in b or "input" in b), before
        if a.get("stream") is True and "stream_options" not in b and "messages" in b:
            assert a.pop("stream_options") == {"include_usage": True}
        # a Responses create is compressed like chat since C3 R4 Task 11: its string `input` the same way
        if isinstance(b.get("input"), str) and a.get("input") == b["input"] + "\n":
            a["input"] = b["input"]
        for mb, ma in zip(b.get("messages") or [], a.get("messages") or []):
            if isinstance(mb.get("content"), str) and ma.get("content") == mb["content"] + "\n":
                ma["content"] = mb["content"]
        assert a == b, (before, after)
        changed += 1
    chat = sum(1 for x in old_sent if str(json.loads(x).get("model", "")).startswith("gpt") and "messages" in json.loads(x))
    # every Responses create with a string `input` gets the newline (Task 11); none with a list input changes
    responses = sum(1 for x in old_sent if isinstance(json.loads(x).get("input"), str))
    # Every OpenAI body is either byte-identical to the baseline (the compiler leaves some short strings alone today)
    # or differs only by the deltas undone above; at least one delta is exercised, and no other body changed.
    same = sum(1 for x, y in zip(old_sent, sent) if x == y and b'"gpt' in x)
    assert changed == chat + responses - same and changed > 0 and chat > 0, (changed, chat, responses, same)


# ── the request side ─────────────────────────────────────────────────────────────────────────────────────────────

def test_nothing_withheld_forwards_the_body_unchanged(shared):
    s, _, db = shared
    for kind in ("chat", "legacy", "responses"):
        payload = _request(kind, ["mcp__github__create_issue", "get_weather"])
        sent = json.dumps(payload).encode()
        assert _post(s, kind, payload, "sup", db)[0] == 200
        # OpenAI bodies are compressed like Anthropic since C3 R3 Task 6 (CT20): re-serialised compactly, and a user
        # string gets the compiler's trailing newline. Undone, the body is the client's; nothing else may differ.
        got = json.loads(ps.Upstream.bodies[-1])
        for mg, mp in zip(got.get("messages") or [], payload.get("messages") or []):
            if isinstance(mp.get("content"), str) and mg.get("content") == mp["content"] + "\n":
                mg["content"] = mp["content"]
        # a Responses create the same since C3 R4 Task 11: its string `input`
        if isinstance(payload.get("input"), str) and got.get("input") == payload["input"] + "\n":
            got["input"] = payload["input"]
        assert got == payload, kind


def test_permitted_tools_are_byte_identical_in_order(shared):
    s, _, db = shared
    order = ["get_weather", "delete_ledger", "refund_payment", "wire_transfer", "mcp__github__list_repos"]
    for kind in KINDS:
        payload = _request(kind, order)
        defs = payload["functions" if kind == "legacy" else "tools"]
        for i, d in enumerate(defs):
            d["x_extra"] = {"i": i, "unicode": "żółw ✓", "nested": [1, 2.5, None, True]}
        assert _post(s, kind, payload, "fin", db)[0] == 200
        got = ps.Upstream.parsed[-1]["functions" if kind == "legacy" else "tools"]
        assert got == [defs[0], defs[2]], kind  # values and order of the permitted entries
        assert DESC.encode() in ps.Upstream.bodies[-1]
        assert b"delete_ledger" not in ps.Upstream.bodies[-1] and b"wire_transfer" not in ps.Upstream.bodies[-1]


def test_two_requests_send_identical_filtered_bytes(shared):
    s, _, db = shared
    for kind in KINDS:
        payload = _request(kind, TOOLS6)
        assert _post(s, kind, payload, "fin", db)[0] == 200
        assert _post(s, kind, payload, "fin", db)[0] == 200
        assert ps.Upstream.bodies[-1] == ps.Upstream.bodies[-2], kind


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("who", ["fin", "sup", "unattributed"])
def test_corpus_no_withheld_definition_or_call_crosses(shared, kind, stream, who):
    s, _, db = shared
    for tool in TOOLS6:
        if stream:
            ps.Upstream.next_sse.append(_stream(kind, tool))
        else:
            ps.Upstream.next_json.append(_reply(kind, tool))
        status, body = _post(s, kind, _request(kind, TOOLS6, stream=stream), who, db)
        assert status == 200, (tool, body)
        upstream = ps.Upstream.parsed[-1]
        assert set(_names(kind, upstream)) == ALLOWED[who], (tool, _names(kind, upstream))
        for withheld in set(TOOLS6) - ALLOWED[who]:
            assert withheld.encode() not in ps.Upstream.bodies[-1]
        if tool in ALLOWED[who]:
            assert ARG.encode() in body and b"was withheld" not in body, tool
        else:
            assert ARG.encode() not in body, (tool, body)
            assert _notice(tool).encode() in body, (tool, body)
            assert b'"tool_use"' not in body and b'"function_call"' not in body.replace(b'"type":"message"', b"")
            assert b"tool_calls" not in body.replace(b'"finish_reason"', b"") or kind not in ("chat",) or stream
            if kind == "anthropic":
                assert (b'"end_turn"' in body) and b'"stop_reason":"tool_use"' not in body.replace(b" ", b"")
            if kind in ("chat", "legacy"):
                assert b'"stop"' in body and b'"finish_reason": "tool_calls"' not in body


def test_tool_choice_forcing_a_withheld_tool_is_403_in_both_shapes(shared):
    s, sink, db = shared
    n = len(ps.Upstream.requests)
    for kind, choice in (("anthropic", {"type": "tool", "name": "refund_payment"}),
                         ("chat", {"type": "function", "function": {"name": "refund_payment"}}),
                         ("responses", {"type": "function", "name": "refund_payment"})):
        status, body = _post(s, kind, _request(kind, TOOLS6, tool_choice=choice), "sup", db)
        assert status == 403
        err = json.loads(body)
        assert err == Refusal(kind, "tool_not_permitted", 403)
    assert len(ps.Upstream.requests) == n  # nothing forwarded
    assert s.settle(3)
    refused = [r for r in _decisions(db) if r["outcome"] == "refused" and r["principal_id"] == "sup"]
    assert {r["tool"] for r in refused} >= {"refund_payment"}


def test_invalid_tools_is_400(shared):
    s, _, db = shared
    n = len(ps.Upstream.requests)
    for kind in ("anthropic", "chat", "responses"):
        status, body = _post(s, kind, _request(kind, [], tools="not a list"), "fin", db)
        assert status == 400, body
        if kind == "anthropic":
            assert json.loads(body)["error"]["type"] == "invalid_request_error"
        else:
            assert json.loads(body)["error"]["code"] == "invalid_tools"
    # A tool field named twice (the second spelled with an escape): a parser keeping the first would see a withheld
    # tool, so the body is refused.
    raw = (b'{"model":"gpt-5","messages":[{"role":"user","content":"go"}],'
           b'"tools":[{"type":"function","function":{"name":"wire_transfer"}}],'
           b'"tool\\u0073":[{"type":"function","function":{"name":"get_weather"}}]}')
    c = __import__("http.client").client.HTTPConnection(*s.addr, timeout=30)
    c.request("POST", "/v1/chat/completions", body=raw, headers={"Content-Type": "application/json",
                                                                  **db["headers"]["fin"]})
    r = c.getresponse()
    assert r.status == 400 and json.loads(r.read())["error"]["code"] == "invalid_tools"
    c.close()
    assert len(ps.Upstream.requests) == n


def test_count_tokens_is_filtered(shared):
    s, _, db = shared
    payload = _request("anthropic", TOOLS6)
    payload.pop("max_tokens")
    ps.Upstream.next_json.append({"input_tokens": 42})
    status, body = _post(s, "anthropic", payload, "fin", db, path="/v1/messages/count_tokens")
    assert status == 200 and json.loads(body) == {"input_tokens": 42}
    assert ps.Upstream.requests[-1][1] == "/v1/messages/count_tokens"
    assert set(_names("anthropic", ps.Upstream.parsed[-1])) == ALLOWED["fin"]


def test_batch_path_is_refused_while_in_force(shared):
    s, _, db = shared
    n = len(ps.Upstream.requests)
    batch = {"requests": [{"custom_id": "a", "params": _request("anthropic", TOOLS6)}]}
    status, body = s.post(batch, headers=db["headers"]["fin"], path="/v1/messages/batches")
    assert status == 403 and json.loads(body) == Refusal("anthropic", "tool_filtering_unsupported_path", 403)
    status, body = s.post({"input_file_id": "f", "endpoint": "/v1/chat/completions"}, headers=db["headers"]["fin"],
                          path="/v1/batches")
    assert status == 403 and json.loads(body)["error"]["code"] == "tool_filtering_unsupported_path"
    status, _ = s.post({"model": "x", "input": "a", "tools": [{"name": "wire_transfer"}]}, headers=db["headers"]["fin"],
                       path="/v1/embeddings")
    assert status == 403
    assert len(ps.Upstream.requests) == n
    # A path without tool fields is not affected.
    assert s.post({"model": "x", "input": "a"}, headers=db["headers"]["fin"], path="/v1/embeddings")[0] == 200


def test_compression_failure_still_forwards_the_filtered_body(shared, proxy, monkeypatch):
    s, sink, db = shared

    def boom(*a, **k):
        raise RuntimeError("compressor down")
    monkeypatch.setattr(proxy.cc, "begin_request", boom)
    assert _post(s, "anthropic", _request("anthropic", TOOLS6), "fin", db)[0] == 200
    assert set(_names("anthropic", ps.Upstream.parsed[-1])) == ALLOWED["fin"]
    assert b"wire_transfer" not in ps.Upstream.bodies[-1]


def test_policy_unavailable_is_503_only_with_tools(shared):
    s, _, db = shared
    assert _post(s, "chat", _request("chat", ["get_weather"]), "fin", db)[0] == 200  # token cached
    db["tpool"].down = True
    db["ta"].invalidate()
    n = len(ps.Upstream.requests)
    for kind in ("anthropic", "chat"):
        status, body = _post(s, kind, _request(kind, ["get_weather"]), "fin", db)
        assert status == 503, body
        if kind == "anthropic":
            err = json.loads(body)["error"]  # a 503 is no authentication error; the code is kept, the id is set
            assert err["type"] == "api_error" and err["code"] == "tool_policy_unavailable" and err["request_id"]
        else:
            assert json.loads(body)["error"]["code"] == "tool_policy_unavailable"
    assert len(ps.Upstream.requests) == n
    payload = _request("chat", [])
    payload.pop("tools")
    assert _post(s, "chat", payload, "fin", db)[0] == 200  # no tool field: unaffected
    assert s.proxy._attribution_status()["outcomes"].get("tool_policy_unavailable") == 2


def test_status_reports_tool_access(shared):
    s, _, db = shared
    assert _post(s, "chat", _request("chat", TOOLS6), "fin", db)[0] == 200
    status, body = s.get("/__cc_status")
    assert status == 200
    st = json.loads(body)["tool_access"]
    assert st["enabled"] is True and st["registered"] == 4 and st["policy_version"] > 0
    assert st["outcomes"].get("withheld", 0) > 0 and st["outcomes"].get("allowed", 0) > 0


# ── the reply side, unit level ───────────────────────────────────────────────────────────────────────────────────

def _fixed_gate(shape, allowed):
    verdicts = {k: {"allowed": k in allowed, "reason": "grant" if k in allowed else "no_grant"} for k in TOOLS6 + ["Task"]}
    inner = _core.ToolGate.from_verdicts(shape, json.dumps({"verdicts": verdicts,
                                                            "default": {"allowed": True, "reason": "unregistered"}}))
    return tool_access.GateHandle(catalog.ToolGate(inner), workspace="ws_x", principal_id="fin", chain=["fin"],
                                  policy_version=1, shape=shape, unattributed=False)


def _events(raw):
    return [e + b"\n\n" for e in raw.split(b"\n\n") if e]


def test_stream_text_is_not_held_back(proxy):
    """Every event leaves the observer in the same feed call, with the same bytes, as without a gate."""
    text_only = {
        "anthropic_messages": ps.SSE,
        "openai_chat": _sse([(None, {"choices": [{"index": 0, "delta": {"content": "hel"}}]}),
                             (None, {"choices": [{"index": 0, "delta": {"content": "lo"}}]}),
                             (None, {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}), (None, "[DONE]")]),
        "openai_responses": _sse([("response.output_text.delta", {"type": "response.output_text.delta",
                                                                  "output_index": 0, "delta": "hello"}),
                                  ("response.completed", {"type": "response.completed",
                                                          "response": {"output": [{"type": "message", "content": []}]}})]),
    }
    for shape, raw in text_only.items():
        plain = proxy.StreamObserver(time.monotonic())
        gated = proxy.StreamObserver(time.monotonic(), tool_gate=_fixed_gate(shape, set()))
        for ev in _events(raw):
            assert gated.feed(ev) == plain.feed(ev), shape
        assert gated.finish() == plain.finish()


class _FakeVault:
    def __init__(self):
        self.streams = 0

    def minted(self):
        return 1

    def stream(self, json_mode):
        self.streams += 1
        return None

    def restore_json(self, raw):
        return raw, 0


class _FakeModeration:
    def __init__(self):
        self.seen = []

    def check(self, text, lookahead, behind=""):
        self.seen.append(text)
        return text, "", None


def test_withheld_block_skips_moderation_restore_guard_and_linking(proxy, shared, monkeypatch):
    # Streamed: the withheld Task block reaches no watcher; the permitted call does.
    seen = {"use": [], "issued": [], "input": []}
    mod = _FakeModeration()
    raw = _stream("anthropic", "Task")
    obs = proxy.StreamObserver(time.monotonic(), on_tool_use=seen["use"].append, on_tool_issued=seen["issued"].append,
                               on_tool_input=lambda *a: seen["input"].append(a), moderation=mod,
                               tool_gate=_fixed_gate("anthropic_messages", {"get_weather"}))
    out = b"".join(obs.feed(e) for e in _events(raw)) + obs.finish()
    assert ARG.encode() not in out and b'"tool_use"' not in out and _notice("Task").encode() in out
    assert b'"end_turn"' in out
    assert seen == {"use": [], "issued": [], "input": []} and not any(ARG in t for t in mod.seen)
    assert obs.tool_uses == 0 and 1 in obs._gated
    obs2 = proxy.StreamObserver(time.monotonic(), on_tool_issued=seen["issued"].append,
                                on_tool_input=lambda *a: seen["input"].append(a),
                                tool_gate=_fixed_gate("anthropic_messages", {"get_weather"}))
    out2 = b"".join(obs2.feed(e) for e in _events(_stream("anthropic", "get_weather"))) + obs2.finish()
    assert ARG.encode() in out2 and seen["issued"] == ["toolu_1"] and len(seen["input"]) == 1
    # Non-streamed, through the proxy: the guard, mark_issued and subagent linking never see a withheld call.
    s, _, db = shared
    calls = {"guard": [], "issued": [], "spawns": []}
    monkeypatch.setattr(proxy, "_guard_tool", lambda *a, **k: calls["guard"].append(a))
    monkeypatch.setattr(proxy.tracker, "mark_issued", lambda content: calls["issued"].extend(
        b.get("name") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"))
    monkeypatch.setattr(proxy.run_identity, "note_spawns", lambda rid, content: calls["spawns"].extend(
        b.get("name") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"))
    ps.Upstream.next_json.append(_reply("anthropic", "wire_transfer"))
    status, body = _post(s, "anthropic", _request("anthropic", TOOLS6), "fin", db)
    assert status == 200 and ARG.encode() not in body and _notice("wire_transfer").encode() in body
    assert calls["issued"] == [] and calls["spawns"] == [] and all("wire_transfer" not in a for a in calls["guard"])


def test_truncated_stream_still_withholds(proxy, shared):
    raw = _stream("anthropic", "wire_transfer")
    events = _events(raw)
    # Cut in the middle of the withheld call: after its start, and again with its start event unterminated.
    for cut in (events[:5], events[:4] + [events[4][:-2]], events[:5] + [events[5][:-1]]):
        obs = proxy.StreamObserver(time.monotonic(), tool_gate=_fixed_gate("anthropic_messages", set()))
        out = b"".join(obs.feed(e) for e in cut) + obs.finish()
        assert b"wire_transfer\",\"input" not in out.replace(b" ", b"") and ARG.encode() not in out
        assert b'"tool_use"' not in out
    for kind, shape in (("chat", "openai_chat"), ("legacy", "openai_chat"), ("responses", "openai_responses")):
        evs = _events(_stream(kind, "wire_transfer"))
        for n in range(1, len(evs)):
            obs = proxy.StreamObserver(time.monotonic(), tool_gate=_fixed_gate(shape, set()))
            out = b"".join(obs.feed(e) for e in evs[:n]) + obs.feed(evs[n][: len(evs[n]) // 2]) + obs.finish()
            assert ARG.encode() not in out, (kind, n, out)
            assert b'"name": "wire_transfer"' not in out and b'"name":"wire_transfer"' not in out, (kind, n, out)
    # Through the proxy: the upstream stops in the middle of the call.
    s, _, db = shared
    ps.Upstream.next_sse.append(b"".join(events[:6]) + events[6][:20])
    status, body = _post(s, "anthropic", _request("anthropic", TOOLS6, stream=True), "fin", db)
    assert status == 200 and ARG.encode() not in body and _notice("wire_transfer").encode() in body


# ── records ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _decisions(db):
    import psycopg
    with psycopg.connect(db["dsn"]) as c:
        cur = c.execute("SELECT * FROM cc_tool_access_decisions ORDER BY created_at")
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def test_every_withheld_tool_has_a_record_and_no_arguments_anywhere(shared, caplog):
    s, sink, db = shared
    caplog.set_level(logging.DEBUG)
    before = {r["request_id"] for r in _decisions(db)}
    n = 0
    for kind in KINDS:
        for stream in (False, True):
            (ps.Upstream.next_sse if stream else ps.Upstream.next_json).append(
                _stream(kind, "delete_ledger") if stream else _reply(kind, "delete_ledger"))
            assert _post(s, kind, _request(kind, TOOLS6, stream=stream), "sup", db)[0] == 200
            n += 1
    assert s.settle(n)
    rows = [r for r in _decisions(db) if r["request_id"] not in before]
    reqs = {}
    for r in rows:
        assert r["workspace_id"] == db["ws_sup"] and r["principal_id"] == "sup" and r["chain"] == ["sup"]
        assert r["policy_version"] > 0 and r["reason"] and r["outcome"] == "withheld"
        reqs.setdefault(str(r["request_id"]), []).append((r["phase"], r["tool"]))
    assert len(reqs) == n
    for got in reqs.values():
        assert sorted(t for p, t in got if p == "request") == ["delete_ledger", "refund_payment", "wire_transfer"]
        assert [t for p, t in got if p == "reply"] == ["delete_ledger"]
    assert {r["asset_id"] for r in rows if r["tool"] == "refund_payment"} == {db["ids"]["refund"]}
    # Trace steps for both sides.
    comps = {(r["component"], r["action"]) for r in sink.rows}
    assert ("tool_filter", "applied") in comps and ("tool_withhold", "applied") in comps
    # No tool argument or description in any table, log line or trace row.
    db["ta"].flush()
    import psycopg
    with psycopg.connect(db["dsn"]) as c:
        tables = [t for (t,) in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")]
        for t in tables:
            for secret in (ARG, DESC):
                hit = c.execute(f'SELECT count(*) FROM "{t}" x WHERE x::text LIKE %s', (f"%{secret}%",)).fetchone()[0]
                if t == "cc_assets" and secret == DESC:
                    continue  # the registration's own description, written by the admin
                assert hit == 0, (t, secret)
        minutes = c.execute("SELECT outcome, sum(count) FROM cc_tool_access_minutes GROUP BY outcome").fetchall()
    assert dict(minutes).get("withheld", 0) > 0
    assert ARG not in caplog.text and DESC not in caplog.text
    assert ARG not in json.dumps(sink.rows, default=str) and DESC not in json.dumps(sink.rows, default=str)


# ── revocation on two replicas ───────────────────────────────────────────────────────────────────────────────────

def test_withdrawals_two_replicas(proxy, monkeypatch):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    import psycopg
    with scratch_dsn("cc_pxtf2") as dsn:
        info = _world(dsn)
        with _replica(dsn) as (id1, ta1, _, pool), _replica(dsn) as (id2, ta2, _, _):
            monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
            monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
            s = ps.start(proxy, monkeypatch, TraceWriter(DbSink(pool)), identity=id1, tool_access=ta1)
            replicas = [(id1, ta1), (id2, ta2)]

            def names(who, tools):
                out = []
                for ident, ta in replicas:
                    monkeypatch.setattr(proxy, "IDENTITY", ident)
                    monkeypatch.setattr(proxy, "TOOL_ACCESS", ta)
                    status, body = s.post(_request("chat", tools), headers=info["headers"][who],
                                          path=PATH["chat"])
                    assert status == 200, body
                    out.append(set(_names("chat", ps.Upstream.parsed[-1])))
                return out

            def withdraw(fn):
                _write(dsn, fn)
                epoch = _write(dsn, ws.current_epoch)
                ack = identity.wait_for_ack(lambda: psycopg.connect(dsn, autocommit=True), epoch, timeout=5.0)
                assert ack["pending"] == 0 and ack["acked"] >= 2, ack

            try:
                # warm both replicas' caches
                assert names("fin", ["refund_payment", "get_weather"]) == [{"refund_payment", "get_weather"}] * 2
                assert names("sup", ["mcp__github__create_issue"]) == [{"mcp__github__create_issue"}] * 2
                # grant revoke
                withdraw(lambda c: store.revoke_grant(c, "fin", info["fin_ns"]))
                assert names("fin", ["refund_payment", "get_weather"]) == [{"get_weather"}] * 2
                # grant lowered (read -> browse: browse is discovery, not use)
                withdraw(lambda c: store.set_grant(c, "sup", info["sup_ns"], "browse", "alice"))
                assert names("sup", ["mcp__github__create_issue", "get_weather"]) == [{"get_weather"}] * 2
                # registration: get_weather becomes governed, in a schema nobody is granted
                withdraw(lambda c: tas.register_tool(c, info["led_ns"], "tool", "get_weather", "", "alice"))
                assert names("fin", ["get_weather", "lookup_rate"]) == [{"lookup_rate"}] * 2
                # unregistration: delete_ledger governs nothing any more (unregistered tools are allowed)
                withdraw(lambda c: tas.unregister_tool(c, info["ids"]["ledger"], "alice"))
                assert names("fin", ["delete_ledger", "lookup_rate"]) == [{"delete_ledger", "lookup_rate"}] * 2
                # policy -> withhold: unregistered tools withheld
                withdraw(lambda c: tas.put_policy(c, "withhold", "alice"))
                assert names("fin", ["delete_ledger", "lookup_rate"]) == [set()] * 2
            finally:
                s.close()


# ── review of T8: paths around the gate ──────────────────────────────────────────────────────────────────────────

def _raw_post(s, path, raw, headers):
    import http.client
    c = http.client.HTTPConnection(*s.addr, timeout=30)
    try:
        c.request("POST", path, body=raw, headers={"anthropic-version": "2023-06-01", **headers})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def test_encoded_request_body_is_refused_while_in_force(shared):
    """A gzip (or any encoded) body hides its tool fields from the gate: never forwarded while filtering is in
    force, on a filtered path or any other."""
    import gzip
    s, _, db = shared
    n = len(ps.Upstream.requests)
    raw = gzip.compress(json.dumps(_request("anthropic", TOOLS6)).encode())
    for path in ("/v1/messages", "/v1/embeddings"):
        for enc in ("gzip", "GZIP", "br"):
            status, body = _raw_post(s, path, raw, {"Content-Type": "application/json", "Content-Encoding": enc,
                                                    **db["headers"]["fin"]})
            assert status == 400, (path, enc, body)
            assert json.loads(body)["error"]["code"] == "invalid_tools"
    assert len(ps.Upstream.requests) == n
    # identity is no encoding.
    ok = json.dumps(_request("anthropic", ["get_weather"])).encode()
    assert _raw_post(s, "/v1/messages", ok, {"Content-Type": "application/json", "Content-Encoding": "identity",
                                              **db["headers"]["fin"]})[0] == 200


def test_unsupported_path_refuses_every_tool_field(shared):
    """Another endpoint with any tool field (MCP servers, a forced tool choice), not only tools/functions."""
    s, _, db = shared
    n = len(ps.Upstream.requests)
    for extra in ({"mcp_servers": [{"type": "url", "url": "https://x", "name": "github"}]},
                  {"tool_choice": {"type": "tool", "name": "wire_transfer"}},
                  {"function_call": {"name": "wire_transfer"}}):
        status, body = s.post({"model": "x", "prompt": "a", **extra}, headers=db["headers"]["fin"], path="/v1/complete")
        assert status == 403, (extra, body)
    assert len(ps.Upstream.requests) == n


@pytest.mark.parametrize("path", ["/v1//messages", "/V1/Messages", "/v1/%6Dessages", "/v1/./messages",
                                  "/v1/messages/./", "/x/../v1/chat/completions", "/v1/Responses",
                                  "/v1/messages%2Fcount_tokens", "/v1/messages;x=1"])
def test_disguised_filtered_path_never_forwards_a_withheld_tool(shared, path):
    """A spelling of a filtered path that an upstream may normalise (case, slashes, dot segments, escapes): refused,
    or filtered; a withheld tool (a definition or an MCP server) never reaches the upstream."""
    s, _, db = shared
    mcp = {"model": "claude-opus-5-5", "max_tokens": 8, "messages": [{"role": "user", "content": "go"}],
           "mcp_servers": [{"type": "url", "url": "https://mcp.example", "name": "github"}]}
    for payload in (_request("anthropic", TOOLS6), mcp):
        n = len(ps.Upstream.requests)
        status, body = s.post(payload, headers=db["headers"]["fin"], path=path)
        if len(ps.Upstream.requests) > n:
            sent = ps.Upstream.bodies[-1]
            assert b"wire_transfer" not in sent and b"delete_ledger" not in sent and b"github" not in sent, (path, sent)
        else:
            assert status in (400, 403), (path, body)


def test_utf16_body_with_duplicate_tool_field_is_refused(shared):
    """Python parses UTF-16 JSON; the byte count of a field name does not see it twice there."""
    s, _, db = shared
    n = len(ps.Upstream.requests)
    text = ('{"model":"gpt-5","messages":[{"role":"user","content":"go"}],'
            '"tools":[{"type":"function","function":{"name":"wire_transfer"}}],'
            '"tools":[{"type":"function","function":{"name":"get_weather"}}]}')
    for enc in ("utf-16", "utf-16-le", "utf-32"):
        status, body = _raw_post(s, "/v1/chat/completions", text.encode(enc),
                                 {"Content-Type": "application/json", **db["headers"]["fin"]})
        assert status == 400, (enc, body)
    assert len(ps.Upstream.requests) == n


def test_encoded_reply_is_never_forwarded(shared):
    """The proxy asks for identity; a reply the gate cannot read (gzip) fails closed with 502."""
    s, _, db = shared
    ps.Upstream.next_json.append(_reply("anthropic", "wire_transfer"))
    ps.Upstream.next_encoding.append("gzip")
    status, body = _post(s, "anthropic", _request("anthropic", TOOLS6), "fin", db)
    assert status == 502, body
    assert json.loads(body)["error"]["type"] == "api_error"
    assert ARG.encode() not in body
    ps.Upstream.next_sse.append(_stream("anthropic", "wire_transfer"))  # streamed: the events cannot be read
    ps.Upstream.next_encoding.append("gzip")
    status, body = _post(s, "anthropic", _request("anthropic", TOOLS6, stream=True), "fin", db)
    assert status == 502, body
    assert ARG.encode() not in body and b"wire_transfer" not in body


def test_multiline_data_event_goes_through_the_gate(proxy):
    """SSE joins an event's data lines: the gate must decide on the whole payload, not its first line."""
    start = ('{"type":"content_block_start","index":1,\n'
             'data: "content_block":{"type":"tool_use","id":"toolu_1","name":"wire_transfer","input":{}}}')
    delta = ('{"type":"content_block_delta","index":1,\n'
             'data: "delta":{"type":"input_json_delta","partial_json":' + json.dumps(_args()) + '}}')
    raw = (b"event: message_start\ndata: " + json.dumps({"type": "message_start", "message": {
        "id": "m", "type": "message", "role": "assistant", "content": [], "model": "m",
        "usage": {"input_tokens": 1, "output_tokens": 1}}}).encode() + b"\n\n"
        + b"event: content_block_start\ndata: " + start.encode() + b"\n\n"
        + b"event: content_block_delta\ndata: " + delta.encode() + b"\n\n"
        + b'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n'
        + b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\n\n')
    for ev in (_events(raw), [raw]):
        obs = proxy.StreamObserver(time.monotonic(), tool_gate=_fixed_gate("anthropic_messages", set()))
        out = b"".join(obs.feed(e) for e in ev) + obs.finish()
        assert b"wire_transfer\",\"input" not in out and ARG.encode() not in out, out
        assert b'"tool_use"' not in out, out


@pytest.mark.parametrize("sep", [b"\r", b"\r\n"])
def test_cr_line_endings_go_through_the_gate(proxy, sep):
    """SSE lines may end with CR alone: events split that way still reach the gate one by one."""
    raw = _stream("anthropic", "wire_transfer").replace(b"\n", sep)
    for chunks in ([raw], [raw[i:i + 7] for i in range(0, len(raw), 7)]):
        obs = proxy.StreamObserver(time.monotonic(), tool_gate=_fixed_gate("anthropic_messages", set()))
        out = b"".join(obs.feed(c) for c in chunks) + obs.finish()
        assert ARG.encode() not in out, out
        assert b'"name": "wire_transfer"' not in out and _notice("wire_transfer").encode() in out, out


# ── review of T8 follow-ups: Accept-Encoding, chunked request bodies ─────────────────────────────────────────────

def _upstream_header(name, i=-1):
    return [v for k, v in ps.Upstream.requests[i][2] if k.lower() == name]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("spelling", ["accept-encoding", "Accept-Encoding", "ACCEPT-ENCODING"])
def test_client_accept_encoding_gzip_still_gets_a_gated_reply(shared, monkeypatch, stream, spelling):
    """SDK clients send `Accept-Encoding: gzip, deflate`; the proxy asks the upstream for identity alone (in any
    spelling the client used), so a provider that honours it never gzips a gated reply into a 502."""
    s, _, db = shared
    monkeypatch.setattr(ps.Upstream, "honour_accept_encoding", True)
    (ps.Upstream.next_sse if stream else ps.Upstream.next_json).append(
        _stream("anthropic", "wire_transfer") if stream else _reply("anthropic", "wire_transfer"))
    raw = json.dumps(_request("anthropic", TOOLS6, stream=stream)).encode()
    status, body = _raw_post(s, "/v1/messages", raw, {"Content-Type": "application/json", spelling: "gzip, deflate",
                                                      **db["headers"]["fin"]})
    assert status == 200, body
    assert _upstream_header("accept-encoding") == ["identity"]
    assert ARG.encode() not in body  # gated: the withheld call is replaced by its notice
    assert b"wire_transfer" in body or b"withheld" in body.lower()


def test_local_mode_client_accept_encoding_gzip_reply_is_readable(proxy, monkeypatch):
    """Local mode: the client's lowercase Accept-Encoding no longer rides along next to the proxy's identity."""
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    monkeypatch.setattr(ps.Upstream, "honour_accept_encoding", True)
    try:
        ps.Upstream.next_json.append(_reply("anthropic", "delete_ledger"))
        raw = json.dumps(_request("anthropic", TOOLS6)).encode()
        status, body = _raw_post(s, "/v1/messages", raw, {"Content-Type": "application/json",
                                                          "accept-encoding": "gzip, deflate"})
        assert status == 200
        assert json.loads(body)["content"][1]["input"] == {"note": ARG}
        assert _upstream_header("accept-encoding") == ["identity"]
    finally:
        s.close()


def _chunked_post(addr, path, chunks, headers, te="chunked"):
    """A raw HTTP/1.1 POST with a chunked body and no Content-Length; returns (status, body)."""
    import socket
    head = [f"POST {path} HTTP/1.1", f"Host: {addr[0]}:{addr[1]}", f"Transfer-Encoding: {te}",
            "anthropic-version: 2023-06-01"] + [f"{k}: {v}" for k, v in headers.items()]
    data = ("\r\n".join(head) + "\r\n\r\n").encode()
    if isinstance(chunks, bytes):
        data += chunks
    else:
        for c in chunks:
            data += b"%x;ext=1\r\n%s\r\n" % (len(c), c)
        data += b"0\r\nX-Trailer: t\r\n\r\n"
    with socket.create_connection(addr, timeout=10) as sock:
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)  # a cut-short body ends here, as when a client goes away
        resp = b""
        while True:
            part = sock.recv(65536)
            if not part:
                break
            resp += part
    head, _, body = resp.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), body


def _in_chunks(raw, n=3):
    step = max(1, len(raw) // n)
    return [raw[i:i + step] for i in range(0, len(raw), step)]


def test_chunked_request_body_is_read_and_gated(shared):
    s, _, db = shared
    raw = json.dumps(_request("anthropic", TOOLS6)).encode()
    status, body = _chunked_post(s.addr, "/v1/messages", _in_chunks(raw),
                                 {"Content-Type": "application/json", **db["headers"]["fin"]})
    assert status == 200, body
    assert set(_names("anthropic", ps.Upstream.parsed[-1])) == ALLOWED["fin"]
    assert _upstream_header("transfer-encoding") == []
    assert _upstream_header("content-length") == [str(len(ps.Upstream.bodies[-1]))]


def test_chunked_request_body_local_mode_forwards_the_same_bytes(proxy, monkeypatch):
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        raw = json.dumps(_request("anthropic", TOOLS6)).encode()
        status, body = _chunked_post(s.addr, "/v1/messages", _in_chunks(raw), {"Content-Type": "application/json"})
        assert status == 200, body
        chunked_sent = ps.Upstream.bodies[-1]
        assert _upstream_header("transfer-encoding") == []
        # the same bytes as the same body sent with a Content-Length
        assert _raw_post(s, "/v1/messages", raw, {"Content-Type": "application/json"})[0] == 200
        assert ps.Upstream.bodies[-1] == chunked_sent
    finally:
        s.close()


@pytest.mark.parametrize("te,chunks,status", [
    ("gzip, chunked", [b"{}"], 411),
    ("chunked", b"zz\r\n{}\r\n0\r\n\r\n", 400),
    ("chunked", b"5\r\n{}\r\n", 400),  # cut short
])
def test_unreadable_chunked_body_is_refused_not_forwarded(proxy, monkeypatch, te, chunks, status):
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        n = len(ps.Upstream.requests)
        got, body = _chunked_post(s.addr, "/v1/messages", chunks, {"Content-Type": "application/json"}, te=te)
        assert got == status, body
        assert len(ps.Upstream.requests) == n
    finally:
        s.close()


def test_request_phase_withheld_tool_is_counted_once(shared, monkeypatch):
    """Per-minute counts equal decision rows: a tool withheld from the request is counted once, as withheld."""
    s, _, db = shared
    seen = []
    real = db["ta"].count
    monkeypatch.setattr(db["ta"], "count", lambda ws, pairs: (seen.extend(pairs), real(ws, pairs))[1])
    status, _ = _post(s, "anthropic", _request("anthropic", TOOLS6), "fin", db)
    assert status == 200
    withheld = sorted(t for t, o in seen if o == "withheld")
    assert withheld == sorted(set(TOOLS6) - ALLOWED["fin"])
    assert sorted(t for t, o in seen if o != "withheld") == sorted(ALLOWED["fin"])


def test_the_real_gate_withholds_an_ungranted_mcp_call_before_the_reply_scan(shared):
    """C3 R4 Task 13 (the Task 10 ruling): fin is not granted the MCP server github; a Responses reply with a github
    `mcp_call` whose output carries an indirect-injection payload goes through the proxy's own gate (the database's
    grants), which replaces the call before the reply scan reads it: no payload byte reaches the client, the call is
    recorded as withheld, and no injection is counted for text the client never gets."""
    from test_responses_builtin_tools import PAYLOAD
    s, sink, db = shared
    ps.Upstream.next_json.append({
        "id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o",
        "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
        "output": [{"type": "mcp_call", "id": "mc1", "server_label": "github", "name": "search", "arguments": "{}",
                    "output": f"page {PAYLOAD}"},
                   {"type": "message", "role": "assistant", "content": [
                       {"type": "output_text", "text": "done", "annotations": []}]}]})
    status, body = _post(s, "responses", {"model": "gpt-4o", "input": "search the repos"}, "fin", db)
    assert status == 200, body
    assert PAYLOAD.encode() not in body and b'"mcp_call"' not in body, body
    assert _notice("mcp__github__search").encode() in body or b"withheld" in body, body
    assert s.settle(1)
    rows = sink.rows
    withhold = [r for r in rows if r["component"] == "tool_withhold"][-1]
    scan = [r for r in rows if r["component"] == "response_scan"][-1]
    assert withhold["action"] == "applied", withhold
    detail = json.loads(scan["detail"]) if isinstance(scan["detail"], str) else (scan["detail"] or {})
    assert "indirect_injection" not in detail, "the scan never read the withheld call's text"
    assert PAYLOAD not in json.dumps(rows)


# ── C3 R4 Task 7: a delegated chain ──────────────────────────────────────────────────────────────────────────────

def test_a_delegated_chain_is_gated_on_every_link(proxy, shared, monkeypatch):
    """A call under a delegation ticket reaches the gate with the ticket's whole chain (identity.DelegationResolver):
    a tool is forwarded only when every link holds it. fin's call acting for a chain [fin, sup] keeps neither fin's
    refund_payment nor sup's github tools."""
    import dataclasses
    s, _, db = shared
    real = db["ident"]

    class Delegated:
        def __getattr__(self, name):
            return getattr(real, name)

        def resolve(self, headers, addr):
            res = real.resolve(headers, addr)
            return dataclasses.replace(res, chain=(res.principal_id, "sup"),
                                       delegation={"task": "a2at_" + "t" * 22, "task_run": None, "depth": 1})

    monkeypatch.setattr(proxy, "IDENTITY", Delegated())
    status, _ = _post(s, "chat", _request("chat", ["refund_payment", "mcp__github__create_issue", "get_weather"]),
                      "fin", db)
    assert status == 200
    assert "refund_payment" not in _names("chat", ps.Upstream.parsed[-1])
    assert "mcp__github__create_issue" not in _names("chat", ps.Upstream.parsed[-1])
    monkeypatch.setattr(proxy, "IDENTITY", real)
    status, _ = _post(s, "chat", _request("chat", ["refund_payment", "get_weather"]), "fin", db)
    assert status == 200 and "refund_payment" in _names("chat", ps.Upstream.parsed[-1])
