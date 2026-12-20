"""Content privacy modes: the settings store and the thin calls into the Rust core (decision D9).

Every decision is Rust's (`cc_safety::privacy`, through `_core.privacy_*`): the mode order, narrow-only resolution,
which changes are refused, encryption at rest and the Sealed view. This module only does the I/O: it reads and writes
`cc_privacy_settings`, hands a change to Rust to judge, and gives the write paths a function that makes a text storable
under the effective mode.

Settings: scope `org` is the floor (the account holds the key and sets it); any other scope is a workspace id
(`ws_default` is the one implicit workspace of local mode). A workspace override looser than the floor is never
applied. A stricter mode applies to content written from then on; stored content is not re-encrypted here.

Honest limit: the proxy sees plaintext in memory while it forwards a request. Nothing here protects against a hostile
host or memory inspection. Matched values and keys are never logged.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional, Tuple

from context_compiler import _core

logger = logging.getLogger(__name__)

MODES = ("standard", "encrypted", "sealed")
ORG_SCOPE = "org"
WS_DEFAULT = "ws_default"  # local mode's one implicit workspace; also what a request with no workspace resolves to
ENV_FLOOR = "CC_PRIVACY_MODE"  # a floor for an install with no database row (or no database)
_TTL_S = 3.0

SETTINGS_SQL = """
CREATE TABLE IF NOT EXISTS cc_privacy_settings (
    scope       VARCHAR(64) PRIMARY KEY,
    mode        VARCHAR(12) NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(255) NOT NULL DEFAULT ''
)"""

#: The workspace of the request on this thread/task (set by the interceptor at the start of a request).
CURRENT_WORKSPACE: ContextVar[Optional[str]] = ContextVar("cc_privacy_workspace", default=None)

#: The privacy mode the request's client profile asks for (set by the proxy per request; None = the profile sets
#: none). It only ever tightens: `current_mode` takes the strictest of it and the workspace's mode (Rust).
CURRENT_CLIENT_FLOOR: ContextVar[Optional[str]] = ContextVar("cc_privacy_client_floor", default=None)

UNAVAILABLE = "[unavailable: privacy key missing]"


class PrivacyChangeError(Exception):
    """A change the core refuses. `code` is fixed and machine-readable; `reason` is safe to show."""

    def __init__(self, code: str, reason: str, status: int = 403):
        super().__init__(code)
        self.code, self.reason, self.status = code, reason, status


def ensure_schema(conn: Any) -> None:
    """Additive and repeatable: creates the table when missing, and the opt-in command-capture columns
    (tool_command_capture.py: two nullable booleans)."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SETTINGS_SQL)
    from context_compiler.tool_command_capture import SCHEMA_SQL as _CAPTURE_SQL
    conn.execute(_CAPTURE_SQL)
    from context_compiler.plan_text_capture import SCHEMA_SQL as _PLAN_TEXT_SQL
    conn.execute(_PLAN_TEXT_SQL)
    from context_compiler.protection_settings import SCHEMA_SQL as _PROTECTION_SQL
    conn.execute(_PROTECTION_SQL)


def encryption_key() -> Optional[str]:
    """The installation key (CC_ENCRYPTION_KEY, 64 hex chars) or None. Never logged."""
    k = os.environ.get("CC_ENCRYPTION_KEY", "").strip()
    return k if len(k) == 64 else None


def env_floor() -> str:
    v = os.environ.get(ENV_FLOOR, "").strip().lower()
    return v if v in MODES else "standard"


def read_settings(conn: Any) -> Tuple[str, Dict[str, str]]:
    """(floor, {workspace: mode}) from the settings table. The floor is the strictest of the env floor
    (CC_PRIVACY_MODE) and the `org` row (Rust privacy_resolve): an org row never lowers the install floor."""
    floor, overrides = env_floor(), {}
    for scope, mode in conn.execute("SELECT scope, mode FROM cc_privacy_settings").fetchall():
        if mode not in MODES:
            continue
        if scope == ORG_SCOPE:
            floor = _core.privacy_resolve(floor, mode)  # strictest of the install floor and the org row
        else:
            overrides[scope] = mode
    return floor, overrides


def effective(floor: str, overrides: Dict[str, str], workspace: Optional[str]) -> str:
    """The mode a workspace runs under (Rust: the floor, or a stricter override). Workspace None = unknown here: the
    strictest of the floor and every override, so an unattributed write is never looser than any workspace's."""
    if workspace is None:
        modes = [floor, *overrides.values()]
        return max(modes, key=MODES.index)
    return _core.privacy_resolve(floor, overrides.get(workspace or WS_DEFAULT))


class PrivacyResolver:
    """Reads the settings through `get_conn()` (a context manager yielding a connection), cached for a few seconds.
    A read failure keeps the last known settings; with none yet, the env floor (else Standard) applies."""

    def __init__(self, get_conn: Optional[Callable[[], Any]] = None, ttl: float = _TTL_S):
        self._get_conn, self._ttl = get_conn, ttl
        self._cache: Optional[Tuple[str, Dict[str, str]]] = None
        self._at = 0.0
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._at = 0.0

    def settings(self) -> Tuple[str, Dict[str, str]]:
        with self._lock:
            if self._cache is not None and time.monotonic() - self._at < self._ttl:
                return self._cache
            if self._get_conn is not None:
                try:
                    with self._get_conn() as conn:
                        self._cache = read_settings(conn)
                        self._at = time.monotonic()
                except Exception as e:  # keep what we knew
                    logger.warning("privacy settings unreadable (%s): using the last known", type(e).__name__)
                    if self._cache is None:
                        self._cache = (env_floor(), {})
                    self._at = time.monotonic()  # back off one TTL: a database outage never blocks every request
            elif self._cache is None:
                self._cache = (env_floor(), {})
            return self._cache

    def mode(self, workspace: Optional[str] = None) -> str:
        floor, overrides = self.settings()
        return effective(floor, overrides, workspace)


_resolver: PrivacyResolver = PrivacyResolver()


def set_resolver(r: Optional[PrivacyResolver]) -> None:
    """Install the process-wide resolver (the proxy and the dashboard do this at start)."""
    global _resolver
    _resolver = r or PrivacyResolver()


def get_resolver() -> PrivacyResolver:
    return _resolver


def client_floor_of(source: Any) -> Optional[str]:
    """The privacy mode a request's client profile asks for, read off its trace (or its `client_resolution` dict):
    None when no profile applied or it sets none. Data extraction only; the strictest-wins combine is Rust's."""
    res = source if isinstance(source, dict) else getattr(source, "client_resolution", None)
    lv = res.get("protection_levels") if isinstance(res, dict) and res.get("applied") else None
    floor = lv.get("privacy_mode") if isinstance(lv, dict) else None
    return floor if floor in MODES else None


def current_mode(workspace: Optional[str] = None, client_floor: Optional[str] = None) -> str:
    """The effective mode for `workspace`, else for the request on this thread (CURRENT_WORKSPACE), else the
    strictest mode in force anywhere. The client profile's floor is `client_floor` when a caller off the request
    thread passes it (the trace writer, which has the trace but not the request's context), else the request's
    CURRENT_CLIENT_FLOOR. It only tightens."""
    ws = workspace if workspace is not None else CURRENT_WORKSPACE.get()
    mode = _resolver.mode(ws)
    floor = client_floor if client_floor in MODES else CURRENT_CLIENT_FLOOR.get()
    return _core.privacy_resolve(mode, floor) if floor in MODES else mode  # strictest of the two (Rust)


def apply_change(conn: Any, *, scope: str, requested: str, actor: str) -> Dict[str, Any]:
    """Judge a change with the Rust core and, when allowed, write it. Raises PrivacyChangeError when refused.
    Returns {"scope", "from", "to", "change"}; `change` is same | tighten | weaken (the caller audit-logs a weaken
    BEFORE calling this, so a weakening never lands without its record). The caller commits."""
    r = preview_change(conn, scope=scope, requested=requested)
    scope, requested, current, change = r["scope"], r["to"], r["from"], r["change"]
    if change != "same":
        conn.execute(
            """INSERT INTO cc_privacy_settings (scope, mode, updated_by) VALUES (%s, %s, %s)
               ON CONFLICT (scope) DO UPDATE SET mode = EXCLUDED.mode, updated_at = NOW(),
                 updated_by = EXCLUDED.updated_by""", (scope, requested, (actor or "unknown")[:255]))
    return {"scope": scope, "from": current, "to": requested, "change": change}


def _org_has_key(scope: str) -> bool:
    """True when the scope's org has a key service key, so Encrypted needs no CC_ENCRYPTION_KEY."""
    from context_compiler import key_management as km
    ring = km.get_ring()
    row = ring.row(ring.org_of(None if scope == ORG_SCOPE else scope))
    return row is not None and row["provider"] != "local" and row["status"] == "active"


def preview_change(conn: Any, *, scope: str, requested: str) -> Dict[str, Any]:
    """What `apply_change` would do, without writing (so the caller can audit a weakening first)."""
    requested = (requested or "").strip().lower()
    if requested not in MODES:
        raise PrivacyChangeError("unknown_mode", "Choose standard, encrypted or sealed.", 400)
    scope = (scope or "").strip()
    if not scope or len(scope) > 64:
        raise PrivacyChangeError("bad_scope", "Give the org or a workspace id.", 400)
    is_floor = scope == ORG_SCOPE
    floor, overrides = read_settings(conn)
    current = floor if is_floor else overrides.get(scope, floor)
    if is_floor and _core.privacy_resolve(env_floor(), requested) != requested:
        raise PrivacyChangeError("below_install_floor", "The install floor (CC_PRIVACY_MODE) is stricter; the "
                                 "organization floor cannot be set below it.", 409)
    ok, change, code, reason = _core.privacy_check_change(floor, current, requested, is_floor)
    if not ok:
        raise PrivacyChangeError(code, reason, 403)
    if requested == "encrypted" and change != "same" and encryption_key() is None and not _org_has_key(scope):
        raise PrivacyChangeError("key_missing", "Set CC_ENCRYPTION_KEY (64 hex characters) before choosing Encrypted.", 409)
    return {"scope": scope, "from": current, "to": requested, "change": change}


def view(conn: Any) -> Dict[str, Any]:
    """The settings as the dashboard shows them: floor, workspace overrides (with the mode each effectively runs
    under), and whether the key is set (never its value)."""
    floor, overrides = read_settings(conn)
    rows = {scope: {"mode": mode, "effective": effective(floor, overrides, scope)} for scope, mode in overrides.items()}
    rows.setdefault(WS_DEFAULT, {"mode": None, "effective": effective(floor, overrides, WS_DEFAULT)})
    return {"floor": floor, "workspaces": rows, "key_set": encryption_key() is not None, "modes": list(MODES)}


def _envelope(workspace: Optional[str]):
    """(EnvelopeCrypto, org, workspace) when the workspace's org keeps its Encrypted content under a key service key
    (key_management), else None (the installation key path). Raises key_management.KeyRefused if that key is off."""
    from context_compiler import key_management as km
    ws = workspace or WS_DEFAULT
    org = km.get_ring().org_of(ws)
    crypto = km.get_ring().envelope_for(org)
    return None if crypto is None else (crypto, org, ws)


def _protect_one(text: str, mode: str, workspace: Optional[str], column: str, vault_key: Optional[str]):
    """_core.privacy_protect, through the org's key service key in Encrypted mode when it has one."""
    if mode == "encrypted":
        env = _envelope(workspace)
        if env is not None:
            crypto, org, ws = env
            return _core.privacy_protect_envelope(text, mode, crypto, org, ws, column, encryption_key(), vault_key)
    return _core.privacy_protect(text, mode, encryption_key(), vault_key)


_withheld = 0
_withheld_lock = threading.Lock()


def _count_withheld() -> None:
    global _withheld
    with _withheld_lock:
        _withheld += 1


def withheld_writes() -> int:
    """How many texts this process replaced by the UNAVAILABLE marker (Encrypted without a usable key): the stored
    value is lost, so /__cc_status shows the count."""
    return _withheld


def key_missing() -> bool:
    """True when some workspace runs Encrypted and CC_ENCRYPTION_KEY is not set (writes then store the marker)."""
    floor, overrides = _resolver.settings()
    return "encrypted" in (floor, *overrides.values()) and encryption_key() is None


def protect_text(text: str, mode: Optional[str] = None, *, vault_key: Optional[str] = None,
                 column: str = "content.text") -> str:
    """One text made storable under `mode` (default: the current effective mode), for the write paths that keep a
    single string (a title, a prompt preview, a prompt version). Secrets are replaced one-way in every mode. Fail
    closed: if the Rust core cannot do it (Encrypted without a key, or the org's key service key disabled, destroyed or
    unreachable) the text is replaced by a fixed marker, never stored in the clear."""
    if not text:
        return text
    mode = mode or current_mode()
    try:
        return _protect_one(text, mode, CURRENT_WORKSPACE.get(), column, vault_key)[0]
    except Exception as e:
        logger.warning("privacy protect failed (%s): text withheld", _why(e))
        _count_withheld()
        return UNAVAILABLE


def _why(e: BaseException) -> str:
    """A log-safe reason: the key refusal code when there is one, else the exception class."""
    from context_compiler import key_management as km
    code = km.refusal_of(e)[0] if isinstance(e, ValueError) and ": " in str(e) else ""
    return code if code.startswith("key_") else type(e).__name__


def protect_label(text: str, mode: Optional[str] = None) -> str:
    """A short label column (run title, prompt preview) under `mode`: unchanged in Standard (the caller already
    redacted it); in Encrypted and Sealed a length-and-hash view, because ciphertext does not fit these columns'
    widths and a truncated ciphertext could not be read back."""
    if not text:
        return text
    mode = mode or current_mode()
    if mode == "standard":
        return text
    try:
        return _core.privacy_protect(text, "sealed", encryption_key(), None)[0]
    except Exception as e:
        logger.warning("privacy protect failed (%s): label withheld", type(e).__name__)
        _count_withheld()
        return UNAVAILABLE


_SEALED_VIEW = re.compile(r"^\[SEALED chars=\d+(?: h=[0-9a-f]+)?\]$")


def already_protected(text: Optional[str]) -> bool:
    """True for a value a protect_* call already produced in a non-Standard mode (ciphertext, sealed view, the
    marker): protecting it again would change it, so rewrites skip it (idempotent backfill)."""
    return isinstance(text, str) and (text.startswith(("ccenc1:", "ccenc2:")) or text == UNAVAILABLE
                                      or bool(_SEALED_VIEW.match(text)))


def protect_stored(text: Optional[str], mode: Optional[str] = None, *, column: str = "content.text") -> Optional[str]:
    """A free-text column (eval goldens, eval answers) under `mode`: Standard redacts PII and secrets one-way (the Rust
    storage gate), Encrypted keeps ciphertext only, Sealed a length-and-hash view. Never the raw text; fails closed.
    An already protected value is returned unchanged."""
    if not text or already_protected(text):
        return text
    mode = mode or current_mode()
    if mode == "standard":
        from context_compiler import content_protect
        return content_protect.protect_text(text)
    return protect_text(text, mode, column=column)


def reveal_stored(value: Optional[str], *, column: str = "content.text") -> Optional[str]:
    """The readable form of a `protect_stored` value: Encrypted values are decrypted (a marker when that fails);
    anything else is returned as stored."""
    if not value or not isinstance(value, str) or not value.startswith(("ccenc1:", "ccenc2:")):
        return value
    try:
        return decrypt(value, column=column)
    except Exception as e:
        logger.warning("privacy reveal failed (%s): text withheld", _why(e))
        return UNAVAILABLE


def protect_tree(obj: Any, mode: Optional[str] = None) -> Any:
    """Every string (keys too) of a JSON-like value under `mode`: Standard redacts PII and secrets one-way; Encrypted
    and Sealed keep a length-and-hash view (a structured column such as a CBE breakdown is never decrypted for
    display). Numbers, booleans and None pass through."""
    mode = mode or current_mode()

    def one(s: str) -> str:
        if already_protected(s):
            return s
        if mode == "standard":
            from context_compiler import content_protect
            return content_protect.protect_text(s)
        return protect_label(s, mode)

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return one(v) if v else v
        if isinstance(v, dict):
            return {(one(k) if isinstance(k, str) and k else k): walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        return v

    return walk(obj)


def protect_pair(original: str, compressed: str, mode: str, *, vault_key: Optional[str] = None,
                 vault_store: Any = None, workspace: Optional[str] = None):
    """The storable form of a content pair under a non-Standard mode, or None when it must not be stored (Encrypted
    without a key, or the org's key service key is disabled, destroyed or unreachable). No vault entry is ever minted
    (restore is impossible by design). Returns (original, compressed, protection). `workspace` defaults to the
    request's (CURRENT_WORKSPACE); it is part of what an envelope value is bound to."""
    from context_compiler import key_management as km
    ws = workspace or CURRENT_WORKSPACE.get()
    try:
        o = _protect_one(original, mode, ws, km.COL_ORIGINAL, vault_key)
        # an envelope value is bound to its column, so an unchanged text is sealed again for the second column
        c = o if compressed == original and not o[0].startswith("ccenc2:") else _protect_one(
            compressed, mode, ws, km.COL_COMPRESSED, vault_key)
    except Exception as e:
        logger.warning("privacy protect failed (%s): pair not stored", _why(e))
        return None
    return o[0], c[0], o[1]


def decrypt(stored: str, *, workspace: Optional[str] = None, column: str = "content.text",
            org: Optional[str] = None) -> str:
    """The text of an Encrypted-mode value. A `ccenc1:` value opens with the installation key; a `ccenc2:` envelope
    opens through the org's key service key and needs the (workspace, column) it was written for. ValueError when the
    key is missing, disabled, destroyed or denied (the message starts with a fixed code such as `key_disabled`), the
    context is wrong, or the data was altered."""
    if _core.envelope_is_envelope(stored):
        from context_compiler import key_management as km
        return km.decrypt_value(stored, workspace=workspace, column=column, org=org)
    key = encryption_key()
    if key is None:
        raise ValueError("no encryption key")
    return _core.privacy_decrypt(stored, key)


__all__ = ["MODES", "ORG_SCOPE", "WS_DEFAULT", "CURRENT_WORKSPACE", "CURRENT_CLIENT_FLOOR", "client_floor_of", "PrivacyChangeError", "PrivacyResolver",
           "apply_change", "current_mode", "decrypt", "effective", "ensure_schema", "preview_change",
           "protect_pair", "protect_text", "read_settings", "set_resolver", "view"]
