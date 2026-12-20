"""The embedded SDK's decisions over the Rust core: a thin wrapper, nothing is decided here.

- Identity contract 4 (`cc-identity`): `runtime_keygen`, `runtime_sign`, `runtime_verify` (Ed25519 tokens for runtime
  bundles and leases). A core that does not answer contract 4, or any binding error, gives the closed answer
  `{"ok": False, "error": code, "refuse": code, "status": n}`.
- `cc-embed` contract 1: the stateless ops (`bundle_compile`, `bundle_parse`, `bundle_open`, `bundle_tools`,
  `ingest_check`, `lease_size`, `lease_admit`, `tool_execute`, `conversation_id`) through `handle`, the verdict for
  running one tool (`Runtime.tool_execute`) and a framework thread's conversation id (`Runtime.conversation_id`), and the host's per-call sequence through `Runtime` and
  `Call` (`pre -> admit -> reply | event.. finish -> usage -> close`).

Fail closed: a missing or old core, a binding error or an unreadable answer never allows. A `Call` method that cannot be
answered gives a refusal (`{"ok": False, "action": "refuse", "code": "engine_error", ...}`, never `forward`), a reply
that cannot be answered is withheld (`refuse` set, no body), an event answers no frames. A runtime that cannot start is
`None` with the closed answer (`invalid_bundle`, `bundle_expired`, `unsupported_core`, ...).

Under CC_CORE_STRICT=1 a core without these contracts raises ImportError at import (like `gateway_core`)."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Iterable, Optional, Union

from context_compiler import _core

logger = logging.getLogger(__name__)

#: The cc-identity contract the runtime signing ops are sent at.
RUNTIME_CONTRACT = 4
#: The cc-embed contract the stateless ops are sent at.
EMBED_CONTRACT = 1
UNSUPPORTED_CORE = "unsupported_core"
RUNTIME_OPS = ("runtime_keygen", "runtime_sign", "runtime_verify")
EMBED_OPS = ("bundle_compile", "bundle_parse", "bundle_open", "bundle_tools", "ingest_check", "lease_size",
             "lease_admit", "tool_execute", "conversation_id", "agent_presence", "application_config", "batch_sign",
             "batch_verify")


def _closed(error: str, status: int = 503) -> dict:
    return {"ok": False, "error": error, "refuse": error, "status": status}


def _handshake() -> bool:
    try:
        ok = (RUNTIME_CONTRACT in {int(v) for v in _core.identity_contracts()}
              and EMBED_CONTRACT in {int(v) for v in _core.embed_contracts()}
              and hasattr(_core, "EmbedRuntime") and hasattr(_core, "EmbedCall")
              and hasattr(_core, "EmbedTurns"))
    except Exception:  # noqa: BLE001 - a core without the symbols does not speak the contracts
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer identity contract {RUNTIME_CONTRACT} and embed contract "
               f"{EMBED_CONTRACT}: embedded calls will fail closed ({UNSUPPORTED_CORE}); rebuild it: "
               "cd python && python dev_build_core.py")
        if os.environ.get("CC_CORE_STRICT", "").strip() == "1":
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


def core_supports_embedded() -> bool:
    """Whether the loaded core answers identity contract 4 and embed contract 1 (checked once at import)."""
    return _SUPPORTED


def _stateless(fn_name: str, version: int, op: str, fields: dict) -> dict:
    if not _SUPPORTED:
        return _closed(UNSUPPORTED_CORE)
    try:
        raw = getattr(_core, fn_name)(json.dumps({**fields, "v": version, "op": op}))
        out = json.loads(raw)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return _closed("invalid_request", 500)
    except Exception:  # noqa: BLE001 - fail closed on anything the binding raises
        return _closed("engine_error", 500)
    return out if isinstance(out, dict) else _closed("unreadable_answer", 500)


def _managed(fn_name: str, *args: Any) -> dict:
    """One call of a managed-source binding (Bedrock tool check, Bedrock trace map, OTLP map): the decoded answer, or
    `{"error": code}` (fail closed; the code is fixed, never driver or input text)."""
    fn = getattr(_core, fn_name, None)
    if fn is None:
        return {"error": UNSUPPORTED_CORE}
    try:
        out = json.loads(fn(*args))
    except Exception:  # noqa: BLE001 - fail closed on anything the binding raises
        return {"error": "engine_error"}
    return out if isinstance(out, dict) else {"error": "unreadable_answer"}


def bedrock_tool_check(bundle_json: str, event_json: str, agent: Optional[str]) -> dict:
    """`{allowed, code, tool, text, response}` for a Bedrock action-group event under a compiled bundle payload, or
    `{error}`. The verdict and the Bedrock-shaped refusal are Rust's (`cc_embed::managed_tool`)."""
    return _managed("embed_bedrock_tool_check", bundle_json, event_json, agent)


def bedrock_trace_map(workspace: str, agent_id: str, session_id: str, trace_json: str, store_content: bool) -> dict:
    """`{batch, span_keys, record_span, refusals, dropped}` or `{error}` (`cc_embed::bedrock_trace`)."""
    return _managed("embed_bedrock_trace_map", workspace, agent_id, session_id, trace_json, bool(store_content))


def otlp_map(workspace: str, body: bytes, content_type: str, store_content: bool) -> dict:
    """`{batch, span_keys, record_span, refusals, dropped}` or `{error}` (`cc_embed::otlp`)."""
    return _managed("embed_otlp_map", workspace, bytes(body), content_type, bool(store_content))


def runtime_handle(op: str, /, **fields: Any) -> dict:
    """One identity contract 4 request. A `v` or `op` among the fields is overridden."""
    if op not in RUNTIME_OPS:
        return _closed("unknown_op", 400)
    return _stateless("identity_handle", RUNTIME_CONTRACT, op, fields)


def runtime_keygen(seed: str) -> dict:
    """`{ok, kid, public_b64}` for a 32-byte seed (standard base64)."""
    return runtime_handle("runtime_keygen", seed=seed)


def runtime_sign(**fields: Any) -> dict:
    """`{ok, token}`; the fields are the sign request's (`kind`, `seed`, `kid`, `payload`)."""
    return runtime_handle("runtime_sign", **fields)


def runtime_verify(**fields: Any) -> dict:
    """`{ok, payload, ttl_s}` or `{ok: False, refuse}`; the fields are the verify request's (`token`, `kind`, `keys`,
    `expect`, `now_server?`)."""
    return runtime_handle("runtime_verify", **fields)


def handle(op: str, /, **fields: Any) -> dict:
    """One cc-embed contract 1 request. A `v` or `op` among the fields is overridden."""
    if op not in EMBED_OPS:
        return _closed("unknown_op", 400)
    return _stateless("embed_handle", EMBED_CONTRACT, op, fields)


# ---- the runtime ----

def _refusal(code: str, status: int = 503) -> dict:
    """A refusal no binding error can turn into a forward."""
    return {"ok": False, "action": "refuse", "code": code, "error": code, "status": status, "body": None,
            "wait_ms": 0, "steps": [],
            "refuse": {"status": status, "code": code, "component": "embedded", "body": None, "headers": []}}


def _json(value: Any) -> Optional[str]:
    try:
        return json.dumps(value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def _load(raw: Any) -> Optional[dict]:
    try:
        out = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return out if isinstance(out, dict) and isinstance(out.get("ok"), bool) else None


def _bytes(body: Any) -> Optional[bytes]:
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return None


def _headers(headers: Union[dict, Iterable, None]) -> Optional[str]:
    if headers is None:
        return "[]"
    try:
        pairs = list(headers.items()) if isinstance(headers, dict) else list(headers)
        return json.dumps([[str(k), str(v)] for k, v in pairs])
    except (TypeError, ValueError):
        return None


class Call:
    """One call's sequence. Every method answers a dict with `ok`; `ok` false is a refusal or an empty answer, never a
    forward."""

    def __init__(self, native: Any, code: Optional[str] = None):
        self._native = native
        self._code = code or ("engine_error" if native is None else None)
        self._ender = native  # kept after a failure: it still answers `abort` (CT13)
        self.ended = False    # an OpenAI chat stream was ended with the guard's marker: stop reading upstream

    def set_client(self, client: Optional[str] = None, adapter: Optional[str] = None) -> None:
        """The run's client: an explicit `client` wins over the wrapping adapter's id (validated in Rust; invalid is
        empty). Never raises."""
        if self._native is None or not hasattr(self._native, "set_client"):
            return
        try:
            self._native.set_client(client if isinstance(client, str) else None,
                                    adapter if isinstance(adapter, str) else None)
        except Exception:  # noqa: BLE001 - a bad label never refuses the call
            pass

    def set_framework(self, framework: Optional[str] = None) -> None:
        """The agent framework that produced the run (validated in Rust; invalid is ignored). Never raises; a core built
        before the field existed ignores it."""
        if self._native is None or not hasattr(self._native, "set_framework"):
            return
        try:
            self._native.set_framework(framework if isinstance(framework, str) else None)
        except Exception:  # noqa: BLE001 - a bad label never refuses the call
            pass

    def note_compression(self, stats_json: str) -> None:
        """What the host's body compressor did (`compress_body`'s JSON answer): the Rust call turns it into one trace
        step per stage and the run's savings totals. Never raises; a core without it notes nothing."""
        if self._native is None or not hasattr(self._native, "note_compression"):
            return
        try:
            self._native.note_compression(stats_json)
        except Exception:  # noqa: BLE001 - trace facts are not a decision
            pass

    def _bytes_call(self, method: str, *args: Any) -> tuple:
        """(answer dict | None, body bytes | None) of a method that answers (JSON text, bytes)."""
        if self._native is None:
            return None, None
        try:
            meta, body = getattr(self._native, method)(*args)
        except Exception:  # noqa: BLE001 - fail closed on anything the binding raises
            self._native = None
            self._code = "engine_error"
            return None, None
        out = _load(meta)
        return out, (bytes(body) if body is not None else None)

    def _text_call(self, method: str, *args: Any) -> Optional[dict]:
        if self._native is None:
            return None
        try:
            return _load(getattr(self._native, method)(*args))
        except Exception:  # noqa: BLE001
            self._native = None
            self._code = "engine_error"
            return None

    def _admission(self, out: Optional[dict], body: Optional[bytes]) -> dict:
        if out is None:
            return _refusal(self._code or "engine_error", 500)
        if not out.get("ok") or "action" not in out:
            code = str(out.get("error") or "engine_error")
            return _refusal(code, 500 if code == "engine_error" else 400)
        out["body"] = body
        return out

    def pre(self, path: str, headers: Union[dict, Iterable, None], body: Any) -> dict:
        """Attribution, provider policy, tool filter, budget, moderation, vault. `{ok, action: forward | refuse, body
        (the bytes to send on when changed, else None), refuse, wait_ms, steps}`."""
        h, b = _headers(headers), _bytes(body)
        if h is None or b is None or not isinstance(path, str):
            return _refusal("invalid_request", 400)
        return self._admission(*self._bytes_call("pre", path, h, b))

    def admit(self, body: Any) -> dict:
        """The guard, on the body the host will send (after its compression). Same answer as `pre`."""
        b = _bytes(body)
        if b is None:
            return _refusal("invalid_request", 400)
        return self._admission(*self._bytes_call("admit", b))

    def reply(self, status: int, body: Any) -> dict:
        """A whole provider reply: `{ok, body (the bytes for the client when changed, else None), refuse}`. `refuse`
        set: send it instead of the reply."""
        b = _bytes(body)
        out, new = (None, None) if b is None or not isinstance(status, int) or isinstance(status, bool) \
            else self._bytes_call("reply", status, b)
        if out is None or not out.get("ok") or "refuse" not in out:
            return {"ok": False, "error": (out or {}).get("error") or self._code or "invalid_request", "body": None,
                    "refuse": {"status": 502, "code": "tool_gate_error", "component": "embedded", "body": None,
                               "headers": []}}
        out["body"] = new
        return out

    def event(self, data: str, event: Optional[str] = None) -> dict:
        """One provider SSE frame: `{ok, frames: [{event, data}]}` to send to the client. On a failure the frames are
        those that end an OpenAI chat stream (the guard's marker, finish "stop", `[DONE]`; none for Anthropic) and
        `ended` is set: the host stops reading upstream (C3 R3 CT13)."""
        if self.ended:
            return {"ok": True, "frames": []}
        out = self._text_call("event", event, data) if isinstance(data, str) else None
        if out is None or not out.get("ok") or not isinstance(out.get("frames"), list):
            return {"ok": False, "error": (out or {}).get("error") or self._code or "engine_error",
                    "frames": self._abort()}
        return out

    def _abort(self) -> list:
        """CT13: the core's frames that end the stream (once); [] when it has none to give."""
        native, self._ender = self._ender, None
        if native is None:
            return []
        try:
            out = _load(native.abort())
        except Exception:  # noqa: BLE001 - a binding that cannot answer: nothing more is sent
            out = None
        frames = out.get("frames") if isinstance(out, dict) and out.get("ok") else None
        frames = frames if isinstance(frames, list) else []
        self.ended = bool(frames)  # an Anthropic stream has none: it goes on as before (every later frame dropped)
        return frames

    def finish(self) -> dict:
        """The end of a stream: `{ok, frames}` still held (none on a failure)."""
        if self.ended:
            self._text_call("finish")  # the steps are still recorded; nothing more is sent
            return {"ok": True, "frames": []}
        out = self._text_call("finish")
        if out is None or not out.get("ok") or not isinstance(out.get("frames"), list):
            return {"ok": False, "error": (out or {}).get("error") or self._code or "engine_error", "frames": []}
        return out

    def usage(self, usage: dict, now: float) -> dict:
        """The host's usage report: `{ok, debit_micros, verdict, recorded}` (the provider's own figure wins)."""
        raw = _json(usage)
        out = self._text_call("usage", raw, float(now)) if raw is not None and isinstance(now, (int, float)) else None
        if out is None or not out.get("ok") or "debit_micros" not in out:
            return {"ok": False, "error": (out or {}).get("error") or self._code or "engine_error",
                    "debit_micros": 0, "verdict": None, "recorded": False}
        return out

    def close(self) -> dict:
        """`{ok, decision_summary, records, steps}`; no records on a failure."""
        out = self._text_call("close")
        if out is None or not out.get("ok") or not isinstance(out.get("records"), list):
            return {"ok": False, "error": (out or {}).get("error") or self._code or "engine_error",
                    "decision_summary": None, "records": [], "steps": []}
        return out


class Runtime:
    """The embedded runtime of one bundle. Build it with `open_runtime` or `runtime_from_payload`."""

    def __init__(self, native: Any, ttl_s: Optional[int] = None):
        self._native = native
        self.ttl_s = ttl_s

    def facts(self) -> Optional[dict]:
        """A summary of the bundle's facts (workspace, chain, budget, ...), or None."""
        out = self._wrap(lambda: self._native.facts())
        return out.get("facts") if out and out.get("ok") else None

    def set_lease(self, lease: Optional[dict]) -> dict:
        """Replace the lease (None: none). `{ok}` or `{ok: False, error: invalid_lease}` (the old lease stays)."""
        raw = None if lease is None else _json(lease)
        if lease is not None and raw is None:
            return {"ok": False, "error": "invalid_lease"}
        return self._wrap(lambda: self._native.set_lease(raw)) or {"ok": False, "error": "engine_error"}

    def adopt_lease(self, other: "Runtime") -> dict:
        """Take over `other`'s lease (a newer bundle replacing `other`: one lease book, its debits carried over).
        `{ok}` or `{ok: False, error: invalid_lease}` (another workspace)."""
        return self._wrap(lambda: self._native.adopt_lease(other._native)) or {"ok": False, "error": "engine_error"}

    def lease_status(self, now: float) -> dict:
        """`{ok, verdict}`: the lease's verdict at `now` without spending (null without a lease)."""
        return self._wrap(lambda: self._native.lease_status(float(now))) or {"ok": False, "error": "engine_error"}

    def tool_execute(self, request_id: str, now: float, key: str, run_id: Optional[str] = None,
                     server: Optional[str] = None, agent: Optional[str] = None) -> dict:
        """The verdict for running one tool now, from this bundle: `{ok, outcome: "allowed" | "withheld", reason,
        records}` (one content-free `tool_decision` record, direction `execute`). Fail closed: any answer that is not
        a well-formed verdict is `{ok: False, outcome: "withheld", error}` with no records, never an allow."""
        if agent is None:
            out = self._wrap(lambda: self._native.tool_execute(request_id, float(now), key, run_id, server))
        else:  # the agent's use-list narrowing (an older core without it fails closed: engine_error)
            out = self._wrap(lambda: self._native.tool_execute(request_id, float(now), key, run_id, server, agent))
        if (out and out.get("ok") is True and out.get("outcome") in ("allowed", "withheld")
                and isinstance(out.get("reason"), str) and isinstance(out.get("records"), list)):
            return out
        code = str((out or {}).get("error") or "engine_error") if out and out.get("ok") is False else "engine_error"
        return {"ok": False, "outcome": "withheld", "reason": code, "error": code, "records": []}

    def conversation_id(self, framework: str, thread: str) -> Optional[str]:
        """The conversation id of a framework's thread id (keyed by this runtime's vault key; `"fw"` + 30 hex), or
        None when it cannot be computed (an empty or over-1-KiB thread, a bad framework name)."""
        out = self._wrap(lambda: self._native.conversation_id(framework, thread))
        conv = (out or {}).get("conversation") if out and out.get("ok") is True else None
        return conv if isinstance(conv, str) else None

    def call(self, request_id: str, now: float, run_id: Optional[str] = None) -> Call:
        """A new call. A call that cannot start refuses every method with the code (`invalid_request` for a bad id)."""
        try:
            return Call(self._native.call(request_id, float(now), run_id))
        except ValueError as e:
            out = _load(str(e))
            return Call(None, str((out or {}).get("error") or "engine_error"))
        except Exception:  # noqa: BLE001
            return Call(None, "engine_error")

    def _wrap(self, f) -> Optional[dict]:
        try:
            return _load(f())
        except Exception:  # noqa: BLE001
            return None


def _started(factory, *args: Any) -> tuple:
    try:
        native = factory(*args)
    except ValueError as e:
        out = _load(str(e))
        code = (out or {}).get("error") or (out or {}).get("refuse")
        return None, (_closed(str(code), 400) if out and not out.get("ok") and code else _closed("engine_error", 500))
    except Exception:  # noqa: BLE001
        return None, _closed("engine_error", 500)
    ttl = native.ttl_s()
    return Runtime(native, ttl), {"ok": True, "ttl_s": ttl}


def new_turns(cap: int = 10_000) -> Any:
    """A turn book for a host runtime: pass it as `turns=` to every `open_runtime` of that host, so a run's turn count
    survives bundle refreshes and person switches. Dropped with its last holder. None when the core lacks it."""
    return _core.EmbedTurns(cap) if _SUPPORTED else None


def open_runtime(token: str, keys: list, iss: str, aud: list, config: dict, lease: Optional[dict] = None,
                 now_server: Optional[int] = None, turns: Any = None) -> tuple:
    """Verify a bundle token (`keys`: [{kid, public}], standard base64 public keys) and start its runtime. Returns
    `(Runtime | None, answer)`; the answer is `{ok: True, ttl_s}` or `{ok: False, error, refuse}` (`bundle_expired`,
    `wrong_audience`, `invalid_bundle`, `invalid_lease`, `unsupported_core`, ...). `config`: `{vault_key (64 hex),
    workspace_name?, lexicon?, max_tracked?}`."""
    if not _SUPPORTED:
        return None, _closed(UNSUPPORTED_CORE)
    req: dict = {"token": token, "keys": keys, "iss": iss, "aud": aud}
    if now_server is not None:
        req["now_server"] = now_server
    req_j, cfg_j = _json(req), _json(config)
    lease_j = None if lease is None else _json(lease)
    if req_j is None or cfg_j is None or (lease is not None and lease_j is None):
        return None, _closed("invalid_request", 400)
    return _started(_core.EmbedRuntime.open, req_j, cfg_j, lease_j, turns)


def runtime_from_payload(payload: str, config: dict, lease: Optional[dict] = None, turns: Any = None) -> tuple:
    """Start a runtime from a bundle payload the caller has already verified (canonical text). Same answer as
    `open_runtime`."""
    if not _SUPPORTED:
        return None, _closed(UNSUPPORTED_CORE)
    cfg_j = _json(config)
    lease_j = None if lease is None else _json(lease)
    if not isinstance(payload, str) or cfg_j is None or (lease is not None and lease_j is None):
        return None, _closed("invalid_request", 400)
    return _started(_core.EmbedRuntime, payload, cfg_j, lease_j, turns)
