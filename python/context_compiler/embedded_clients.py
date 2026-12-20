"""The embedded runtime's client adapters (C3 R3, EM21 / EM23 / EM27; P3): an `anthropic`, `openai` or `cohere` client
(sync or async) governed in place by `Runtime.wrap(client)`. A boto3 `bedrock-runtime` client and a
`google.genai.Client` (Gemini) are governed at the SDK method by `embedded_bedrock` and `embedded_gemini`.

How: the SDK still builds, retries and parses everything; the adapter sits on the client's HTTP client `send`, so every
request it would put on the wire (`messages.create`, `messages.stream`, `chat.completions.create`, `stream=True`,
`with_raw_response`, `with_streaming_response`, and any other path, which the core refuses) runs through the runtime:

    request bytes -> rt.begin (pre -> compression -> admit; Refused before any provider byte) -> provider ->
    whole reply: call.reply | stream: call.event per SSE frame, call.finish at the end -> call.close (records queued)

- A refusal never reaches the provider: the adapter answers the SDK with the refusal (the proxy's client-shaped body,
  `x-should-retry: false`) and the SDK raises its own status error class, which is also a `Refused` (`except Refused`
  and `except anthropic.PermissionDeniedError` both catch it). Refusals the core did not shape (`policy_unavailable`,
  `embedded_not_permitted`, ...) get the client family's error shape (Anthropic `error.type`, OpenAI `error.code`).
- Every admitted call is closed exactly once: at the end of a whole reply, at the end of a stream, when a stream is
  closed or dropped early (`finish` runs on what was seen, so usage is the partial usage), when the provider request
  fails or the task is cancelled.
- OpenAI streams: the core asks for `stream_options.include_usage` and strips the usage-only chunk unless the client
  asked for it (as the proxy does).
- Async clients: `begin` runs on the event loop only on the warm path (`Runtime.inline_ok`); a bundle or lease fetch
  or compression runs in a worker thread, so a cold start never blocks the loop.
- EM27: `wrap` refuses (`embedded_behind_proxy`) a client whose base URL is one of the install's proxy URLs; a client
  derived later with such a base URL is refused per call.
- `require_acting`: a wrapped client (or `governed_http` client) built with it refuses `acting_required` (403, the client
  family's error shape, the SDK's PermissionDeniedError) any call with no user token in scope on the calling thread or
  task, before the runtime is asked anything. The scope is read where the request is sent, so a pool worker or a bare
  thread that did not copy the context is refused. Once set, a client keeps it (wrapping again cannot clear it).
- Cohere (P3): `cohere.ClientV2` / `AsyncClientV2` (`chat`, `chat_stream`) are governed on the SDK's own httpx client
  (`client._client_wrapper.httpx_client.httpx_client`), as the others. The SDK has no `_make_status_error`, so each
  public method of the client is wrapped to raise the SDK's status error that is also a `Refused` when the adapter
  refused the call. Every Cohere path but `/v2/chat` is refused `unsupported_path` by the core.
- Nothing here decides: the decisions are the core's (`embedded` -> `embedded_core` -> `cc-embed`).

Not here (bundle has no outbound gateway list yet): merging `cc_request_id` into a registered gateway's metadata
header."""
from __future__ import annotations

import contextvars
import functools
import importlib
import inspect
import json
import re
import logging
import threading
import time
import weakref
from typing import Any, Optional

from context_compiler import embedded_egress as _egress
from context_compiler.embedded import _ACTING, Refused, behind_proxy

logger = logging.getLogger(__name__)

#: Headers never handed to the core (the provider key and cookies stay between the SDK and the provider).
_SECRET_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "api-key", "cookie", "proxy-authorization"})
#: Response headers that no longer describe the bytes the adapter hands back.
_BODY_HEADERS = frozenset({"content-length", "content-encoding", "transfer-encoding"})
_MARK = "cc_embedded_refused"
#: Known provider auth / token endpoints (credential-profile token fetches, not model calls): (family, method, host
#: domain, path, exact path). Only over https, only to the provider's own domain (the host or a subdomain of it): the
#: Anthropic SDK builds `{base}/v1/oauth/token` (the path may follow a base path), OpenAI's workload identity posts to
#: `https://auth.openai.com/oauth/token` exactly. These pass through ungoverned; every other path still refuses.
AUTH_ENDPOINTS = (("anthropic", "POST", "anthropic.com", "/v1/oauth/token", False),
                  ("openai", "POST", "auth.openai.com", "/oauth/token", True))


def auth_endpoint(family: str, method: str, host: Optional[str], path: str, query: str = "",
                  scheme: str = "https") -> bool:
    """`method scheme://host path` is one of the provider's own token endpoints (AUTH_ENDPOINTS): https, the
    provider's domain, the token path, no query."""
    if query or str(scheme or "").lower() != "https":
        return False
    h = str(host or "").lower().rstrip(".")
    for fam, m, domain, suffix, exact in AUTH_ENDPOINTS:
        if fam != family or m != str(method).upper() or not (h == domain or h.endswith("." + domain)):
            continue
        if path == suffix or (not exact and path.endswith(suffix)):
            return True
    return False


# ---- client family, HTTP module ----

def _family(client: Any) -> Optional[str]:
    for cls in type(client).__mro__:
        root = (getattr(cls, "__module__", "") or "").partition(".")[0]
        if root in ("anthropic", "openai", "cohere"):
            return root
    return None


def _http_of(client: Any, family: Optional[str]) -> Any:
    """The httpx client the SDK sends through."""
    if family == "cohere":
        wrapper = getattr(client, "_client_wrapper", None)
        return getattr(getattr(wrapper, "httpx_client", None), "httpx_client", None)
    return getattr(client, "_client", None)


def _base_url_of(client: Any, family: Optional[str]) -> str:
    if family == "cohere":
        try:
            return str(client._client_wrapper.get_base_url())
        except Exception:  # noqa: BLE001
            return ""
    return str(client.base_url)


def http_module(http: Any) -> Any:
    """The `httpx` flavour (`httpx` or `httpx2`) the SDK's HTTP client belongs to."""
    for cls in type(http).__mro__:
        root = (getattr(cls, "__module__", "") or "").partition(".")[0]
        if root in ("httpx", "httpx2"):
            return importlib.import_module(root)
    raise TypeError("the client's HTTP client is not an httpx client")


def governed_by(client: Any) -> Any:
    """The runtime governing `client` (None: not wrapped)."""
    adapter = getattr(_http_of(client, _family(client)), "_cc_embedded", None)
    if adapter is None:
        from context_compiler import embedded_bedrock
        owner = embedded_bedrock.governed_by(client)
        if owner is None:  # a google.genai.Client: governed at its httpx client (the sync one, else the async one)
            api = getattr(client, "_api_client", None)
            for attr in ("_httpx_client", "_async_httpx_client"):
                adapter = getattr(getattr(api, attr, None), "_cc_embedded", None)
                if adapter is not None:
                    return adapter.rt
        return owner
    return adapter.rt


def _governed_path(path: str, family: str) -> str:
    """The provider route the core knows (`/v1/messages`, `/v1/chat/completions`, `/v1/responses` and its subpaths)
    behind any base-URL prefix."""
    if family == "cohere":  # `/v2/chat` is the one governed route; any other path is refused `unsupported_path`
        return "/v2/chat" if path.rstrip("/").endswith("/v2/chat") else "/_unsupported_cohere" + path
    if family == "gemini":  # `/v1beta/models/m:generateContent`, Vertex `/v1/projects/...`: from the version segment
        m = _GEMINI_VERSION.search(path)
        return path[m.start():] if m else path
    i = path.rfind("/v1/")
    if i >= 0:
        return path[i:]
    if family == "openai" and path.endswith("/chat/completions"):
        return "/v1/chat/completions"
    if family == "openai":  # a base URL without /v1: the Responses API (C3 R4 RA1, RA39)
        j = path.find("/responses")
        if j >= 0 and path[j:].rstrip("/").count("/") <= 3:
            return "/v1" + path[j:]
    return path


#: Provider token-count routes: governed like any request (policy, compression) but never a billed model call, so no
#: `model_call` execution node and no usage row stands for them (they carry no model usage).
_NON_BILLABLE = re.compile(r"/(?:count_tokens|input_tokens)/?$|:countTokens/?$")


def billable_model_path(path: str) -> bool:
    """False for a token-count route (`/v1/messages/count_tokens`, `/v1/responses/input_tokens`, `:countTokens`)."""
    return _NON_BILLABLE.search(path) is None


_GEMINI_VERSION = re.compile(r"/v1(?:beta1?|alpha)?/")
_STORED = re.compile(r"/responses/[^/]+(/input_items)?/?$")


def _stored_query(request: Any) -> str:
    """The query of a stored-response call (`?stream=true`, `?starting_after=`), which the core reads (C3 R4 RA17);
    other calls travel without one."""
    if not _STORED.search(request.url.path):
        return ""
    q = request.url.query
    q = q.decode("ascii", "replace") if isinstance(q, bytes) else str(q or "")
    return "?" + q if q else ""


def _gemini_query(request: Any) -> str:
    """`?alt=sse` (the streaming route) is the one query the core reads; nothing else (`key=`) travels."""
    return "?alt=sse" if "alt=sse" in str(request.url.query.decode("ascii", "replace")
                                           if isinstance(request.url.query, bytes) else request.url.query or "") else ""


# ---- refusals ----

def _shape(r: Refused, family: str) -> Refused:
    """A refusal the core did not shape gets this client family's error body."""
    if r.default_body:
        message = f"AgentQila refused this call ({r.code})."
        kind = ("api_error" if r.status >= 500 else "permission_error" if r.status == 403
                else "invalid_request_error")
        if family == "cohere":
            r.body = {"message": message}
        elif family == "gemini":
            from context_compiler.embedded_gemini import gemini_body
            r.body = gemini_body(r.code, r.status, message)
        elif family == "openai":
            r.body = {"error": {"message": message, "type": "server_error" if r.status >= 500
                                else "invalid_request_error", "code": r.code}}
        else:
            r.body = {"type": "error", "error": {"type": kind, "message": message}}
        r.default_body = False
    return r


_REFUSED: contextvars.ContextVar = contextvars.ContextVar("cc_embedded_last_refusal", default=None)
_COMBINED: dict = {}
_COMBINED_LOCK = threading.Lock()


def _combine(exc: BaseException, r: Refused) -> BaseException:
    """The SDK's own status error, also a `Refused` carrying the runtime's code / status / body / headers."""
    base = type(exc)
    with _COMBINED_LOCK:
        cls = _COMBINED.get(base)
        if cls is None:
            cls = _COMBINED[base] = type(f"Refused{base.__name__}", (Refused, base), {"__module__": __name__})
    out = cls.__new__(cls)
    out.__dict__.update(exc.__dict__)
    out.args = exc.args
    out.code, out.status, out.component, out.definite = r.code, r.status, r.component, r.definite
    out.headers, out.default_body, out.body = list(r.headers), False, r.body
    return out


def _refusal_of(response: Any) -> Optional[Refused]:
    try:
        return (getattr(response, "extensions", None) or {}).get(_MARK)
    except Exception:  # noqa: BLE001
        return None


# ---- SSE ----

class _SSE:
    """An incremental SSE frame reader: `feed(bytes)` -> [(event, data)]; `end()` -> the frame still open."""

    def __init__(self) -> None:
        self._buf = b""
        self._event: Optional[str] = None
        self._data: list = []

    def feed(self, chunk: bytes) -> list:
        self._buf += chunk
        out: list = []
        while True:
            i = self._buf.find(b"\n")
            if i < 0:
                return out
            line, self._buf = self._buf[:i].rstrip(b"\r"), self._buf[i + 1:]
            self._line(line.decode("utf-8", errors="replace"), out)

    def end(self) -> list:
        out: list = []
        if self._buf:
            line, self._buf = self._buf.rstrip(b"\r"), b""
            self._line(line.decode("utf-8", errors="replace"), out)
        self._line("", out)
        return out

    def _line(self, line: str, out: list) -> None:
        if not line:
            if self._data:
                out.append((self._event, "\n".join(self._data)))
            self._event, self._data = None, []
            return
        if line.startswith(":"):
            return
        name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if name == "event":
            self._event = value
        elif name == "data":
            self._data.append(value)


def _encode(frame: dict) -> bytes:
    lines = [f"event: {frame['event']}"] if frame.get("event") else []
    lines += [f"data: {d}" for d in str(frame.get("data", "")).split("\n")]
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _is_sse(response: Any) -> bool:
    return response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", "").lower()


# ---- one governed stream ----

class _StreamState:
    """The governed half of a stream: the call's frames in, the client's frames out; closed exactly once."""

    def __init__(self, call: Any) -> None:
        self.call = call
        self.sse = _SSE()
        self.lock = threading.Lock()
        self.finished = False
        self.closed = False
        self.terminal = False  # the provider's own end-of-reply frame went by: the reply was read to its end

    def frames(self, chunk: bytes) -> bytes:
        out = []
        with self.lock:
            for event, data in self.sse.feed(chunk):
                out += [_encode(f) for f in self.call.event(data, event)]
                if self.ended:
                    break
        return b"".join(out)

    def pieces(self, out: bytes):
        """`out` as one piece per frame. Reaching the provider's end-of-reply frame is marked just before that frame is
        handed over: openai's SDK stops reading at `[DONE]` and closes the stream without resuming it, so the end of the
        reply is the frame, not the generator reaching its tail."""
        for piece in filter(None, out.split(b"\n\n")):
            if b"[DONE]" in piece or b"message_stop" in piece:
                self.terminal = True
            yield piece + b"\n\n"

    @property
    def ended(self) -> bool:
        """C3 R3 CT13: the call ended the stream with the guard's marker; nothing more is read upstream."""
        return bool(getattr(self.call, "ended", False))

    def finish(self) -> bytes:
        with self.lock:
            out = [_encode(f) for event, data in self.sse.end() for f in self.call.event(data, event)]
            self.finished = True
            out += [_encode(f) for f in self.call.finish()]
        return b"".join(out)

    def close(self) -> bool:
        """Finish an abandoned stream on what was seen (its usage is the partial usage) and close the call. True the
        first time."""
        with self.lock:
            if self.closed:
                return False
            self.closed = True
            partial = not (self.finished or self.terminal)
            try:
                if partial:
                    self.finished = True
                    self.call.finish()
            finally:
                self.call.close(partial=partial)
        return True


@functools.lru_cache(maxsize=None)
def _stream_classes(hx: Any) -> tuple:
    class GovernedStream(hx.SyncByteStream):
        def __init__(self, state: _StreamState, upstream: Any) -> None:
            self._state, self._up = state, upstream

        def __iter__(self):
            try:
                for chunk in self._up.iter_bytes():
                    out = self._state.frames(chunk)
                    yield from self._state.pieces(out)
                    if self._state.ended:
                        break
                yield from self._state.pieces(self._state.finish())
            finally:
                self.close()

        def close(self) -> None:
            try:
                self._state.close()
            finally:
                self._up.close()

        def __del__(self) -> None:
            try:
                self._state.close()
            except Exception:  # noqa: BLE001
                pass

    class AsyncGovernedStream(hx.AsyncByteStream):
        def __init__(self, state: _StreamState, upstream: Any) -> None:
            self._state, self._up = state, upstream

        async def __aiter__(self):
            try:
                async for chunk in self._up.aiter_bytes():
                    out = self._state.frames(chunk)
                    for piece in self._state.pieces(out):
                        yield piece
                    if self._state.ended:
                        break
                for piece in self._state.pieces(self._state.finish()):
                    yield piece
            finally:
                await self.aclose()

        async def aclose(self) -> None:
            try:
                self._state.close()
            finally:
                await self._up.aclose()

        def __del__(self) -> None:
            try:
                self._state.close()  # the call is closed even if the stream is never awaited to its end
            except Exception:  # noqa: BLE001
                pass

    return GovernedStream, AsyncGovernedStream


# ---- the adapter on one HTTP client ----

class _Adapter:
    def __init__(self, rt: Any, family: str, hx: Any, require_acting: bool = False) -> None:
        self.rt, self.family, self.hx = rt, family, hx
        self.require_acting = bool(require_acting)
        self.observer: Any = None  # set by the loopback relay on the HTTP client it owns: gets each closed call's records

    # -- requests --

    def begin(self, request: Any) -> Any:
        """The admitted call for `request`, or Refused (shaped for the client family)."""
        if self.require_acting and not _ACTING.get().user_token:
            # no person in scope here (a thread that did not copy the context, or no `acting_as`): refused before the
            # runtime is asked anything; the fallback would be the runtime's own, possibly wider, principal
            raise _shape(self.rt._refuse(Refused("acting_required", 403)), self.family)
        try:
            body = request.read()
            headers = [(k, v) for k, v in request.headers.multi_items() if k.lower() not in _SECRET_HEADERS]
            path = _governed_path(request.url.path, self.family) + (
                _gemini_query(request) if self.family == "gemini" else _stored_query(request))
            call = self.rt.begin(path, headers, body, target=str(request.url), adapter=self.family)
            if not billable_model_path(path):
                call._exec_ctx = None  # control traffic: no `model_call` node under the running execution
            return call
        except Refused as r:
            raise _shape(r, self.family) from None
        except Exception as e:  # noqa: BLE001 - never forward on an adapter failure
            logger.warning("embedded call refused: %s", type(e).__name__)
            raise _shape(Refused("engine_error", 500), self.family) from None

    def upstream(self, request: Any, body: bytes) -> Any:
        headers = [(k, v) for k, v in request.headers.multi_items()
                   if k.lower() not in _BODY_HEADERS and not k.lower().startswith("x-cc-")]
        return self.hx.Request(request.method, request.url, headers=headers, content=body,
                               extensions=request.extensions)

    # -- responses --

    def refusal(self, request: Any, r: Refused) -> Any:
        _REFUSED.set(r)  # a Cohere client reads it back to raise its status error as a Refused too
        headers = [(str(k), str(v)) for k, v in r.headers if str(k).lower() not in _BODY_HEADERS]
        if not any(k.lower() == "x-should-retry" for k, _ in headers):
            headers.append(("x-should-retry", "false"))
        headers.append(("content-type", "application/json"))
        return self.hx.Response(r.status, headers=headers, content=json.dumps(r.body).encode("utf-8"),
                                request=request, extensions={_MARK: r})

    def _headers(self, up: Any) -> list:
        return [(k, v) for k, v in up.headers.multi_items() if k.lower() not in _BODY_HEADERS]

    def whole(self, request: Any, call: Any, up: Any, content: bytes) -> Any:
        out = call.reply(up.status_code, content)
        ref = out.get("refuse")
        if ref:
            r = _shape(Refused(str(ref.get("code") or "tool_gate_error"), int(ref.get("status") or 502),
                               ref.get("body"), ref.get("headers"), str(ref.get("component") or "embedded")),
                       self.family)
            call.close(r.code)
            return self.refusal(request, r)
        call.close()
        body = out.get("body")
        return self.hx.Response(up.status_code, headers=self._headers(up),
                                content=content if body is None else bytes(body), request=request)

    def stream(self, request: Any, call: Any, up: Any, aio: bool) -> Any:
        sync_cls, async_cls = _stream_classes(self.hx)
        state = _StreamState(call)
        s = (async_cls if aio else sync_cls)(state, up)
        return self.hx.Response(up.status_code, headers=self._headers(up), stream=s, request=request)

    # -- send --

    def _passthrough(self, request: Any) -> bool:
        u = request.url
        return auth_endpoint(self.family, request.method, u.host, u.path, u.query.decode("ascii", "replace")
                             if isinstance(u.query, bytes) else str(u.query or ""), u.scheme)

    def send(self, original: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        if self._passthrough(request):  # a provider token fetch: not a model call, sent as is
            return original(request, *args, **kwargs)
        want_stream = bool(kwargs.pop("stream", False))
        try:
            call = self.begin(request)
        except Refused as r:
            return self.refusal(request, r)
        closing = _Closing(call, self.observer)
        try:
            if call.wait_ms:
                time.sleep(call.wait_ms / 1000.0)
            with _egress.governed():
                up = original(self.upstream(request, call.body), *args, stream=True, **kwargs)
        except BaseException:
            closing.close("provider_error")
            raise
        try:
            if _is_sse(up):
                resp = self.stream(request, closing, up, aio=False)
                if not want_stream:
                    resp.read()
                return resp
            content = up.read()
            up.close()
            return self.whole(request, closing, up, content)
        except BaseException:
            up.close()
            closing.close("provider_error")
            raise

    async def asend(self, original: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        if self._passthrough(request):  # a provider token fetch: not a model call, sent as is
            return await original(request, *args, **kwargs)
        want_stream = bool(kwargs.pop("stream", False))
        try:
            if self.require_acting and not _ACTING.get().user_token:
                call = self.begin(request)  # refuses acting_required (here, on the caller's own task)
            elif self.rt.inline_ok(_governed_path(request.url.path, self.family)):
                call = self.begin(request)
            else:  # a bundle / lease fetch or compression: off the event loop (contextvars carried: acting_as)
                import anyio
                ctx = contextvars.copy_context()
                call = await anyio.to_thread.run_sync(ctx.run, self.begin, request)
        except Refused as r:
            return self.refusal(request, r)
        closing = _Closing(call, self.observer)
        try:
            if call.wait_ms:
                import anyio
                await anyio.sleep(call.wait_ms / 1000.0)
            with _egress.governed():
                up = await original(self.upstream(request, call.body), *args, stream=True, **kwargs)
        except BaseException:
            closing.close("provider_error")
            raise
        try:
            if _is_sse(up):
                resp = self.stream(request, closing, up, aio=True)
                if not want_stream:
                    await resp.aread()
                return resp
            content = await up.aread()
            await up.aclose()
            return self.whole(request, closing, up, content)
        except BaseException:
            await up.aclose()
            closing.close("provider_error")
            raise


class _Closing:
    """A GovernedCall closed at most once (whichever path gets there first)."""

    def __init__(self, call: Any, observer: Any = None) -> None:
        self._call = call if not isinstance(call, _Closing) else call._call
        self._observer = observer  # called once with the call's records when it closes (the loopback relay's count)
        self._done = False
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._call, name)

    def close(self, outcome: str = "forwarded", partial: bool = False) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        closed = self._call.close(outcome, partial=partial)
        if self._observer is not None:
            try:
                self._observer(closed.get("records") or [])
            except Exception:  # noqa: BLE001 - an observer never changes what the call did
                pass


# ---- wrap ----

def _install_errors(client: Any, rt: Any, require_acting: bool = False) -> None:
    """The SDK raises a Refused-and-SDK error for a refusal response; derived clients (`with_options`, `copy`) are
    wrapped too."""
    if client.__dict__.get("_cc_embedded_errors"):
        return
    make = client._make_status_error

    def _make_status_error(err_msg: str, *, body: Any, response: Any) -> Any:
        exc = make(err_msg, body=body, response=response)
        r = _refusal_of(response)
        return _combine(exc, r) if r is not None else exc

    copy = client.copy

    def _copy(*args: Any, **kwargs: Any) -> Any:
        adapter = getattr(client._client, "_cc_embedded", None)
        return wrap(rt, copy(*args, **kwargs), require_acting=require_acting or bool(adapter and adapter.require_acting))

    client._make_status_error = _make_status_error
    client.copy = _copy
    client.with_options = _copy
    client._cc_embedded_errors = True


def _install(rt: Any, http: Any, family: str, hx: Any, require_acting: bool) -> None:
    """Put the adapter on the HTTP client's `send` (once); a client that already has one keeps it, and may only gain
    `require_acting`."""
    current = http.__dict__.get("_cc_embedded")
    if current is not None and current.rt is not rt:
        raise ValueError("this client is already governed by another embedded runtime")
    if current is not None:
        current.require_acting = current.require_acting or bool(require_acting)
        return
    adapter = _Adapter(rt, family, hx, require_acting)
    original = http.send
    if isinstance(http, hx.AsyncClient):
        async def send(request: Any, *args: Any, **kwargs: Any) -> Any:
            return await adapter.asend(original, request, *args, **kwargs)
    else:
        def send(request: Any, *args: Any, **kwargs: Any) -> Any:
            return adapter.send(original, request, *args, **kwargs)
    http.send = send
    http._cc_embedded = adapter


def governed_http(rt: Any, family: str, aio: bool = False, *, require_acting: bool = False, **kwargs: Any) -> Any:
    """A new HTTP client (`kwargs` go to its constructor) governed by `rt` for `family`: the provider SDK's own default
    httpx client class when the SDK is installed (so it is the flavour, httpx or httpx2, the SDK takes as
    `http_client=`), else a plain `httpx` client."""
    if family not in ("anthropic", "openai", "cohere"):
        raise ValueError("family must be 'anthropic', 'openai' or 'cohere'")
    cls = None
    try:  # the SDK's own default client class: the httpx flavour (httpx or httpx2) and the defaults the SDK expects
        cls = getattr(importlib.import_module(family), "DefaultAsyncHttpxClient" if aio else "DefaultHttpxClient", None)
    except ImportError:
        pass
    if cls is None:
        import httpx
        cls = httpx.AsyncClient if aio else httpx.Client
    http = cls(**kwargs)
    _install(rt, http, family, http_module(http), require_acting)
    return http


def _install_cohere_errors(client: Any) -> None:
    """The Cohere SDK raises its status errors inline (no `_make_status_error` to wrap): every public method of the
    client is wrapped so a call the adapter refused raises the SDK's own error that is also a `Refused`."""
    if client.__dict__.get("_cc_embedded_errors"):
        return
    api_error = _api_error()

    def typed(exc: BaseException) -> BaseException:
        r = _REFUSED.get()
        status = getattr(exc, "status_code", None)
        if r is not None and status == r.status and hasattr(exc, "body"):
            _REFUSED.set(None)
            return _combine(exc, r)
        return exc

    def sync_fn(fn: Any) -> Any:
        @functools.wraps(fn)
        def call(*a: Any, **kw: Any) -> Any:
            _REFUSED.set(None)
            try:
                return fn(*a, **kw)
            except api_error as e:
                raise typed(e) from None
        return call

    def sync_gen(fn: Any) -> Any:
        @functools.wraps(fn)
        def call(*a: Any, **kw: Any) -> Any:
            _REFUSED.set(None)
            try:
                yield from fn(*a, **kw)
            except api_error as e:
                raise typed(e) from None
        return call

    def async_fn(fn: Any) -> Any:
        @functools.wraps(fn)
        async def call(*a: Any, **kw: Any) -> Any:
            _REFUSED.set(None)
            try:
                return await fn(*a, **kw)
            except api_error as e:
                raise typed(e) from None
        return call

    def async_gen(fn: Any) -> Any:
        @functools.wraps(fn)
        async def call(*a: Any, **kw: Any) -> Any:
            _REFUSED.set(None)
            try:
                async for item in fn(*a, **kw):
                    yield item
            except api_error as e:
                raise typed(e) from None
        return call

    import inspect
    for name in dir(type(client)):
        if name.startswith("_"):
            continue
        fn = getattr(client, name, None)
        if not inspect.ismethod(fn):
            continue
        if inspect.isasyncgenfunction(fn):
            wrapped = async_gen(fn)
        elif inspect.iscoroutinefunction(fn):
            wrapped = async_fn(fn)
        elif inspect.isgeneratorfunction(fn):
            wrapped = sync_gen(fn)
        else:
            wrapped = sync_fn(fn)
        setattr(client, name, wrapped)
    client._cc_embedded_errors = True


def _api_error() -> Any:
    from cohere.core.api_error import ApiError
    return ApiError


def wrap(rt: Any, client: Any, *, require_acting: bool = False) -> Any:
    """Govern `client` (Anthropic / AsyncAnthropic / OpenAI / AsyncOpenAI / Cohere ClientV2 / AsyncClientV2, a boto3
    `bedrock-runtime` client, or a `google.genai.Client`) with `rt`; the same object comes back."""
    from context_compiler import embedded_bedrock
    if embedded_bedrock.is_bedrock_client(client):
        return embedded_bedrock.wrap(rt, client, require_acting=require_acting)
    from context_compiler import embedded_gemini
    if embedded_gemini.is_genai(client):
        return embedded_gemini.wrap(rt, client, require_acting=require_acting)
    family = _family(client)
    http = _http_of(client, family)
    if family is None or http is None or not hasattr(http, "send"):
        raise TypeError("the embedded runtime governs anthropic, openai, cohere, boto3 bedrock-runtime and google-genai clients only, "
                        f"not {type(client).__name__}")
    hx = http_module(http)
    urls = rt.proxy_urls()
    if urls and behind_proxy(_base_url_of(client, family), urls):
        raise _shape(Refused("embedded_behind_proxy", 400), family)
    _install(rt, http, family, hx, require_acting)
    if family == "cohere":
        _install_cohere_errors(client)
    else:
        _install_errors(client, rt, require_acting)
    return client


#: The runtime the patched constructors govern new clients with (a weakref; `patch_constructors` sets it each call).
_CTOR_RT: list = [None]
_CTOR_ORIGINALS: list = []  # (class, attribute, original) of every patched constructor


def patch_constructors(rt: Any) -> None:
    """`context_compiler.auto` with `CC_RUNTIME=embedded`: every Anthropic, AsyncAnthropic, OpenAI and AsyncOpenAI
    client created from now on is governed by `rt`."""
    targets = []
    for mod, names in (("anthropic", ("Anthropic", "AsyncAnthropic")), ("openai", ("OpenAI", "AsyncOpenAI")),
                       ("cohere", ("ClientV2", "AsyncClientV2")), ("google.genai", ("Client",))):
        try:
            m = importlib.import_module(mod)
        except ImportError:
            continue
        targets += [getattr(m, n) for n in names if hasattr(m, n)]
    _CTOR_RT[0] = ref = weakref.ref(rt)  # a later call re-points the clients created from then on
    for cls in targets:
        if not getattr(cls.__init__, "_cc_embedded", False):
            _CTOR_ORIGINALS.append((cls, "__init__", cls.__init__))
            cls.__init__ = _governed_init(cls.__init__, _CTOR_RT)
    try:
        session = importlib.import_module("boto3.session").Session
    except ImportError:
        return
    if not getattr(session.client, "_cc_embedded", False):
        _CTOR_ORIGINALS.append((session, "client", session.client))
        session.client = _governed_client(session.client, _CTOR_RT)


def adopt_existing(rt: Any) -> int:
    """Govern provider clients that were created BEFORE `patch_constructors` (an application that builds its client at import
    time, above the `import context_compiler.autowire` line): every live, ungoverned instance of the classes whose
    constructors were patched is wrapped in place (the same `wrap` a new client gets). A client that cannot be wrapped (one
    pointed at the proxy, `embedded_behind_proxy`, or an unsupported shape) is left as it was; the egress tripwire still
    records its calls as bypasses. Returns how many clients were governed."""
    import gc
    import sys
    classes = tuple({cls for cls, attr, _ in _CTOR_ORIGINALS if attr == "__init__"})
    if not classes or not any(m in sys.modules for m in ("anthropic", "openai", "cohere", "google.genai")):
        return 0  # no provider SDK imported yet: no client can exist, and the heap scan is skipped
    kinds: set = set()  # the client classes and every subclass of them (an application's own `class MyClient(Anthropic)`)
    todo = list(classes)
    while todo:
        cls = todo.pop()
        if cls not in kinds:
            kinds.add(cls)
            try:
                todo.extend(cls.__subclasses__())
            except TypeError:
                pass
    found = 0
    for obj in gc.get_objects():
        if type(obj) not in kinds:  # one hash lookup per live object: no isinstance, no attribute probing
            continue
        try:
            if governed_by(obj) is not None:
                continue
            wrap(rt, obj)
            found += 1
        except Exception as exc:  # noqa: BLE001 - one odd client never stops the others
            logger.info("an existing %s client was not governed (%s)", type(obj).__name__, getattr(exc, "code", type(exc).__name__))
    return found


def unpatch_constructors() -> None:
    """Undo `patch_constructors`: the provider client classes get their own constructors back and the runtime is forgotten
    (tests, teardown; a dead runtime would otherwise refuse every client created afterwards)."""
    while _CTOR_ORIGINALS:
        owner, attr, original = _CTOR_ORIGINALS.pop()
        setattr(owner, attr, original)
    _CTOR_RT[0] = None


def _governed_client(original: Any, ref: Any) -> Any:
    """`boto3.Session.client`: a `bedrock-runtime` client created from now on is governed (Bedrock is governed at the
    SDK method level, `embedded_bedrock`)."""
    @functools.wraps(original)
    def client(self: Any, *args: Any, **kwargs: Any) -> Any:
        out = original(self, *args, **kwargs)
        from context_compiler import embedded_bedrock
        if embedded_bedrock.is_bedrock_client(out):
            live = ref[0]()
            if live is None:
                raise RuntimeError("the embedded runtime is gone; no ungoverned client is created")
            embedded_bedrock.wrap(live, out)
        return out

    client._cc_embedded = True
    return client


def _governed_init(original: Any, ref: Any) -> Any:
    @functools.wraps(original)
    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        live = ref[0]()
        if live is None:
            raise RuntimeError("the embedded runtime is gone; no ungoverned client is created")
        wrap(live, self)

    init._cc_embedded = True
    # Frameworks filter their keyword arguments with inspect.getfullargspec(Client.__init__), which does not follow
    # __wrapped__: without an explicit signature they see (self, *args, **kwargs) and drop base_url and api_key.
    try:
        init.__signature__ = inspect.signature(original)
    except (TypeError, ValueError):
        pass
    return init
