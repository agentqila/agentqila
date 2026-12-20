"""Shared glue for the framework middleware (C3 R5, FM1-FM32): what every per-framework module
(`embedded_langchain`, `embedded_openai_agents`, `embedded_claude_agent`, `embedded_strands`) needs from the embedded
runtime, in one place. It decides nothing: tool verdicts and conversation ids come from the Rust core through
`Runtime.tool_call` / `Runtime.conversation_id`; this module only carries them to where a framework honours them.

    from context_compiler import embedded_frameworks as fw

    if rt is None:                                   # local mode (FM25): the framework object comes back unchanged
        return fw.local_passthrough(agent, "govern_agent")
    fw.check_requires("strands", REQUIRES)           # FM27: a missing structural assumption refuses, never half-governs
    binding = fw.Binding(user_token=tok, thread=session_id)
    with binding.scope(rt, "strands", fw.new_run_id()):
        fw.ensure_governed(rt, client)               # FM3: the client this call will use is governed by *this* runtime
        ...
        check = fw.check_tool(rt, fw.tool_key(name, server), require_acting=binding.requires_person)
        if not check.allowed:
            return check.text                        # "AgentQila refused this tool call (no_grant)."

- `Binding`: who a framework run acts for (FM11): a static person token / project, an explicit conversation or the
  framework's thread id (digested by the core, FM10), and an optional per-run context source the framework hands in.
  `scope(rt, framework, run)` enters `rt.acting_as` for the run; a binding with a person (or a per-run source) makes
  `requires_person` true, which the helpers pass as `require_acting` (FM12).
- `tool_key` maps a framework's tool (and MCP server) to the key the model sees (FM6); `check_tool` asks the core and
  turns every non-allow (withheld, or no verdict at all: FM8) into a refusal text that names the code only (FM7).
- `ensure_governed` (FM3) and `wrap_client` are the per-call and attach-time model checks; `check_requires` and
  `SUPPORTED` the structural / version checks (FM27, FM28).
- Test-only switches (G11, the honesty gate): with `CC_FW_TEST_SWITCHES=1`, `CC_FW_TOOL_HOOKS=0` turns the tool checks
  off and `CC_FW_WRAP_MODELS=0` the model wrapping and the per-call model check. Without `CC_FW_TEST_SWITCHES=1` both
  are always on, whatever the other two variables say."""
from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib
import logging
import os
import re
import sys
import threading
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional

from context_compiler.embedded import Refused, ToolVerdict, conversation_valid

logger = logging.getLogger(__name__)

#: The text a refused tool call gets in the framework's own refusal mechanism (FM7): content-free, the code only.
REFUSAL_TEXT = "AgentQila refused this tool call ({code})."
_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")

#: Supported framework versions (FM28): per integration, per package, the latest release at planning and the oldest
#: release that passes the integration's suite (`min`, recorded by `scripts/fw_compat.py --bisect`). Outside the window an
#: attach logs a warning; the `REQUIRES` checks still decide.
SUPPORTED: dict = {
    "langchain": {"langchain": {"min": "1.4.4", "latest": "1.4.7"}, "langchain-core": {"min": "1.6.9", "latest": "1.7.0"},
                  "langgraph": {"min": "1.2.14", "latest": "1.2.17"},
                  "langgraph-prebuilt": {"min": "1.1.0", "latest": "1.1.1"},
                  "langchain-anthropic": {"min": "1.7.5", "latest": "1.7.6"},
                  "langchain-openai": {"min": "1.7.0", "latest": "1.7.2"}},
    "openai-agents": {"openai-agents": {"min": "0.22.1", "latest": "0.24.0"}},
    "claude-agent": {"claude-agent-sdk": {"min": "0.2.100", "latest": "0.2.199"}},  # 0.2.199: unit + real-CLI tests 2026-12-19
    "strands": {"strands-agents": {"min": "1.58.0", "latest": "1.62.0"}},
    # window = the one version tested (.bench-venv metadata); not bisected
    "msaf": {"agent-framework-core": {"min": "1.26.0", "latest": "1.26.0"},
             "agent-framework-orchestrations": {"min": "1.4.2", "latest": "1.4.2"}},
    "pydantic-ai": {"pydantic-ai-slim": {"min": "2.61.0", "latest": "2.61.0"}},
    # window = the one version tested (llama-index-core 0.14.25 in .bench-venv); not bisected
    "llamaindex": {"llama-index-core": {"min": "0.14.25", "latest": "0.14.25"}},
}

_SWITCHES = "CC_FW_TEST_SWITCHES"
_logged: set = set()
_logged_lock = threading.Lock()


def _once(key: str, level: int, msg: str, *args: Any) -> None:
    with _logged_lock:
        if key in _logged:
            return
        _logged.add(key)
    logger.log(level, msg, *args)


# ---- local mode, test switches ----

def _require_capability(integration: Any) -> None:
    """`Refused(capability_excluded)` when `framework:<integration>` is excluded (capabilities); no-op at zero config."""
    if isinstance(integration, str) and integration:
        from context_compiler import capabilities
        capabilities.require_framework(integration)


def local_passthrough(obj: Any, what: str) -> Any:
    """Local mode (FM25: no runtime, `Runtime.from_env()` answered None): `obj` comes back unchanged, logged once per
    `what` at INFO. The per-framework helpers call this first when `rt is None`. A framework switched off by the
    capabilities (`framework:<name>`) is refused here too, so local mode does not hide it."""
    _require_capability(sys._getframe(1).f_globals.get("INTEGRATION"))
    _once(f"local:{what}", logging.INFO, "context_compiler: no embedded runtime (local mode); %s returns the framework "
          "object unchanged", what)
    return obj


def _switch(name: str) -> bool:
    if os.environ.get(_SWITCHES) != "1":
        return True
    on = os.environ.get(name, "1").strip() != "0"
    if not on:
        _once(f"switch:{name}", logging.WARNING, "context_compiler: %s=0 with %s=1: governance is OFF (test only)",
              name, _SWITCHES)
    return on


def tool_hooks_enabled() -> bool:
    """False only when `CC_FW_TEST_SWITCHES=1` and `CC_FW_TOOL_HOOKS=0` (test only, G11): tool checks are skipped."""
    return _switch("CC_FW_TOOL_HOOKS")


def wrap_models_enabled() -> bool:
    """False only when `CC_FW_TEST_SWITCHES=1` and `CC_FW_WRAP_MODELS=0` (test only, G11): model clients are not wrapped
    and the per-call model check passes."""
    return _switch("CC_FW_WRAP_MODELS")


# ---- runs, conversations, bindings ----

def new_run_id() -> str:
    """A run id for one top-level framework invocation (FM9): `fw_` + 32 hex. When the application has already bound a
    run (`rt.acting_as(run=...)`, or an enclosing governed framework run), that run is the invocation's run: a framework
    started inside another run (a crew inside a LangGraph node, an agent inside a tool) belongs to the one run tree
    (H1/H4) and is never split into an unrelated root."""
    from context_compiler import embedded as emb
    return emb._ACTING.get().run or "fw_" + uuid.uuid4().hex


def conversation_for(rt: Any, framework: str, thread: str) -> str:
    """The conversation id of `framework`'s thread id `thread` (FM10; the core's keyed digest, `fw` + 30 hex): a thread
    id never leaves the process. `ValueError` for an empty or over-1-KiB thread; `Refused` when no bundle can be had."""
    return rt.conversation_id(framework, thread)


def _conversation_or_none(rt: Any, framework: str, thread: str) -> Optional[str]:
    """`conversation_for`, or None when no bundle can be had now: the scope is then entered without a conversation and
    the call (or tool check) inside refuses for that same reason, with the error type of the client it goes through
    (the provider SDK's), not a bare `Refused` from the scope."""
    try:
        return conversation_for(rt, framework, thread)
    except Refused:
        return None


_FIELDS = ("user_token", "project", "conversation", "thread")


@dataclass(frozen=True)
class Binding:
    """Who one framework run acts for (FM11). All fields optional:

    - `user_token`: the person's `ccwt_` token (chain [person, app]); `project`: the project id;
    - `conversation`: an explicit conversation id (1..64 of `[A-Za-z0-9_.:-]`), which wins over `thread`;
    - `thread`: the framework's thread / session id, digested by the core into the conversation (FM10);
    - `context_source`: a callable given the framework's per-run context (LangChain `runtime.context`, Agents
      `RunContextWrapper.context`, ...) that answers a mapping with any of the four keys above, or None. Per-run values
      win over the static ones (the closest binding wins). What it answers is never uploaded.

    `requires_person`: a person was bound (statically or per run): the helpers then require one in scope at every model
    and tool call (`require_acting`, FM12), so a framework thread that lost the context is refused, never widened to
    the application's own rights."""
    user_token: Optional[str] = None
    project: Optional[str] = None
    conversation: Optional[str] = None
    thread: Optional[str] = None
    context_source: Optional[Callable[[Any], Optional[Mapping]]] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        for name in _FIELDS:
            v = getattr(self, name)
            if v is not None and not isinstance(v, str):
                raise TypeError(f"{name} must be a string")
        if self.user_token is not None:
            from context_compiler import embedded_control as ctl
            if ctl.token_id(self.user_token) is None:
                raise ValueError("user_token is not an AgentQila token")
        if self.conversation is not None and not conversation_valid(self.conversation):
            raise ValueError("conversation must be an id: 1 to 64 characters of [A-Za-z0-9_.:-]")
        if self.context_source is not None and not callable(self.context_source):
            raise TypeError("context_source must be callable")

    @property
    def requires_person(self) -> bool:
        return self.user_token is not None or self.context_source is not None

    def __repr__(self) -> str:  # never the token or the thread id
        return (f"Binding(person={self.user_token is not None}, project={self.project!r}, "
                f"conversation={self.conversation is not None}, thread={self.thread is not None}, "
                f"context_source={self.context_source is not None})")

    def resolve(self, context: Any = None) -> "Binding":
        """This binding with the per-run values `context_source(context)` answers laid over it (a missing source or a
        None answer: unchanged). A per-run `thread` without a `conversation` drops a static `conversation`."""
        if self.context_source is None or context is None:
            return self
        got = self.context_source(context)
        if got is None:
            return self
        if not isinstance(got, Mapping):
            raise TypeError("context_source must answer a mapping or None")
        over = {k: got[k] for k in _FIELDS if got.get(k) is not None}
        if "thread" in over and "conversation" not in over:
            over["conversation"] = None
        return replace(self, **over) if over else self

    def _scope_args(self, run: Optional[str]) -> dict:
        return {"user_token": self.user_token, "project": self.project, "run": run}

    @contextlib.contextmanager
    def scope(self, rt: Any, framework: str, run: Optional[str] = None):
        """`rt.acting_as` for this binding and run, with the conversation: `conversation`, else the digest of `thread`
        computed inside the person's scope (their bundle; a cold one is fetched here), else none. When no bundle can be
        had the scope is entered without a conversation and the calls inside refuse on their own (with their client's
        error type). Sync and in the calling thread: enter it in the thread that makes the calls (FM11)."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(rt.acting_as(**self._scope_args(run)))
            conv = self.conversation
            if conv is None and self.thread is not None:
                conv = _conversation_or_none(rt, framework, self.thread)
            if conv is not None:
                stack.enter_context(rt.acting_as(conversation=conv))
            yield self

    @contextlib.asynccontextmanager
    async def ascope(self, rt: Any, framework: str, run: Optional[str] = None):
        """`scope` for async code: a cold bundle fetch for the conversation digest runs in a worker thread."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(rt.acting_as(**self._scope_args(run)))
            conv = self.conversation
            if conv is None and self.thread is not None:
                if rt.inline_ok(None):
                    conv = _conversation_or_none(rt, framework, self.thread)
                else:
                    import anyio
                    ctx = contextvars.copy_context()
                    conv = await anyio.to_thread.run_sync(
                        functools.partial(ctx.run, _conversation_or_none, rt, framework, self.thread))
            if conv is not None:
                stack.enter_context(rt.acting_as(conversation=conv))
            yield self


# ---- tools ----

def tool_key(name: str, server: Optional[str] = None) -> str:
    """The tool key the model sees and the core decides (FM6): `name` itself, or `mcp__<server>__<name>` for a tool of
    MCP server `server` (a name already carrying that prefix is kept). The core decides whether the key is valid (an
    invalid one is withheld `invalid_tool`); nothing here changes a decision."""
    if not isinstance(name, str) or (server is not None and not isinstance(server, str)):
        raise TypeError("name and server must be strings")
    if not server:
        return name
    prefix = f"mcp__{server}__"
    return name if name.startswith(prefix) else prefix + name


def refusal_for(what: Any) -> str:
    """The refusal text for a tool verdict that is not allowed (`ToolVerdict`), a `Refused`, or a bare code: only the
    code, as `REFUSAL_TEXT` (a code that is not `[a-z0-9_]{1,64}` reads `refused`)."""
    if isinstance(what, ToolVerdict):
        code = what.code
    elif isinstance(what, Refused):
        code = what.code
    elif isinstance(what, str):
        code = what
    else:
        raise TypeError("refusal_for takes a ToolVerdict, a Refused or a code")
    return REFUSAL_TEXT.format(code=code if isinstance(code, str) and _CODE_RE.fullmatch(code) else "refused")


@dataclass(frozen=True)
class ToolCheck:
    """One tool execution's answer: `allowed` (run the tool) or not, with `code` (the core's reason, or the refusal
    code when no verdict could be had), `text` (the refusal text, None when allowed), `verdict` (the core's, None when
    none was had or the check was switched off) and `error` (the `Refused` when no verdict could be had: FM8)."""
    allowed: bool
    code: str
    text: Optional[str] = None
    verdict: Optional[ToolVerdict] = None
    error: Optional[Refused] = None


def _checked(verdict: ToolVerdict) -> ToolCheck:
    if verdict.allowed:
        return ToolCheck(True, verdict.code, None, verdict)
    return ToolCheck(False, verdict.code, refusal_for(verdict), verdict)


def check_tool(rt: Any, key: str, *, require_acting: bool = False) -> ToolCheck:
    """May the tool `key` (see `tool_key`) run now? `rt.tool_call` under the current scope. Withheld, or no verdict at
    all (`Refused`: no bundle, placement off, no person with `require_acting`, ...) -> not allowed with the refusal
    text: a tool whose verdict cannot be computed never runs (FM8). Raises nothing but `TypeError`."""
    if not tool_hooks_enabled():
        return ToolCheck(True, "switched_off")
    try:
        return _checked(rt.tool_call(key, require_acting=require_acting))
    except Refused as r:
        return ToolCheck(False, r.code, refusal_for(r), None, r)


async def acheck_tool(rt: Any, key: str, *, require_acting: bool = False) -> ToolCheck:
    """`check_tool` for async callers (inline on the warm path, a worker thread when the bundle must be fetched)."""
    if not tool_hooks_enabled():
        return ToolCheck(True, "switched_off")
    try:
        return _checked(await rt.tool_call_async(key, require_acting=require_acting))
    except Refused as r:
        return ToolCheck(False, r.code, refusal_for(r), None, r)


# ---- models ----

def refuse(rt: Any, code: str, status: int = 400, message: Optional[str] = None, **attrs: Any) -> Refused:
    """A `Refused` for the middleware's own codes (`model_ungoverned`, `unsupported_client`,
    `unsupported_framework_version`, ...), counted in `rt.status()` when a runtime is given. `message` (class and
    attribute names only, never content) goes into the body; `attrs` become attributes of the error."""
    r = Refused(code, status, component="middleware")
    if message:
        r.body = {"type": "error", "error": {"type": "invalid_request_error",
                                             "message": f"AgentQila refused this call ({code}): {message}"}}
        r.args = (f"{code}: {message}",)
    for k, v in attrs.items():
        setattr(r, k, v)
    return rt._refuse(r) if rt is not None else r


def as_sdk_error(r: Refused, family: Optional[str], client: Any) -> BaseException:
    """A middleware refusal as the provider SDK's status error (`anthropic.BadRequestError`, `openai.BadRequestError`,
    ...) that is also the `Refused` (plan section 3a: the type a refused model call raises), built by `client`'s own
    `_make_status_error`. No family or no SDK client to build it with: the plain `Refused`. Cosmetic: any failure to
    shape it leaves the refusal itself, which stands either way."""
    if family is None or client is None or not hasattr(client, "_make_status_error"):
        return r
    try:
        from context_compiler import embedded_clients
        hx = embedded_clients.http_module(client._client)
        message = f"AgentQila refused this call ({r.code})."
        if family == "openai":
            r.body = {"error": {"message": message, "type": "invalid_request_error", "code": r.code}}
        headers = {"x-should-retry": "false", "content-type": "application/json"}
        response = hx.Response(r.status, headers=headers, json=r.body,
                               request=hx.Request("POST", str(getattr(client, "base_url", "")) or "https://refused"))
        exc = client._make_status_error(message, body=r.body, response=response)
        out = embedded_clients._combine(exc, r)
        for k, v in r.__dict__.items():
            out.__dict__.setdefault(k, v)  # .missing, .integration, ...
        return out
    except Exception:  # noqa: BLE001
        return r


def ensure_governed(rt: Any, client: Any) -> Any:
    """FM3: `client` (an anthropic / openai SDK client, or an httpx client from `rt.governed_http`) is governed by this
    very runtime; else `Refused("model_ungoverned", 400)` before any request. Answers `client`."""
    if not wrap_models_enabled():
        return client
    from context_compiler import embedded_clients
    owner = embedded_clients.governed_by(client)
    if owner is None:
        adapter = getattr(client, "_cc_embedded", None)  # an httpx client from governed_http
        owner = adapter.rt if adapter is not None else None
    if owner is not rt:
        raise refuse(rt, "model_ungoverned", 400, "the model client is not governed by this runtime"
                     if owner is None else "the model client is governed by another runtime")
    return client


def wrap_client(rt: Any, client: Any, *, require_acting: bool = False) -> Any:
    """`rt.wrap(client, require_acting=...)`, honouring the test-only `CC_FW_WRAP_MODELS` switch."""
    if not wrap_models_enabled():
        return client
    return rt.wrap(client, require_acting=require_acting)


# ---- structural assumptions, versions ----

_VERSIONS: dict = {}


def installed_version(pkg: str) -> Optional[str]:
    """The installed version of `pkg`, or None. Cached for the process: `importlib.metadata.version` scans every
    distribution on `sys.path` (about 1 ms each and hundreds of file stats), and a hook calls `check_requires` once per
    framework node; a package does not change under a running process."""
    try:
        return _VERSIONS[pkg]
    except KeyError:
        pass
    from importlib import metadata
    try:
        v: Optional[str] = metadata.version(pkg)
    except metadata.PackageNotFoundError:
        v = None
    _VERSIONS[pkg] = v
    return v


def _version_tuple(v: str) -> tuple:
    out = []
    for part in re.split(r"[.+-]", v):
        m = re.match(r"\d+", part)
        if not m:
            break
        out.append(int(m.group()))
    return tuple(out)


def _resolve(spec: str) -> bool:
    module, _, attrs = spec.partition(":")
    try:
        obj: Any = importlib.import_module(module)
    except Exception:  # noqa: BLE001 - an import that fails for any reason is a missing item
        return False
    for a in filter(None, attrs.split(".")):
        if not hasattr(obj, a):
            return False
        obj = getattr(obj, a)
    return True


def check_requires(name: str, requires: Iterable[Any]) -> dict:
    """FM27: every structural assumption of integration `name` holds, else `Refused("unsupported_framework_version",
    400)` naming the first missing one (`.missing`). An item is `"module:Attr.attr"` (importable, attributes present)
    or `(label, predicate)` (the predicate answers truthy; an exception is a miss). Then FM28: each package of
    `SUPPORTED[name]` installed outside its window logs a warning (attach still proceeds). Answers the installed
    versions `{package: version or None}`. First: a framework switched off by the capabilities is refused
    (`capability_excluded`, naming the level)."""
    _require_capability(name)
    for item in requires:
        if isinstance(item, str):
            label, ok = item, _resolve(item)
        else:
            label, pred = item
            try:
                ok = bool(pred())
            except Exception:  # noqa: BLE001 - a check that cannot run is a missing item
                ok = False
        if not ok:
            raise refuse(None, "unsupported_framework_version", 400,
                         f"{name}: {label} is missing in the installed framework", missing=label, integration=name)
    found: dict = {}
    for pkg, window in (SUPPORTED.get(name) or {}).items():
        v = installed_version(pkg)
        found[pkg] = v
        if v is None:
            continue
        lo, hi = window.get("min"), window.get("latest")
        if (lo and _version_tuple(v) < _version_tuple(lo)) or (hi and _version_tuple(v) > _version_tuple(hi)):
            _once(f"window:{pkg}:{v}", logging.WARNING, "context_compiler: %s %s is outside the tested window "
                  "(%s to %s); governance still checks its structure", pkg, v, lo or "?", hi or "?")
    return found
