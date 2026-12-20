"""OpenTelemetry export settings (spec Phase C "Configuration").

Precedence: the standard OTEL_EXPORTER_OTLP_* / OTEL_SERVICE_NAME / OTEL_SDK_DISABLED variables, then the "otel"
section of cc.config.json, then (only when that section is missing) the legacy CC_OTEL_* variables, each use logged
as deprecated. `headers` may hold backend API keys: never logged, never in repr, never returned (headers_set only).
"""
from __future__ import annotations

import logging
import os
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from context_compiler.telemetry_catalog import catalog

logger = logging.getLogger("context_compiler.otel")

LEVELS = tuple(catalog()["levels"])
DEFAULT_ENDPOINT = "http://localhost:4318"
DEFAULT_SERVICE_NAME = "context-compiler"
PROTOCOLS = ("http/protobuf", "grpc")
_SIGNAL_ENV = {"traces": "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "metrics": "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
               "logs": "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"}
_PATHS = {"traces": "/v1/traces", "metrics": "/v1/metrics", "logs": "/v1/logs"}
PROXY_STATUS_KEYS = ("enabled", "available", "reason", "level", "pseudonyms", "traces", "metrics", "logs",
                     "dropped_fields", "record_failed", "profiles_loaded", "profiles", "profile_failures",
                     "profile_last_error")


@dataclass
class OtelSettings:
    enabled: bool = False
    endpoint: str = DEFAULT_ENDPOINT
    protocol: str = "http/protobuf"
    headers: dict = field(default_factory=dict, repr=False)
    level: str = "info"
    service_name: str = DEFAULT_SERVICE_NAME
    environment: str = ""
    deprecated: list = field(default_factory=list)  # legacy CC_OTEL_* variables that were used
    warnings: list = field(default_factory=list)


def _parse_headers(text: str) -> dict:
    out = {}
    for part in text.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = urllib.parse.unquote(k).strip(), urllib.parse.unquote(v).strip()
            if k:
                out[k] = v
    return out


def _legacy(s: OtelSettings, env: Mapping[str, str]) -> None:
    v = env.get("CC_OTEL_ENABLED")
    if v is not None:
        s.enabled = v.strip().lower() == "true"
        s.deprecated.append("CC_OTEL_ENABLED")
    v = (env.get("CC_OTEL_PROTOCOL") or "").strip().lower()
    if v:
        s.protocol = "grpc" if v == "grpc" else "http/protobuf"
        s.deprecated.append("CC_OTEL_PROTOCOL")
    v = (env.get("CC_OTEL_ENDPOINT") or "").strip()
    if v:
        s.endpoint = v if "://" in v else "http://" + v
        s.deprecated.append("CC_OTEL_ENDPOINT")
        if env.get("CC_OTEL_ENABLED") is None:  # as before: the endpoint alone turned the interceptor's export on
            s.enabled = True
    elif s.protocol == "grpc":
        s.endpoint = "http://localhost:4317"
    v = (env.get("CC_OTEL_SERVICE_NAME") or "").strip()
    if v:
        s.service_name = v
        s.deprecated.append("CC_OTEL_SERVICE_NAME")


def _valid_service_name(name: str) -> bool:
    """Whether the export guard (Rust, the catalog's `slug` kind) lets service.name through: otherwise the resource
    would carry no service.name at all."""
    try:
        from context_compiler.telemetry_guard import ExportGuard
        return "service.name" in ExportGuard("error", None).filter("resource", {"service.name": name})
    except Exception:
        return True  # no binding: nothing is exported anyway


def load_settings(cfg: Any, env: Optional[Mapping[str, str]], log: bool = True) -> OtelSettings:
    """Effective settings. log=False skips logging warnings and deprecations (the dashboard reads these per request
    and returns them instead; the proxy logs them once at start)."""
    env = env or {}
    s = OtelSettings()
    if isinstance(cfg, dict):
        if isinstance(cfg.get("enabled"), bool):
            s.enabled = cfg["enabled"]
        if isinstance(cfg.get("endpoint"), str) and cfg["endpoint"].strip():
            s.endpoint = cfg["endpoint"].strip()
        if cfg.get("protocol") in PROTOCOLS:
            s.protocol = cfg["protocol"]
        elif cfg.get("protocol") is not None:
            s.warnings.append("unknown otel.protocol; using http/protobuf")
        if isinstance(cfg.get("headers"), dict):
            s.headers = {str(k): str(v) for k, v in cfg["headers"].items()}
        if isinstance(cfg.get("level"), str):
            s.level = cfg["level"]
        if isinstance(cfg.get("service_name"), str) and cfg["service_name"].strip():
            s.service_name = cfg["service_name"].strip()
        if isinstance(cfg.get("environment"), str):
            s.environment = cfg["environment"].strip()
    else:
        _legacy(s, env)
    v = (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if v:
        s.endpoint = v
    v = (env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "").strip()
    if v in PROTOCOLS:
        s.protocol = v
    v = env.get("OTEL_EXPORTER_OTLP_HEADERS")
    if v:
        s.headers = _parse_headers(v)
    v = (env.get("OTEL_SERVICE_NAME") or "").strip()
    if v:
        s.service_name = v
    if (env.get("OTEL_SDK_DISABLED") or "").strip().lower() == "true":
        s.enabled = False
    if s.level not in LEVELS:
        s.warnings.append("unknown otel.level; using info")
        s.level = "info"
    if s.service_name != DEFAULT_SERVICE_NAME and not _valid_service_name(s.service_name):
        s.warnings.append("otel.service_name is not a slug ([a-z0-9][a-z0-9._-]{0,63}); using context-compiler")
        s.service_name = DEFAULT_SERVICE_NAME
    if not log:
        return s
    for w in s.warnings:
        logger.warning("otel config: %s", w)
    for name in s.deprecated:
        logger.warning("%s is deprecated (one release): use the \"otel\" section of cc.config.json or the standard "
                       "OTEL_* variables", name)
    return s


def signal_endpoint(s: OtelSettings, signal: str, env: Optional[Mapping[str, str]]) -> str:
    own = ((env or {}).get(_SIGNAL_ENV[signal]) or "").strip()
    if own:
        return own
    if s.protocol == "grpc":
        return s.endpoint
    return s.endpoint.rstrip("/") + _PATHS[signal]


def safe_endpoint(url: str) -> str:
    """scheme://host[:port]/path only: no user info, query or fragment."""
    try:
        p = urllib.parse.urlsplit(url)
        if not p.scheme or not p.hostname:
            return ""
        port = f":{p.port}" if p.port else ""
        return f"{p.scheme}://{p.hostname}{port}{p.path}"
    except Exception:
        return ""


def endpoint_origin(url: str) -> str:
    """scheme://host[:port] only, for logs: no user info, path, query or fragment (some vendors put tokens in
    paths)."""
    try:
        p = urllib.parse.urlsplit(url)
        if not p.scheme or not p.hostname:
            return ""
        port = f":{p.port}" if p.port else ""
        return f"{p.scheme}://{p.hostname}{port}"
    except Exception:
        return ""


def sdk_available() -> tuple:
    try:
        import opentelemetry.sdk  # noqa: F401
    except ImportError:
        return False, "opentelemetry-sdk not installed (pip install agentqila[otel])"
    return True, ""


def proxy_otel_block(status: Any) -> Optional[dict]:
    """The proxy's /__cc_status `otel` block, whitelisted (availability, level, counts; never headers)."""
    o = status.get("otel") if isinstance(status, dict) else None
    return {k: o[k] for k in PROXY_STATUS_KEYS if k in o} if isinstance(o, dict) else None


def api_payload(cfg: Any, env: Optional[Mapping[str, str]] = None, proxy: Optional[dict] = None) -> dict:
    """GET /api/config/otel: effective settings (no header values) and the proxy's export counts. `cfg` is the
    cc.config.json "otel" section (None: no section, so the legacy CC_OTEL_* variables apply); `proxy` is the
    dashboard's reduced /__cc_status ({"reachable": ..., "otel": ...}). No I/O here: the dashboard reads both."""
    s = load_settings(cfg, os.environ if env is None else env, log=False)
    available, reason = sdk_available()
    return {"enabled": s.enabled, "available": available, "reason": reason, "level": s.level, "protocol": s.protocol,
            "endpoint": safe_endpoint(s.endpoint), "service_name": s.service_name, "environment": s.environment,
            "headers_set": bool(s.headers), "deprecated": list(s.deprecated), "warnings": list(s.warnings),
            "proxy": proxy if proxy is not None else {"reachable": False}}
