"""One-line integration for the embedded runtime.

    import context_compiler.autowire          # side effect: governs every provider client created from now on

or, explicitly (and with options):

    import context_compiler
    cc = context_compiler.autowire()          # same thing, returns what it did; idempotent

It reads `CC_URL` and a credential (`CC_CLIENT_ID` + `CC_CLIENT_SECRET` + `CC_WORKSPACE`, or `CC_TOKEN`) and
optionally `CC_APPLICATION` from the environment, or from the `.env` that `cc init` wrote (the nearest `.env` from the
working directory upward, or `CC_ENV_FILE`; only `CC_*` keys are read and the real environment always wins), then calls
`embedded_auto.auto_instrument`: provider clients are governed, supported agent frameworks get their process-wide
hooks, the egress tripwire records (or, with `strict=True` / `CC_EGRESS_STRICT=1`, refuses) provider requests that did
not go through a governed client, and runs are attributed to the application of the credential.

It fails SOFT. No configuration, an unreachable dashboard, a refused credential or an application that does not match
all end the same way: one warning, and the application runs exactly as it did without this line (nothing is patched).
`strict=True` is opt-in and turns a bad configuration into an exception instead. Every decision (tool verdicts, budgets,
guards, conversation ids) stays in the Rust core behind the adapters; this module only finds the configuration and
checks that the control plane answers before it patches anything.

A control plane that goes away AFTER start-up: the runtime keeps using the policy bundle it holds (up to 5 minutes), then
`CC_AUTOWIRE_ON_OUTAGE` decides what a MODEL call does: `block` refuses it (`policy_unavailable`, the product's fail-closed
guarantee) or `allow` sends it ungoverned, counted and logged as degraded until the control plane answers again. The default
is `allow` when `CC_URL` is a loopback address (a laptop running its own stack: the dashboard being stopped must not break
your app) and `block` for any other control plane (a shared install: governance outranks availability). Tool checks and
definite refusals (a revoked credential, an invalid bundle) block in both modes.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import sys
import threading
import types
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("context_compiler.autowire")

_LOCK = threading.Lock()
_WARNED: set = set()
# `importlib.reload(context_compiler.autowire)` (a notebook cell, a dev server) re-runs this module in the SAME namespace:
# the result of the first wiring is kept, so the reload does not wire a second runtime.
_RESULT: Optional["AutoWire"] = globals().get("_RESULT")
_ENV_NAME = ".env"
# the only keys read from a .env file: the runtime's own configuration, never another program's secret
_ENV_PREFIX = "CC_"


@dataclass
class AutoWire:
    """What `autowire()` did. `active` is False when it passed everything through; `reason` then names why."""
    active: bool
    reason: str = "wired"
    url: Optional[str] = None
    application: Optional[dict] = None
    frameworks: list = field(default_factory=list)
    hooks: list = field(default_factory=list)
    env_file: Optional[str] = None
    auto: Any = None  # the embedded_auto.AutoInstrument (None when not active)
    outage: Optional[str] = None  # "allow" | "block": what a model call does when the control plane goes away (None: not active)
    adopted: int = 0  # provider clients that existed before this wiring and were governed in place

    @property
    def rt(self) -> Any:
        return self.auto.rt if self.auto is not None else None

    @property
    def degraded(self) -> dict:
        """Model calls let through ungoverned during a control-plane outage: {calls, episodes, pending, ...} (zeros when none)."""
        rt = self.rt
        return dict(rt.status().get("degraded") or {}) if rt is not None else {}

    @property
    def agents(self) -> dict:
        """The agents this process enrolled: `{connected: [...], pending: [...]}` (empty when nothing is wired)."""
        return self.auto.agents if self.auto is not None else {"connected": [], "pending": []}

    def agent(self, name: str, framework: Optional[str] = None) -> str:
        """Enrol one agent by name: `connected | pending | dismissed | failed | off`. Never raises."""
        return self.auto.agent(name, framework) if self.auto is not None else "off"

    def govern(self, obj: Any, **options: Any) -> Any:
        """Govern one framework object; the object itself when nothing is wired."""
        return self.auto.govern(obj, **options) if self.auto is not None else obj


def find_env_file(start: Optional[Path] = None, environ: Optional[dict] = None) -> Optional[Path]:
    """`CC_ENV_FILE`, else the nearest `.env` from `start` (default: the working directory) upward."""
    env = os.environ if environ is None else environ
    named = str(env.get("CC_ENV_FILE") or "").strip()
    if named:
        p = Path(named).expanduser()
        return p if p.is_file() else None
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        cand = d / _ENV_NAME
        try:
            if cand.is_file():
                return cand
        except OSError:
            return None
    return None


def read_env_file(path: Path) -> dict:
    """The `CC_*` assignments of a dotenv file (`KEY=value`, optional quotes, `#` comments, `export `); {} when it
    cannot be read. Nothing else is returned, so another program's keys in the same file are never touched."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    out: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.startswith(_ENV_PREFIX):
            continue
        value = value.strip()
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def _warn(code: str, text: str, tail: str = "; the application runs unchanged") -> None:
    """One warning per reason per process, never a value. Printed once on stderr (a logger warning as well would print a second time through the last-resort handler)."""
    with _LOCK:
        first = code not in _WARNED
        _WARNED.add(code)
    if first:
        logger.debug("context_compiler.autowire: %s%s", text, tail)  # the one visible copy is on stderr
        print(f"[context-compiler] {text}{tail}", file=sys.stderr)


def _passthrough(reason: str, text: str, env_file: Optional[Path]) -> "AutoWire":
    _warn(reason, text)
    return AutoWire(False, reason, env_file=str(env_file) if env_file else None)


def outage_policy(merged: dict, url: str) -> tuple:
    """(mode, warning): `CC_AUTOWIRE_ON_OUTAGE` allow | block; unset or `auto` = allow for a loopback control plane, else block.
    An unknown value is the default with a warning (a typo must not silently open or close the guarantee)."""
    raw = str(merged.get("CC_AUTOWIRE_ON_OUTAGE") or "").strip().lower()
    if raw in ("allow", "block"):
        return raw, None
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    default = "allow" if loopback else "block"
    bad = f"CC_AUTOWIRE_ON_OUTAGE={raw!r} is not allow or block; using {default}" if raw and raw != "auto" else None
    return default, bad


def _status_reason(exc: BaseException) -> tuple:
    """(reason code, sentence) of a control-plane failure, from the status and code only (never the message)."""
    status = int(getattr(exc, "status", 0) or 0)
    if status in (401, 403):
        return "credential_refused", "the credential was refused by the dashboard (mint a new one: `cc init`)"
    if status == 0 or status == 408 or status >= 500:
        return "dashboard_unreachable", "the dashboard did not answer (`cc doctor` says what to check)"
    reason = str(getattr(exc, "code", "") or "")
    said = f" ({reason})" if reason and not reason.startswith("http_") else ""
    return "control_plane_error", (f"the dashboard answered {status}{said}: the credential, CC_WORKSPACE or CC_APPLICATION "
                                   f"does not match this dashboard; run `cc doctor`, or `cc init` to write them again")


def autowire(*, strict: Optional[bool] = None, application: Optional[str] = None, environ: Optional[dict] = None,
             env_file: Optional[str] = None, framework: Optional[str] = None, force: bool = False, **kw: Any) -> AutoWire:
    """Wire this process. Idempotent: a second call returns the first result (`force=True` wires again).

    `strict` (default `CC_EGRESS_STRICT`): refuse provider requests that bypassed a governed client; also turns a bad
    configuration into an exception instead of a warning. `application`: the application name or id this process must
    belong to (default `CC_APPLICATION`). `environ`: a mapping instead of `os.environ` (tests). `env_file`: a dotenv path
    instead of the discovered one. `register_agents="propose" | "auto" | "off"` (default env
    `CC_AUTOWIRE_REGISTER_AGENTS`, else propose): connect each governed agent, or report an unlisted one as a pending
    proposal an admin approves (`auto` asks the server to register it when the workspace allows). Other keyword
    arguments go to `embedded_auto.auto_instrument`."""
    global _RESULT
    with _LOCK:
        if _RESULT is not None and not force:
            return _RESULT
    result = _wire(strict, application, environ, env_file, framework, kw)
    with _LOCK:
        _RESULT = result
    return result


def _wire(strict: Optional[bool], application: Optional[str], environ: Optional[dict], env_file: Optional[str],
          framework: Optional[str], kw: dict) -> AutoWire:
    real = os.environ if environ is None else environ
    path = Path(env_file).expanduser() if env_file else find_env_file(environ=real)
    merged = dict(read_env_file(path)) if path else {}
    merged.update({k: v for k, v in real.items() if v not in (None, "")})  # the real environment always wins
    hard = strict is True or str(merged.get("CC_AUTOWIRE_STRICT") or "").strip().lower() in ("1", "true", "yes")

    def soft(reason: str, text: str) -> AutoWire:
        if hard:
            raise RuntimeError(f"autowire: {reason}")
        return _passthrough(reason, text, path)

    url = str(merged.get("CC_URL") or "").strip()
    has_cred = bool(str(merged.get("CC_TOKEN") or "").strip()
                    or (merged.get("CC_CLIENT_ID") and merged.get("CC_CLIENT_SECRET") and merged.get("CC_WORKSPACE")))
    if str(merged.get("CC_AUTOWIRE") or "").strip().lower() in ("0", "off", "false", "no"):
        return _passthrough("disabled", "autowire is switched off (CC_AUTOWIRE=off)", path)
    if not url or not has_cred:
        return soft("not_configured", "CC_URL or a credential is not set, so AgentQila is not active "
                                       "(run `cc init` to write them)")
    from context_compiler import embedded_control as ctl
    if environ is None and path is not None:  # later readers of os.environ (strict mode, extra hosts) see the file's values too
        for k, v in merged.items():
            if k.startswith(_ENV_PREFIX) and k not in os.environ:
                os.environ[k] = v
    rt = None
    try:
        from context_compiler.embedded import Runtime
        rt = Runtime.from_env(merged)
        if rt is None:
            return soft("not_configured", "no AgentQila configuration found")
        # reachability and the credential, checked once before anything is patched
        try:
            rt.application_config()
        except ctl.ControlError as exc:
            if exc.status != 404:  # 404: a valid credential that belongs to no application (workspace-level runs)
                code, text = _status_reason(exc)
                _close(rt)
                return soft(code, text)
        mode, bad = outage_policy(merged, url)
        if bad:
            _warn("outage_policy", bad)
        rt.set_outage_policy(mode)
        from context_compiler.embedded_auto import auto_instrument
        auto = auto_instrument(framework, rt=rt, environ=merged, strict=strict if strict is not None else None,
                               application=application, **kw)
    except BaseException as exc:  # noqa: BLE001 - nothing here may stop the host application
        _undo_patches()  # the promise is "unchanged": no patched constructor, adopted client or tripwire may survive
        _close(rt)
        if hard or isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        code = getattr(exc, "code", None) or type(exc).__name__
        text = str(exc) if isinstance(exc, RuntimeError) and str(exc).split(":")[0] in (
            "application_mismatch", "application_not_registered", "runtime_shared_only") else f"setup failed ({code})"
        return _passthrough("setup_failed", text, path)
    for name, text in (getattr(auto, "skipped", None) or {}).items():
        _warn(f"unsupported_{name}", text, "")
    return AutoWire(True, "wired", url, auto.application, list(auto.frameworks), list(auto.hooks),
                    str(path) if path else None, auto, mode, int(getattr(auto, "adopted", 0) or 0))


def _undo_patches() -> None:
    try:
        from context_compiler import embedded_auto
        embedded_auto.reset()
    except Exception:  # noqa: BLE001
        pass


def _close(rt: Any) -> None:
    if rt is not None:
        try:
            rt.close()
        except Exception:  # noqa: BLE001
            pass


def status() -> Optional[AutoWire]:
    """The result of the last `autowire()` in this process (None before it ran)."""
    return _RESULT


def reset() -> None:
    """Undo the wiring and forget the result (tests and teardown)."""
    global _RESULT
    with _LOCK:
        res, _RESULT = _RESULT, None
        _WARNED.clear()
    if res is not None and res.auto is not None:
        from context_compiler import embedded_auto
        embedded_auto.reset()
        _close(res.rt)


class _CallableModule(types.ModuleType):
    """`context_compiler.autowire(...)` works whether the name is the module or the function."""

    def __call__(self, *args: Any, **kwargs: Any) -> AutoWire:
        return autowire(*args, **kwargs)


sys.modules[__name__].__class__ = _CallableModule

# `import context_compiler.autowire` is the one-liner. `context_compiler.autowire()` reaches this module through the
# package's lazy attribute with the flag below set, so that explicit call (with its options) is the only wiring.
_lazy = getattr(sys.modules.get("context_compiler"), "_AUTOWIRE_EXPLICIT", False)
if not _lazy and os.environ.get("CC_AUTOWIRE_ON_IMPORT", "1").strip().lower() not in ("0", "off", "false", "no"):
    autowire()
