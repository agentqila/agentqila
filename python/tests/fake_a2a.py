"""A fake A2A 1.0 agent for tests (C3 R4 A2A gateway): a JSON-RPC agent on a loopback thread, no real agent or provider.

    agent = FakeA2A("echo").start()          # agent.card_url, agent.endpoint, agent.requests
    agent.set("artifact", secret="AKIA...")   # change the behaviour between requests
    agent.change_card(description="new")      # the next card fetch (and the digest) changes
    agent.stop()

Served: `GET /.well-known/agent-card.json` (also `/card-moved`, which answers 302 when `moved_card` is set), and
`POST /a2a` (JSON-RPC: SendMessage, SendStreamingMessage, GetTask, CancelTask, SubscribeToTask, GetExtendedAgentCard,
Create/Get/List/DeleteTaskPushNotificationConfig). Behaviours (`set(name, **options)`):

- `echo`: a COMPLETED task whose artifact is `echo: <first text part>`;
- `artifact`: a COMPLETED task with one artifact (`text`, plus `secret` appended when set);
- `stream`: streaming answers as chunked artifact updates (`chunks`, default the text split in three); a blocking
  SendMessage gets the whole artifact;
- `input_required`: INPUT_REQUIRED for a new task, COMPLETED when the caller continues it with `taskId`;
- `working`: WORKING, for a new task and for every message continuing it (the task stays open);
- `slow`: waits `delay` seconds (default 30; `stop()` and `release()` end the wait) before answering like `echo`;
- `push`: answers WORKING at once, then POSTs a COMPLETED status update to the push config's URL with its token;
- `delegate`: calls another agent through the gateway (`gateway_url`, `credential` the agent's own credential, `target`
  the path) with the ticket read from AQ's extension in the message metadata, as `X-CC-Delegation`; the artifact is the
  downstream answer's first text (or its error reason);
- `llm`: one LLM call through the proxy (`llm_url`, `credential`) with the ticket; the artifact is the reply's id.

Option `task_id` (any behaviour): every new task gets that upstream id (an agent that reuses ids across callers).
Option `hold` (a `threading.Event`, streams): after the first event the stream waits for it (10 s at most).
CancelTask answers the Task (A2A 1.0); SubscribeToTask answers `{"task"}` as one JSON answer.

Every request is logged in `requests`: `{"http", "path", "rpc", "id", "headers" (lower-case names), "message_id",
"task_id", "context_id", "texts" (every text part), "metadata", "bytes"}`."""
from __future__ import annotations

import copy
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

CC_EXTENSION = "https://contextcompiler.dev/a2a/ext/delegation/v1"
TERMINAL = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")


class FakeA2A:
    def __init__(self, behavior: str = "echo", *, name: str = "Fake Agent", token: Optional[str] = None,
                 extended: bool = False, push: bool = False, streaming: bool = True, **options: Any):
        self.requests: list = []
        self.behavior, self.options = behavior, dict(options)
        self.token = token  # a Bearer token the agent requires for JSON-RPC and the extended card (None: open)
        self.tasks: dict = {}
        self.push_configs: dict = {}
        self.moved_card: Optional[str] = None  # the card URL answers 302 to this
        self.card_delay = 0.0
        self.raw_card: Optional[str] = None  # served verbatim instead of the card (duplicate keys, oversized, ...)
        self._release = threading.Event()
        self._seq = 0
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._card: dict = {}
        self._extended_extra = [{"id": "secret-skill", "name": "Secret", "description": "extended only",
                                 "tags": ["x"]}]
        self._name, self._extended, self._push, self._streaming = name, extended, push, streaming

    # --- lifecycle ---------------------------------------------------------------------------------------------------
    def start(self) -> "FakeA2A":
        handler = _handler(self)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True, name="fake-a2a").start()
        self._card = self._default_card()
        return self

    def stop(self) -> None:
        self._release.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "FakeA2A":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def base(self) -> str:
        assert self._server is not None, "not started"
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def card_url(self) -> str:
        return self.base + "/.well-known/agent-card.json"

    @property
    def endpoint(self) -> str:
        return self.base + "/a2a"

    def _default_card(self) -> dict:
        return {"name": self._name, "description": "A fake agent for tests", "version": "1.0.0",
                "supportedInterfaces": [{"url": self.endpoint, "protocolBinding": "JSONRPC",
                                         "protocolVersion": "1.0"}],
                "capabilities": {"streaming": self._streaming, "pushNotifications": self._push,
                                 "extendedAgentCard": self._extended},
                "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
                "skills": [{"id": "echo", "name": "Echo", "description": "Echoes the message", "tags": ["test"]}]}

    # --- scripting ---------------------------------------------------------------------------------------------------
    def set(self, behavior: str, **options: Any) -> None:
        self.behavior, self.options = behavior, dict(options)

    def release(self) -> None:
        """End a `slow` wait."""
        self._release.set()

    def change_card(self, mutate: Optional[Callable[[dict], None]] = None, **fields: Any) -> None:
        """Change the card served from now on: top-level `fields` replaced, then `mutate(card)` (any shape)."""
        card = copy.deepcopy(self._card)
        card.update(fields)
        if mutate is not None:
            mutate(card)
        self._card = card

    def card(self) -> dict:
        return copy.deepcopy(self._card)

    def calls(self, rpc: Optional[str] = None) -> list:
        return [r for r in self.requests if rpc is None or r.get("rpc") == rpc]

    def texts(self) -> list:
        return [t for r in self.requests for t in r.get("texts", [])]

    # --- JSON-RPC ----------------------------------------------------------------------------------------------------
    def _id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}-{self._seq}"

    def _task(self, state: str, text: Optional[str], ctx: Optional[str], task_id: Optional[str] = None) -> dict:
        task = self.tasks.get(task_id) if task_id else None
        if task is None:
            task = {"id": task_id or self.options.get("task_id") or self._id("up-task"), "contextId": ctx or self._id("up-ctx"), "artifacts": [],
                    "history": []}
            self.tasks[task["id"]] = task
        task["status"] = {"state": state}
        if text is not None:
            task["artifacts"] = [{"artifactId": "art-1", "name": "answer", "parts": [{"text": text}]}]
        return task

    def _outcome(self, message: dict, params: dict, texts: list, meta: dict) -> tuple:
        """-> (task dict, extra) for a SendMessage; `extra` is the full text and chunks for a streaming answer."""
        b, o = self.behavior, self.options
        first = texts[0] if texts else ""
        task_id, ctx = message.get("taskId"), message.get("contextId")
        if b == "working":
            known = task_id if task_id and task_id in self.tasks else None
            return self._task("TASK_STATE_WORKING", None, ctx, known), ""
        if b == "input_required":
            if task_id and task_id in self.tasks:
                return self._task("TASK_STATE_COMPLETED", "thanks", ctx, task_id), "thanks"
            return self._task("TASK_STATE_INPUT_REQUIRED", None, ctx), ""
        if b == "artifact":
            text = o.get("text", "the artifact") + (" " + o["secret"] if o.get("secret") else "")
            return self._task("TASK_STATE_COMPLETED", text, ctx), text
        if b == "stream":
            text = o.get("text", "streamed answer in chunks")
            return self._task("TASK_STATE_COMPLETED", text, ctx), text
        if b == "slow":
            self._release.wait(float(o.get("delay", 30)))
            text = "echo: " + first
            return self._task("TASK_STATE_COMPLETED", text, ctx), text
        if b == "push":
            task = self._task("TASK_STATE_WORKING", None, ctx)
            cfg = (params.get("configuration") or {}).get("taskPushNotificationConfig") \
                or (params.get("configuration") or {}).get("pushNotificationConfig")
            if cfg:
                self.push_configs[task["id"]] = cfg
            threading.Thread(target=self._push_later, args=(task["id"],), daemon=True).start()
            return task, ""
        if b == "delegate":
            text = self._delegate(meta, first)
            return self._task("TASK_STATE_COMPLETED", text, ctx), text
        if b == "llm":
            text = self._llm(meta, first)
            return self._task("TASK_STATE_COMPLETED", text, ctx), text
        text = "echo: " + first
        return self._task("TASK_STATE_COMPLETED", text, ctx), text

    def _ticket(self, meta: dict) -> Optional[str]:
        ext = meta.get(CC_EXTENSION) if isinstance(meta, dict) else None
        return ext.get("ticket") if isinstance(ext, dict) else None

    def _delegate(self, meta: dict, text: str) -> str:
        o = self.options
        headers = {"Content-Type": "application/json", "A2A-Version": "1.0",
                   "Authorization": "Bearer " + o.get("credential", "")}
        ticket = self._ticket(meta)
        if ticket:
            headers["X-CC-Delegation"] = ticket
        body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                "params": {"message": {"messageId": self._id("dm"), "role": "ROLE_USER", "parts": [{"text": text}]}}}
        try:
            req = urllib.request.Request(o["gateway_url"].rstrip("/") + "/" + o["target"], method="POST",
                                         data=json.dumps(body).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            return f"http {e.code}"
        except (OSError, ValueError):
            return "unreachable"
        if "error" in out:
            data = out["error"].get("data") or [{}]
            return "refused: " + str(data[0].get("reason", out["error"].get("message")))
        task = (out.get("result") or {}).get("task") or {}
        for art in task.get("artifacts") or []:
            for p in art.get("parts") or []:
                if "text" in p:
                    return p["text"]
        return ""

    def _llm(self, meta: dict, text: str) -> str:
        o = self.options
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + o.get("credential", "")}
        ticket = self._ticket(meta)
        if ticket:
            headers["X-CC-Delegation"] = ticket
        body = {"model": o.get("model", "fake-model"), "messages": [{"role": "user", "content": text}]}
        try:
            req = urllib.request.Request(o["llm_url"], method="POST", data=json.dumps(body).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                return str(json.loads(r.read()).get("id", ""))
        except urllib.error.HTTPError as e:
            return f"http {e.code}"
        except (OSError, ValueError):
            return "unreachable"

    def _push_later(self, task_id: str) -> None:
        time.sleep(float(self.options.get("push_delay", 0.2)))
        cfg = self.push_configs.get(task_id)
        task = self._task("TASK_STATE_COMPLETED", "pushed", None, task_id)
        if not cfg or not cfg.get("url"):
            return
        headers = {"Content-Type": "application/json"}
        if cfg.get("token"):
            headers["X-A2A-Notification-Token"] = cfg["token"]
        auth = cfg.get("authentication") or {}
        if auth.get("credentials"):
            headers["Authorization"] = f"{auth.get('scheme', 'Bearer')} {auth['credentials']}"
        body = {"statusUpdate": {"taskId": task_id, "contextId": task["contextId"], "status": task["status"],
                                 "final": True}}
        try:
            req = urllib.request.Request(cfg["url"], method="POST", data=json.dumps(body).encode(), headers=headers)
            urllib.request.urlopen(req, timeout=10).close()
        except (OSError, ValueError):
            self.requests.append({"http": "WEBHOOK_FAILED", "path": cfg["url"], "headers": {}, "texts": []})

    def rpc(self, method: str, params: dict, headers: dict) -> tuple:
        """-> (result dict | None, error dict | None)."""
        if method in ("SendMessage", "SendStreamingMessage"):
            message = params.get("message") or {}
            texts = [p["text"] for p in message.get("parts") or [] if isinstance(p, dict) and "text" in p]
            meta = message.get("metadata") or {}
            task, text = self._outcome(message, params, texts, meta)
            return {"task": copy.deepcopy(task), "_text": text}, None
        if method in ("GetTask", "CancelTask", "SubscribeToTask"):
            task = self.tasks.get(params.get("id"))
            if task is None:
                return None, {"code": -32001, "message": "Task not found"}
            if method == "CancelTask":
                task["status"] = {"state": "TASK_STATE_CANCELED"}
            return {"task": copy.deepcopy(task)} if method == "SubscribeToTask" else copy.deepcopy(task), None
        if method == "GetExtendedAgentCard":
            if not self._extended:
                return None, {"code": -32007, "message": "Authenticated Extended Card not configured"}
            card = self.card()
            card["skills"] = card["skills"] + self._extended_extra
            return card, None
        if method == "CreateTaskPushNotificationConfig":
            cfg = dict(params.get("taskPushNotificationConfig") or params)
            cid = self._id("up-cfg")
            self.push_configs[params.get("taskId") or cfg.get("taskId")] = cfg
            return {"id": cid, "taskId": params.get("taskId"), **{k: v for k, v in cfg.items() if k != "token"}}, None
        if method in ("GetTaskPushNotificationConfig", "ListTaskPushNotificationConfigs",
                      "DeleteTaskPushNotificationConfig"):
            return {}, None
        return None, {"code": -32601, "message": "Method not found"}


def _handler(agent: FakeA2A) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a: Any) -> None:  # silence
            return

        def _headers(self) -> dict:
            return {k.lower(): v for k, v in self.headers.items()}

        def _send(self, status: int, body: bytes, ctype: str = "application/json", extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            agent.requests.append({"http": "GET", "path": self.path, "headers": self._headers(), "texts": []})
            if self.path == "/.well-known/agent-card.json":
                if agent.card_delay:
                    time.sleep(agent.card_delay)
                if agent.moved_card:
                    return self._send(302, b"", extra={"Location": agent.moved_card})
                body = agent.raw_card.encode() if agent.raw_card is not None else json.dumps(agent._card).encode()
                return self._send(200, body)
            self._send(404, b"{}")

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            headers = self._headers()
            entry = {"http": "POST", "path": self.path, "headers": headers, "texts": [], "bytes": n}
            agent.requests.append(entry)
            try:
                req = json.loads(raw)
            except ValueError:
                return self._send(400, b"{}")
            method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
            msg = params.get("message") or {}
            entry.update(rpc=method, id=rid, message_id=msg.get("messageId"), task_id=msg.get("taskId") or params.get("id"),
                         context_id=msg.get("contextId"), metadata=msg.get("metadata"),
                         texts=[p["text"] for p in msg.get("parts") or [] if isinstance(p, dict) and "text" in p])
            if agent.token and headers.get("authorization") != "Bearer " + agent.token:
                return self._send(401, b'{"error":"unauthorized"}')
            result, error = agent.rpc(method, params, headers)
            if error is not None:
                return self._send(200, json.dumps({"jsonrpc": "2.0", "id": rid, "error": error}).encode())
            if method == "SendStreamingMessage":
                return self._stream(rid, result)
            result.pop("_text", None)
            self._send(200, json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode())

        def _stream(self, rid: Any, result: dict) -> None:
            task, text = result["task"], result.get("_text", "")
            chunks = agent.options.get("chunks") or ([text[i:i + max(1, len(text) // 3)]
                                                      for i in range(0, len(text), max(1, len(text) // 3))]
                                                     if agent.behavior == "stream" else [])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()

            def emit(obj: dict) -> None:
                self.wfile.write(b"data: " + json.dumps({"jsonrpc": "2.0", "id": rid, "result": obj}).encode() + b"\n\n")
                self.wfile.flush()
            tid, cid = task["id"], task["contextId"]
            emit({"statusUpdate": {"taskId": tid, "contextId": cid, "status": {"state": "TASK_STATE_WORKING"}}})
            hold = agent.options.get("hold")  # a threading.Event: the rest of the stream waits for it (10 s at most)
            if hold is not None:
                hold.wait(10)
            for i, c in enumerate(chunks):
                emit({"artifactUpdate": {"taskId": tid, "contextId": cid, "append": i > 0,
                                         "lastChunk": i == len(chunks) - 1,
                                         "artifact": {"artifactId": "art-1", "parts": [{"text": c}]}}})
            if not chunks:
                emit({"task": {k: v for k, v in task.items() if k != "history"}})
            else:
                emit({"statusUpdate": {"taskId": tid, "contextId": cid, "status": task["status"], "final": True}})
            self.close_connection = True

    return Handler
