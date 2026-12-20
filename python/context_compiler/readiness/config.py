"""Readiness settings (task readiness B9), thin over the Rust resolution (`_core.readiness_resolve_mode`,
crates/cc-rules/src/readiness.rs).

- Install: `cc.config.json` `"readiness": {"mode", "minimum_mode"}`. Without that key the install mode is the
  ask-first mode read as an alias (`shadow` = Warn async, `block` = Review), so the live config keeps working with no
  edit; the startup line names the alias. The minimum is install-only (whoever can edit cc.config.json: the admin).
- Workspace: an override `{"mode": ...}` stored in `cc_readiness_settings`, refused below the minimum.
- Profile (agent / project / client): may only tighten (resolution input; not stored yet).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

MODES = ("off", "local", "warn", "review")
#: canonical mode -> the prompt_scoring.ask_first value the proxy's existing paths key on
LEGACY = {"off": "off", "local": "local", "warn": "shadow", "review": "block"}
OVERRIDE_FIELDS = ("mode",)


def _core_resolve(payload: dict) -> dict:
    from context_compiler._core import readiness_resolve_mode
    return json.loads(readiness_resolve_mode(json.dumps(payload)))


def canonical(name) -> Optional[tuple]:
    """(mode, alias or None), or None for an unknown name. Rust decides (via the resolver)."""
    if not isinstance(name, str):
        return None
    r = _core_resolve({"minimum": "off", "install": name})
    if "error" in r:
        return None
    return r["mode"], (name.strip().lower() if r["install_alias"] else None)


@dataclass
class ReadinessConfig:
    mode: str = "off"
    minimum: str = "off"
    #: the alias the install mode was written as (`shadow` / `block`), else None
    alias: Optional[str] = None
    #: True when cc.config.json has a `readiness` key; False: the mode follows prompt_scoring.ask_first
    explicit: bool = True
    errors: list = field(default_factory=list)

    @classmethod
    def load(cls, path, prompt_cfg=None) -> "ReadinessConfig":
        try:
            top = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            top = {}
        raw = top.get("readiness") if isinstance(top, dict) else None
        errors = []
        if isinstance(raw, dict):
            m = canonical(raw.get("mode", "off"))
            if m is None:
                errors.append(f"readiness.mode {raw.get('mode')!r} is not one of {MODES}; using off")
                m = ("off", None)
            mn = canonical(raw.get("minimum_mode", "off"))
            if mn is None:
                errors.append(f"readiness.minimum_mode {raw.get('minimum_mode')!r} is not one of {MODES}; using off")
                mn = ("off", None)
            return cls(m[0], mn[0], m[1], True, errors)
        m = canonical(getattr(prompt_cfg, "ask_first", "off") or "off") or ("off", None)
        return cls(m[0], "off", m[1], False, errors)

    def startup_note(self) -> str:
        src = f"'{self.alias}' (alias of {self.mode})" if self.alias else self.mode
        where = "readiness.mode" if self.explicit else "prompt_scoring.ask_first"
        return f"Readiness mode: {src} from {where}; minimum {self.minimum}"


_INSTALL: Optional[ReadinessConfig] = None


def install_config() -> ReadinessConfig:
    """The install's config from the repository's cc.config.json (read once)."""
    global _INSTALL
    if _INSTALL is None:
        from context_compiler.prompt_scoring.config import PromptScoringConfig
        path = Path(__file__).resolve().parents[3] / "cc.config.json"
        _INSTALL = ReadinessConfig.load(path, PromptScoringConfig.load(path))
    return _INSTALL


def resolve(install: str, minimum: str, workspace: Optional[str] = None, profile: Optional[str] = None) -> dict:
    """{"mode", "scope", "clamped", "install_alias"} (Rust). Raises ValueError for an unknown mode."""
    r = _core_resolve({"minimum": minimum, "install": install, "workspace": workspace, "profile": profile})
    if "error" in r:
        raise ValueError(r["error"])
    return r


def validate_override(override, minimum: str) -> list:
    """Errors of a workspace override (empty = valid). Below the minimum is refused, not silently clamped."""
    if not isinstance(override, dict):
        return ["send a JSON object of settings"]
    errs = [f"unknown field: {k}" for k in override if k not in OVERRIDE_FIELDS]
    if errs or "mode" not in override:
        return errs
    m = canonical(override["mode"])
    if m is None:
        return [f"mode: unknown readiness mode {override['mode']!r}; one of {MODES}"]
    if MODES.index(m[0]) < MODES.index(canonical(minimum)[0]):
        return [f"install_forbids: mode below the minimum {minimum}"]
    return []


# ---- the workspace override store (cc_readiness_settings) -----------------------------------------------------------

def load_override(conn, workspace_id: str) -> dict:
    row = conn.execute("SELECT settings FROM cc_readiness_settings WHERE workspace_id = %s",
                       (workspace_id,)).fetchone()
    return dict(row[0]) if row and isinstance(row[0], dict) else {}


def settings_view(conn, workspace_id: str, cfg: Optional[ReadinessConfig] = None) -> dict:
    """GET /api/settings/readiness: install values (minimum shown locked), this workspace's override, the effective
    mode and the scope that set it."""
    cfg = cfg or install_config()
    ov = load_override(conn, workspace_id)
    eff = resolve(cfg.mode, cfg.minimum, workspace=ov.get("mode"))
    row = conn.execute("SELECT updated_at, updated_by FROM cc_readiness_settings WHERE workspace_id = %s",
                       (workspace_id,)).fetchone()
    return {"workspace_id": workspace_id, "install": {"mode": cfg.mode, "minimum": cfg.minimum, "alias": cfg.alias},
            "override": ov, "effective": eff, "modes": list(MODES),
            "updated_at": row[0].isoformat() if row else None, "updated_by": row[1] if row else None}


def save_override(conn, workspace_id: str, override: dict, actor: str, cfg: Optional[ReadinessConfig] = None) -> dict:
    cfg = cfg or install_config()
    errs = validate_override(override, cfg.minimum)
    if errs:
        return {"ok": False, "errors": errs}
    if "mode" in override:
        override = {"mode": canonical(override["mode"])[0]}  # stored canonical, never as an alias
    conn.execute("""INSERT INTO cc_readiness_settings (workspace_id, settings, updated_at, updated_by)
                    VALUES (%s, %s::jsonb, NOW(), %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = NOW(),
                    updated_by = EXCLUDED.updated_by""", (workspace_id, json.dumps(override), actor[:255]))
    return {"ok": True}
