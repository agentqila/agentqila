"""Egress tripwire: nothing reaches a model provider outside the governed path (owner rule 2026-11-19).

`auto_instrument()` installs it. From then on every outgoing HTTP request of the process whose host is a model provider
must have been sent by a governed client (guard, compression, accounting, attribution). A request that was not is
a bypass: it is recorded on the run as a `bypass:<host><path>:<framework>` execution node (no body, no query), and in
strict mode (`strict=True`, or `CC_EGRESS_STRICT=1`) it is refused before it is sent, fail closed.

This module is wiring only. Which hosts are providers, and what to do with an ungoverned request, are Rust decisions
(`cc_embed::egress`, `_core.embed_egress_decide` / `embed_egress_label`). The hook sits on the HTTP client classes the
frameworks use: httpx (and httpx2) `Client.send` / `AsyncClient.send`, urllib3's `HTTPConnectionPool.urlopen` (requests,
botocore) and aiohttp's `ClientSession._request`. A library imported after `install` is hooked as soon as it is imported.
A governed client marks its own sends (`governed()`), so only a request that did not come through one is a bypass.
"""
from __future__ import annotations

import contextvars
import importlib.abc
import importlib.machinery
import importlib.util
import logging
import os
import sys
import threading
from typing import Any, Optional

logger = logging.getLogger("context_compiler.embedded_egress")

_GOVERNED: contextvars.ContextVar = contextvars.ContextVar("cc_egress_governed", default=False)
_MAX_EVENTS = 200


class EgressBlocked(RuntimeError):
    """A strict process refused a provider request that did not come through the governed client."""


class governed:
    """`with governed():` marks the sends made inside it as governed (sync and async; one contextvar token)."""
    __slots__ = ("token",)

    def __enter__(self) -> "governed":
        self.token = _GOVERNED.set(True)
        return self

    def __exit__(self, *exc: Any) -> None:
        _GOVERNED.reset(self.token)


def in_governed_send() -> bool:
    return bool(_GOVERNED.get())


class Tripwire:
    """The installed tripwire: strictness, the caller's extra provider hosts, and what it has seen."""

    def __init__(self, rt: Any, strict: bool, extra: list) -> None:
        self.rt, self.strict, self.extra = rt, bool(strict), list(extra)
        self.bypasses = 0
        self.checked = 0
        self.events: list = []  # [{"host", "path", "framework", "decision"}], bounded; never a body or a query
        self._lock = threading.Lock()

    def check(self, host: str, path: str) -> None:
        from context_compiler import _core
        governed_now = in_governed_send()
        decision = _core.embed_egress_decide(host or "", governed_now, self.strict, self.extra)
        if decision == "not_provider":
            return
        with self._lock:
            self.checked += 1
        if decision == "governed":
            return
        fw = _framework_of_stack()
        with self._lock:
            self.bypasses += 1
            if len(self.events) < _MAX_EVENTS:
                self.events.append({"host": host, "path": path.split("?")[0][:200], "framework": fw, "decision": decision})
        label = _core.embed_egress_label(host or "", path or "", fw)
        logger.warning("egress bypass: %s (%s)", label, "blocked" if decision == "block" else "recorded")
        self._record(label, decision)
        if decision == "block":
            raise EgressBlocked(f"strict egress: a request to a model provider ({label}) did not go through the governed client")

    def _record(self, label: str, decision: str) -> None:
        try:
            self.rt.exec_event("custom", "denied" if decision == "block" else "failed", label=label,
                               error=None if decision == "block" else "other")
        except Exception as exc:  # noqa: BLE001 - recording a bypass never breaks the call (strict blocks it anyway)
            logger.debug("bypass not recorded: %s", type(exc).__name__)


_ACTIVE: Optional[Tripwire] = None
_PATCHED: set = set()
_ORIGINALS: list = []  # (class, attribute, original) of every patched method, so `uninstall` can put them back
_PATCH_LOCK = threading.Lock()


def active() -> Optional[Tripwire]:
    return _ACTIVE


def _framework_of_stack() -> str:
    """The first framework in the call stack (by module root), '' when none: attribution for the bypass label."""
    from context_compiler.embedded_auto import FRAMEWORKS
    roots = {}
    for name, (mods, _pip, _adapter) in FRAMEWORKS.items():
        for m in mods:
            roots.setdefault(m.partition(".")[0], name)
    roots.pop("agents", None)  # too generic a module name
    f = sys._getframe(2)
    for _ in range(80):
        if f is None:
            break
        root = str(f.f_globals.get("__name__", "")).partition(".")[0]
        if root in roots:
            return roots[root]
        f = f.f_back
    return ""


def _hit(host: Any, path: Any) -> None:
    tw = _ACTIVE
    if tw is not None:
        tw.check(str(host or ""), str(path or ""))


# ---- hooks ----

def _patch_httpx(mod: Any) -> None:
    for name, is_async in (("Client", False), ("AsyncClient", True)):
        cls = getattr(mod, name, None)
        original = getattr(cls, "send", None)
        if cls is None or original is None or getattr(original, "_cc_egress", False):
            continue
        if is_async:
            async def send(self: Any, request: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:
                _hit(request.url.host, request.url.path)
                return await _o(self, request, *a, **kw)
        else:
            def send(self: Any, request: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:  # type: ignore[misc]
                _hit(request.url.host, request.url.path)
                return _o(self, request, *a, **kw)
        send._cc_egress = True  # type: ignore[attr-defined]
        _ORIGINALS.append((cls, "send", original))
        cls.send = send


def _patch_urllib3(mod: Any) -> None:
    pool = getattr(getattr(mod, "connectionpool", None), "HTTPConnectionPool", None)
    original = getattr(pool, "urlopen", None)
    if pool is None or original is None or getattr(original, "_cc_egress", False):
        return

    def urlopen(self: Any, method: Any, url: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:
        _hit(getattr(self, "host", ""), url)
        return _o(self, method, url, *a, **kw)
    urlopen._cc_egress = True  # type: ignore[attr-defined]
    _ORIGINALS.append((pool, "urlopen", original))
    pool.urlopen = urlopen


def _patch_aiohttp(mod: Any) -> None:
    session = getattr(mod, "ClientSession", None)
    original = getattr(session, "_request", None)
    if session is None or original is None or getattr(original, "_cc_egress", False):
        return

    async def _request(self: Any, method: Any, str_or_url: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:
        try:
            url = self._build_url(str_or_url)
            _hit(url.host, url.path)
        except EgressBlocked:
            raise
        except Exception:  # noqa: BLE001 - an unreadable URL is the library's own error to raise
            pass
        return await _o(self, method, str_or_url, *a, **kw)
    _request._cc_egress = True  # type: ignore[attr-defined]
    _ORIGINALS.append((session, "_request", original))
    session._request = _request


_HOOKS = {"httpx": _patch_httpx, "httpx2": _patch_httpx, "urllib3": _patch_urllib3, "aiohttp": _patch_aiohttp}


def _apply(name: str) -> None:
    mod = sys.modules.get(name)
    with _PATCH_LOCK:
        if mod is None or name in _PATCHED:
            return
        try:
            _HOOKS[name](mod)
            _PATCHED.add(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("egress hook not installed on %s: %s", name, type(exc).__name__)


class _LateHook(importlib.abc.MetaPathFinder):
    """Hooks an HTTP library the first time it is imported after `install` (a framework that imports aiohttp lazily)."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname not in _HOOKS or fullname in _PATCHED:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        loader = getattr(spec, "loader", None)
        if spec is None or loader is None or not hasattr(loader, "exec_module"):
            return None
        original = loader.exec_module

        def exec_module(module: Any) -> None:
            original(module)
            _apply(fullname)
        loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def _extra_hosts(extra: Optional[list]) -> list:
    env = [h.strip() for h in os.environ.get("CC_EGRESS_EXTRA_HOSTS", "").split(",") if h.strip()]
    return list(extra or []) + env


def install(rt: Any, *, strict: Optional[bool] = None, extra_hosts: Optional[list] = None) -> Tripwire:
    """Install (or re-point) the process-wide tripwire for `rt`. `strict` defaults to `CC_EGRESS_STRICT` (off)."""
    global _ACTIVE
    if strict is None:
        strict = os.environ.get("CC_EGRESS_STRICT", "").strip().lower() in ("1", "true", "yes", "on")
    tw = Tripwire(rt, strict, _extra_hosts(extra_hosts))
    _ACTIVE = tw
    for name in _HOOKS:
        _apply(name)
    if not any(isinstance(f, _LateHook) for f in sys.meta_path):
        sys.meta_path.insert(0, _LateHook())
    return tw


def uninstall() -> None:
    """Turn the tripwire off and undo it (tests, teardown): the patched HTTP client methods are restored, the import hook
    is removed and the process-level state is cleared, so a later `install` starts from the library's own classes."""
    global _ACTIVE
    _ACTIVE = None
    with _PATCH_LOCK:
        while _ORIGINALS:
            owner, attr, original = _ORIGINALS.pop()
            try:
                setattr(owner, attr, original)
            except Exception as exc:  # noqa: BLE001
                logger.warning("egress hook not removed from %s.%s: %s", owner, attr, type(exc).__name__)
        _PATCHED.clear()
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _LateHook)]
