"""Admin-editable instance settings: a stored value per setting (`cc_instance_settings`), the Rust registry that says
what is editable and valid (`_core.instance_setting_*`), and the process snapshot the consumers read through
`effective(name)`. Resolution is environment variable set > stored UI value > default; all of it is Rust, this
module only stores and looks up. A setting the registry marks `secret` (the incident notification URL) is stored
encrypted with the installation key (`CC_ENCRYPTION_KEY`, `_core.instance_setting_seal` / `_open`); a plaintext value
written before that reads as is and is encrypted on its next save. The registry holds no other secret, path or address."""
from __future__ import annotations

import os
import threading
from typing import Any, Mapping, Optional

from context_compiler import _core

TABLE_SQL = """CREATE TABLE IF NOT EXISTS cc_instance_settings (
    name       TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT NOT NULL DEFAULT 'system'
)"""

#: Settings with their own page: the generic editor never changes them (debug mode holds live requests: typed confirmation, auto-off, audit).
MANAGED_ELSEWHERE = {"CC_PROXY_DEBUG": "/debug/setup"}

_lock = threading.Lock()
_stored: dict = {}   # name -> stored UI value, as of the last load or save
_started: dict = {}  # name -> effective value when this process started (what a restart setting is running with)


def defs() -> dict:
    """name -> definition dict from the Rust registry."""
    return {d["name"]: d for d in _core.instance_setting_defs()}


def names() -> frozenset:
    return frozenset(defs())


def display_value(name: str, value: Any) -> Any:
    """The value as the UI and the audit log may show it: a secret URL is cut to scheme and host by the Rust core."""
    return _core.instance_setting_display(name, value) if isinstance(value, str) else value


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(TABLE_SQL)


def _enc_key() -> Optional[str]:
    """The installation key (CC_ENCRYPTION_KEY, 64 hex chars) or None. Never logged."""
    return os.environ.get("CC_ENCRYPTION_KEY", "").strip() or None


def load_rows(conn: Any) -> dict:
    """name -> {value, updated_at, updated_by} for the stored rows (secrets decrypted by the Rust core); unknown names
    are ignored. A ciphertext that cannot be opened (no key, wrong key) is left out: the setting reads as unset."""
    known = names()
    out = {}
    for name, value, at, by in conn.execute("SELECT name, value, updated_at, updated_by FROM cc_instance_settings").fetchall():
        if name not in known:
            continue
        try:
            value, _legacy = _core.instance_setting_open(name, value, _enc_key())
        except ValueError:
            continue
        out[name] = {"value": value, "updated_at": at, "updated_by": by}
    return out


def load_all(conn: Any) -> dict:
    return {n: r["value"] for n, r in load_rows(conn).items()}


def set_snapshot(stored: Mapping[str, str]) -> None:
    with _lock:
        _stored.clear()
        _stored.update(stored)


def refresh(conn: Any) -> None:
    set_snapshot(load_all(conn))


def start(stored: Mapping[str, str], env: Mapping[str, str] = os.environ) -> None:
    """Called once at process start: load the stored values and remember what each setting runs with."""
    set_snapshot(stored)
    with _lock:
        _started.clear()
        _started.update({n: _resolve(n, env, _stored)["value"] for n in defs()})


def started() -> dict:
    with _lock:
        return dict(_started)


def _resolve(name: str, env: Mapping[str, str], stored: Mapping[str, str]) -> dict:
    return _core.instance_setting_resolve(name, env.get(name), stored.get(name))


def effective(name: str, env: Optional[Mapping[str, str]] = None) -> str:
    """The value a consumer uses now: environment variable if set, else the stored value, else the default."""
    with _lock:
        stored = dict(_stored)
    return _resolve(name, os.environ if env is None else env, stored)["value"]


def flag_on(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    return effective(name, env).strip().lower() in ("1", "true", "yes", "on")


def overlay_env(env: Mapping[str, str]) -> dict:
    """A copy of `env` with every registry setting resolved (for code that takes an env mapping)."""
    out = dict(env)
    for n in defs():
        out[n] = effective(n, env)
    return out


def save(conn: Any, name: str, value: Any, actor: str) -> dict:
    """Validate through the registry and upsert. Raises ValueError(reason); the caller commits and calls refresh()."""
    ok, res = _core.instance_setting_validate(name, value if isinstance(value, str) else str(value))
    if not ok:
        raise ValueError(res)
    stored = _core.instance_setting_seal(name, res, _enc_key())  # ValueError("encryption_key_missing") for a secret without a key
    conn.execute("INSERT INTO cc_instance_settings (name, value, updated_at, updated_by) VALUES (%s, %s, NOW(), %s) "
                 "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                 (name, stored, (actor or "unknown")[:255]))
    return {"name": name, "value": res}


def clear(conn: Any, name: str, actor: str) -> dict:
    """Remove the stored value (a no-op when none). The caller commits and calls refresh()."""
    if name not in names():
        raise ValueError("not_editable")
    conn.execute("DELETE FROM cc_instance_settings WHERE name = %s", (name,))
    return {"name": name, "cleared": True}


def story(items: list) -> dict:
    """The Rust settings story with each `setting:` ref's matching view item attached under "setting"."""
    import json
    by_name = {i["name"]: i for i in items}
    out = json.loads(_core.settings_story_json())
    for ch in out["chapters"]:
        for it in ch["items"]:
            if it["ref"].startswith("setting:") and it["ref"][8:] in by_name:
                it["setting"] = by_name[it["ref"][8:]]
    return out


def view(conn: Optional[Any], env: Mapping[str, str], started_values: Mapping[str, str]) -> dict:
    """{"items": [...]} one entry per editable setting, in registry order. `conn` None (no database): env and defaults only."""
    rows = load_rows(conn) if conn is not None else {}
    items = []
    for d in _core.instance_setting_defs():
        n = d["name"]
        row = rows.get(n)
        r = _resolve(n, env, {n: row["value"]} if row else {})
        at = row["updated_at"] if row else None
        items.append({
            "name": n, "label": d["label"], "kind": d["kind"], "options": d["options"], "min": d["min"], "max": d["max"],
            "default": d["default"], "value": display_value(n, r["value"]), "secret": d["secret"],
            "has_value": bool(r["value"]), "env_role": d["env_role"], "source": r["source"], "locked": r["locked"],
            "editable": n not in MANAGED_ELSEWHERE, "managed_at": MANAGED_ELSEWHERE.get(n),
            "applies": d["applies"],
            "pending_restart": d["applies"] == "restart" and r["value"] != started_values.get(n, r["value"]),
            "updated_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "updated_by": row["updated_by"] if row else None,
        })
    return {"items": items}


def presets_view(items: list, env: Mapping[str, str]) -> dict:
    """{"presets": [...]} the Rust preset table for a dropdown: each with what applying it would change here (`changes`, from the
    effective values in `items` and the installation environment) and `refusal`, the reason it cannot run on a loopback-only
    install (None otherwise). The embedded database is not asked: this dashboard already runs on its database."""
    from urllib.parse import urlparse
    effective = [(i["name"], str(i["value"])) for i in items if i.get("name") and i.get("value") not in (None, "") and not i.get("secret")]
    effective += [(n, str(env[n])) for n in ("CC_GOVERNANCE_MODE", "CC_EGRESS_STRICT") if str(env.get(n) or "").strip()]
    host = (urlparse(str(env.get("CC_DASHBOARD_PUBLIC_URL") or "")).hostname or "").lower()
    loopback = host in ("", "localhost", "127.0.0.1", "::1")
    out = []
    for p in _core.onboarding_presets():
        out.append({**p, "changes": _core.onboarding_preset_diff(p["id"], effective),
                    "refusal": _core.onboarding_preset_guard(p["id"], loopback, False)})
    return {"presets": out}
