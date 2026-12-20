"""Shared harness for the embedded SDK's Postgres tests (C3 R3 Task 11): the real dashboard routes (`runtime_api` in a
`server.create_app`) on a scratch database, and embedded `Runtime`s whose control-plane transport is a TestClient on
that app (no sockets). A separate process builds its own app on the same database, so N processes are N dashboard
replicas and N embedded hosts sharing one ledger.

    env = runtime_env(seed)                     # the environment every process needs (signing key, shared mode)
    app = app_for(dsn); rt = runtime_for(app, token, workspace)"""
from __future__ import annotations

import os
import urllib.parse
from typing import Any, Optional

URL = "https://testserver"
MODEL = "claude-sonnet-4-5"


def runtime_env(seed: str) -> dict:
    return {"CC_INSTALL_MODE": "shared", "CC_RUNTIME_ISSUER": "inst_test", "CC_RUNTIME_KEY_MAIN": seed,
            "CC_RUNTIME_SIGNING_KEY": "env:CC_RUNTIME_KEY_MAIN", "CC_PROXY_URL": "https://proxy.example.internal/"}


def schema(dsn: str) -> None:
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        conn.commit()


def app_for(dsn: str) -> Any:
    from context_compiler.dashboard import server
    server._proxy_status = lambda: {"reachable": False}
    return server.create_app(dsn)


class ClientTransport:
    """`embedded_control.Transport` over a TestClient: the runtime talks to the real routes in-process."""

    def __init__(self, client: Any):
        self.client = client
        self.requests: list = []

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
        u = urllib.parse.urlsplit(url)
        path = u.path + (f"?{u.query}" if u.query else "")
        self.requests.append((method, u.path))
        r = self.client.request(method, path, headers=headers, content=body)
        return r.status_code, dict(r.headers), r.content


def client_for(app: Any) -> Any:
    from _dash import remote_client
    return remote_client(app)


def runtime_for(app_or_client: Any, token: str, workspace: Optional[str], **kw) -> Any:
    from context_compiler.embedded import Runtime
    client = app_or_client if hasattr(app_or_client, "request") else client_for(app_or_client)
    kw.setdefault("background", False)
    return Runtime(URL, token, workspace, transport=ClientTransport(client), **kw)


def body(text: str = "hello there", model: str = MODEL) -> bytes:
    import json
    return json.dumps({"model": model, "max_tokens": 10, "messages": [{"role": "user", "content": text}]}).encode()


def reply(text: str = "hi", input_tokens: int = 50, output_tokens: int = 20, model: str = MODEL) -> bytes:
    import json
    return json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                       "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                       "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}}).encode()


def call(rt: Any, text: str = "hello there", answer: str = "hi", project: Optional[str] = None, **usage: int) -> Any:
    """One admitted call (`project`: the X-CC-Project a principal without a personal project must name)."""
    headers = {"content-type": "application/json", **({"X-CC-Project": project} if project else {})}
    c = rt.begin("/v1/messages", headers, body(text))
    out = c.reply(200, reply(answer, **usage))
    assert out["ok"] and out["refuse"] is None, out
    c.close()
    return c


def text_columns_containing(dsn: str, needle: str) -> list:
    """Every (table, column) of the public schema whose text / json value contains `needle`."""
    import psycopg
    hits = []
    with psycopg.connect(dsn) as conn:
        cols = conn.execute("""SELECT table_name, column_name FROM information_schema.columns
                               WHERE table_schema = 'public'
                                 AND data_type IN ('text', 'character varying', 'json', 'jsonb', 'ARRAY')""").fetchall()
        for table, col in cols:
            n = conn.execute(f'SELECT count(*) FROM "{table}" WHERE "{col}"::text LIKE %s',
                             (f"%{needle}%",)).fetchone()[0]
            if n:
                hits.append((table, col))
    return hits


def set_env(env: dict) -> None:
    os.environ.update(env)
