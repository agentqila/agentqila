"""Bedrock AgentCore Runtime wiring: one decorator that boots the embedded SDK and scopes each invocation to its session.

    from bedrock_agentcore.runtime import BedrockAgentCoreApp
    from context_compiler.cloud_agentcore import entrypoint

    app = BedrockAgentCoreApp()

    @entrypoint(app)                      # instead of @app.entrypoint
    def handler(payload, context):
        ...

On the first invocation (or at `boot()`) it calls `embedded_auto.auto_instrument()`: every provider client created
afterwards is governed and the egress tripwire is installed. For each invocation it opens
`rt.acting_as(conversation=<id>)`, where the id is `rt.conversation_id("agentcore", <runtime session id>)`, so the
guards and budgets count one AgentCore session as one conversation. The session id itself never leaves the process
(Rust digests it). Decisions stay in the Rust core: nothing here inspects the payload.

Local mode (`CC_URL` unset): `auto_instrument` returns a passthrough and the handler runs unchanged.

Contract used (read from the AgentCore docs, https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html,
2026-11-21): `@app.entrypoint` registers a handler that receives the JSON payload and optionally a context object with
`session_id`. The package is NOT installed in this repository's test environment: the wrapper is duck-typed (it needs
`app.entrypoint(fn)` and optionally `context.session_id`) and has not been verified against the real
`bedrock-agentcore` package.
"""
from __future__ import annotations

import contextlib
import functools
import inspect
import logging
import os
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.cloud_agentcore")

_lock = threading.Lock()
_cc: Any = None
_booted = False
_active = 0  # invocations running now: heartbeats are sent only while this is above zero
_gated = False


def boot(**options: Any) -> Any:
    """Apply `auto_instrument` once per process and return the `AutoInstrument` (cached). Failures to reach the control
    plane are the SDK's own (it refuses calls, it never lets them through ungoverned)."""
    global _cc, _booted
    with _lock:
        if not _booted:
            from context_compiler.embedded_auto import auto_instrument
            _cc = auto_instrument(**options)
            _booted = True
        return _cc


def reset() -> None:
    """Forget the cached boot (tests). Does not undo `auto_instrument`; use `embedded_auto.uninstrument`."""
    global _cc, _booted, _active, _gated
    with _lock:
        _cc, _booted, _active, _gated = None, False, 0, False


def session_id_of(context: Any) -> Optional[str]:
    sid = getattr(context, "session_id", None)
    if sid is None and isinstance(context, dict):
        sid = context.get("session_id")
    return sid if isinstance(sid, str) and sid else None


def session_scope(cc: Any, session_id: Optional[str]) -> Any:
    """The acting scope for one AgentCore session (a context manager). A no-op scope in local mode or without a session
    id; a session id the core will not digest also gives a no-op scope (the call is still governed, just unattributed)."""
    import contextlib
    rt = getattr(cc, "rt", None)
    if rt is None or not session_id:
        return contextlib.nullcontext()
    try:
        conv = rt.conversation_id("agentcore", session_id)
    except (ValueError, TypeError):
        return contextlib.nullcontext()
    return rt.acting_as(conversation=conv)


def _context_of(args: tuple, kwargs: dict) -> Any:
    return args[1] if len(args) > 1 else kwargs.get("context")


def agent_id(explicit: Optional[str], context: Any, fn: Callable) -> str:
    """The agent id this handler enrols as: the `agent=` option, else `CC_AGENT`, else the runtime name AgentCore puts on
    the context (`agent_name` / `runtime_name`, duck-typed: not verified against the real package), else the function name.
    The id is reduced to the agent-id alphabet by `agent_enrol`."""
    from context_compiler.agent_enrol import agent_name_of
    for candidate in (explicit, os.environ.get("CC_AGENT"), getattr(context, "agent_name", None),
                      getattr(context, "runtime_name", None), getattr(fn, "__name__", None)):
        if isinstance(candidate, str) and candidate.strip():
            got = agent_name_of(type("H", (), {})(), explicit=candidate)
            if got != "H":
                return got
    return "agent"


def _gate() -> bool:
    return _active > 0


def _enrol(cc: Any, name: str) -> None:
    """Enrol the agent (connect, or a pending proposal) and open the heartbeat gate: AgentCore scales to zero, so the
    runtime heartbeats only while an invocation runs (one at boot through `connect`, one when each invocation starts, then
    its 30 s pace), never while idle. Never raises: the handler runs whether or not the control plane answers."""
    global _gated
    try:
        agent = getattr(cc, "agent", None)
        if agent is not None:
            agent(name, "agentcore")
        rt = getattr(cc, "rt", None)
        if rt is not None and not _gated and hasattr(rt, "set_presence_gate"):
            rt.set_presence_gate(_gate)
            _gated = True
    except Exception as exc:  # noqa: BLE001
        logger.info("agent %r not enrolled (%s)", name, getattr(exc, "code", type(exc).__name__))


@contextlib.contextmanager
def _invocation(cc: Any, name: str, session_id: Optional[str]):
    global _active
    _enrol(cc, name)
    with _lock:
        _active += 1
    try:
        rt = getattr(cc, "rt", None)
        if rt is not None and hasattr(rt, "heartbeat"):
            try:
                rt.heartbeat(name)
            except Exception:  # noqa: BLE001 - presence is best effort
                pass
        with session_scope(cc, session_id):
            yield
    finally:
        with _lock:
            _active -= 1


def govern_handler(fn: Callable, **options: Any) -> Callable:
    """Wrap an AgentCore handler (sync, async, generator or async generator) in the boot and the session scope. The
    wrapper keeps the original signature (`functools.wraps`), so an SDK that inspects whether the handler takes a
    context object sees the same shape."""
    explicit = options.pop("agent", None)

    def scope(args: tuple, kwargs: dict) -> Any:
        context = _context_of(args, kwargs)
        return _invocation(boot(**options), agent_id(explicit, context, fn), session_id_of(context))

    if inspect.isasyncgenfunction(fn):
        @functools.wraps(fn)
        async def agen(*args: Any, **kwargs: Any):
            with scope(args, kwargs):
                async for item in fn(*args, **kwargs):
                    yield item
        return agen
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def coro(*args: Any, **kwargs: Any):
            with scope(args, kwargs):
                return await fn(*args, **kwargs)
        return coro
    if inspect.isgeneratorfunction(fn):
        @functools.wraps(fn)
        def gen(*args: Any, **kwargs: Any):
            with scope(args, kwargs):
                yield from fn(*args, **kwargs)
        return gen

    @functools.wraps(fn)
    def plain(*args: Any, **kwargs: Any):
        with scope(args, kwargs):
            return fn(*args, **kwargs)
    return plain


def entrypoint(app: Any, **options: Any) -> Callable:
    """`@entrypoint(app)`: register the governed handler with `app.entrypoint`. Returns the registered function.

    `agent="researcher"`: the agent id this handler enrols as (default: `CC_AGENT`, else the runtime name on the context,
    else the function name). The first invocation connects it, or, when the application does not list the id, reports it as
    a pending proposal an admin approves in Workspace > Agents (`register_agents="auto"` asks the server to register it
    when the workspace allows). Other options go to `auto_instrument`."""
    def deco(fn: Callable) -> Callable:
        wrapped = govern_handler(fn, **options)
        registered = app.entrypoint(wrapped)
        return registered if registered is not None else wrapped
    return deco


def load_secret_env(client: Any, secret_id: str, mapping: dict, environ: Optional[dict] = None) -> list:
    """Copy keys of one AWS Secrets Manager JSON secret into environment variables (before `boot()`): `mapping` is
    `{ENV_NAME: json_key}`, e.g. `{"CC_CLIENT_SECRET": "client_secret"}`. AgentCore Runtime environment variables are
    plain configuration (a request for Secrets Manager references in them is open on the SDK's tracker:
    https://github.com/aws/bedrock-agentcore-sdk-python/issues/396, read 2026-11-21), so the container fetches the
    secret itself with its execution role. `client` is a boto3 `secretsmanager` client (only `get_secret_value` is
    used). Returns the names set; a value is never logged or returned. Not verified against real boto3."""
    import json
    import os
    env = os.environ if environ is None else environ
    raw = client.get_secret_value(SecretId=secret_id).get("SecretString")
    if not isinstance(raw, str):
        raise ValueError("the secret has no SecretString")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("the secret is not a JSON object")
    set_names = []
    for name, key in mapping.items():
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise KeyError(f"secret key {key!r} is missing or empty")
        env[name] = value
        set_names.append(name)
    return set_names
