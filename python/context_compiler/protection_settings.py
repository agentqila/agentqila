"""Workspace Protection settings: privacy mode, content storage and debug logs for one workspace (thin: Rust decides).

Levels, top to bottom: the install floor (cc.config.json / env, set outside the dashboard), the organization (the
`org` row of `cc_privacy_settings`, privacy mode only), this workspace (its row in `cc_privacy_settings`). The
effective value is the strictest level that sets it (`_core.protection_resolve`, cc_safety::privacy::resolve_levels);
a lower level can only tighten. A client profile is a fourth level (`client_profile`, its `protection` object in the
clients file): the proxy applies it per request and `client_results` shows what each profile runs under, with the
source named; the Protection view lists it under `clients`.

Store: the existing `cc_privacy_settings` table (already RLS-classified, in the leakage harness inventory). The
workspace row's `mode` is the privacy override ('' = none, as the capture flags already use), and two additive
nullable columns hold the content storage / debug log overrides (NULL = inherit). No secret is stored or accepted:
the encryption key stays CC_ENCRYPTION_KEY (or an org key service key); only its presence is reported.

The proxy reads the two flags through `workspace_limits()` (a 3 s cache over the privacy resolver's connection, the
same mechanism as the privacy mode); an off flag narrows that workspace's requests.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from context_compiler import _core
from context_compiler import privacy_mode as pm

logger = logging.getLogger(__name__)

FIELDS = ("privacy_mode", "content_storage", "debug_logs")
FLAG_VALUES = ("on", "off")  # loosest to strictest
ALL_LEVELS =tuple(_core.protection_levels())  # install_floor, organization, this_workspace, client_profile (Rust)
LEVELS = ALL_LEVELS[:3]  # what a workspace edits over
COLUMN = {"content_storage": "store_content", "debug_logs": "debug_logs"}
_TTL_S = 3.0

SCHEMA_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'store_content') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS store_content BOOLEAN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'debug_logs') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS debug_logs BOOLEAN;
    END IF;
END $$"""


def _flag(v: Any) -> Optional[str]:
    return None if v is None else ("on" if v else "off")


def _env_on(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on") or (
        name == "CC_PROXY_DEBUG_LOG" and (os.environ.get(name) or "").strip() not in ("", "0", "false", "no", "off"))


def install_floor(proxy_recording: Optional[dict] = None) -> Dict[str, Any]:
    """The install level: privacy mode from CC_PRIVACY_MODE, storage / debug log as the proxy reports them (else
    the env flags of this process; `known` False then)."""
    rec = proxy_recording if isinstance(proxy_recording, dict) else None
    if rec is not None:
        store, debug = bool(rec.get("store_content")), bool(rec.get("debug_log"))
    else:
        store, debug = _env_on("CC_PROXY_STORE_CONTENT"), _env_on("CC_PROXY_DEBUG_LOG")
    return {"privacy_mode": pm.env_floor(), "content_storage": _flag(store), "debug_logs": _flag(debug),
            "known": rec is not None}


def read_rows(conn: Any, workspace: str) -> Tuple[Optional[str], Dict[str, Any]]:
    """(org privacy mode or None, this workspace's overrides {field: value or None})."""
    rows = conn.execute("SELECT scope, mode, store_content, debug_logs, updated_at, updated_by FROM cc_privacy_settings "
                        "WHERE scope IN (%s, %s)", (pm.ORG_SCOPE, workspace)).fetchall()
    org, ws = None, {"privacy_mode": None, "content_storage": None, "debug_logs": None, "updated_at": None,
                     "updated_by": None}
    for scope, mode, store, debug, at, by in rows:
        if scope == pm.ORG_SCOPE:
            org = mode if mode in pm.MODES else None
        else:
            ws.update(privacy_mode=mode if mode in pm.MODES else None, content_storage=_flag(store),
                      debug_logs=_flag(debug), updated_at=at.isoformat() if hasattr(at, "isoformat") else at,
                      updated_by=by)
    return org, ws


def key_present(workspace: str) -> bool:
    if pm.encryption_key() is not None:
        return True
    try:
        return pm._org_has_key(workspace)
    except Exception:
        return False


def resolve_field(field: str, floor: Optional[str], org: Optional[str], ws: Optional[str]) -> Dict[str, Any]:
    eff, src, minimum, raised, allowed = _core.protection_resolve(field, [floor, org, ws])
    return {"effective": eff, "source": LEVELS[src] if src is not None else "install_floor", "minimum": minimum,
            "raised": raised, "allowed": list(allowed), "install_floor": floor, "organization": org, "workspace": ws}


def client_results(floor: Dict[str, Any], org: Optional[str], ws: Dict[str, Any],
                   table: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """What a request from each client profile runs under in this workspace: per profile that sets a level, per field
    `{effective, source, raised, ...}` over install floor > organization > workspace > client profile (Rust, strictest
    wins; `source` is `client_profile` exactly when the profile binds). `table` is `client_profiles.effective()`; the
    profile's own level comes from the core (`protection_levels`), never read from its fields here."""
    rows = dict(table.get("clients") or {})
    if isinstance(table.get("default_client"), dict):
        rows["default"] = table["default_client"]
    out: Dict[str, Dict[str, Any]] = {}
    for cid, prof in rows.items():
        lv = prof.get("protection_levels") if isinstance(prof, dict) else None
        if not isinstance(lv, dict) or not any(lv.get(f) for f in FIELDS):
            continue
        out[cid] = {}
        for f in FIELDS:
            levels = [floor[f], org if f == "privacy_mode" else None, ws[f], lv.get(f)]
            eff, src, minimum, raised, allowed = _core.protection_resolve(f, levels)
            out[cid][f] = {"effective": eff, "source": ALL_LEVELS[src] if src is not None else "install_floor",
                           "minimum": minimum, "raised": raised, "client_profile": lv.get(f)}
    return out


def view_from(workspace: str, floor: Dict[str, Any], org: Optional[str], ws: Dict[str, Any],
              key: bool, can_edit: bool, clients: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    fields = {"privacy_mode": resolve_field("privacy_mode", floor["privacy_mode"], org, ws["privacy_mode"])}
    for f in ("content_storage", "debug_logs"):
        fields[f] = resolve_field(f, floor[f], None, ws[f])  # no org level for these two yet
    return {"workspace_id": workspace, "fields": fields, "modes": list(pm.MODES), "flag_values": list(FLAG_VALUES),
            "encryption_key_present": key, "install_known": floor["known"], "can_edit": can_edit,
            "edit_privilege": "config", "updated_at": ws["updated_at"], "updated_by": ws["updated_by"],
            "clients": clients or {}}


class ProtectionError(Exception):
    def __init__(self, code: str, errors: list, status: int = 422):
        super().__init__(code)
        self.code, self.errors, self.status = code, errors, status


def validate(body: Any, floor: Dict[str, Any], org: Optional[str], key: bool) -> Dict[str, Optional[str]]:
    """The override to store ({field: value or None = inherit}); raises ProtectionError. Closed value lists, unknown
    fields refused, no secret field exists."""
    if not isinstance(body, dict):
        raise ProtectionError("invalid settings", ["send a JSON object"], 400)
    unknown = [f"unknown field: {k}" for k in body if k not in FIELDS]
    if unknown:
        raise ProtectionError("invalid settings", unknown)
    missing = [f for f in FIELDS if f not in body]
    if missing:  # a PUT replaces the whole row: a partial body would silently clear the fields it leaves out
        raise ProtectionError("all_fields_required", [f"missing field: {f} (send null to inherit)" for f in missing])
    out: Dict[str, Optional[str]] = {}
    for f in FIELDS:
        v = body.get(f)
        if v is None:
            out[f] = None
            continue
        allowed_values = pm.MODES if f == "privacy_mode" else FLAG_VALUES
        if not isinstance(v, str) or v not in allowed_values:
            raise ProtectionError("invalid settings", [f"{f}: one of {list(allowed_values)} or null"])
        r = resolve_field(f, floor[f], org if f == "privacy_mode" else None, None)
        if v not in r["allowed"]:
            raise ProtectionError("install_forbids", [f"install_forbids: {f} below the floor {r['minimum']}"])
        out[f] = v
    if out["privacy_mode"] == "encrypted" and not key:
        raise ProtectionError("encryption_key_missing", [
            "encryption_key_missing: no encryption key is available (set CC_ENCRYPTION_KEY or an org key service "
            "key); Encrypted would store withheld markers and lose content"])
    return out


def save(conn: Any, workspace: str, override: Dict[str, Optional[str]], actor: str) -> None:
    """Replace this workspace's three overrides (the caller audit-logs first and commits)."""
    store = None if override["content_storage"] is None else override["content_storage"] == "on"
    debug = None if override["debug_logs"] is None else override["debug_logs"] == "on"
    conn.execute("""INSERT INTO cc_privacy_settings (scope, mode, updated_by, store_content, debug_logs)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (scope) DO UPDATE SET mode = EXCLUDED.mode, store_content = EXCLUDED.store_content,
                      debug_logs = EXCLUDED.debug_logs, updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
                 (workspace, override["privacy_mode"] or "", (actor or "unknown")[:255], store, debug))


# ── proxy runtime: what an off flag narrows for a workspace (cached; keeps the last known on a read failure) ──

_source: Optional[Callable[[], Dict[str, Dict[str, bool]]]] = None
_cache: Optional[Dict[str, Dict[str, bool]]] = None
_at = 0.0
_lock = threading.Lock()


def set_settings_source(fn: Optional[Callable[[], Dict[str, Dict[str, bool]]]]) -> None:
    """Override where the overrides come from (tests); None = the privacy resolver's database connection."""
    global _source, _cache, _at, _refreshing, _state, _last_ok
    with _lock:
        _source, _cache, _at, _refreshing, _state, _last_ok = fn, None, 0.0, False, "reading", None


def read_flags(conn: Any) -> Dict[str, Dict[str, bool]]:
    out: Dict[str, Dict[str, bool]] = {}
    for scope, store, debug in conn.execute(
            "SELECT scope, store_content, debug_logs FROM cc_privacy_settings WHERE scope <> 'org'").fetchall():
        d = {k: bool(v) for k, v in (("store_content", store), ("debug_logs", debug)) if v is not None}
        if d:
            out[scope] = d
    return out


def _read() -> Dict[str, Dict[str, bool]]:
    if _source is not None:
        return _source()
    get_conn = getattr(pm.get_resolver(), "_get_conn", None)
    if get_conn is None:
        return {}
    with get_conn() as conn:
        conn.execute("SET LOCAL statement_timeout = %s" % _STATEMENT_TIMEOUT_MS)  # a slow read ends, never hangs
        try:
            return read_flags(conn)
        finally:
            conn.rollback()


_CLOSED = {"store_content": False, "debug_logs": False}
_refreshing = False
_state = "reading"  # reading (no successful read yet) | ok | failed (the last read failed)
_last_ok: Optional[float] = None
_STATEMENT_TIMEOUT_MS = 2000


def status() -> Dict[str, Any]:
    """For the proxy's /__cc_status: whether the overrides are known (`reading` and `failed` with no read yet mean
    the proxy runs fail closed: no content storage, no debug log) and the age of the last good read."""
    with _lock:
        age = None if _last_ok is None else round(time.monotonic() - _last_ok, 1)
        return {"state": _state, "last_ok_age_s": age}


def prime() -> None:
    """Start the first read in the background (proxy start): requests meanwhile run fail closed."""
    global _refreshing
    with _lock:
        if _refreshing or _cache is not None:
            return
        _refreshing = True
    threading.Thread(target=_refresh, name="cc-protection-prime", daemon=True).start()


def _refresh() -> None:
    """One read of the overrides, outside `_lock` (a slow database never holds a request). A failure keeps the
    last known; with none known yet the cache stays empty, which reads as fail closed."""
    global _cache, _at, _refreshing, _state, _last_ok
    try:
        fresh = _read()
        with _lock:
            _cache, _at, _state, _last_ok = fresh, time.monotonic(), "ok", time.monotonic()
    except Exception as e:
        logger.warning("protection overrides unreadable (%s): using the last known", type(e).__name__)
        with _lock:
            _at, _state = time.monotonic(), "failed"  # back off one TTL
    finally:
        with _lock:
            _refreshing = False


def workspace_limits(workspace: Optional[str]) -> Dict[str, bool]:
    """{"store_content": False} / {"debug_logs": False} for what the workspace turned off (narrow-only: an `on`
    override never turns anything on). Workspace None (unattributed): off when any workspace has it off.
    The first read is synchronous (fail CLOSED: both off when it fails); later refreshes run in a background thread
    and requests answer from the last known overrides meanwhile."""
    global _refreshing
    with _lock:
        first, stale = _cache is None, time.monotonic() - _at >= _TTL_S
        start = stale and not _refreshing
        if start:
            _refreshing = True
    if first and start:
        _refresh()
    elif start:
        threading.Thread(target=_refresh, name="cc-protection-refresh", daemon=True).start()
    with _lock:
        if _cache is None:
            return dict(_CLOSED)
        rows = list(_cache.values()) if workspace is None else [_cache.get(workspace) or {}]
    return {k: False for k in ("store_content", "debug_logs") if any(r.get(k) is False for r in rows)}
