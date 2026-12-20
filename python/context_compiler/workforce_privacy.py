"""Install-wide works-council profile: prevent recording rather than relabel identities.

This is a local relay profile, not an anonymity or legal-compliance certification.
Apply before initializing any recorder or opening a database.
"""
from __future__ import annotations

import ipaddress
import logging
from typing import MutableMapping

PROFILE_ENV = "CC_WORKFORCE_PROFILE"
PROFILE = "works_council"
LOCKED = {
    "CC_PROXY_NO_DB": "1", "CC_PROXY_STORE_CONTENT": "0", "CC_PROXY_DEBUG_LOG": "0",
    "CC_PROXY_TRACE": "0", "CC_PROXY_OTEL": "0", "CC_OTEL_ENABLED": "0",
    "CC_PROXY_CHECKPOINT": "0", "CC_PROXY_TOOL_DECISIONS": "0",
    "CC_PROXY_CAPTURE_DECISIONS": "0", "CC_WORKFLOW_CAPTURE": "off",
    "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_DEBUG": "0",
    "CC_PRIVACY_MODE": "sealed", "CC_INSTALL_MODE": "local",
}


def apply(env: MutableMapping[str, str]) -> bool:
    value = env.get(PROFILE_ENV, "").strip().lower()
    if value in ("", "standard"):
        return False
    if value != PROFILE:
        raise ValueError("unknown workforce profile")
    host = env.get("CC_PROXY_HOST", "").strip() or str(ipaddress.ip_address(bytes([127, 0, 0, 1])))
    try:
        loopback = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or env.get("CC_INSTALL_MODE", "local").strip() not in ("", "local"):
        raise ValueError("works_council requires local mode on loopback")
    env.update(LOCKED)
    # Even an inherited legacy endpoint must not instantiate the interceptor exporter.
    env.pop("CC_OTEL_ENDPOINT", None)
    return True


def suppress_activity_logging() -> None:
    # Includes request diagnostics from dependencies, not merely the debug log.
    # Startup errors still fail the process; this profile intentionally has no request log.
    logging.disable(logging.CRITICAL)


def status() -> dict:
    return {"profile": PROFILE, "activity_recording": False, "individual_attribution": False,
            "rankings": False, "deployment": "local_loopback", "provider_processing": True,
            "historical_data_erased": False}


def provider_path(path: str) -> bool:
    path = path.split("?", 1)[0]
    return path in ("/v1/messages", "/v1/chat/completions", "/v1/responses", "/v1/responses/compact")


class DiscardSink:
    """No packet, span, identity, timestamp or dimension is retained or aggregated."""
    @property
    def packets(self):
        return []

    def emit(self, packet):
        pass

    def emit_span(self, span):
        pass

    def flush(self):
        pass

    def close(self):
        pass

    def clear(self):
        pass
