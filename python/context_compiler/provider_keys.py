"""Provider API keys pasted in the console (connect your first agent): one sealed row per provider family in
`cc_provider_keys`. What a family is, what a valid key looks like, the hint shown and which source wins (row, stored,
environment) are the Rust core (`_core.provider_key_*`); this module only stores and looks up. The value is sealed with
the installation key (`CC_ENCRYPTION_KEY`) and the family name is bound into the ciphertext. Nothing here returns,
logs or audits a key: callers get the family and a hint (the last characters)."""
from __future__ import annotations

import os
from typing import Any, Mapping, Optional

from context_compiler import _core

TABLE_SQL = """CREATE TABLE IF NOT EXISTS cc_provider_keys (
    family     TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    hint       TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT NOT NULL DEFAULT 'system'
)"""


def families() -> list:
    return list(_core.provider_key_families())


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(TABLE_SQL)


def _enc_key() -> Optional[str]:
    """The installation key (CC_ENCRYPTION_KEY, 64 hex chars) or None. Never logged."""
    return os.environ.get("CC_ENCRYPTION_KEY", "").strip() or None


def why_not(writable: bool, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """None when a key can be stored here, else one plain sentence saying why not."""
    if not writable:
        return "This install has no writable database, so a key cannot be stored here."
    e = os.environ if env is None else env
    if not (e.get("CC_ENCRYPTION_KEY") or "").strip():
        return "No CC_ENCRYPTION_KEY is set on this install, so a key cannot be stored safely."
    return None


def save(conn: Any, family: str, raw_key: str, actor: str) -> dict:
    """Normalize through the Rust core (a bad key is refused before anything is sealed), seal, upsert. Raises
    ValueError(reason): a sentence for a refused key, `encryption_key_missing` without the installation key. The caller
    commits."""
    ok, res = _core.provider_key_normalize(family, raw_key if isinstance(raw_key, str) else "")
    if not ok:
        raise ValueError(res)
    sealed = _core.provider_key_seal(family, res, _enc_key())
    hint = _core.provider_key_hint(res)
    conn.execute("INSERT INTO cc_provider_keys (family, value, hint, updated_at, updated_by) VALUES (%s, %s, %s, NOW(), %s) "
                 "ON CONFLICT (family) DO UPDATE SET value = EXCLUDED.value, hint = EXCLUDED.hint, "
                 "updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                 (family, sealed, hint, (actor or "unknown")[:255]))
    return {"family": family, "hint": hint}


def clear(conn: Any, family: str, actor: str) -> dict:
    """Remove the stored key (a no-op when none). The caller commits."""
    if family not in {f["id"] for f in families()}:
        raise ValueError("Unknown provider family.")
    conn.execute("DELETE FROM cc_provider_keys WHERE family = %s", (family,))
    return {"family": family, "cleared": True}


def _rows(conn: Any) -> dict:
    out = {}
    for family, hint, at, by in conn.execute("SELECT family, hint, updated_at, updated_by FROM cc_provider_keys").fetchall():
        out[family] = {"hint": hint, "updated_at": at, "updated_by": by}
    return out


def status(conn: Optional[Any], env: Optional[Mapping[str, str]] = None) -> list:
    """One entry per family: {family, label, set, hint, updated_at, updated_by, source_in_use}. `conn` None: nothing stored.
    source_in_use is the Rust verdict over stored key and the family's environment variable: stored, env or none.
    The dashboard cannot know whether a proxy upstream row names its own credential, so row credential is passed as
    False here; the proxy decides per row at request time (a row's own key beats both). The dashboard also cannot know
    each proxy's mode (CC_PROXY_STORED_KEYS) or environment key, so this is the `on` reading over the dashboard's own
    environment; each live proxy's mode and readability is in GET /api/connect/provider-keys `proxies`, and the page
    words "in use" conditionally from that."""
    e = os.environ if env is None else env
    rows = _rows(conn) if conn is not None else {}
    out = []
    for f in families():
        r = rows.get(f["id"])
        at = r["updated_at"] if r else None
        out.append({
            "family": f["id"], "label": f["label"], "set": r is not None, "hint": r["hint"] if r else None,
            "updated_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "updated_by": r["updated_by"] if r else None,
            "source_in_use": _core.provider_key_pick_source(False, r is not None, bool((e.get(f["env_var"]) or "").strip())),
        })
    return out


def stored_key(conn: Any, family: str) -> Optional[str]:
    """The stored key opened, or None (absent, no installation key, wrong key, missing table, closed connection, any
    error). Never raises: the proxy calls this on the request path. Only the exception type name is logged, never the
    value. For the proxy-side reader, never a route."""
    try:
        row = conn.execute("SELECT value FROM cc_provider_keys WHERE family = %s", (family,)).fetchone()
        if not row:
            return None
        return _core.provider_key_open(family, row[0], _enc_key())
    except Exception as exc:  # noqa: BLE001 - "no stored key" is the only safe answer on the request path
        _log_once(type(exc).__name__)
        return None


def row_exists(conn: Any, family: str) -> bool:
    """True when a stored row exists for `family` (whether or not it can be opened). Never raises, never reads the value
    out. For the proxy's status, which tells "no key saved" from "saved but unreadable here"."""
    try:
        return conn.execute("SELECT 1 FROM cc_provider_keys WHERE family = %s", (family,)).fetchone() is not None
    except Exception as exc:  # noqa: BLE001
        _log_once(type(exc).__name__)
        return False


_LOGGED: set = set()


def _log_once(kind: str) -> None:
    """Log a failed stored-key read once per process per exception type (no request-path spam, no key material)."""
    if kind in _LOGGED:
        return
    _LOGGED.add(kind)
    import logging
    logging.getLogger(__name__).warning("stored provider key unreadable (%s); treated as no stored key", kind)
