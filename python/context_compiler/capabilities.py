"""The capabilities switchboard as the proxy, the embedded runtime, the framework helpers and the CLI use it. Carries
only: evaluation, validation, the id registry and the audit are Rust (`cc-policy::capabilities`, through `_core`).
See docs/capabilities.md.

    # capabilities.yaml (CC_CAPABILITIES_FILE), or the `capabilities:` key of CC_PROVIDERS_FILE
    preset: standard
    exclude: [provider:deepseek, gateway:a2a, ui:topology]

Zero config changes nothing. A section that fails validation leaves the previous good set in force; `audit()` says
why (codes only, never pattern text). Safety controls are not capabilities and cannot be named.

Plugins: a package declares its capabilities through the entry-point group `context_compiler.capabilities` (the entry
point is a manifest `dict`, or a callable returning one: `{"name", "version"?, "capabilities": [id | {id, title}]}`).
`discover_plugins()` registers them; a plugin that is excluded (`plugin:<name>`) is never imported."""
from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

from context_compiler import _core

#: The entry-point group plugins declare their capabilities in.
ENTRY_POINT_GROUP = "context_compiler.capabilities"
LEVELS = ("install", "org", "workspace")
#: The `ui:` ids that are parts of a page, not pages (the registry in cc-policy is the source; a test keeps them equal).
_PART_IDS = frozenset(f"ui:{n}" for n in ("incidents", "connect", "sources", "debug-setup", "tool-decisions",
                                           "attachments", "approvals", "compression-reach"))


def _j(text: Optional[str]) -> Optional[dict]:
    return None if text is None else json.loads(text)


def load(text: str, level: str = "install") -> dict:
    """Offer one level's section (JSON or YAML text; a `capabilities:` key is read too). The audit comes back; the
    previous set stays in force when it is refused."""
    return json.loads(_core.capabilities_load(level, text))


def load_file(path: str, level: str = "install") -> dict:
    """`load` from a file."""
    return json.loads(_core.capabilities_load_file(level, str(path)))


def set_levels(levels: dict) -> dict:
    """Offer all three levels at once: `{"install": {...}, "org": {...}, "workspace": {...}}`, each optional. This is
    how shared mode will feed org and workspace settings."""
    return json.loads(_core.capabilities_set_levels(json.dumps(levels)))


def clear(level: str = "install") -> None:
    _core.capabilities_clear(level)


def reset() -> None:
    """Zero config, no plugins (tests)."""
    _core.capabilities_reset()


def audit() -> Optional[dict]:
    """The audit of the last offer (`{"ok", "levels", "issues": [{"code", "level", "list", "index"}]}`), or None."""
    a = _j(_core.capabilities_audit())
    off = excluded_new()
    if off:
        a = dict(a) if a is not None else {"ok": True, "levels": [], "issues": []}
        a["excluded"] = [e["id"] for e in off]
    return a


def evaluate(levels: dict, ids: Iterable[str]) -> dict:
    """Stateless: `{"ok", "audit", "decisions": {id: {"enabled", "level", "rule", "pattern"?}}}` (conformance)."""
    return json.loads(_core.capabilities_evaluate(json.dumps(levels), json.dumps(list(ids))))


def check(capability_id: str) -> Optional[dict]:
    """None when the capability is on; else `{"code", "capability", "level", "rule"}`."""
    return _j(_core.capabilities_check(str(capability_id)))


def check_provider(target: str) -> Optional[dict]:
    """The refusal for a call to `target` (a URL or host): `provider_excluded`, or None."""
    return _j(_core.capabilities_check_provider(str(target or "")))


def check_framework(integration: str) -> Optional[dict]:
    """The refusal for attaching framework helper `integration` (`langchain`, `strands`, ...), or None."""
    return _j(_core.capabilities_check_framework(str(integration)))


def check_gateway(name: str) -> Optional[dict]:
    """The refusal for gateway `name` (`mcp`, `a2a`, `portkey`, `litellm`; its protocol too), or None."""
    return _j(_core.capabilities_check_gateway(str(name)))


def check_ui(page: str) -> Optional[dict]:
    """The refusal for dashboard page `page` (the first path segment of its route), or None."""
    return _j(_core.capabilities_check_ui(str(page)))


#: Merged dashboard pages (page-consolidation plan): first path segment -> {tab: ids that own the tab}, in tab order. A tab is
#: refused when ANY of its ids is excluded (the same rule as the SPA's ds/pageTabs.js); a hub root is refused only when EVERY
#: tab is. The old per-page `ui:` ids keep working on the new tab URLs. `dashboard/src/ds/hubTabs.js` is the other copy;
#: python/tests/test_hub_capabilities.py keeps the two equal. Routing plumbing only: each decision is `check()` in the core.
HUB_TABS = {
    "incidents": {"open": ("ui:incidents",), "feed": ("feature:anomaly-detector", "ui:anomalies"),
                  "agent": ("feature:anomaly-detector", "ui:rogue")},
    "debug": {"held": ("ui:debug",), "setup": ("ui:debug-setup",), "step": ("ui:debugger",)},
    "guard": {"guard": ("ui:guard",), "security": ("ui:security",), "alerts": ("ui:alerts",),
              "tools": ("ui:tool-decisions",), "attachments": ("ui:attachments",), "approvals": ("ui:approvals",)},
    "settings/audit": {"changes": ("ui:changes",), "compliance": ("ui:compliance",), "admin": ()},
    "#overview": {"today": (), "suggestions": ("ui:insights",)},
    "connect": {"applications": ("ui:connect",), "connect": ("ui:connect",), "sources": ("ui:sources",), "routing": ("ui:connect",),
                "playground": ("ui:playground",)},
    "settings": {"general": (), "privacy": (), "configuration": (), "telemetry": (), "dictionary": ("ui:dictionary",)},
    "runs": {"list": ("ui:runs",), "heatmap": ("ui:runs",), "topology": ("ui:topology",), "lineage": ("ui:lineage",),
             "traces": ("ui:runs", "ui:traces"), "explore": ("ui:runs",), "compare": ("ui:runs",)},
    "cost": {"savings": ("ui:compression",), "limits": ("ui:budget",), "agents": ("ui:analytics",), "models": ("ui:analytics",),
             "combined": ("ui:finsecops",)},
    "quality": {"dashboard": ("ui:evaluation",), "results": ("ui:evaluation",), "checks": ("ui:quality",), "reliability": ("ui:reliability",)},
    "offline-eval": {"overview": ("ui:evaluation",), "probes": ("ui:evaluation",), "datasets": ("ui:datasets",), "review": ("ui:datasets",),
                     "setups": ("ui:ab-tests",), "runs": ("ui:ab-compare",)},
}
#: Old first segments that now redirect to a tab (ds/routeAliases.js): segment -> (hub, tab).
HUB_OLD_SEGMENTS = {"anomalies": ("incidents", "feed"), "rogue": ("incidents", "agent"), "debugger": ("debug", "step"),
                    "evaluation": ("quality", "results"), "reliability": ("quality", "reliability"),
                    "ab-tests": ("offline-eval", "setups"), "ab-compare": ("offline-eval", "runs"), "datasets": ("offline-eval", "datasets"),
                    "security": ("guard", "security"), "alerts": ("guard", "alerts"), "tool-decisions": ("guard", "tools"),
                    "attachments": ("guard", "attachments"),
                    "changes": ("settings/audit", "changes"), "compliance": ("settings/audit", "compliance"),
                    "approvals": ("guard", "approvals"), "playground": ("connect", "playground"), "dictionary": ("settings", "dictionary"),
                    "topology": ("runs", "topology"), "lineage": ("runs", "lineage"),
                    "insights": ("#overview", "suggestions"), "compression": ("cost", "savings"), "budget": ("cost", "limits"),
                    "analytics": ("cost", "agents"), "finsecops": ("cost", "combined")}


#: Tabs that moved to another hub: (old hub, tab, new hub). The old URL redirects in the SPA and decides the same ids meanwhile
#: (dashboard/src/ds/hubTabs.js HUB_MOVED_TABS is the other copy).
HUB_MOVED_TABS = (("quality", "overview", "offline-eval"), ("quality", "probes", "offline-eval"), ("quality", "datasets", "offline-eval"),
                  ("quality", "review", "offline-eval"), ("quality", "setups", "offline-eval"), ("quality", "runs", "offline-eval"))


def _tab_refusal(ids: Iterable[str]) -> Optional[dict]:
    for i in ids:
        r = check(i)
        if r is not None:
            return r
    return None


def ui_path_refusal(parts: list) -> Optional[dict]:
    """The refusal for a dashboard page path (segments after any /w/<ws> prefix), or None. Merged pages are decided per
    tab (a sub-path that names no tab belongs to the first tab: an incident id, `review`); everything else by the first
    segment, as before."""
    if not parts:
        return None
    seg = parts[0]
    old = HUB_OLD_SEGMENTS.get(seg)
    if old is not None and len(parts) == 1:
        return _tab_refusal(HUB_TABS[old[0]][old[1]])
    # a key may be `settings/audit`; the longest matching key wins (`settings` is a hub too)
    key = next((k for k in sorted(HUB_TABS, key=lambda k: -len(k.split("/"))) if parts[:len(k.split("/"))] == k.split("/")), None)
    if key is None:
        return _tab_refusal(HUB_TABS[old[0]][old[1]]) if old is not None else check_ui(seg)
    tabs = HUB_TABS[key]
    depth = len(key.split("/"))
    sub = parts[depth] if len(parts) > depth else ""
    if sub in tabs:
        return _tab_refusal(tabs[sub])
    moved = next((m for m in HUB_MOVED_TABS if m[0] == key and m[1] == sub), None)
    if moved is not None:
        return _tab_refusal(HUB_TABS[moved[2]][sub])
    if sub == "":
        refusals = [_tab_refusal(ids) for ids in tabs.values()]
        return refusals[0] if all(r is not None for r in refusals) else None
    return _tab_refusal(next(iter(tabs.values())))


def check_feature(name: str) -> Optional[dict]:
    """The refusal for optional feature `name` (`stale-truncate`, `cache-guard`, `quality-monitor`, ...), or None."""
    return check(f"feature:{name}")


def check_part(name: str) -> Optional[dict]:
    """The refusal for dashboard part `name` (`connect`, `sources`, `tool-decisions`, ...; pages share the `ui:` ids), or None."""
    return check(f"ui:{name}")


def excluded_new() -> list:
    """The ids of the optional features and dashboard parts that are switched off, with the deciding level (for the
    audit and the dashboard): `[{"id", "level", "rule"}]`, empty at zero config."""
    return [{"id": r["id"], "level": r["level"], "rule": r["rule"]} for r in list_all()
            if not r["enabled"] and (r["kind"] == "feature" or r["id"] in _PART_IDS)]


def effective() -> dict:
    """What the dashboard needs: every id that is off, `{"excluded": [{"id", "level", "rule", "kind"}]}`."""
    return {"excluded": [{"id": r["id"], "kind": r["kind"], "level": r["level"], "rule": r["rule"]}
                         for r in list_all() if not r["enabled"]]}


def check_connector(kind: str) -> Optional[dict]:
    """The refusal for connector `kind`, or None."""
    return _j(_core.capabilities_check_connector(str(kind)))


def list_all() -> list:
    """Every id with its state and deciding level: rows of `{"id", "kind", "tier", "enabled", "level", "rule", "pattern"?,
    "enforced", "enforced_at", "source", "title"}`."""
    return json.loads(_core.capabilities_list())["capabilities"]


def explain(capability_id: str) -> dict:
    """The decision for one id: `{"id", "known", "enabled", "level", "rule", "pattern"?, "why", "entry"?}`."""
    return json.loads(_core.capabilities_explain(str(capability_id)))


def message(refusal: dict) -> str:
    """One content-free sentence for a refusal (ids and level names only)."""
    how = {"plugin": "its plugin is excluded"}.get(refusal.get("rule", ""), f"{refusal.get('rule')} rule")
    return f"{refusal['capability']} is excluded at the {refusal['level']} level ({how})"


def refused(refusal: dict, status: int = 400) -> Any:
    """The `embedded.Refused` for a capability refusal (code `provider_excluded` or `capability_excluded`), naming the
    capability and the deciding level in its message and attributes."""
    from context_compiler.embedded import Refused
    r = Refused(refusal["code"], status, component="capabilities")
    text = message(refusal)
    r.body = {"type": "error", "error": {"type": "invalid_request_error", "code": refusal["code"],
                                         "message": f"AgentQila refused this call ({refusal['code']}): {text}"}}
    r.args = (f"{refusal['code']}: {text}",)
    r.capability, r.level, r.rule = refusal["capability"], refusal["level"], refusal.get("rule")
    return r


def require_framework(integration: str) -> None:
    """Raises `Refused` (`capability_excluded`) when the framework helper is switched off; called at attach."""
    r = check_framework(integration)
    if r is not None:
        raise refused(r)


# ---- plugins ----

def register_plugin(manifest: dict) -> dict:
    """Register one plugin manifest (data only). The audit comes back; a manifest naming a control, a verdict, a
    provider or an id that is already taken is refused whole."""
    return json.loads(_core.capabilities_register_plugin(json.dumps(manifest)))


def _manifest_of(obj: Any) -> Optional[dict]:
    if callable(obj):
        obj = obj()
    return obj if isinstance(obj, dict) else None


def discover_plugins(entry_points: Optional[Iterable[Any]] = None,
                     loader: Optional[Callable[[Any], Any]] = None) -> list:
    """Find and register the plugins of the entry-point group `context_compiler.capabilities`. Returns one row per
    plugin: `{"name", "status": "registered" | "excluded" | "refused" | "failed", "issues"?}`.

    The entry-point name is the plugin's name and must equal the manifest's. An excluded plugin (`plugin:<name>`) is
    never imported. A plugin cannot register a safety control or change a verdict: the manifest has no field for it."""
    if entry_points is None:
        from importlib import metadata
        try:
            entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)
        except TypeError:  # Python < 3.10 selects differently
            entry_points = metadata.entry_points().get(ENTRY_POINT_GROUP, [])
    out = []
    for ep in entry_points:
        name = str(getattr(ep, "name", ""))
        if check(f"plugin:{name}") is not None:
            out.append({"name": name, "status": "excluded"})
            continue
        try:
            manifest = _manifest_of(loader(ep) if loader is not None else ep.load())
        except Exception:  # noqa: BLE001 - a plugin that cannot load is skipped, never fatal
            out.append({"name": name, "status": "failed"})
            continue
        if manifest is None or manifest.get("name") != name:
            out.append({"name": name, "status": "refused", "issues": [{"code": "bad_shape"}]})
            continue
        a = register_plugin(manifest)
        out.append({"name": name, "status": "registered" if a.get("ok") else "refused", **({} if a.get("ok") else {"issues": a.get("issues", [])})})
    return out
