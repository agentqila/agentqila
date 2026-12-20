"""Governed Claude Agent SDK (Python) on the embedded runtime (C3 R5, FM16-FM18; plan 2026-10-24 Task 9).

    from claude_agent_sdk import ClaudeAgentOptions
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_claude_agent import governed_query, GovernedClaudeSDKClient, govern_options

    rt = Runtime.from_env()                                  # None in local mode: every helper hands its object back
    async for msg in governed_query(rt, prompt="...", options=ClaudeAgentOptions(...), user_token=tok):
        ...
    async with GovernedClaudeSDKClient(rt, ClaudeAgentOptions(...), user_token=tok) as client:
        await client.query("..."); [m async for m in client.receive_response()]
    go = govern_options(rt, options, user_token=tok)         # the lower level: `go.options` for claude_agent_sdk.query
    ...                                                      # `go.close()` when done

The agent loop runs in the Claude Code CLI subprocess, so there is no in-process client to wrap. What is done instead
(it decides nothing; verdicts come from the Rust core through `Runtime.tool_call` and the relay's runtime):

- model calls: `govern_options` starts an `embedded_relay.Relay` on 127.0.0.1 (capability URL, FM16) in front of the
  application's own Anthropic base URL (`ANTHROPIC_BASE_URL` of the process, else the public API) and gives the CLI the
  relay's URL as its `ANTHROPIC_BASE_URL`. Every CLI model request then goes through the same runtime as any wrapped
  client, with the application's own key. Options whose `env` already sets `ANTHROPIC_BASE_URL` (or whose inline
  `settings` do, or an `apiKeyHelper`) are refused `model_ungoverned`; the Bedrock / Vertex / Foundry / Mantle / AWS /
  Google Cloud / gateway switches are emptied and `ANTHROPIC_UNIX_SOCKET` too (the CLI would otherwise leave the relay);
  a base URL that is one of the install's proxy URLs is refused `embedded_behind_proxy`. The CLI is also asked not to
  make its non-essential direct connections (telemetry, update and policy checks; `CLAUDE_CODE_DISABLE_NONESSENTIAL_
  TRAFFIC=1`, unless the application set that variable itself): they are not model calls and would leave the process
  ungoverned and unobserved (plan section 7, Task 9).
- tool calls: a `PreToolUse` hook with no matcher, appended after the application's own hooks (FM18). It asks
  `rt.tool_call(tool_name)` under the options' binding and the turn's run id and answers either nothing (no decision:
  it never widens what the application's own hooks and permission rules decide) or `permissionDecision: "deny"` with
  `REFUSAL_TEXT`. A verdict that cannot be had (no bundle, placement off, ...) denies and also stops the run
  (`continue_: False`, FM8). With `on_tool_refused="raise"` a refusal also ends the turn with `Refused`.
- runs and conversations: one run per `query` (a client: per `query()` call, FM9); the CLI session id is the
  conversation (digest, FM10), known before the first model call because the options' `session_id` is set when the
  application neither resumes nor continues one.
- detection (FM17): on every `ResultMessage` the turn's `usage` (input + output tokens) is compared with the tokens the
  relay governed during the turn; an excess means a call went around the relay (settings files, a key helper) and
  `ungoverned_calls_detected` is raised instead of the result; calls the runtime refused during the turn raise the
  refusal. Both are `Refused` and `claude_agent_sdk.ClaudeSDKError`. This is detection after the turn, not prevention.

Not governed (docs 3b): what an allowed tool does; a CLI redirected around the relay is only detected, after the turn."""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import threading
import time
import uuid
from typing import Any, AsyncIterator, Optional

from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused, behind_proxy

logger = logging.getLogger(__name__)

FRAMEWORK = "claude-agent"    # the framework name in the conversation digest (FM10)
INTEGRATION = "claude-agent"  # the SUPPORTED / REQUIRES integration name
DEFAULT_UPSTREAM = "https://api.anthropic.com"
#: How long a finished turn waits for the relay to have counted the last call's usage (the relay counts when the call's
#: stream closes, which can be a moment after the CLI has read its last byte).
SETTLE_S = 2.0

#: Environment switches that send the CLI to another provider / transport; emptied in the CLI's environment.
PROVIDER_SWITCHES = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                     "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
                     "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_GATEWAY", "ANTHROPIC_UNIX_SOCKET")
QUIET = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"


def _options_fields() -> bool:
    from claude_agent_sdk import ClaudeAgentOptions
    names = {f.name for f in dataclasses.fields(ClaudeAgentOptions)}
    return {"env", "hooks", "session_id", "resume", "settings"} <= names


def _result_usage() -> bool:
    from claude_agent_sdk import ResultMessage
    return "usage" in {f.name for f in dataclasses.fields(ResultMessage)}


def _hook_matcher() -> bool:
    from claude_agent_sdk import HookMatcher
    names = {f.name for f in dataclasses.fields(HookMatcher)}
    return {"matcher", "hooks"} <= names


#: FM27: what the integration relies on.
REQUIRES = [
    "claude_agent_sdk:ClaudeAgentOptions", "claude_agent_sdk:HookMatcher", "claude_agent_sdk:ResultMessage",
    "claude_agent_sdk:SystemMessage", "claude_agent_sdk:ClaudeSDKError", "claude_agent_sdk:ClaudeSDKClient",
    "claude_agent_sdk:query",
    ("ClaudeAgentOptions.env / .hooks / .session_id / .resume / .settings", _options_fields),
    ("ResultMessage.usage", _result_usage),
    ("HookMatcher(matcher=, hooks=)", _hook_matcher),
]

_ERRORS: dict = {}
_ERRORS_LOCK = threading.Lock()


def _error_class() -> type:
    """`Refused` that is also `claude_agent_sdk.ClaudeSDKError`, built on first use (the SDK is imported only then)."""
    with _ERRORS_LOCK:
        cls = _ERRORS.get("cls")
        if cls is None:
            from claude_agent_sdk import ClaudeSDKError
            cls = _ERRORS["cls"] = type("RefusedClaudeSDKError", (Refused, ClaudeSDKError), {"__module__": __name__})
        return cls


def as_sdk_error(r: Refused) -> Refused:
    """A middleware refusal as the Claude Agent SDK's error type: also a `ClaudeSDKError`, same code / status / body."""
    out = _error_class().__new__(_error_class())
    out.__dict__.update(r.__dict__)
    out.args = r.args
    return out


def _refusal(rt: Any, code: str, status: int, message: str, **attrs: Any) -> Refused:
    return as_sdk_error(fw.refuse(rt, code, status, message, integration=INTEGRATION, **attrs))


# ---- the options ----

def _upstream() -> str:
    return (os.environ.get("ANTHROPIC_BASE_URL") or "").strip() or DEFAULT_UPSTREAM


def _settings_redirect(settings: Any) -> Optional[str]:
    """Inline `settings` JSON that points the CLI elsewhere (a base URL in its `env`, an `apiKeyHelper`), else None.
    A path or an unparsable string is not read (a settings file is only detected after the turn, FM17)."""
    if not isinstance(settings, str) or not settings.lstrip().startswith("{"):
        return None
    import json
    try:
        data = json.loads(settings)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    env = data.get("env")
    if isinstance(env, dict):
        for k in env:
            if str(k).upper() in ("ANTHROPIC_BASE_URL",) or str(k).upper() in PROVIDER_SWITCHES:
                return f"settings env {k}"
    if data.get("apiKeyHelper"):
        return "settings apiKeyHelper"
    return None


class GovernedOptions:
    """Claude Agent options governed by `rt`: `.options` (a `ClaudeAgentOptions` copy: the relay's URL in `env`, the
    provider switches emptied, the tool hook appended), `.relay`, the turn state the hook and the detection use, and
    `close()` (the relay). Pass `.options` to `claude_agent_sdk.query` / `ClaudeSDKClient` yourself, or hand this object
    to `governed_query`; either way one turn at a time per object (a run id is per turn). A context manager."""

    def __init__(self, rt: Any, options: Any, relay: Any, base: fw.Binding, on_tool_refused: str) -> None:
        self.rt = rt
        self.options = options
        self.relay = relay
        self._base = base
        self._binding = base
        self._on_refused = on_tool_refused
        self._lock = threading.Lock()
        self._run: str = fw.new_run_id()
        self._tokens0 = 0
        self._refusals0 = 0
        self._tool_refusal: Optional[Refused] = None
        self._closed = False
        self._seen_session: Optional[str] = None

    # -- the turn --

    @property
    def run(self) -> str:
        return self._run

    def set_session(self, session: Any) -> None:
        """The CLI session id (the conversation, FM10): later calls and tool checks use it. Only the first one counts
        (a resumed session gets a new id from the CLI but continues the conversation of the one it resumes)."""
        if not isinstance(session, str) or not session or len(session) > 1024:
            return
        with self._lock:
            if self._seen_session is not None:
                return   # the conversation is the first session id seen: a resumed session continues its conversation
            self._seen_session = session
            self._binding = dataclasses.replace(self._base, thread=session)
            binding = self._binding
        self.relay.bind(binding=binding)

    def begin_turn(self) -> str:
        """A new run for the turn about to start; the baselines the detection compares against."""
        with self._lock:
            self._run = run = fw.new_run_id()
            self._tool_refusal = None
            binding = self._binding
        self._tokens0 = self.relay.governed_tokens
        self._refusals0 = self.relay.refusals
        self.relay.bind(binding=binding, run=run)
        return run

    async def finish_turn(self, result: Any) -> None:
        """At a `ResultMessage`: raise what the turn must not be reported without (see the module doc)."""
        used = _usage_tokens(getattr(result, "usage", None))
        refusals_before = self._refusals0
        if used > self.relay.governed_tokens - self._tokens0:
            import asyncio
            deadline = time.monotonic() + SETTLE_S
            while used > self.relay.governed_tokens - self._tokens0 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
        governed = self.relay.governed_tokens - self._tokens0
        self._tokens0, self._refusals0 = self.relay.governed_tokens, self.relay.refusals   # a next result is a new segment
        refused_now = self.relay.refusals - refusals_before
        if used > governed:
            err = _refusal(self.rt, "ungoverned_calls_detected", 400,
                           f"the session reported {used} input + output tokens, the relay governed {governed}: "
                           "a model call went around the relay", used=used, governed=governed, result=result)
            raise err
        if refused_now > 0:
            status = self.relay.last_refusal_status
            raise _refusal(self.rt, self.relay.last_refusal or "refused", status if isinstance(status, int) else 400,
                           "the runtime refused a model call of this turn", result=result)
        with self._lock:
            tool = self._tool_refusal
        if tool is not None:
            tool.result = result
            raise tool

    # -- the tool hook (FM18) --

    async def pre_tool_use(self, input_data: Any, tool_use_id: Optional[str], context: Any) -> dict:
        """The no-matcher `PreToolUse` hook. Never raises: any failure is a denial that stops the run."""
        try:
            return await self._decide(input_data)
        except Exception as e:  # noqa: BLE001 - a tool that cannot be checked does not run
            logger.warning("claude-agent tool check failed: %s", type(e).__name__)
            text = fw.refusal_for("refused")
            return _deny(text, stop=True)

    async def _decide(self, input_data: Any) -> dict:
        name = input_data.get("tool_name") if isinstance(input_data, dict) else None
        if not isinstance(name, str):
            check_text, error = fw.refusal_for("invalid_tool"), None
            allowed = False
        else:
            with self._lock:
                binding, run = self._binding, self._run
            async with binding.ascope(self.rt, FRAMEWORK, run):
                check = await fw.acheck_tool(self.rt, fw.tool_key(name), require_acting=binding.requires_person)
            allowed, check_text, error = check.allowed, check.text, check.error
        if allowed:
            return {}
        if self._on_refused == "raise":
            r = (error if isinstance(error, Refused) else
                 fw.refuse(self.rt, "tool_refused", 403, "a tool call was refused", integration=INTEGRATION))
            with self._lock:
                self._tool_refusal = self._tool_refusal or as_sdk_error(r)
        return _deny(check_text or fw.refusal_for("refused"), stop=error is not None or self._on_refused == "raise")

    # -- lifecycle --

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.relay.close()

    def __enter__(self) -> "GovernedOptions":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:  # never the relay URL (the capability)
        return f"GovernedOptions(relay={self.relay!r}, closed={self._closed})"


def _deny(text: str, *, stop: bool = False) -> dict:
    out: dict = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                        "permissionDecisionReason": text}}
    if stop:
        out["continue_"] = False
        out["stopReason"] = text
    return out


def _usage_tokens(usage: Any) -> int:
    """Input + output tokens of a `ResultMessage.usage` (cache tokens are not part of either: the relay counts the
    provider's `input_tokens` and `output_tokens` too, so the two sides agree; pinned by the real-CLI tests)."""
    if not isinstance(usage, dict):
        return 0
    n = 0
    for key in ("input_tokens", "output_tokens"):
        v = usage.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            n += int(v)
    return n


def govern_options(rt: Any, options: Any = None, *, user_token: Optional[str] = None, project: Optional[str] = None,
                   conversation: Optional[str] = None, on_tool_refused: str = "deny") -> Any:
    """`options` (a `ClaudeAgentOptions`, None: the SDK's defaults) governed by `rt`: a `GovernedOptions`. `rt=None`
    (local mode, FM25): `options` unchanged. The application's `options` object is never modified. Starts the relay;
    `close()` it (or use `governed_query` / `GovernedClaudeSDKClient`, which do)."""
    if on_tool_refused not in ("deny", "raise"):
        raise ValueError('on_tool_refused must be "deny" or "raise"')
    if rt is None:
        return fw.local_passthrough(options, "govern_options")
    fw.check_requires(INTEGRATION, REQUIRES)
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
    from context_compiler.embedded_relay import Relay

    if options is None:
        options = ClaudeAgentOptions()
    if not isinstance(options, ClaudeAgentOptions):
        raise _refusal(rt, "unsupported_client", 400, f"{type(options).__name__} is not a ClaudeAgentOptions")
    env = dict(options.env or {})
    if any(str(k).upper() == "ANTHROPIC_BASE_URL" for k in env):
        raise _refusal(rt, "model_ungoverned", 400,
                        "options.env sets ANTHROPIC_BASE_URL: the CLI would not use the relay")
    redirect = _settings_redirect(options.settings)
    if redirect:
        raise _refusal(rt, "model_ungoverned", 400, f"options.settings sets {redirect}: the CLI would leave the relay")
    binding = fw.Binding(user_token=user_token, project=project, conversation=conversation)
    upstream = _upstream()
    with rt.acting_as(user_token=user_token):
        urls = rt.proxy_urls()
    if behind_proxy(upstream, urls):
        raise _refusal(rt, "embedded_behind_proxy", 400,
                        "the Anthropic base URL is one of this install's proxy URLs: the proxy already governs it")
    relay = Relay(rt, binding, upstream)
    try:
        for key in PROVIDER_SWITCHES:
            env[key] = ""
        env["ANTHROPIC_BASE_URL"] = relay.url
        if QUIET not in env and QUIET not in os.environ:
            env[QUIET] = "1"
        new_hooks = {k: list(v) for k, v in (options.hooks or {}).items()}
        go = GovernedOptions(rt, None, relay, binding, on_tool_refused)
        new_hooks.setdefault("PreToolUse", []).append(HookMatcher(matcher=None, hooks=[go.pre_tool_use]))
        changes: dict = {"env": env, "hooks": new_hooks}
        session = options.session_id
        if session is None and not options.resume and not options.continue_conversation:
            session = changes["session_id"] = str(uuid.uuid4())   # known up front: the conversation of call one
        elif session is None and options.resume and not getattr(options, "fork_session", False):
            session = options.resume
        go.options = dataclasses.replace(options, **changes)
        if session:
            go.set_session(session)
        go.begin_turn()
    except BaseException:
        relay.close()
        raise
    return go


# ---- query ----

async def _observe(go: GovernedOptions, stream: Any) -> AsyncIterator[Any]:
    from claude_agent_sdk import ResultMessage, SystemMessage
    async with contextlib.aclosing(stream) as inner:
        async for msg in inner:
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                go.set_session((msg.data or {}).get("session_id"))
            elif isinstance(msg, ResultMessage):
                await go.finish_turn(msg)
            yield msg


async def governed_query(rt: Any, *, prompt: Any, options: Any = None, user_token: Optional[str] = None,
                         project: Optional[str] = None, conversation: Optional[str] = None,
                         on_tool_refused: str = "deny", transport: Any = None) -> AsyncIterator[Any]:
    """`claude_agent_sdk.query` governed by `rt`: one run, the options governed (or a `GovernedOptions` of yours, which
    stays open for you to close), the detection at the `ResultMessage`; the relay is closed when the iterator ends or
    is closed. `rt=None` (local mode): the plain `query`. A custom `transport` cannot be given the relay's URL and is
    refused `unsupported_client`."""
    if rt is None:
        fw.local_passthrough(None, "governed_query")
        async for msg in _original_query()(prompt=prompt, options=options, transport=transport):
            yield msg
        return
    if transport is not None:
        raise _refusal(rt, "unsupported_client", 400, "a custom transport cannot be pointed at the relay")
    owned = not isinstance(options, GovernedOptions)
    go = govern_options(rt, options, user_token=user_token, project=project, conversation=conversation,
                        on_tool_refused=on_tool_refused) if owned else options
    if go.rt is not rt:
        raise _refusal(rt, "model_ungoverned", 400, "the options are governed by another runtime")
    try:
        go.begin_turn()
        async for msg in _observe(go, _original_query()(prompt=prompt, options=go.options)):
            yield msg
    finally:
        if owned:
            go.close()


def _client_class() -> type:
    cls = _ERRORS.get("client")
    if cls is not None:
        return cls
    fw.check_requires(INTEGRATION, REQUIRES)
    from claude_agent_sdk import ClaudeSDKClient

    class _GovernedClaudeSDKClient(ClaudeSDKClient):
        """`ClaudeSDKClient` governed by `rt`: one run per `query()` call, the detection at each `ResultMessage`, the
        relay closed on `disconnect()` (also if `connect()` fails)."""

        def __init__(self, rt: Any, options: Any = None, *, user_token: Optional[str] = None,
                     project: Optional[str] = None, conversation: Optional[str] = None,
                     on_tool_refused: str = "deny", transport: Any = None) -> None:
            self._go: Optional[GovernedOptions] = None
            if rt is None:
                fw.local_passthrough(None, "GovernedClaudeSDKClient")
                super().__init__(options, transport)
                return
            if transport is not None:
                raise _refusal(rt, "unsupported_client", 400, "a custom transport cannot be pointed at the relay")
            go = govern_options(rt, options, user_token=user_token, project=project, conversation=conversation,
                                on_tool_refused=on_tool_refused)
            self._go = go
            try:
                super().__init__(go.options, None)
            except BaseException:
                go.close()
                raise

        @property
        def governed(self) -> Optional[GovernedOptions]:
            return self._go

        async def connect(self, prompt: Any = None) -> None:
            try:
                await super().connect(prompt)
            except BaseException:
                if self._go is not None:
                    self._go.close()
                raise

        async def query(self, prompt: Any, session_id: str = "default") -> None:
            if self._go is not None:
                self._go.begin_turn()
            await super().query(prompt, session_id)

        async def receive_messages(self) -> AsyncIterator[Any]:
            if self._go is None:
                async for msg in super().receive_messages():
                    yield msg
                return
            async for msg in _observe(self._go, super().receive_messages()):
                yield msg

        async def disconnect(self) -> None:
            try:
                await super().disconnect()
            finally:
                if self._go is not None:
                    self._go.close()

    _ERRORS["client"] = _GovernedClaudeSDKClient
    return _GovernedClaudeSDKClient


class _ClientMeta(type):
    def __instancecheck__(cls, obj: Any) -> bool:
        return isinstance(obj, _client_class())


class GovernedClaudeSDKClient(metaclass=_ClientMeta):
    """`ClaudeSDKClient` governed by `rt` (see the module doc): `GovernedClaudeSDKClient(rt, options, *, user_token,
    project, conversation, on_tool_refused)`. The instance is a real `ClaudeSDKClient` subclass; the Claude Agent SDK is
    imported when one is made."""

    def __new__(cls, rt: Any, options: Any = None, **kw: Any) -> Any:
        return _client_class()(rt, options, **kw)


# ---- auto-instrumentation (autowire / auto_instrument) ----
#
# The agent loop runs in the CLI subprocess, so the provider-client patches and the egress tripwire never see it. What
# `instrument(rt)` does instead: `claude_agent_sdk.query` (the package attribute, and every already-imported module that
# bound the same function with `from claude_agent_sdk import query`) becomes `governed_query(rt, ...)`, and a plain
# `ClaudeSDKClient(options)` gets governed options (relay + tool hook), one run per `query()`, the detection at each
# `ResultMessage` and the relay closed on `disconnect()`. `uninstrument()` puts every original back.

_PATCH: dict = {}
_PATCH_LOCK = threading.Lock()


def _original_query() -> Any:
    """The SDK's own `query` (the one `instrument` replaced, else the current one)."""
    orig = _PATCH.get("query")
    if orig is not None:
        return orig
    import claude_agent_sdk
    return claude_agent_sdk.query


def instrumented() -> bool:
    return bool(_PATCH)


def instrument(rt: Any) -> list:
    """Make plain `claude_agent_sdk.query(...)` and `ClaudeSDKClient(...)` governed by `rt` (see above). Returns the hook
    names applied. `rt=None` (local mode): nothing. Idempotent; raises what `check_requires` raises when the installed SDK
    lacks what the integration relies on (nothing is patched then)."""
    if rt is None:
        return []
    fw.check_requires(INTEGRATION, REQUIRES)
    import sys
    import claude_agent_sdk
    from claude_agent_sdk import ClaudeSDKClient
    with _PATCH_LOCK:
        if _PATCH:
            _PATCH["rt"] = rt
            return ["claude_agent.query", "claude_agent.client"]
        orig_query = claude_agent_sdk.query
        orig = {name: ClaudeSDKClient.__dict__[name] for name in ("__init__", "query", "receive_messages", "disconnect")}

        async def query(*, prompt: Any, options: Any = None, transport: Any = None) -> AsyncIterator[Any]:
            async for msg in governed_query(_PATCH.get("rt", rt), prompt=prompt, options=options, transport=transport):
                yield msg
        query.__wrapped__ = orig_query  # type: ignore[attr-defined]
        query.__doc__ = orig_query.__doc__

        def __init__(self: Any, options: Any = None, transport: Any = None) -> None:
            if "_go" in self.__dict__:
                return orig["__init__"](self, options, transport)   # GovernedClaudeSDKClient governs itself
            cur = _PATCH.get("rt", rt)
            if transport is not None:
                raise _refusal(cur, "unsupported_client", 400, "a custom transport cannot be pointed at the relay")
            go = options if isinstance(options, GovernedOptions) else govern_options(cur, options)
            self.__dict__["_cc_go"] = go
            try:
                orig["__init__"](self, go.options, None)
            except BaseException:
                go.close()
                raise

        async def client_query(self: Any, prompt: Any, session_id: str = "default") -> None:
            go = self.__dict__.get("_cc_go")
            if go is not None:
                go.begin_turn()
            await orig["query"](self, prompt, session_id)

        async def receive_messages(self: Any) -> AsyncIterator[Any]:
            go = self.__dict__.get("_cc_go")
            stream = orig["receive_messages"](self)
            if go is None:
                async for msg in stream:
                    yield msg
                return
            async for msg in _observe(go, stream):
                yield msg

        async def disconnect(self: Any) -> None:
            try:
                await orig["disconnect"](self)
            finally:
                go = self.__dict__.get("_cc_go")
                if go is not None:
                    go.close()

        rebound = []
        for mod in list(sys.modules.values()):
            try:
                if mod is not None and getattr(mod, "query", None) is orig_query:
                    rebound.append(mod)
            except Exception:  # noqa: BLE001 - a module with an odd __getattr__
                continue
        for mod in rebound:
            setattr(mod, "query", query)
        ClaudeSDKClient.__init__ = __init__
        ClaudeSDKClient.query = client_query
        ClaudeSDKClient.receive_messages = receive_messages
        ClaudeSDKClient.disconnect = disconnect
        _PATCH.update({"query": orig_query, "patched_query": query, "client": orig, "modules": rebound, "rt": rt})
    return ["claude_agent.query", "claude_agent.client"]


def uninstrument() -> None:
    """Undo `instrument`: the SDK's `query` back in every module it was rebound in, `ClaudeSDKClient` as it was."""
    with _PATCH_LOCK:
        if not _PATCH:
            return
        from claude_agent_sdk import ClaudeSDKClient
        for mod in _PATCH["modules"]:
            if getattr(mod, "query", None) is _PATCH["patched_query"]:
                setattr(mod, "query", _PATCH["query"])
        for name, fn in _PATCH["client"].items():
            setattr(ClaudeSDKClient, name, fn)
        _PATCH.clear()
