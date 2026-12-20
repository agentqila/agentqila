"""The client profile table as the proxy and the CLI use it. Carries only: validation, the merge, resolution and
narrowing are Rust (`cc-policy::clients`, through `_core`); this module passes JSON text in and out and interprets no
field. `CC_CLIENTS_FILE` (JSON or YAML) is read once at first use, like `CC_PROVIDERS_FILE`; a file that fails
validation leaves the built-in table in force and `load_file` says why, content-free (codes and field names).

When `CC_CLIENTS_FILE` is unset, the managed file `~/.context-compiler/clients.json` (the dashboard's state dir; the
Clients & routing page writes it) is used when it exists; it not existing behaves exactly as before (built-ins only).
`clients_path()` is the one place that decides; the proxy and the dashboard both call it."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

from context_compiler import _core

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_started = False
_last_audit: Optional[dict] = None


_operator_default: Optional[bool] = None  # cached per table in force; cleared by every load and reset


def has_operator_default() -> bool:
    """True when the table in force has an operator `default_client`. Computed once per table."""
    global _operator_default
    _ensure()
    v = _operator_default
    if v is None:
        v = _operator_default = bool(effective().get("operator_default"))
    return v


def _note(audit: dict, source: str) -> None:
    """Remember the last load audit; a refusal is logged once, content-free (code, client id, field)."""
    global _last_audit, _operator_default
    _last_audit = audit
    _operator_default = None
    if not audit.get("ok"):
        for i in audit.get("issues", []):
            _log.warning("client profiles %s refused: %s", source,
                         " ".join(str(i[k]) for k in ("code", "client", "field") if i.get(k)))


MANAGED_NAME = "clients.json"


def _state_dir() -> Path:
    """The dashboard's state dir (dashboard/security.py state_dir); injectable in tests."""
    return Path.home() / ".context-compiler"


def managed_path() -> Path:
    """The managed clients file, whether or not it exists: `CC_CLIENTS_MANAGED_FILE` (tests, unusual layouts), else
    `<state dir>/clients.json`."""
    env = (os.environ.get("CC_CLIENTS_MANAGED_FILE") or "").strip()
    return Path(env) if env else _state_dir() / MANAGED_NAME


def env_file() -> Optional[str]:
    """`CC_CLIENTS_FILE` when set (it always wins over the managed file)."""
    return (os.environ.get("CC_CLIENTS_FILE") or "").strip() or None


def _watched() -> str:
    """The path whose mtime is watched: the env file, else the managed path (existing or not)."""
    return env_file() or str(managed_path())


def clients_path() -> Optional[str]:
    """The operator file in force: `CC_CLIENTS_FILE`, else the managed file when it exists, else None."""
    env = env_file()
    if env:
        return env
    p = managed_path()
    return str(p) if p.is_file() else None


def _ensure() -> None:
    global _started, _seen_mtime
    if _started:
        return
    with _lock:
        if _started:
            return
        path = clients_path()
        if path:
            _seen_mtime = _mtime(path)
            _note(json.loads(_core.clients_load_file(path)), "CC_CLIENTS_FILE" if env_file() else "managed file")
        _started = True


def last_audit() -> Optional[dict]:
    """The audit of the last load (the env file at first use, or load_text/load_file); None before any."""
    _ensure()
    return _last_audit


#: The built-in profile of an application embedding the runtime through an SDK (`cc_policy::clients::EMBEDDED_SDK`).
EMBEDDED_SDK = "embedded_sdk"


def builtin_labels() -> dict:
    """Display names of the built-in profiles (`{id: label}`), from the core's field options."""
    try:
        return dict(json.loads(options_text()).get("builtin_labels") or {})
    except Exception:
        return {}


def options_text() -> str:
    """The closed value lists of the enumerated profile fields (`clients::field_options`), JSON text."""
    return _core.clients_options()


def check_text(text: str) -> dict:
    """Validate an operator file (JSON or YAML text) without changing the table in force; returns the audit."""
    return json.loads(_core.clients_check(text))


def load_text(text: str) -> dict:
    """Offer an operator file; an accepted one becomes the table in force. Returns the audit."""
    _ensure()
    a = json.loads(_core.clients_load(text))
    _note(a, "load_text")
    return a


def load_file(path: str) -> dict:
    """`load_text` from a file."""
    _ensure()
    a = json.loads(_core.clients_load_file(str(path)))
    _note(a, "load_file")
    return a


def effective() -> dict:
    """The table in force as the core serialises it, including its `digest`."""
    _ensure()
    return json.loads(_core.clients_effective())


def builtin_digest() -> str:
    """The digest of the table with no operator file."""
    return _core.clients_builtin_digest()


def resolve(route: str, user_agent: str, explicit_client: Optional[str] = None, ceiling: Optional[dict] = None) -> dict:
    """`{"client", "matched_by", "profile"}` for a request; `matched_by` is explicit|route|user_agent|default.

    `route` must be a normalized path (no query string, no trailing slash): the core does not normalize it and this
    module does not either. With `ceiling` (allow_content_storage, allow_prompt_scoring, allow_mcp, max_reach,
    max_depth) the profile comes back narrowed to it."""
    _ensure()
    return json.loads(_core.clients_resolve(str(route or ""), str(user_agent or ""), explicit_client,
                                            None if ceiling is None else json.dumps(ceiling)))


def capability(kind, target, route, headers, *, depth=0, catalog_max_depth=8, peer=None, caller=None,
               inline=False, endpoint=None, gateway_bases=None, workspace=None, application_profile=None):
    """Gateway host context only; no body field may select a profile or claim a caller."""
    reload_if_changed()
    pairs = headers.items() if hasattr(headers, "items") else (headers or ())
    ua = next((str(value) for name,value in pairs if str(name).lower()=="user-agent"), "")
    return json.loads(_core.clients_capability(json.dumps({"kind":kind,"target":target,"route":route,"user_agent":ua,
        "depth":depth,"catalog_max_depth":catalog_max_depth,"peer":peer,"caller":caller,
        "inline":inline,"endpoint":endpoint,"gateway_bases":gateway_bases,"workspace":workspace,"application_profile":application_profile})))


def inbound_agent(asset_id, caller):
    """Host-owned catalog asset -> target profile bindings; callers come only from verified identity chains."""
    text = os.environ.get("CC_AGENT_CLIENT_PROFILES", "{}")
    if len(text) > 65536:
        raise ValueError("invalid_agent_profile_bindings")
    bindings = json.loads(text)
    if not isinstance(bindings, dict) or len(bindings) > 1000:
        raise ValueError("invalid_agent_profile_bindings")
    if asset_id not in bindings:
        return {"allowed":True,"applied":False}
    target_profile = bindings[asset_id]
    if not isinstance(target_profile, str) or not target_profile:
        raise ValueError("invalid_agent_profile_binding")
    reload_if_changed()
    return json.loads(_core.clients_capability(json.dumps({"kind":"inbound_agent","target_profile":target_profile,"caller":caller})))


_clock = time.monotonic  # injectable (tests)
_checked_at: Optional[float] = None
_seen_mtime: Optional[float] = None


def _mtime(path: str) -> Optional[float]:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def reload_if_changed() -> bool:
    """Re-offer the clients file (`CC_CLIENTS_FILE`, else the managed file) when its mtime changed; stat at most once per second. A refused file keeps the
    table in force (the core guarantees it) and its audit is kept for `last_audit()`. True when the file was
    re-offered. Never raises."""
    global _checked_at, _seen_mtime
    try:
        _ensure()
        path = _watched()
        now = _clock()
        with _lock:
            if _checked_at is not None and now - _checked_at < 1.0:
                return False
            _checked_at = now
            m = _mtime(path)
            if m is None or m == _seen_mtime:
                return False
            _seen_mtime = m
            _note(json.loads(_core.clients_load_file(path)), "clients file reload")
            return True
    except Exception as e:
        _log.warning("client profiles reload failed (non-fatal): %s", type(e).__name__)
        return False


def reload_now() -> Optional[dict]:
    """Re-offer the file in force now (after the dashboard wrote it), ignoring the one-second throttle. Returns the
    audit, or None when there is no file."""
    global _seen_mtime
    _ensure()
    path = clients_path()
    if not path:
        return None
    with _lock:
        _seen_mtime = _mtime(path)
        a = json.loads(_core.clients_load_file(path))
        _note(a, "clients file reload")
    return a


def reset() -> None:
    """Back to the built-in table; `CC_CLIENTS_FILE` is read again at the next use."""
    global _started, _last_audit, _checked_at, _seen_mtime, _operator_default
    with _lock:
        _core.clients_reset()
        _last_audit = None
        _operator_default = None
        _started = False
        _checked_at = None
        _seen_mtime = None
