"""Gateway decisions (C3 R3 gateways) over the Rust core: a thin wrapper, nothing is decided here.

- Identity contract 3 (`cc-identity`): `outbound`, `reply_headers`, `inbound`, `assert_sign`, `assert_verify`,
  `hop_sign`, `hop_verify`. A core that does not answer contract 3, or any binding error, gives the closed answer
  `{"ok": False, "error": code, "refuse": code, "status": n}`; a caller that checks only `ok` refuses.
- Reconciliation (`cc-rules`): `reply_facts`, `parse_logs`, `reconcile`. A failure gives all-null facts, no rows, or
  the `unknown` verdict, each with `error`; nothing is ever reported matched or ok on a failure.
- `decision_summary` (`cc-telemetry`): the canonical decision JSON text, or None when it cannot be had.
- `decision_steps` (`cc-telemetry`): the summary input of one request from its identity and trace steps, or None
  when it cannot be had.

Under CC_CORE_STRICT=1 a core without contract 3 raises ImportError at import (like `idp`)."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

from context_compiler import _core

logger = logging.getLogger(__name__)

#: The cc-identity contract version the gateway ops are sent at (the core answers [1, 2, 3]).
GATEWAY_CONTRACT = 3
UNSUPPORTED_CORE = "unsupported_core"
GATEWAY_OPS = ("gateway_outbound", "gateway_reply_headers", "gateway_inbound", "gateway_assert_sign",
               "gateway_assert_verify", "gateway_hop_sign", "gateway_hop_verify")


def _closed(error: str, status: int = 503) -> dict:
    return {"ok": False, "error": error, "refuse": error, "status": status}


def _handshake() -> bool:
    try:
        ok = GATEWAY_CONTRACT in {int(v) for v in _core.identity_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer identity contract {GATEWAY_CONTRACT}: gateway calls will "
               f"fail closed ({UNSUPPORTED_CORE}); rebuild it: cd python && python dev_build_core.py")
        if os.environ.get("CC_CORE_STRICT", "").strip() == "1":
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


def core_supports_gateway() -> bool:
    """Whether the loaded core answers identity contract 3 (checked once at import)."""
    return _SUPPORTED


def handle(op: str, /, **fields: Any) -> dict:
    """One contract 3 request. A `v` or `op` among the fields is overridden."""
    if op not in GATEWAY_OPS:
        return _closed("unknown_op", 400)
    if not _SUPPORTED:
        return _closed(UNSUPPORTED_CORE)
    try:
        out = json.loads(_core.identity_handle(json.dumps({**fields, "v": GATEWAY_CONTRACT, "op": op})))
    except (TypeError, ValueError, OverflowError, RecursionError):
        return _closed("invalid_request", 500)
    except Exception:  # noqa: BLE001 - fail closed on anything the binding raises
        return _closed("engine_error", 500)
    return out if isinstance(out, dict) else _closed("unreadable_answer", 500)


#: The least length of an assertion secret or hop key, in bytes (cc-identity MIN_SECRET_BYTES).
MIN_SECRET_BYTES = 32


def secret_b64(value: Any) -> Optional[str]:
    """A secret's UTF-8 value as the core takes it (standard base64), None when not a string, blank or shorter than
    MIN_SECRET_BYTES once stripped (fail closed: a weak secret is no secret). The proxy and the LiteLLM hook encode
    the assertion secret with this one function, so both hold the same key."""
    import base64
    if not isinstance(value, str):
        return None
    raw = value.strip().encode("utf-8")
    if len(raw) < MIN_SECRET_BYTES:
        return None
    return base64.b64encode(raw).decode("ascii")


def outbound(**fields: Any) -> dict:
    return handle("gateway_outbound", **fields)


def reply_headers(**fields: Any) -> dict:
    return handle("gateway_reply_headers", **fields)


def inbound(**fields: Any) -> dict:
    return handle("gateway_inbound", **fields)


def assert_sign(**fields: Any) -> dict:
    return handle("gateway_assert_sign", **fields)


def assert_verify(**fields: Any) -> dict:
    return handle("gateway_assert_verify", **fields)


def hop_sign(**fields: Any) -> dict:
    return handle("gateway_hop_sign", **fields)


def hop_verify(**fields: Any) -> dict:
    return handle("gateway_hop_verify", **fields)


def _error(e: BaseException) -> str:
    """The core fixed error code (a ValueError), else engine_error."""
    text = str(e)
    ok = isinstance(e, ValueError) and text and text.replace("_", "").isalnum() and text.islower()
    return text if ok else "engine_error"


def _object(raw: str) -> dict:
    out = json.loads(raw)
    if not isinstance(out, dict):
        raise RuntimeError("unreadable_answer")
    return out


def reply_facts(kind: str, headers: list) -> dict:
    """`{gateway_call_id, provisional_cost_micros, gateway_cache_hit, cache_status}` of a gateway reply (headers as
    `[[name, value]]`); all-null with `error` on any failure."""
    try:
        return _object(_core.rules_reconcile_facts(kind, json.dumps(headers)))
    except Exception as e:  # noqa: BLE001
        return {"gateway_call_id": None, "provisional_cost_micros": None, "gateway_cache_hit": False,
                "cache_status": None, "error": _error(e)}


def parse_logs(kind: str, page: Any, cc_keys: Optional[list] = None) -> dict:
    """`{rows, rejected, page, total_pages}` for one page of spend logs (text or a parsed value); no rows with
    `error` on any failure. With `cc_keys` (AQ's own gateway key values; hashed in Rust, never returned) each row
    whose log names its key carries `cc_key`."""
    text = page if isinstance(page, str) else json.dumps(page)
    try:
        if cc_keys is not None:
            return _object(_core.rules_reconcile_parse_keyed(kind, text, json.dumps(list(cc_keys))))
        return _object(_core.rules_reconcile_parse(kind, text))
    except Exception as e:  # noqa: BLE001
        return {"rows": [], "rejected": {}, "page": None, "total_pages": None, "error": _error(e)}


def reconcile(cc_rows: list, gw_rows: list, prices: Any, params: Optional[dict] = None) -> dict:
    """The reconciliation report; `{"verdict": "unknown", "error": code}` on any failure."""
    try:
        return _object(_core.rules_reconcile_run(json.dumps(cc_rows), json.dumps(gw_rows), json.dumps(prices),
                                                 json.dumps(params or {})))
    except Exception as e:  # noqa: BLE001
        return {"verdict": "unknown", "error": _error(e)}


def decision_steps(identity: Any, steps: Any) -> Optional[list]:
    """The decision-summary input (`[{component, action, detail?}]`) of one request from its identity (ids) and its
    trace steps (`(component, action, decision, tokens_before, tokens_after, duration_ms, detail)`), or None on any
    failure. A value JSON cannot carry is sent as its text (the core reads only ids, actions and reasons)."""
    try:
        out = json.loads(_core.telemetry_decision_steps(json.dumps(identity, default=str, skipkeys=True),
                                                        json.dumps(list(steps or ()), default=str, skipkeys=True)))
        return out if isinstance(out, list) else None
    except Exception:  # noqa: BLE001
        return None


def decision_summary(steps: Any) -> Optional[str]:
    """The canonical, content-free decision JSON text of a request trace steps, or None on any failure."""
    try:
        return _core.telemetry_decision_summary(steps if isinstance(steps, str) else json.dumps(steps))
    except Exception:  # noqa: BLE001
        return None
