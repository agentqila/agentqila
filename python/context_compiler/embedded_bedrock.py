"""The embedded runtime's AWS Bedrock Converse adapter (C3 provider adapters P2): a boto3 `bedrock-runtime` client
governed in place by `Runtime.wrap(client)`.

Why the SDK method level: Bedrock requests are SigV4 signed, so the request bytes cannot be changed on the wire (a
redacted body would no longer match its signature) and the model id lives in the URL. The adapter therefore sits on the
client's `_make_api_call`, the one place every operation (`converse`, `converse_stream`, every other method, the
paginators) goes through, before botocore serialises and signs anything:

    kwargs -> the Converse JSON body (what botocore would send) -> rt.begin (pre -> compression -> admit; Refused before
    any request is built) -> the original call with the admitted body (re-signed by botocore as usual) ->
    whole reply: call.reply | stream: call.event per event, call.finish at the end -> call.close (records queued)

- `converse` and `converse_stream` are governed. Every other operation (`invoke_model`, `invoke_model_with_response_stream`,
  `apply_guardrail`, `count_tokens`, the async-invoke family, ...) is refused `unsupported_path` (400) before any request:
  the proxy refuses the same routes, and only Converse has a decision the core can make.
- A refusal never reaches Bedrock: it raises `botocore.exceptions.ClientError` (`ValidationException` for a 400,
  `AccessDeniedException` for a 403, `ThrottlingException` for a 429, `InternalServerException` for a 5xx) which is also a
  `Refused` (`except Refused` and `except ClientError` both catch it). It is raised above botocore's retry handler, so
  it is never retried.
- A streamed reply is an event iterator like botocore's `EventStream` (iterate, `close()`, `with`); every admitted call
  is closed exactly once: at the end of the stream, when the stream is closed or dropped early (the usage is then the
  partial usage), or when the provider call fails.
- The model comes from `modelId`; the usage is read from `usage` (`inputTokens`, `outputTokens`, `cacheReadInputTokens`,
  `cacheWriteInputTokens`). Blob fields (`image.source.bytes`, `redactedContent`, ...) cross the core as base64, as on
  the wire, and come back as bytes.
- `require_acting`: as for the HTTP adapters, a call with no user token in scope is refused `acting_required` (403).
- Nothing here decides: the decisions are the core's. Sync boto3 only (an async client such as aioboto3 is refused by
  `wrap`)."""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import quote

from context_compiler import embedded_egress as _egress
from context_compiler.embedded import _ACTING, Refused, behind_proxy

logger = logging.getLogger(__name__)

SERVICE = "bedrock-runtime"
_GOVERNED = {"Converse": "converse", "ConverseStream": "converse-stream"}
_MARK = "_cc_embedded_bedrock"
#: Blob members of the Converse request and reply that the JSON protocol carries as base64.
_BLOB_KEYS = frozenset({"bytes", "redactedContent"})


def is_bedrock_client(client: Any) -> bool:
    meta = getattr(client, "meta", None)
    model = getattr(meta, "service_model", None)
    return getattr(model, "service_name", None) == SERVICE and hasattr(client, "_make_api_call")


def governed_by(client: Any) -> Any:
    adapter = client.__dict__.get(_MARK) if hasattr(client, "__dict__") else None
    return adapter.rt if adapter is not None else None


# ---- JSON <-> kwargs (blobs as base64, as botocore writes them) ----

def _b64(o: Any) -> Any:
    if isinstance(o, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(o)).decode("ascii")
    raise TypeError(f"{type(o).__name__} is not JSON serialisable")


def _unblob(o: Any) -> Any:
    """The wire JSON back to what boto3 takes / returns: every blob member decoded from base64."""
    if isinstance(o, dict):
        return {k: (base64.b64decode(v) if k in _BLOB_KEYS and isinstance(v, str) else _unblob(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [_unblob(v) for v in o]
    return o


def _dumps(o: Any) -> str:
    return json.dumps(o, default=_b64, ensure_ascii=False, separators=(",", ":"))


# ---- refusals ----

def _aws_code(status: int) -> str:
    return ("AccessDeniedException" if status == 403 else "ThrottlingException" if status == 429
            else "InternalServerException" if status >= 500 else "ValidationException")


def _message(r: Refused) -> str:
    err = r.body.get("error") if isinstance(r.body, dict) else None
    msg = err.get("message") if isinstance(err, dict) else None
    return str(msg or f"AgentQila refused this call ({r.code}).")


def _error(r: Refused, operation: str) -> BaseException:
    """The `ClientError` boto3 raises for an AWS error, also a `Refused` carrying the runtime's code / status / body."""
    from botocore.exceptions import ClientError
    from context_compiler.embedded_clients import _combine
    exc = ClientError({"Error": {"Code": _aws_code(r.status), "Message": _message(r)},
                       "ResponseMetadata": {"HTTPStatusCode": r.status, "HTTPHeaders": {"x-should-retry": "false"},
                                            "RetryAttempts": 0}}, operation)
    return _combine(exc, r)


# ---- one governed event stream ----

class GovernedEventStream:
    """The reply stream of `converse_stream`: botocore's event dicts (`{"contentBlockDelta": {...}}`, ...), the core's
    frames in between. Closed exactly once."""

    def __init__(self, call: Any, upstream: Any) -> None:
        self._call, self._up = call, upstream
        self._it: Any = None
        self._lock = threading.Lock()
        self._pending: list = []
        self._finished = False
        self._closed = False

    def _frames(self, frames: list) -> list:
        out = []
        for f in frames:
            try:
                out.append(_unblob(json.loads(f.get("data", ""))))
            except ValueError:
                continue
        return out

    def __iter__(self) -> "GovernedEventStream":
        return self

    def __next__(self) -> dict:
        while True:
            if self._pending:
                return self._pending.pop(0)
            if self._finished:
                self._end(False)
                raise StopIteration
            try:
                if self._it is None:
                    self._it = iter(self._up)
                if getattr(self._call, "ended", False):
                    raise StopIteration
                ev = next(self._it)
            except StopIteration:
                with self._lock:
                    self._finished = True
                    self._pending += self._frames(self._call.finish())
                continue
            except BaseException:
                self._end(True, "provider_error")
                raise
            if not isinstance(ev, dict) or len(ev) != 1:
                self._pending.append(ev)
                continue
            (name, payload), = ev.items()
            with self._lock:
                self._pending += self._frames(self._call.event(_dumps({name: payload}), name))

    def _end(self, partial: bool, outcome: str = "forwarded") -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if partial and not self._finished:
                    self._finished = True
                    self._call.finish()
            finally:
                try:
                    self._call.close(outcome, partial=partial)
                finally:
                    close = getattr(self._up, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass

    def close(self) -> None:
        self._end(not self._finished)

    def __enter__(self) -> "GovernedEventStream":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


# ---- the adapter ----

_URI_PARAM = re.compile(r"\{([A-Za-z0-9_]+)\+?\}")


class _Adapter:
    def __init__(self, rt: Any, client: Any, original: Any, require_acting: bool) -> None:
        self.rt, self.client, self.original = rt, client, original
        self.require_acting = bool(require_acting)

    def _path(self, operation: str, params: dict) -> str:
        """The route the call would take (`/model/{modelId}/converse`); an operation that is not governed gets its own
        route, which the core refuses `unsupported_path`."""
        if operation in _GOVERNED:
            return f"/model/{quote(str(params.get('modelId', '')), safe='')}/{_GOVERNED[operation]}"
        try:
            uri = self.client.meta.service_model.operation_model(operation).http.get("requestUri") or "/"
        except Exception:  # noqa: BLE001
            return "/" + re.sub(r"(?<!^)(?=[A-Z])", "-", operation).lower()
        return _URI_PARAM.sub(lambda m: quote(str(params.get(m.group(1), "")), safe=""), uri)

    def _begin(self, operation: str, params: dict) -> Any:
        from context_compiler.embedded_clients import _shape
        try:
            if self.require_acting and not _ACTING.get().user_token:
                raise self.rt._refuse(Refused("acting_required", 403))
            body = _dumps({k: v for k, v in params.items() if k != "modelId"}) if operation in _GOVERNED else "{}"
            target = str(self.client.meta.endpoint_url).rstrip("/") + self._path(operation, params)
            return self.rt.begin(self._path(operation, params), [("content-type", "application/json")], body,
                                 target=target, adapter="bedrock")
        except Refused as r:
            raise _error(_shape(r, "openai"), operation) from None
        except Exception as e:  # noqa: BLE001 - never forward on an adapter failure
            logger.warning("embedded call refused: %s", type(e).__name__)
            raise _error(_shape(Refused("engine_error", 500), "openai"), operation) from None

    def call(self, operation: str, params: dict) -> Any:
        if operation not in _GOVERNED:
            # the core's own refusal for the route (`unsupported_path`), before any request is built
            self._begin(operation, params)
            raise _error(Refused("unsupported_path", 400), operation)  # a core that admits it is still not Converse
        gc = self._begin(operation, params)
        try:
            if gc.wait_ms:
                time.sleep(gc.wait_ms / 1000.0)
            admitted = _unblob(json.loads(gc.body.decode("utf-8")))
            sent = {"modelId": params["modelId"], **admitted}
            with _egress.governed():
                result = self.original(operation, sent)
        except BaseException:
            gc.close("provider_error")
            raise
        if operation == "ConverseStream":
            stream = result.get("stream")
            if stream is None:
                gc.close("provider_error")
                return result
            return {**result, "stream": GovernedEventStream(gc, stream)}
        try:
            meta = result.get("ResponseMetadata")
            payload = {k: v for k, v in result.items() if k != "ResponseMetadata"}
            out = gc.reply(200, _dumps(payload))
        except BaseException:
            gc.close("provider_error")
            raise
        ref = out.get("refuse")
        if ref:
            from context_compiler.embedded_clients import _shape
            r = _shape(Refused(str(ref.get("code") or "tool_gate_error"), int(ref.get("status") or 502),
                               ref.get("body"), ref.get("headers"), str(ref.get("component") or "embedded")), "openai")
            gc.close(r.code)
            raise _error(r, operation)
        gc.close()
        body = out.get("body")
        if body is None:
            return result
        changed = _unblob(json.loads(bytes(body).decode("utf-8")))
        if meta is not None:
            changed["ResponseMetadata"] = meta
        return changed


def wrap(rt: Any, client: Any, *, require_acting: bool = False) -> Any:
    """Govern a boto3 `bedrock-runtime` client with `rt`; the same object comes back."""
    if not is_bedrock_client(client):
        raise TypeError(f"not a boto3 bedrock-runtime client: {type(client).__name__}")
    current = client.__dict__.get(_MARK)
    if current is not None:
        if current.rt is not rt:
            raise ValueError("this client is already governed by another embedded runtime")
        current.require_acting = current.require_acting or bool(require_acting)
        return client
    urls = rt.proxy_urls()
    endpoint = str(client.meta.endpoint_url)
    if urls and behind_proxy(endpoint, urls):
        raise _error(Refused("embedded_behind_proxy", 400), "Converse")
    adapter = _Adapter(rt, client, client._make_api_call, require_acting)

    def _make_api_call(operation_name: str, api_params: Any) -> Any:
        return adapter.call(operation_name, dict(api_params))

    client._make_api_call = _make_api_call
    client.__dict__[_MARK] = adapter
    return client
