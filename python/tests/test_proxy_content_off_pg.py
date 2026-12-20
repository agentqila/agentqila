"""With content storage off (the default) the proxy stores no prompt or reply text in Postgres (README, docs/security.md
"What is stored"): requests with a marker in the prompt and the reply go through a shared-mode proxy writing to a
scratch database, then every row of every table is searched for the markers. Counts, scores and ids are still recorded.

The two documented exceptions hold redacted prompt text and are checked column by column: the run title
(cc_runs.title, secrets and PII redacted: response-restore spec section 5 row 6) and the turn prompt preview
(cc_spans.metadata.prompt, at most 200 characters, secrets and PII redacted: docs/security.md, roles)."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn

DEMO = Path(__file__).resolve().parents[2] / "proxy"
PROMPT = "promptmarker5521"  # in the user's prompt, the system prompt and a tool result
REPLY = "replymarker8830"    # in the model's reply
EMAIL = "carol.content@example.com"  # PII in the prompt: never stored, not even in the documented columns
PROVIDER_KEY = "sk-ant-provider-key-content-off"
UA = "claude-cli/2.1.291 (external, cli)"
USERS = [("alice", "admin", True), ("fin", "viewer", True)]

pytestmark = requires_postgres


class _Upstream(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = self.path
        stream = bool(json.loads(raw).get("stream"))
        text = f"Done: {REPLY} for you."
        if "chat" in path:
            body = {"id": "c1", "object": "chat.completion", "model": "gpt-5", "choices": [{
                "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}}
            out = json.dumps(body).encode()
        elif stream:
            ev = [("message_start", {"type": "message_start", "message": {
                      "id": "m", "type": "message", "role": "assistant", "content": [], "model": "claude-opus-5-5",
                      "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                  ("content_block_start", {"type": "content_block_start", "index": 0,
                                           "content_block": {"type": "text", "text": ""}}),
                  ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "text_delta", "text": text}}),
                  ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                  ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                     "usage": {"output_tokens": 5}}),
                  ("message_stop", {"type": "message_stop"})]
            out = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()
        else:
            out = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                              "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                              "usage": {"input_tokens": 12, "output_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def _world(dsn):
    """One workspace with a member and a token (shared mode)."""
    import psycopg
    from context_compiler import catalog, workspace_store as ws
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Finance tools", "alice")
        w = ws.create_workspace(c, "Finance", "", [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}], ns,
                                ["fin"], [], False, "alice")
        token = ws.create_token(c, w, "fin", "t", 30, None, actor="fin")["token"]
        c.commit()
    return token


def _requests():
    """(path, body): Claude Code (streamed and not) and an OpenAI chat request, each carrying PROMPT."""
    sys_text = f"You are Claude Code, Anthropic's official CLI for Claude. {PROMPT} system."
    anth = lambda stream, sid: {  # noqa: E731
        "model": "claude-opus-5-5", "max_tokens": 64, "stream": stream, "system": sys_text,
        "metadata": {"user_id": f"user_x_account__session_{sid}"},
        "messages": [
            {"role": "user", "content": f"Please summarise {PROMPT} in the ledger for {EMAIL}."},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Read",
                                               "input": {"file_path": f"/tmp/{PROMPT}.txt"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                          "content": f"file says {PROMPT}"},
                                         {"type": "text", "text": f"And now {PROMPT} again."}]}],
        "tools": [{"name": "Read", "description": "Reads a file", "input_schema": {"type": "object"}}]}
    first = lambda stream: {  # noqa: E731  # a turn's first request: the run is titled from it
        "model": "claude-opus-5-5", "max_tokens": 64, "stream": stream, "system": sys_text,
        "messages": [{"role": "user", "content": f"Please summarise {PROMPT} in ledger {int(stream)} for {EMAIL}."}],
        "tools": [{"name": "Read", "description": "Reads a file", "input_schema": {"type": "object"}}]}
    return [("/v1/messages", first(False)), ("/v1/messages", first(True)),
            ("/v1/messages", anth(False, uuid.uuid4())), ("/v1/messages", anth(True, uuid.uuid4())),
            ("/v1/chat/completions", {"model": "gpt-5", "messages": [
                {"role": "system", "content": sys_text},
                {"role": "user", "content": f"Please summarise {PROMPT} in the ledger for {EMAIL}."}]})]


def _load_proxy():
    if str(DEMO) not in sys.path:
        sys.path.insert(0, str(DEMO))
    spec = importlib.util.spec_from_file_location(f"cc_proxy_content_off_{uuid.uuid4().hex[:6]}", DEMO / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


#: The documented columns that hold redacted prompt text (see the module docstring), blanked before the search.
DOCUMENTED = {"cc_runs": "jsonb_set(to_jsonb(x), '{title}', '\"\"')",
              "cc_spans": "jsonb_set(to_jsonb(x), '{metadata}', COALESCE(x.metadata, '{}'::jsonb) - 'prompt')"}


def _hits(dsn, markers, documented=False):
    """(tables, [(table, marker, row text)], counts). `documented`: also search the documented columns."""
    import psycopg
    with psycopg.connect(dsn) as conn:
        tables = [t for (t,) in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()").fetchall()]
        hits = []
        for t in tables:
            for m in markers:
                expr = "x::text" if documented or t not in DOCUMENTED else f"({DOCUMENTED[t]})::text"
                for (row,) in conn.execute(f'SELECT {expr} FROM "{t}" x WHERE {expr} LIKE %s', (f"%{m}%",)):
                    hits.append((t, m, row[:400]))
        counts = {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                  for t in ("cc_runs", "cc_spans", "cc_llm_usage", "cc_cbe_evaluations", "cc_trace_steps")
                  if t in tables}
    return tables, hits, counts


@pytest.fixture
def proxied(monkeypatch, tmp_path):
    """Send the requests through a shared-mode proxy (content storage at its default) writing to a scratch database;
    yields the database DSN once every write has landed."""
    with scratch_dsn("cc_pxco") as dsn:
        token = _world(dsn)
        up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        for k in ("CC_PROXY_STORE_CONTENT", "CC_PROXY_NO_DB", "CC_PROXY_DEBUG_LOG"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.chdir(tmp_path)
        for k, v in {"CC_PROXY_DSN": dsn, "CC_INSTALL_MODE": "shared", "CC_UPSTREAM": "http://%s:%d" % up.server_address,
                     "ANTHROPIC_API_KEY": PROVIDER_KEY, "OPENAI_API_KEY": "sk-openai-provider-key-content-off",
                     "CC_DASHBOARD_URL": "http://127.0.0.1:9", "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_OTEL": "0",
                     "CC_VAULT": "0"}.items():
            monkeypatch.setenv(k, v)
        proxy = _load_proxy()
        srv = None
        try:
            assert proxy.INSTALL_MODE == "shared" and proxy.STORE_CONTENT is False and proxy.pg_sink is not None
            assert proxy.IDENTITY.resolvers[0].listener.wait_healthy(10)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            reqs = _requests()
            for path, body in reqs:
                c = http.client.HTTPConnection(*srv.server_address[:2], timeout=30)
                try:
                    c.request("POST", path, body=json.dumps(body).encode(), headers={
                        "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": UA,
                        "x-api-key": token, "Authorization": "Bearer " + token})
                    r = c.getresponse()
                    got = r.read()
                finally:
                    c.close()
                assert r.status == 200, got[:300]
                assert REPLY.encode() in got  # the client still gets the reply
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if proxy.trace_writer.drain(0) and proxy.pg_sink.flush(1):
                    _, _, counts = _hits(dsn, [])
                    if counts.get("cc_cbe_evaluations", 0) >= len(reqs) - 1 and counts.get("cc_runs", 0) >= 1 \
                            and counts.get("cc_llm_usage", 0) >= len(reqs):
                        break
                time.sleep(0.1)
            time.sleep(0.3)
            assert proxy.trace_writer.drain(5) and proxy.pg_sink.flush(5)
            yield dsn
        finally:
            for s in (srv, up):
                if s is not None:
                    s.shutdown()
                    s.server_close()
            for obj in (getattr(proxy, "TOOL_ACCESS", None), getattr(proxy, "IDENTITY", None), proxy.pg_sink):
                try:
                    if obj is not None and hasattr(obj, "close"):
                        obj.close()
                except Exception:  # noqa: BLE001
                    pass


def test_no_prompt_or_reply_text_in_any_table_when_content_storage_is_off(proxied):
    tables, hits, counts = _hits(proxied, [PROMPT, REPLY, EMAIL, EMAIL.split("@")[0]])
    assert not hits, "\n".join(f"{t} [{m}]: {row}" for t, m, row in hits)
    # what is still recorded: runs, spans, usage and evaluations (counts, scores, ids)
    assert counts.get("cc_runs", 0) >= 1 and counts.get("cc_spans", 0) >= 1, counts
    assert counts.get("cc_llm_usage", 0) >= 5 and counts.get("cc_cbe_evaluations", 0) >= 4, counts
    assert len(tables) > 20


def test_the_documented_title_and_preview_hold_no_pii_and_no_reply(proxied):
    import psycopg
    _, hits, _ = _hits(proxied, [REPLY, EMAIL, EMAIL.split("@")[0]], documented=True)
    assert not hits, "\n".join(f"{t} [{m}]: {row}" for t, m, row in hits)
    with psycopg.connect(proxied) as conn:
        titles = [t for (t,) in conn.execute("SELECT title FROM cc_runs WHERE title <> ''")]
        previews = [p for (p,) in conn.execute("SELECT metadata->>'prompt' FROM cc_spans WHERE metadata ? 'prompt'")]
    assert titles and all(PROMPT in t for t in titles), titles  # redacted, not removed: documented
    assert previews and all(len(p) <= 200 for p in previews), previews


def test_cbe_rows_keep_scores_and_counts(proxied):
    import psycopg
    with psycopg.connect(proxied) as conn:
        rows = conn.execute("SELECT overall_score, signal_count, breakdown FROM cc_cbe_evaluations").fetchall()
    assert rows
    for score, signals, b in rows:
        assert score is not None and signals >= 1
        assert isinstance(b["relevancy"]["missed_concepts"], int) and b["relevancy"]["total_task_concepts"] >= 1
