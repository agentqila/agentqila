"""The embedded runtime's Gemini adapter (C3 P1): a `google.genai.Client` (Gemini API or Vertex AI; its sync methods and
`client.aio`, `generate_content` and `generate_content_stream`) governed in place by `Runtime.wrap(client)`.

How: as for `anthropic` / `openai` (`embedded_clients`): the SDK still builds, retries and parses everything and the
adapter sits on the `httpx` clients it sends through (`_api_client._httpx_client`, `_async_httpx_client`), so every
request goes `rt.begin` -> provider -> `call.reply` / `call.event` -> `call.close`. A refusal never reaches the
provider: the adapter answers the SDK with the refusal (Gemini's error shape) and the SDK raises its own `ClientError`
/ `ServerError`, which is also a `Refused`.

Differences the SDK forces:
- google-genai's async path uses `aiohttp` when it is installed and its Vertex path may use `requests`
  (`AuthorizedSession`) or google-auth's async transport when a client certificate is configured. `wrap` puts the async
  calls on the governed httpx client (the one the SDK itself builds) and REFUSES a client that is on a transport the
  adapter cannot see (`unsupported_transport`): nothing is left ungoverned.
- `client.aio.live.connect` (a websocket) is not an HTTP call the adapter sees: it is refused `unsupported_path`.
  Every other operation (embeddings, caches, files, tunings, batches, `count_tokens`, ...) travels through the governed
  httpx client and is refused `unsupported_path` by the core.
- The SDK error carries the HTTP status in `code` (int) and the Google status in `status` (str): the refusal's own
  proxy code is `refused_code` (and `refused_status`), the rest of the `Refused` fields keep their names.
"""
from __future__ import annotations

import functools
import threading
from typing import Any

from context_compiler.embedded import Refused, behind_proxy

_COMBINED: dict = {}
_LOCK = threading.Lock()


def is_genai(client: Any) -> bool:
    """`client` is a `google.genai.Client` or `google.genai.client.AsyncClient`."""
    for cls in type(client).__mro__:
        mod = getattr(cls, "__module__", "") or ""
        if mod == "google.genai.client" or mod.startswith("google.genai.client."):
            return True
    return False


def combine(exc: BaseException, r: Refused) -> BaseException:
    """The SDK's own status error, also a `Refused` (`code` / `status` keep the SDK's meaning)."""
    base = type(exc)
    with _LOCK:
        cls = _COMBINED.get(base)
        if cls is None:
            cls = _COMBINED[base] = type(f"Refused{base.__name__}", (Refused, base), {"__module__": __name__})
    out = cls.__new__(cls)
    out.__dict__.update(exc.__dict__)
    out.args = exc.args
    out.refused_code, out.refused_status, out.component, out.definite = r.code, r.status, r.component, r.definite
    out.headers, out.default_body, out.body = list(r.headers), False, r.body
    return out


def gemini_body(code: str, status: int, message: str) -> dict:
    """A refusal the core did not shape, in Gemini's error shape."""
    kind = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED", 500: "INTERNAL"}.get(status, "UNAVAILABLE")
    return {"error": {"code": status, "message": message, "status": kind,
                      "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": code,
                                   "domain": "contextcompiler"}]}}


def _refusal_of(exc: BaseException) -> Any:
    from context_compiler.embedded_clients import _refusal_of as of
    return of(getattr(exc, "response", None))


def _typed(fn: Any, aio: bool) -> Any:
    """`fn` with a refused call's SDK error made a `Refused` too."""
    from google.genai import errors

    if aio:
        @functools.wraps(fn)
        async def call(*a: Any, **kw: Any) -> Any:
            try:
                return await fn(*a, **kw)
            except errors.APIError as e:
                r = _refusal_of(e)
                if r is not None:
                    raise combine(e, r) from None
                raise
        return call

    @functools.wraps(fn)
    def call(*a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except errors.APIError as e:
            r = _refusal_of(e)
            if r is not None:
                raise combine(e, r) from None
            raise
    return call


def _refuse_live(rt: Any) -> Any:
    def connect(*a: Any, **kw: Any) -> Any:
        from context_compiler.embedded_clients import _shape
        raise _shape(rt._refuse(Refused("unsupported_path", 400)), "gemini")
    return connect


def wrap(rt: Any, client: Any, *, require_acting: bool = False) -> Any:
    """Govern a `google.genai.Client` (its `aio` too); the same object comes back."""
    from context_compiler import embedded_clients as ec

    api = getattr(client, "_api_client", None)
    http, ahttp = getattr(api, "_httpx_client", None), getattr(api, "_async_httpx_client", None)
    if api is None or http is None or not hasattr(http, "send"):
        raise TypeError(f"the embedded runtime cannot govern this google-genai client ({type(client).__name__})")
    for probe in ("_use_google_auth_sync", "_use_google_auth_async"):
        fn = getattr(api, probe, None)
        try:
            on = bool(fn()) if callable(fn) else False
        except Exception:  # noqa: BLE001 - an unreadable transport is an unsupported one
            on = True
        if on and (probe.endswith("sync") or ahttp is None):
            raise ec._shape(rt._refuse(Refused("unsupported_transport", 400)), "gemini")
    urls = rt.proxy_urls()
    base = getattr(getattr(api, "_http_options", None), "base_url", None) or ""
    if urls and behind_proxy(str(base), urls):
        raise ec._shape(rt._refuse(Refused("embedded_behind_proxy", 400)), "gemini")
    hx = ec.http_module(http)
    ec._install(rt, http, "gemini", hx, require_acting)
    if ahttp is not None:
        ec._install(rt, ahttp, "gemini", ec.http_module(ahttp), require_acting)
        opts = getattr(api, "_http_options", None)
        if opts is not None and getattr(opts, "httpx_async_client", None) is None:
            # the SDK prefers aiohttp for async calls unless it is handed an httpx client: hand it the governed one
            opts.httpx_async_client = ahttp
    if getattr(api, "_use_aiohttp", None) is not None and ahttp is not None and api._use_aiohttp():
        raise ec._shape(rt._refuse(Refused("unsupported_transport", 400)), "gemini")
    if not api.__dict__.get("_cc_embedded_errors"):
        api._request_once = _typed(api._request_once, False)
        if hasattr(api, "_async_request_once"):
            api._async_request_once = _typed(api._async_request_once, True)
        api._cc_embedded_errors = True
    aio = getattr(client, "aio", client)
    live = getattr(aio, "live", None)
    if live is not None:
        try:
            live.connect = _refuse_live(rt)
        except Exception:  # noqa: BLE001
            pass
    return client
