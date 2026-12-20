"""A scratch AgentQila stack for `cc demo`, the parity test and live tests: its own Postgres database, its own
dashboard port, an optional scripted provider, an optional proxy. Nothing here touches a live install:

- the database name must start with `cc_test` (and is never `ccdb`); the dashboard and proxy run in child processes with a
  private HOME and a private data directory, on ports chosen here (8741 and 8760 are refused);
- the process that uses this module never needs `CC_METRICS_DSN`; the scratch DSN goes to the children only;
- keys and passwords live in memory and in the private directory, never in output.

The scripted provider is a stand-in for the model PROVIDER ONLY and says so: every reply starts with
`[scripted provider]`, carries `x-cc-scripted-provider: 1`, and its token counts are its own estimate of what it received.
Everything between the client and the provider (compiler, guard, budgets, ingest, dashboard rows) is the real code.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

LOOPBACK = "127.0.0.1"
LIVE_PORTS = {8741, 8760}
SCRIPTED_MODELS = {"anthropic": "claude-sonnet-4-5", "openai": "gpt-4o"}
SCRIPTED_LABEL = "[scripted provider]"


class StackError(RuntimeError):
    """A stack that cannot start or a refused unsafe setting; the message holds no secret."""


# -- the scripted provider ---------------------------------------------------------------------------------------

def _responses_object(body: dict, text: str, tokens: int) -> dict:
    """An OpenAI Responses API reply (`/v1/responses`) carrying `text`."""
    return {"id": "resp_scripted", "object": "response", "created_at": 0, "status": "completed", "error": None,
            "incomplete_details": None, "instructions": None, "max_output_tokens": None,
            "model": body.get("model") or SCRIPTED_MODELS["openai"], "metadata": {}, "parallel_tool_calls": True,
            "temperature": 1.0, "tool_choice": "auto", "tools": [], "top_p": 1.0,
            "output": [{"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}],
            "usage": {"input_tokens": tokens, "output_tokens": 24, "total_tokens": tokens + 24,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}


class ScriptedProvider:
    """An Anthropic-messages and OpenAI-chat shaped HTTP server on loopback. Replies are deterministic; `calls` counts
    requests and `received_tokens` the estimated input tokens it was sent (len/4, what a real provider would bill)."""

    def __init__(self, port: int = 0):
        self.calls = 0
        self.received_tokens = 0
        self.log: list = []  # [{path, input_tokens}]
        self.bodies: list = []  # the raw request bodies received (tests compare what the provider actually got)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # quiet
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                # the estimate is over the canonical JSON of the body, so two clients that serialise the same request
                # differently (spaces after separators) are counted alike
                canon = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode() if body else raw
                tokens = max(1, len(canon) // 4)
                owner.calls += 1
                owner.received_tokens += tokens
                owner.log.append({"path": self.path, "input_tokens": tokens})
                owner.bodies.append(raw)
                text = f"{SCRIPTED_LABEL} received about {tokens} input tokens."
                if body.get("stream") is True:
                    return self._stream(body, text, tokens)
                if self.path.split("?")[0].rstrip("/").endswith("/responses"):
                    out = _responses_object(body, text, tokens)
                elif "/messages" in self.path:
                    out = {"id": "msg_scripted", "type": "message", "role": "assistant", "model": SCRIPTED_MODELS["anthropic"],
                           "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
                           "usage": {"input_tokens": tokens, "output_tokens": 24}}
                else:
                    out = {"id": "chatcmpl-scripted", "object": "chat.completion", "created": 0,
                           "model": body.get("model") or SCRIPTED_MODELS["openai"],
                           "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": tokens, "completion_tokens": 24, "total_tokens": tokens + 24}}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("x-cc-scripted-provider", "1")
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, body: dict, text: str, tokens: int) -> None:
                """The same reply as server-sent events, in the shape of whichever API the path is (Anthropic messages,
                OpenAI Responses, OpenAI chat), split into three text pieces."""
                pieces = [text[i:i + max(1, len(text) // 3)] for i in range(0, len(text), max(1, len(text) // 3))]
                frames: list = []
                path = self.path.split("?")[0].rstrip("/")
                model = body.get("model") or SCRIPTED_MODELS["openai"]
                if path.endswith("/responses"):
                    final = _responses_object(body, text, tokens)
                    frames.append(("response.created", {"type": "response.created", "response": {**final, "status": "in_progress", "output": []}}))
                    for p in pieces:
                        frames.append(("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0,
                                                                      "content_index": 0, "delta": p}))
                    frames.append(("response.completed", {"type": "response.completed", "response": final}))
                elif "/messages" in path:
                    frames.append(("message_start", {"type": "message_start", "message": {
                        "id": "msg_scripted", "type": "message", "role": "assistant", "model": SCRIPTED_MODELS["anthropic"], "content": [],
                        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": tokens, "output_tokens": 1}}}))
                    frames.append(("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}))
                    for p in pieces:
                        frames.append(("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": p}}))
                    frames.append(("content_block_stop", {"type": "content_block_stop", "index": 0}))
                    frames.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                                     "usage": {"output_tokens": 24}}))
                    frames.append(("message_stop", {"type": "message_stop"}))
                else:
                    base = {"id": "chatcmpl-scripted", "object": "chat.completion.chunk", "created": 0, "model": model}
                    for i, p in enumerate(pieces):
                        delta = {"content": p, **({"role": "assistant"} if i == 0 else {})}
                        frames.append((None, {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}))
                    frames.append((None, {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
                    if (body.get("stream_options") or {}).get("include_usage"):
                        frames.append((None, {**base, "choices": [], "usage": {"prompt_tokens": tokens, "completion_tokens": 24,
                                                                               "total_tokens": tokens + 24}}))
                chunks = [(f"event: {e}\n".encode() if e else b"") + b"data: " + json.dumps(d).encode() + b"\n\n" for e, d in frames]
                if not path.endswith("/responses") and "/messages" not in path:
                    chunks.append(b"data: [DONE]\n\n")
                self.send_response(200)  # HTTP/1.0: the body ends when the connection closes, so it can be sent frame by frame
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("x-cc-scripted-provider", "1")
                self.end_headers()
                for c in chunks:
                    self.wfile.write(c)
                    self.wfile.flush()
                    time.sleep(0.02)

        self._server = ThreadingHTTPServer((LOOPBACK, port), Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://{LOOPBACK}:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> "ScriptedProvider":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# -- helpers --------------------------------------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        return s.getsockname()[1]


def http_json(method: str, url: str, body: Any = None, headers: Optional[dict] = None, timeout: float = 30) -> tuple:
    """(status, parsed JSON or text) over urllib, loopback only; never raises on an HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - loopback scratch stack
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode("utf-8", "replace")


def _assert_scratch_db(name: str) -> None:
    if name == "ccdb" or not name.startswith("cc_test"):
        raise StackError(f"refusing database {name!r}: scratch databases start with cc_test")


def _with_db(dsn: str, name: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    return make_conninfo(**{**conninfo_to_dict(dsn), "dbname": name})


@dataclass
class Stack:
    """A running scratch stack. Build with `Stack.start(admin_dsn, workdir)`; `stop()` removes the database."""
    workdir: Path
    admin_dsn: str
    db_name: str
    dsn: str
    dashboard_port: int
    url: str
    workspace: str = ""
    provider: Optional[ScriptedProvider] = None
    proxy_port: int = 0
    proxy_url: str = ""
    workspace_name: str = "Scratch workspace"
    upstream: Optional[str] = None
    _env: dict = field(default_factory=dict, repr=False)
    _procs: dict = field(default_factory=dict, repr=False)
    _admin_password: str = field(default="", repr=False)
    _bearer: str = field(default="", repr=False)

    # -- lifecycle --
    @classmethod
    def start(cls, admin_dsn: str, workdir: Path, *, with_proxy: bool = False, provider: Optional[ScriptedProvider] = None,
              port: int = 0, proxy_port: int = 0, db_name: Optional[str] = None,
              workspace_name: str = "Scratch workspace", upstream: Optional[str] = None) -> "Stack":
        import psycopg
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        name = db_name or f"cc_test_demo_{secrets.token_hex(4)}"
        _assert_scratch_db(name)
        port = port or free_port()
        proxy_port = (proxy_port or free_port()) if with_proxy else 0
        if port in LIVE_PORTS or proxy_port in LIVE_PORTS:
            raise StackError("refusing a live port (8741, 8760)")
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            c.execute(f"CREATE DATABASE {name}")
        s = cls(workdir, admin_dsn, name, _with_db(admin_dsn, name), port, f"http://{LOOPBACK}:{port}",
                provider=provider, proxy_port=proxy_port, proxy_url=f"http://{LOOPBACK}:{proxy_port}" if proxy_port else "",
                workspace_name=workspace_name, upstream=upstream)
        try:
            s._prepare()
            s._spawn_dashboard()
            if with_proxy:
                s._spawn_proxy()
        except BaseException:
            s.stop()
            raise
        return s

    def stop(self) -> None:
        for p in self._procs.values():
            try:
                p.terminate()
                p.wait(15)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass
        self._procs.clear()
        if self.provider is not None:
            try:
                self.provider.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            import psycopg
            with psycopg.connect(self.admin_dsn, autocommit=True) as c:
                c.execute(f"DROP DATABASE IF EXISTS {self.db_name} WITH (FORCE)")
        except Exception:  # noqa: BLE001
            pass

    # -- setup --
    def _prepare(self) -> None:
        import psycopg
        from context_compiler import catalog_store as catalog, project_store, runtime_store, workspace_store as ws
        from context_compiler.metrics.postgres import PostgresSink
        from context_compiler.runtime_api import new_seed
        w = self.workdir
        (w / "home").mkdir(exist_ok=True)
        self._admin_password = secrets.token_hex(24)
        self._env = {
            "CC_INSTALL_MODE": "shared", "CC_RUNTIME_ISSUER": "cc_scratch", "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1",
            "CC_DASHBOARD_USERS_PATH": str(w / "users.json"), "CC_DASHBOARD_SECRET_PATH": str(w / "dashboard.key"),
            "CC_DASHBOARD_PUBLIC_URL": self.url, "CC_PROXY_URL": self.proxy_url or "https://proxy.invalid/",
            "CC_CONFIG_PATH": str(w / "cc.config.json"), "CC_ADMIN_PASSWORD": self._admin_password,
            "CC_SECRET_KEY": secrets.token_hex(32), "CC_RUNTIME_KEY_MAIN": new_seed(),
            "CC_RUNTIME_SIGNING_KEY": "env:CC_RUNTIME_KEY_MAIN", "CC_METRICS_DSN": self.dsn,
            # the dashboard compiles bundles from the proxy's settings it reads from its OWN environment, so every setting
            # the scratch proxy overrides is set here too (docs/security.md: "Configure the dashboard and the proxy alike")
            "CC_VAULT": "0",
            "HOME": str(w / "home"), "USERPROFILE": str(w / "home"), "PYTHONIOENCODING": "utf-8",
        }
        (w / "cc.config.json").write_text("{}", encoding="utf-8")
        PostgresSink(self.dsn).close()
        with psycopg.connect(self.dsn) as conn:
            catalog.ensure_schema(conn)
            conn.commit()
            ws.mirror_users(conn, [("admin", "admin", True)], complete=False)
            cat = catalog.create_catalog(conn, "Scratch demo", "scratch")
            namespace = catalog.create_namespace(conn, cat, "Runs", "scratch")
            self.workspace = ws.create_workspace(conn, self.workspace_name, "Scratch stack: nothing here is a real customer workspace",
                                                 [{"catalog": cat, "access": "read_write"}], namespace, ["admin"], [], False, "scratch")
            runtime_store.set_runtime(conn, self.workspace, {"placement": "proxy_or_embedded"}, "scratch")
            catalog.set_grant(conn, "admin", cat, "manage", "scratch")
            project_store.create_project(conn, self.workspace, "demo", ["admin"], [cat], "scratch")
            conn.commit()

    def _child_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
        env.update(self._env)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH", "")) if p)
        return env

    def _spawn_dashboard(self) -> None:
        log = (self.workdir / "dashboard.log").open("ab")
        code = ("import sys; from context_compiler.scratch_stack import _serve; _serve(int(sys.argv[1]))")
        p = subprocess.Popen([sys.executable, "-c", code, str(self.dashboard_port)], env=self._child_env(), stdout=log, stderr=log,
                             cwd=str(self.workdir), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._procs["dashboard"] = p
        for _ in range(120):
            if p.poll() is not None:
                raise StackError("the scratch dashboard exited; see dashboard.log in the work directory")
            status, _ = http_json("GET", self.url + "/api/health", timeout=2) if _listening(self.dashboard_port) else (0, None)
            if status in (200, 401):
                return
            time.sleep(1)
        raise StackError("the scratch dashboard did not start in time")

    def _spawn_proxy(self) -> None:
        script = find_proxy_script()
        if script is None:
            raise StackError("the proxy script is not part of this install (a released wheel carries it): reinstall, or use a "
                             "source checkout, or set CC_PROXY_SCRIPT")
        home = self.workdir / "proxy-home"
        home.mkdir(exist_ok=True)
        env = self._child_env()
        upstream = self.upstream or (self.provider.url if self.provider is not None else "http://127.0.0.1:9")
        env.update(CC_PROXY_DSN=self.dsn, CC_PROXY_PORT=str(self.proxy_port), CC_PROXY_HOST=LOOPBACK,
                   CC_CONFIG_FILE=str(self.workdir / "cc.config.json"), CC_UPSTREAM=upstream, CC_PROXY_PROMPT_SCORING="0",
                   CC_PROXY_OTEL="0", CC_VAULT="0", CC_OUTBOX_DIR=str(home / "outbox"), CC_CHECKPOINT_DIR=str(home / "checkpoint"),
                   CC_HANDOFF_KEY_PATH=str(home / "handoff.key"), CC_REPLICA_ID="scratch-proxy",
                   ANTHROPIC_API_KEY="sk-ant-scratch-not-a-key", OPENAI_API_KEY="sk-scratch-not-a-key",
                   HOME=str(home), USERPROFILE=str(home))
        env.pop("CC_PROXY_NO_DB", None)
        log = (self.workdir / "proxy.log").open("ab")
        p = subprocess.Popen([sys.executable, str(script)], env=env, stdout=log, stderr=log, cwd=str(script.parent.parent),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._procs["proxy"] = p
        for _ in range(120):
            if p.poll() is not None:
                raise StackError("the scratch proxy exited; see proxy.log in the work directory")
            if _listening(self.proxy_port) and http_json("GET", self.proxy_url + "/__cc_status", timeout=2)[0] == 200:
                return
            time.sleep(1)
        raise StackError("the scratch proxy did not start in time")

    # -- dashboard access (admin; the password and bearer never leave this object) --
    def admin(self, method: str, path: str, body: Any = None) -> tuple:
        if not self._bearer:
            st, out = http_json("POST", self.url + "/api/auth/login", {"username": "admin", "password": self._admin_password})
            if st != 200 or not isinstance(out, dict) or not out.get("token"):
                raise StackError("could not sign in to the scratch dashboard")
            self._bearer = out["token"]
        return http_json(method, self.url + path, body, {"Authorization": f"Bearer {self._bearer}", "X-CC-Workspace": self.workspace})

    def admin_login(self) -> tuple:
        """(username, password): for opening the scratch dashboard in a browser. The caller prints only what it must."""
        return "admin", self._admin_password

    def dashboard_client(self) -> Any:
        """A `wiring.DashboardClient` already signed in as the scratch admin (cc init's own client)."""
        from context_compiler import wiring
        c = wiring.DashboardClient(self.url)
        c.login("admin", self._admin_password)
        return c


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((LOOPBACK, port)) == 0


def find_proxy_script() -> Optional[Path]:
    """The proxy entry point: CC_PROXY_SCRIPT, a source checkout's `proxy/cc_proxy.py`, or the copy a wheel carries
    (`context_compiler/_proxy/`); None only when none exists."""
    from context_compiler import proxy_main
    return proxy_main.find_script()


def _serve(port: int) -> None:  # pragma: no cover - runs in the child process
    """The scratch dashboard (child process): the real server on the scratch database, loopback only."""
    from context_compiler.dashboard import server
    import uvicorn
    server._proxy_status = lambda: {"reachable": False, "reason": "scratch stack"}
    app = server.create_app(os.environ["CC_METRICS_DSN"], bind_host=LOOPBACK)
    uvicorn.run(app, host=LOOPBACK, port=port, proxy_headers=False, log_level="warning")
