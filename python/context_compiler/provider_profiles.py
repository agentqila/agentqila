"""The provider profile registry as the proxy and the embedded wrappers use it. Carries only: detection, validation, the
merge, pricing and usage reading are Rust (`cc-policy::providers`, through `_core`). See docs/providers.md.

`CC_PROVIDERS_FILE` (JSON or YAML) is read by the core at first use. A file that fails validation leaves the built-in
table in force; `audit()` says why, content-free (codes, row indexes, well-formed ids)."""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import _core

#: The refusal the proxy and the wrappers answer for a host that matches no profile.
UNSUPPORTED = "unsupported_provider"


def detect(target: str) -> dict:
    """`{"status": "profile"|"local"|"disabled"|"unknown"|"invalid", "profile", "family", "wire_api", ...}` for a base URL
    or host."""
    return json.loads(_core.providers_detect(str(target or "")))


def check(target: str) -> Optional[str]:
    """None when a call to `target` may be forwarded (a listed, enabled provider, or a host that cannot leave the
    machine); else the refusal code (`unsupported_provider`, `provider_disabled`)."""
    return _core.providers_check(str(target or ""))


def wire_api(target: str) -> str:
    """`anthropic`, `openai`, ... for a listed provider; `generic` for anything else (local test hosts, unknown)."""
    d = detect(target)
    return d.get("wire_api", "generic") if d.get("status") == "profile" else "generic"


def load(text: str) -> dict:
    """Offer an operator table (JSON or YAML text); the audit comes back, the previous table stays when refused."""
    return json.loads(_core.providers_load(text))


def load_file(path: str) -> dict:
    """`load` from a file."""
    return json.loads(_core.providers_load_file(str(path)))


def effective() -> dict:
    """The table in force: built-in plus operator rows, each with its `source`."""
    return json.loads(_core.providers_effective())


def audit() -> Optional[Any]:
    """The audit of the last load, or None when no operator table was offered."""
    a = _core.providers_audit()
    return None if a is None else json.loads(a)
