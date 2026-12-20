"""Attachment observation for the proxy: host chores only (key file, which path is which API, the credential's
account scope, handing rows to the TraceWriter). Everything else is ``_core.AttachmentObserver``
(crates/cc-attach). Spec: docs/superpowers/specs/2026-10-17-attachment-aware-compilation-design.md.

Observation never changes a request and never fails one: every function here is fail-open and records a skipped
step instead. Nothing is fetched: a URL or file id is recorded as a keyed digest only.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Optional

from context_compiler import _core
from context_compiler.telemetry_guard import load_or_create_key

logger = logging.getLogger("context_compiler.attachments")

#: Fingerprint scope of a single-user install (one implicit project; spec section 11, question 1).
DEFAULT_SCOPE = "local"


def default_key_path() -> Path:
    env = os.environ.get("CC_ATTACH_KEY_PATH", "").strip()
    return Path(env) if env else Path.home() / ".context-compiler" / "attach.key"


def api_of(path: str) -> Optional[tuple]:
    """(api, provider) of a model request path, or None. count_tokens is not an inference and is not observed."""
    p = (path or "").split("?", 1)[0].rstrip("/")
    if p.endswith("/v1/messages"):
        return ("anthropic", "anthropic")
    if p.endswith("/v1/chat/completions") or p.endswith("/v1/responses"):
        return ("openai", "openai")
    return None


def is_upload(path: str) -> bool:
    """POST /v1/files (an upload to the provider's Files API)."""
    return (path or "").split("?", 1)[0].rstrip("/").endswith("/v1/files")


def upstream_provider(upstream: str) -> str:
    """The provider of the proxy's upstream base URL (file ids are scoped to it)."""
    from context_compiler.provider_profiles import wire_api  # the host decides (Rust), not a substring of the URL
    return wire_api(upstream)


def _header(headers: Any, name: str) -> str:
    for k, v in (headers.items() if hasattr(headers, "items") else headers or ()):
        if str(k).lower() == name:
            return str(v)
    return ""


class AttachmentHost:
    """One proxy's attachment observer."""

    def __init__(self, secret: bytes, scope: str = DEFAULT_SCOPE, **limits: Any):
        self.observer = _core.AttachmentObserver(secret, **limits)
        self.scope = scope

    @classmethod
    def from_env(cls) -> Optional["AttachmentHost"]:
        """None when CC_PROXY_ATTACHMENTS=0 or the key file cannot be read or created (logged, never raised)."""
        if os.environ.get("CC_PROXY_ATTACHMENTS", "").strip() == "0":
            return None
        try:
            key = load_or_create_key(default_key_path())
            if key is None:
                logger.warning("attachment observation off: no readable key file at %s", default_key_path())
                return None
            return cls(key)
        except Exception as e:
            logger.warning("attachment observation off: %s", type(e).__name__)
            return None

    def account(self, headers: Any, provider: str) -> str:
        """Keyed scope of the request's credential (x-api-key or Authorization); "" without one."""
        cred = _header(headers, "x-api-key") or _header(headers, "authorization")
        return self.observer.account_scope(provider, cred) if cred else ""

    def _deliver(self, trace: Any, report: dict) -> None:
        rows = report.get("rows") or []
        if not rows:
            return
        ids = {"request_id": trace.request_id, "run_id": getattr(trace, "run_id", None)}
        # event_id is fixed here, once per row, so a retried insert of the same batch is idempotent
        trace.attachment_rows = list(getattr(trace, "attachment_rows", None) or ()) + [
            {**r, **ids, "event_id": str(uuid.uuid4())} for r in rows]
        trace.usage_detail["attachments"] = {**(report.get("summary") or {}), "decision": report.get("decision", "")}

    def request(self, trace: Any, path: str, body: bytes, model: str, headers: Any) -> Optional[dict]:
        """Observe one model request (before any transformation). Returns the report, or None."""
        which = api_of(path)
        if which is None:
            return None
        api, provider = which
        try:
            report = json.loads(self.observer.observe_request(body, api, provider, model or "", self.scope,
                                                              self.account(headers, provider)))
            self._deliver(trace, report)
            return report
        except Exception as e:
            logger.warning("attachments not observed (non-fatal): %s", type(e).__name__)
            return None

    def upload(self, trace: Any, path: str, headers: Any, body: bytes, response: bytes, status: int,
               provider: str) -> Optional[dict]:
        """Observe one successful Files API upload and the provider's answer (its file id becomes a mapping)."""
        if not is_upload(path) or not (200 <= int(status or 0) < 300):
            return None
        try:
            report = json.loads(self.observer.observe_upload(
                _header(headers, "content-type"), body, response, provider, provider, self.scope,
                self.account(headers, provider)))
            self._deliver(trace, report)
            return report
        except Exception as e:
            logger.warning("upload not observed (non-fatal): %s", type(e).__name__)
            return None

    def forget_file(self, path: str, headers: Any, status: int, provider: str) -> bool:
        """After `DELETE /v1/files/<id>` answered 2xx: drop the id's mapping. Fail-open; True when one existed."""
        p = (path or "").split("?", 1)[0].rstrip("/")
        head, _, file_id = p.rpartition("/")
        if not head.endswith("/v1/files") or not file_id or not (200 <= int(status or 0) < 300):
            return False
        try:
            return bool(self.observer.forget_file(provider, self.account(headers, provider), file_id))
        except Exception as e:
            logger.warning("file mapping not dropped (non-fatal): %s", type(e).__name__)
            return False

    def status(self) -> dict:
        """For /__cc_status: registry counters and the capability registry version. Never raises."""
        try:
            return {"enabled": True, "stats": json.loads(self.observer.stats()),
                    "capabilities": json.loads(self.observer.capabilities())}
        except Exception as e:
            return {"enabled": True, "error": type(e).__name__}
