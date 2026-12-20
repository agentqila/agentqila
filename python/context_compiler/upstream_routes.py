"""The install's upstream allow-list as the proxy uses it (plan 2026-11-08 "one proxy, many providers"). Carries only:
validation and the route rule are Rust (`cc-policy::upstreams`, through `_core`). See docs/providers.md.

`CC_UPSTREAMS_FILE` (JSON or YAML) names the table; unset, the dashboard's managed `upstreams.json` is read when it
exists (loaded at start only: a saved change applies at the next proxy restart). Without either the proxy keeps its single `CC_UPSTREAM` exactly as
before and never calls this module's route. Here: reading the credential references a row names (`{"env": NAME}`,
`{"file": PATH}`), merging a row's timeouts over `CC_UPSTREAM_*`, and a status view that never shows a key.

The route state lives in the core (one table per process): building a second `Table` replaces the first."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Mapping, Optional

from context_compiler import _core
from context_compiler.upstream_deadline import Timeouts

ENV_FILE = "CC_UPSTREAMS_FILE"
#: The managed table the dashboard's Clients & routing page writes (docs/handoff/upstreams-editor), read only when
#: CC_UPSTREAMS_FILE is unset and the file exists. `CC_UPSTREAMS_MANAGED_FILE` moves it (tests, unusual layouts).
MANAGED_ENV = "CC_UPSTREAMS_MANAGED_FILE"
MANAGED_NAME = "upstreams.json"
#: The largest key file read (a provider key is well under this).
MAX_KEY_FILE_BYTES = 16 * 1024
#: Install keys by wire API when a row names no reference of its own: (header, value format).
_HEADER = {"anthropic": ("x-api-key", "{}"), "openai": ("Authorization", "Bearer {}")}
_WIRE = {"anthropic": "anthropic", "openai_responses": "openai", "openai_chat": "openai"}


def managed_path(env: Mapping[str, str] = os.environ) -> Path:
    """The managed table file, whether or not it exists: `CC_UPSTREAMS_MANAGED_FILE`, else
    `~/.context-compiler/upstreams.json` (the dashboard's state folder, beside the managed clients.json)."""
    p = (env.get(MANAGED_ENV) or os.environ.get(MANAGED_ENV) or "").strip()  # a test's env dict keeps the process's
    return Path(p) if p else Path.home() / ".context-compiler" / MANAGED_NAME


def configured(env: Mapping[str, str]) -> Optional[str]:
    """The table file path in force: `CC_UPSTREAMS_FILE` when set, else the managed file when it exists, else None
    (the legacy single upstream, exactly as before)."""
    p = (env.get(ENV_FILE) or "").strip()
    if p:
        return p
    m = managed_path(env)
    return str(m) if m.is_file() else None


def file_version(path: str) -> Optional[str]:
    """`sha256:<hex>` of the table file's bytes (what the dashboard calls the file's version), None when unreadable."""
    import hashlib
    try:
        with open(path, "rb") as fh:
            return "sha256:" + hashlib.sha256(fh.read(1 << 17)).hexdigest()
    except OSError:
        return None


def path_family(path: str) -> Optional[str]:
    """The family the request path names on its own (`anthropic`, `openai_responses`, `openai_chat`), or None."""
    return _core.upstreams_path_family(str(path or ""))


def credential_mismatch(family: str, value: str) -> bool:
    """True when a client credential is unmistakably shaped for another provider than `family` (core rule)."""
    return bool(_core.upstreams_credential_mismatch(str(family or ""), str(value or "")))


def credential_refused(upstream_id: str, family: str, header: str, value: str) -> bool:
    """True when the client header `header: value` must not be forwarded to a request routed to row `upstream_id` as
    `family` (core rule, plan 2026-11-08 S8): a ChatGPT sign-in (its bearer, `chatgpt-account-id`) reaches the
    account-backend row only, and that row takes nothing else; otherwise the S3 shape rule."""
    # HTTP credential aliases carry the same kind of key as x-api-key; normalize before the core decision.
    header = "x-api-key" if str(header).lower() in ("api-key", "x-goog-api-key") else header
    return bool(_core.upstreams_credential_refused(str(upstream_id or ""), str(family or ""), str(header or ""),
                                                   str(value or "")))


def _read_ref(ref, env: Mapping[str, str]) -> str:
    """The key a reference names, stripped; "" when unset or unreadable (never logged, never raised with a value)."""
    if not isinstance(ref, dict):
        return ""
    if isinstance(ref.get("env"), str):
        return (env.get(ref["env"]) or "").strip()
    if isinstance(ref.get("file"), str):
        try:  # a key file is small: anything larger than MAX_KEY_FILE_BYTES is not a key and is not read
            with open(Path(ref["file"]).expanduser(), "rb") as fh:
                raw = fh.read(MAX_KEY_FILE_BYTES + 1)
            return "" if len(raw) > MAX_KEY_FILE_BYTES else raw.decode("utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""
    return ""


class Upstream:
    """One allow-listed row, ready for the connection factory. `key` and `refs` hold credentials: never logged,
    never in `status()` or `repr`."""

    legacy = False

    def __init__(self, row: dict, env: Mapping[str, str], default_keys: Mapping[str, str], base: Timeouts):
        self.id = row["id"]
        self.scheme = row["scheme"]
        self.host = row["host"]
        self.base_path = row.get("base_path") or ""
        self.family = row["family"]
        self.wire = _WIRE.get(self.family, "anthropic")
        self.enabled = bool(row.get("enabled", True))
        self.refusal = row.get("refusal")
        self.refusal_message = None
        t = row.get("timeouts") or {}
        self.timeouts = Timeouts(connect=float(t.get("connect", base.connect)), header=float(t.get("header", base.header)),
                                 idle=float(t.get("idle", base.idle)), overall=float(t.get("overall", base.overall)))
        self.provider = row.get("provider")
        #: the registry prompt (`name@label` or `name:vN`, validated by the core) every request routed here opts in to
        self.prompt = row.get("prompt") or None
        #: S8: an account backend (ChatGPT) takes the client's own sign-in only: no install key, never the default one
        self.account_backend = bool(row.get("account_backend"))
        #: the row names its own `key` reference: that credential beats a key stored in the console (connect flow)
        self.own_credential = bool(row.get("key")) and not self.account_backend
        if self.account_backend:
            self.key, self.refs = "", {}
        else:
            self.key = _read_ref(row.get("key"), env) if row.get("key") else (default_keys.get(self.wire) or "").strip()
            self.refs = {name: _read_ref(ref, env) for name, ref in (row.get("refs") or {}).items()}

    def target(self, path: str) -> str:
        """The request target sent upstream (the core rule: the client's path, with `/v1` replaced by the row's base
        path when it has one). Raises LookupError when the row is not in force (never a guessed target)."""
        out = _core.upstreams_target(self.id, str(path))
        if out is None:
            raise LookupError("upstream_not_in_force")
        return out

    def credential(self, key: str):
        """(header name, value) carrying `key` in this upstream's wire style."""
        name, fmt = _HEADER[self.wire]
        return name, fmt.format(key)

    def status(self) -> dict:
        return {"id": self.id, "host": self.host, "family": self.family, "enabled": self.enabled,
                "refusal": self.refusal, "key_configured": bool(self.key), "account_backend": self.account_backend}

    def __repr__(self) -> str:
        return f"Upstream({self.id!r}, {self.host!r}, {self.family!r})"


class Route:
    """The route of one request: `upstream` (an Upstream, None when refused), `family`, `client`, `auth`, `refusal`."""

    __slots__ = ("upstream", "family", "client", "auth", "refusal", "message")

    def __init__(self, upstream, family, client, auth, refusal, message=None):
        self.upstream, self.family, self.client, self.auth, self.refusal = upstream, family, client, auth, refusal
        self.message = message  # a refusal's text (a capability names its deciding level), else None


class Table:
    """The table in force. `ok` False: the file was refused and every route answers `upstreams_file_invalid`."""

    def __init__(self, audit: dict, env, default_keys, base_timeouts):
        self.audit = audit
        self.ok = bool(audit.get("ok"))
        self.version: Optional[str] = None  # the file's sha256 when loaded from a file (status: the dashboard compares)
        self.source: Optional[str] = None  # "env" (CC_UPSTREAMS_FILE) or "managed" (the dashboard's file)
        eff = json.loads(_core.upstreams_effective())
        rows = ((eff or {}).get("upstreams") or []) if self.ok else []
        self.rows: Dict[str, Upstream] = {r["id"]: Upstream(r, env, default_keys, base_timeouts) for r in rows}

    @classmethod
    def from_text(cls, text: str, *, sandbox: bool, env: Mapping[str, str], default_keys: Mapping[str, str],
                  base_timeouts: Timeouts) -> "Table":
        return cls(json.loads(_core.upstreams_load(str(text), bool(sandbox))), env, default_keys, base_timeouts)

    @classmethod
    def from_file(cls, path: str, *, sandbox: bool, env: Mapping[str, str], default_keys: Mapping[str, str],
                  base_timeouts: Timeouts) -> "Table":
        return cls(json.loads(_core.upstreams_load_file(str(path), bool(sandbox))), env, default_keys, base_timeouts)

    def route(self, path: str, user_agent: str, explicit_client: Optional[str] = None) -> Route:
        r = json.loads(_core.upstreams_route(str(path or ""), str(user_agent or ""), explicit_client)) if explicit_client is not None else json.loads(_core.upstreams_route(str(path or ""), str(user_agent or "")))
        up = self.rows.get(r.get("upstream")) if r.get("upstream") else None
        refusal = r.get("refusal") or (None if up is not None else "unsupported_provider")
        message = None
        if refusal is None and up.refusal is not None:  # refused here after load (the capabilities switched it off)
            refusal, message = up.refusal, up.refusal_message
        return Route(up if refusal is None else None, r.get("family"), r.get("client") or "unknown", r.get("auth"),
                     refusal, message)

    def status(self) -> dict:
        """Content-free: ids, hosts, families, refusal codes, whether a key is configured; never a key."""
        return {"ok": self.ok, "issues": [i.get("code") for i in self.audit.get("issues", [])],
                "upstreams": [u.status() for u in self.rows.values()], "version": self.version, "source": self.source}


def load(env: Mapping[str, str] = os.environ, *, default_keys: Mapping[str, str], base_timeouts: Timeouts,
         sandbox: Optional[bool] = None) -> Optional[Table]:
    """The table `CC_UPSTREAMS_FILE` names, or None without one. `sandbox` defaults to `CC_SANDBOX=1`."""
    path = configured(env)
    if path is None:
        return None
    if sandbox is None:
        sandbox = (env.get("CC_SANDBOX") or "").strip() == "1"
    version = file_version(path)
    table = Table.from_file(path, sandbox=sandbox, env=env, default_keys=default_keys, base_timeouts=base_timeouts)
    table.version = version
    table.source = "env" if (env.get(ENV_FILE) or "").strip() else "managed"
    return table
