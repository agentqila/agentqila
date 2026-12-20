"""GET /api/version: the dashboard server's version, the proxy's (from its /__cc_status), and every mismatch
between them and the native core. Registered by dashboard/server.py with one call (register_routes)."""
from __future__ import annotations

from typing import Any, Callable, Optional

from context_compiler import versioning

_FIELDS = ("version", "python_version", "core", "commit")


def version_block(raw: Any) -> Optional[dict]:
    """The proxy's /__cc_status `version` reduced to known fields (strings of at most 64 characters, `match` a
    bool); None when absent or malformed."""
    if not isinstance(raw, dict):
        return None
    out = {k: str(raw[k])[:64] for k in _FIELDS if isinstance(raw.get(k), str)}
    if "version" not in out:
        return None
    out["match"] = raw.get("match") is True
    return out


def mismatches(server: dict, proxy: Optional[dict], proxy_reachable: bool = False) -> list:
    """Plain-language problems, [] when every part is one version. A reachable proxy with no version block is one
    older than the version surfaces; an unreachable proxy is not a mismatch."""
    out = []
    if proxy is None and proxy_reachable:
        out.append(f"proxy reports no version (older than {server['version']}): restart it")
    if not server.get("match"):
        out.append(f"dashboard server {server['version']} runs native core {server['core']}: rebuild the core")
    if proxy is not None:
        if not proxy.get("match"):
            out.append(f"proxy {proxy['version']} runs native core {proxy.get('core', 'unknown')}: rebuild the core")
        if proxy["version"] != server["version"]:
            out.append(f"proxy {proxy['version']} and dashboard {server['version']} differ: restart the older one")
    return out


def payload(proxy_status: dict) -> dict:
    server = versioning.info()
    proxy = proxy_status.get("version") if isinstance(proxy_status, dict) else None
    reachable = bool(isinstance(proxy_status, dict) and proxy_status.get("reachable"))
    return {"api": versioning.API_VERSION, "server": server, "proxy": proxy, "proxy_reachable": reachable,
            "mismatches": mismatches(server, proxy, reachable)}


def register_routes(app: Any, proxy_status: Callable[[], dict]) -> None:
    @app.get("/api/version")
    def get_version():
        return payload(proxy_status())
