"""The A2A gateway's decisions through the Rust core (`cc-a2a`): a thin wrapper, it decides nothing.

- `handle(request)`: contract 1 (agent card snapshots, diffs and republishing, the method check, gateway ids, parts,
  the push URL rule) -> the answer dict.
- `gate(state)`: an `A2aGate` for one gateway request (`_core.A2aGate`): `prepare`, `decide`, `apply_packages`,
  `list_tasks`, `push_config`, `extended_card`, `server`, `event`, `finish`.

Fail closed and never raises: a core without cc-a2a, an engine error, a panic or an unreadable answer gives
`{"ok": False, "error": <code>}`, which the gateway treats as a refusal (nothing forwarded, nothing relayed). The
answers' `message`, `answer`, `data` and the members of `before` / `events` stay JSON text: the bytes the host sends.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from . import _core

logger = logging.getLogger(__name__)

#: The cc-a2a contract `handle` speaks.
A2A_CORE_CONTRACT = 1
UNSUPPORTED_CORE = "unsupported_core"


def core_supports_a2a_core() -> bool:
    """Whether the loaded core carries cc-a2a contract 1 and the gate."""
    try:
        return A2A_CORE_CONTRACT in _core.a2a_contracts() and hasattr(_core, "A2aGate")
    except Exception:  # noqa: BLE001 - an old core has no a2a_contracts
        return False


_SUPPORTED = core_supports_a2a_core()


def _text(x: Any) -> str:
    if isinstance(x, (bytes, bytearray, memoryview)):
        return bytes(x).decode("utf-8", errors="replace")
    return x if isinstance(x, str) else json.dumps(x)


def _answer(raw: str) -> dict:
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return {"ok": False, "error": "unreadable_answer"}
    return v if isinstance(v, dict) else {"ok": False, "error": "unreadable_answer"}


def handle(request: Any) -> dict:
    """One contract 1 request (dict or JSON text) -> its answer dict."""
    if not _SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        return _answer(_core.a2a_handle(_text(request)))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("a2a handle failed: %s", type(e).__name__)
        return {"ok": False, "error": "engine_error"}


class A2aGate:
    """The A2A gate of one gateway request: every method returns a dict and never raises. ALWAYS CHECK `ok` FIRST;
    then `action` (see `cc_a2a::gate`). A gate that could not be built has `error` set and answers it everywhere."""

    __slots__ = ("_inner", "error")

    def __init__(self, inner: Any, error: Optional[str] = None):
        self._inner = inner
        self.error = error if inner is not None or error else "engine_error"

    def _call(self, method: str, *args: Any) -> dict:
        if self.error is not None:
            return {"ok": False, "error": self.error}
        try:
            return _answer(getattr(self._inner, method)(*args))
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
            logger.warning("a2a gate %s failed: %s", method, type(e).__name__)
            return {"ok": False, "error": "engine_error"}

    def prepare(self, message: Any, headers: Any = None) -> dict:
        """The caller's request (JSON text or bytes) and its headers (dict name -> value)."""
        return self._call("prepare", _text(message), _text(headers or {}))

    def decide(self, lookups: Any = None, counters: Any = None) -> dict:
        """A forwarded method with the host's lookups and the task's counters (None for a new task)."""
        return self._call("decide", _text(lookups or {}), "null" if counters is None else _text(counters))

    def apply_packages(self, results: Any) -> dict:
        """The import results of the packages `decide` reported."""
        return self._call("apply_packages", _text(results))

    def list_tasks(self, rows: Any) -> dict:
        """`ListTasks` from the caller's task rows."""
        return self._call("list_tasks", _text(rows))

    def push_config(self, lookups: Any) -> dict:
        """The push-config methods with the host's lookups."""
        return self._call("push_config", _text(lookups))

    def extended_card(self, snapshot: Any, gateway_url: str) -> dict:
        """`GetExtendedAgentCard` from the approved canonical snapshot, republished at `gateway_url`."""
        return self._call("extended_card", _text(snapshot), str(gateway_url))

    def server(self, message: Any) -> dict:
        """The upstream's JSON answer (text or bytes)."""
        return self._call("server", _text(message))

    def event(self, data: Any) -> dict:
        """One SSE event's data (text or bytes)."""
        return self._call("event", _text(data))

    def finish(self) -> dict:
        """The end of the stream: held artifact text as last chunks."""
        return self._call("finish")


def _gate(make: Any) -> A2aGate:
    if not _SUPPORTED:
        return A2aGate(None, UNSUPPORTED_CORE)
    try:
        return A2aGate(make())
    except ValueError as e:
        return A2aGate(None, "invalid_state" if str(e) == "invalid_state" else "engine_error")
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("a2a gate build failed: %s", type(e).__name__)
        return A2aGate(None, "engine_error")


def gate(state: Any) -> A2aGate:
    """A gate over `state` (dict or JSON text, see `cc_a2a::gate`). Never raises: a refused state gives a gate whose
    every call answers `invalid_state`."""
    return _gate(lambda: _core.A2aGate(_text(state)))

