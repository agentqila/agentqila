"""The loopback relay (C3 R5, FM16 / FM17): a small HTTP server inside the application's process that the Claude Code
CLI subprocess (Claude Agent SDK) is pointed at, so the CLI's model calls go through the same embedded runtime as any
other governed client, with the application's own key.

    relay = Relay(rt, binding, "https://api.anthropic.com")
    env["ANTHROPIC_BASE_URL"] = relay.url          # http://127.0.0.1:<port>/<capability>
    ...
    relay.governed_tokens                          # input + output tokens the runtime governed (FM17)
    relay.close()

It decides nothing: each request is handed to `rt.governed_http("anthropic")` (the adapter `rt.wrap` installs) under
`binding.scope(...)`, and the reply, a refusal or an SSE stream, is written back as the runtime produced it.

Security (reviewed code; FM32):
  - it listens on 127.0.0.1 only (`BIND_HOST`, a constant: no parameter, setting or environment variable changes it),
    on an ephemeral port;
  - the capability is 32 random bytes (base64url), the first path segment; it is compared in constant time
    (`hmac.compare_digest`); a wrong or missing capability, or a `Host` that is not `127.0.0.1:<port>` /
    `localhost:<port>` (DNS rebinding), is a 404 with an empty body, whatever else the request holds;
  - only `POST /v1/messages` and `POST /v1/messages/count_tokens` are forwarded (query kept); every other path is
    `unsupported_path` in the Anthropic error shape with `x-should-retry: false`; nothing else of the client's URL
    reaches the upstream;
  - hop-by-hop headers and every `X-CC-*` header are dropped (only the runtime sets those); the CLI's own auth headers
    (`x-api-key` / `authorization`), `anthropic-version` and `anthropic-beta` are forwarded to the upstream and never
    handed to the core (the adapter strips them) or logged;
  - bounds: request bodies over 32 MiB are answered 413 before any is read; more than 64 requests in flight are
    answered 503 `relay_busy`; a request body is never chunked-decoded (411) nor content-encoded (415);
  - it fails closed: any error before the reply starts is an error response, never a forward that skipped the runtime;
  - nothing secret is logged: not the capability, headers or bodies. A log line carries the method, the governed path,
    the status and the duration.
"""
from __future__ import annotations

import atexit
import base64
import hmac
import http.client
import http.server
import json
import logging
import re
import secrets
import socket
import threading
import time
import weakref
from typing import Any, Optional

logger = logging.getLogger("context_compiler.relay")

BIND_HOST = "127.0.0.1"          # the only address the relay ever listens on
MAX_BODY = 32 * 1024 * 1024      # a request body over this is 413
MAX_IN_FLIGHT = 64               # more concurrent requests are 503 relay_busy
CLOSE_WAIT_S = 5.0               # close(): in-flight requests get this long to finish
GOVERNED_PATHS = ("/v1/messages", "/v1/messages/count_tokens")
#: Headers that are never forwarded: hop-by-hop (RFC 9110 7.6.1), the framing the relay sets itself, `Host` and
#: `Cookie`. (`X-CC-*` and whatever the `Connection` header names are dropped as well.)
_DROP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
                   "trailer", "transfer-encoding", "upgrade", "host", "content-length", "cookie", "expect",
                   "accept-encoding"})
#: Response headers the relay does not copy back: framing (it sets its own), hop-by-hop, cookies.
_DROP_BACK = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                        "transfer-encoding", "upgrade", "content-length", "content-encoding", "set-cookie"})
_SESSION_HEADER = "x-claude-code-session-id"
_SESSION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
SESSIONS_MAX = 1024

_LIVE: "weakref.WeakSet[Relay]" = weakref.WeakSet()


def _close_all() -> None:
    for relay in list(_LIVE):
        try:
            relay.close()
        except Exception:  # noqa: BLE001 - exit hook
            pass


atexit.register(_close_all)


def _error_body(kind: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode("utf-8")


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False   # on Windows SO_REUSEADDR would let another process share the port
    request_queue_size = 128

    def __init__(self, relay: "Relay") -> None:
        self.relay = relay
        self.connections: set = set()
        self.connections_lock = threading.Lock()
        super().__init__((BIND_HOST, 0), _Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:  # never print a traceback (it can hold secrets)
        import sys
        logger.warning("relay connection error: %s", getattr(sys.exc_info()[0], "__name__", "error"))


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120
    server: _Server

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        with self.server.connections_lock:
            self.server.connections.add(self.connection)

    def finish(self) -> None:
        with self.server.connections_lock:
            self.server.connections.discard(self.connection)
        try:
            super().finish()
        except OSError:
            pass

    # nothing the library would log (the request line holds the capability)
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        pass

    def handle_expect_100(self) -> bool:  # answered by the relay once the request is known to be acceptable
        return True

    def do_POST(self) -> None:
        self.server.relay._serve(self)

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_POST


class Relay:
    """A loopback relay in front of `upstream` (the application's Anthropic base URL) for one Claude Agent SDK session.

    `rt`: the embedded runtime; `binding`: an `embedded_frameworks.Binding` (who the calls act for; None: the runtime's
    own principal); `upstream`: the real base URL; `family`: only `"anthropic"` is supported. Starts listening on
    construction. `url`, `governed_tokens`, `refusals` and `close()` are the API; `bind()` updates the binding / run
    (the session id arrives with the CLI's first message, after the relay started)."""

    def __init__(self, rt: Any, binding: Any, upstream: str, *, family: str = "anthropic") -> None:
        if family != "anthropic":
            raise ValueError("the relay forwards the Anthropic messages API only")
        from urllib.parse import urlsplit
        u = urlsplit(str(upstream or ""))
        if u.scheme not in ("http", "https") or not u.hostname or u.query or u.fragment or u.username or u.password:
            raise ValueError("upstream must be an http(s) base URL without credentials, query or fragment")
        self._upstream = f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}"
        self._rt = rt
        self._family = family
        self._capability = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
        self._cap_bytes = self._capability.encode("ascii")
        self._state: tuple = (binding, None, "claude-agent")   # (binding, run id, framework label)
        self._cond = threading.Condition()
        self._inflight = 0
        self._closing = False
        self._closed = False
        self._refusals = 0
        self._last_refusal: Optional[str] = None
        self._last_refusal_status: Optional[int] = None
        self._tokens = 0
        self._by_session: dict = {}
        self._local = threading.local()
        require = bool(getattr(binding, "requires_person", False))
        # the SDK's own default client class (httpx or httpx2, whichever the installed SDK takes) under the adapter
        self._http = rt.governed_http("anthropic", require_acting=require, follow_redirects=False)
        from context_compiler import embedded_clients
        self._hx = embedded_clients.http_module(self._http)
        self._http.timeout = self._hx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
        self._http._cc_embedded.observer = self._observe
        self._server = _Server(self)
        self._port = self._server.server_address[1]
        self._hosts = (f"127.0.0.1:{self._port}", f"localhost:{self._port}")
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="cc-relay", daemon=True)
        self._thread.start()
        _LIVE.add(self)

    # -- API --

    @property
    def url(self) -> str:
        """The base URL to give the CLI as `ANTHROPIC_BASE_URL`: `http://127.0.0.1:<port>/<capability>`. A secret."""
        return f"http://{BIND_HOST}:{self._port}/{self._capability}"

    @property
    def port(self) -> int:
        return self._port

    @property
    def governed_tokens(self) -> int:
        """Input + output tokens of every call the runtime governed through this relay (the core's usage answers),
        for the FM17 comparison with the CLI's reported usage."""
        with self._cond:
            return self._tokens

    def tokens_for(self, session: str) -> int:
        """`governed_tokens` of the calls that carried the CLI's session id (`x-claude-code-session-id`)."""
        with self._cond:
            return self._by_session.get(session, 0)

    @property
    def refusals(self) -> int:
        """Calls the runtime refused (answered to the CLI as the runtime's refusal)."""
        with self._cond:
            return self._refusals

    @property
    def last_refusal(self) -> Optional[str]:
        """The code of the last runtime refusal."""
        with self._cond:
            return self._last_refusal

    @property
    def last_refusal_status(self) -> Optional[int]:
        """The HTTP status the last runtime refusal was answered with."""
        with self._cond:
            return self._last_refusal_status

    def bind(self, binding: Any = None, run: Optional[str] = None, framework: Optional[str] = None) -> None:
        """Change who later requests act for (a field left None keeps its value; `binding` cannot be unset, and a
        person required at construction stays required). Requests already running keep what they started with."""
        with self._cond:
            b, r, f = self._state
            self._state = (binding if binding is not None else b, run if run is not None else r,
                           framework if framework is not None else f)

    def close(self) -> None:
        """Stop accepting, let in-flight requests finish (5 s), then close the socket and the upstream connections.
        Idempotent; also runs at interpreter exit."""
        with self._cond:
            if self._closed:
                return
            self._closed = self._closing = True
        try:
            self._server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass
        deadline = time.monotonic() + CLOSE_WAIT_S
        with self._cond:
            while self._inflight:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
        try:
            self._http.close()   # what is still running loses its upstream connection
        except Exception:  # noqa: BLE001
            pass
        with self._server.connections_lock:
            open_connections = list(self._server.connections)
        for c in open_connections:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._thread.join(timeout=1.0)

    def __enter__(self) -> "Relay":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:  # never the capability
        return f"Relay(port={self._port}, closed={self._closed})"

    # -- usage count (FM17) --

    def _observe(self, records: list) -> None:
        n = 0
        for r in records:
            if isinstance(r, dict) and r.get("kind") == "usage":
                n += int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
        if not n:
            return
        session = getattr(self._local, "session", "")
        with self._cond:
            self._tokens += n
            if session and (session in self._by_session or len(self._by_session) < SESSIONS_MAX):
                self._by_session[session] = self._by_session.get(session, 0) + n

    # -- one request --

    def _serve(self, h: _Handler) -> None:
        t0 = time.monotonic()
        h.close_connection = True
        out = {"status": 0, "path": "-"}
        try:
            self._handle(h, out)
        except (ConnectionError, TimeoutError, OSError):
            out["status"] = out["status"] or 499
        except Exception as e:  # noqa: BLE001 - fail closed; never print the request
            logger.warning("relay error: %s", type(e).__name__)
            if not out["status"]:
                self._reply(h, out, 500, _error_body("api_error", "relay_error"), refused=True)
        finally:
            if not out.get("read"):
                self._linger(h)
            logger.info("relay %s %s -> %s in %d ms", h.command, out["path"], out["status"] or "-",
                        int((time.monotonic() - t0) * 1000))

    @staticmethod
    def _linger(h: _Handler) -> None:
        """A request answered without reading its body: finish the close politely (half-close, then discard what the
        peer still sends, bounded in bytes and time), so a client sees the answer instead of a connection reset."""
        try:
            h.wfile.flush()
            h.connection.shutdown(socket.SHUT_WR)
            h.connection.settimeout(1.0)
            seen = 0
            while seen < 1024 * 1024:
                chunk = h.connection.recv(65536)
                if not chunk:
                    break
                seen += len(chunk)
        except OSError:
            pass

    def _reply(self, h: _Handler, out: dict, status: int, body: bytes = b"", *, refused: bool = False,
               extra: Optional[list] = None, json_body: bool = True) -> None:
        out["status"] = status
        h.send_response_only(status)
        if body and json_body:
            h.send_header("Content-Type", "application/json")
        if refused:
            h.send_header("x-should-retry", "false")
        for k, v in extra or ():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Connection", "close")
        h.end_headers()
        if body and h.command != "HEAD":
            h.wfile.write(body)

    def _not_found(self, h: _Handler, out: dict) -> None:
        self._reply(h, out, 404)

    def _handle(self, h: _Handler, out: dict) -> None:
        # 1. who may ask: Host (rebinding) and the capability, both always evaluated, then one answer
        hosts = h.headers.get_all("Host") or []
        host_ok = len(hosts) == 1 and hosts[0].strip().lower() in self._hosts
        raw_path = h.path or ""
        path, _, query = raw_path.partition("?")
        seg, slash, rest = path[1:].partition("/") if path.startswith("/") else ("", "", "")
        cap_ok = hmac.compare_digest(seg.encode("utf-8", "replace"), self._cap_bytes)
        if not (host_ok and cap_ok):
            return self._not_found(h, out)
        rest = ("/" + rest) if slash else ""
        # 2. what may be asked: governed paths only
        if rest not in GOVERNED_PATHS or h.command != "POST":
            out["path"] = "(unsupported)"
            return self._reply(h, out, 404, _error_body("not_found_error", "unsupported_path"), refused=True)
        out["path"] = rest
        # 3. bounds, before anything is read
        if h.headers.get("Transfer-Encoding") is not None:
            return self._reply(h, out, 411, _error_body("invalid_request_error", "length_required"), refused=True)
        enc = (h.headers.get("Content-Encoding") or "identity").strip().lower()
        if enc != "identity":
            return self._reply(h, out, 415, _error_body("invalid_request_error", "unsupported_encoding"), refused=True)
        length_raw = h.headers.get("Content-Length")
        if length_raw is None:
            length = 0
        elif length_raw.strip().isdigit():
            length = int(length_raw.strip())
        else:
            return self._reply(h, out, 400, _error_body("invalid_request_error", "bad_length"), refused=True)
        if length > MAX_BODY:
            return self._reply(h, out, 413, _error_body("request_too_large", "request_too_large"), refused=True)
        with self._cond:
            if self._closing:
                return self._reply(h, out, 503, _error_body("api_error", "relay_closed"), refused=True)
            if self._inflight >= MAX_IN_FLIGHT:
                return self._reply(h, out, 503, _error_body("overloaded_error", "relay_busy"))
            self._inflight += 1
        try:
            self._forward(h, out, rest, query, length)
        finally:
            with self._cond:
                self._inflight -= 1
                self._cond.notify_all()

    def _forward(self, h: _Handler, out: dict, path: str, query: str, length: int) -> None:
        if (h.headers.get("Expect") or "").lower() == "100-continue":
            h.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = b""
        while len(body) < length:
            chunk = h.rfile.read(min(65536, length - len(body)))
            if not chunk:
                return self._reply(h, out, 400, _error_body("invalid_request_error", "short_body"), refused=True)
            body += chunk
        out["read"] = True
        named = {t.strip().lower() for v in h.headers.get_all("Connection") or [] for t in v.split(",")}
        headers = [(k, v) for k, v in h.headers.items()
                   if k.lower() not in _DROP and k.lower() not in named and not k.lower().startswith("x-cc-")]
        session = ""
        s = h.headers.get(_SESSION_HEADER)
        if s and _SESSION_RE.fullmatch(s.strip()):
            session = s.strip()
        self._local.session = session
        binding, run, framework = self._state
        url = self._upstream + path + ("?" + query if query else "")
        resp = None
        try:
            try:
                scope = self._scope(binding, framework, run)
                with scope:
                    request = self._http.build_request("POST", url, headers=headers, content=body)
                    resp = self._http.send(request, stream=True)
            except Exception as e:  # noqa: BLE001 - upstream or scope failure: nothing was forwarded ungoverned
                if isinstance(e, (self._hx.HTTPError, OSError)):
                    logger.warning("relay upstream failure: %s", type(e).__name__)
                    return self._reply(h, out, 502, _error_body("api_error", "upstream_unreachable"))
                raise
            self._relay_response(h, out, resp)
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
            self._local.session = ""

    def _scope(self, binding: Any, framework: str, run: Optional[str]):
        if binding is not None:
            return binding.scope(self._rt, framework, run)
        return self._rt.acting_as(run=run)

    def _relay_response(self, h: _Handler, out: dict, resp: Any) -> None:
        from context_compiler import embedded_clients
        refusal = embedded_clients._refusal_of(resp)
        headers = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in _DROP_BACK]
        if refusal is not None:
            with self._cond:
                self._refusals += 1
                self._last_refusal = str(refusal.code)
                self._last_refusal_status = getattr(refusal, "status", None)
            if not any(k.lower() == "x-should-retry" for k, _ in headers):
                headers.append(("x-should-retry", "false"))
        streaming = (refusal is None and resp.status_code == 200
                     and "text/event-stream" in resp.headers.get("content-type", "").lower())
        if not streaming:
            content = resp.read()
            return self._reply(h, out, resp.status_code, content, extra=headers, json_body=False)
        out["status"] = resp.status_code
        h.send_response_only(resp.status_code, http.client.responses.get(resp.status_code, ""))
        for k, v in headers:
            h.send_header(k, v)
        h.send_header("Connection", "close")
        h.end_headers()
        for chunk in resp.iter_bytes():   # frame by frame, as the governed stream yields them
            if chunk:
                h.wfile.write(chunk)
                h.wfile.flush()
