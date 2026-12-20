"""One-call auto-integration for the embedded framework adapters.

    from context_compiler.embedded_auto import auto_instrument

    cc = auto_instrument()               # detects installed frameworks, applies the process-wide hooks that exist
    agent = cc.govern(agent)             # any supported framework object: routed to that adapter's govern_* call

This is plumbing only. It finds which frameworks are importable, enters the adapters' own documented process-wide hooks
(LangGraph execution callbacks, the LlamaIndex span handler) and routes a framework object to the adapter that governs
it. Every decision (tool verdicts, budgets, guards, conversation ids) stays in the Rust core through those adapters;
nothing here decides or inspects content.

Nothing bypasses autowiring (owner rule 2026-11-19): `auto_instrument` also governs every OpenAI, Anthropic, Cohere,
google-genai and Bedrock client created from then on (`embedded_clients.patch_constructors`) and installs the egress
tripwire (`embedded_egress`): a request to a model provider that did not go through a governed client is recorded as a
`bypass:` node on the run and, with `strict=True` (or `CC_EGRESS_STRICT=1`), refused before it is sent. A framework that
is installed but with no embedded adapter is reported in `not_wired` and warned about, never skipped silently.

Local mode (`Runtime.from_env()` is None): `govern` returns the object unchanged and no hook is applied.
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from context_compiler import adopters

logger = logging.getLogger("context_compiler.embedded_auto")

# name -> (modules that must import for the framework to count as installed, pip command, adapter module): the adopter
# registry's framework entries (Rust, `cc_embed::adopters`), so one list says what is hooked, detected and wired.
FRAMEWORKS: dict = adopters.framework_table()

# (module prefix of a class in the object's MRO, class-name regex, framework, adapter function)
_ROUTES: tuple = (
    ("langchain", r".*(Chat|Model).*", "langchain", "govern_chat_model"),
    ("crewai", r"Crew", "crewai", "govern_crew"),
    ("autogen_agentchat", r".*(Team|GroupChat).*", "autogen", "govern_team"),
    ("autogen_agentchat", r".*Agent.*", "autogen", "govern_agent"),
    ("google.adk", r".*Agent", "adk", "govern_agent"),
    ("semantic_kernel", r"Kernel", "semantic-kernel", "govern_kernel"),
    ("agents", r"Agent", "openai-agents", "govern_agent"),
    ("strands.multiagent", r".*", "strands", "govern_multi_agent"),
    ("strands", r"Agent", "strands", "govern_agent"),
    ("agent_framework", r".*Workflow.*", "msaf", "govern_workflow"),
    ("agent_framework", r".*Agent.*", "msaf", "govern_agent"),
    ("pydantic_ai", r"Agent", "pydantic-ai", "govern_agent"),
    ("llama_index", r".*(Agent|Workflow).*", "llamaindex", "govern_agent"),
)


def installed(framework: Optional[str] = None) -> dict:
    """{framework: {"installed": bool, "pip": str}} (one entry when `framework` is given). find_spec only: nothing is
    imported, so asking costs nothing and cannot fail on a broken framework."""
    out = {}
    for name, (modules, pip, _) in FRAMEWORKS.items():
        if framework is not None and name != framework:
            continue
        out[name] = {"installed": all(_has(m) for m in modules), "pip": pip}
    if framework is not None and framework not in out:
        raise ValueError(f"unknown framework {framework!r}; known: {', '.join(sorted(FRAMEWORKS))}")
    return out


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def route(obj: Any) -> Optional[tuple]:
    """(framework, adapter function name) for a framework object, or None when no adapter takes it."""
    for klass in type(obj).__mro__:
        module = klass.__module__ or ""
        for prefix, pattern, framework, fn in _ROUTES:
            if (module == prefix or module.startswith(prefix + ".") or module.startswith(prefix + "_")) \
                    and re.fullmatch(pattern, klass.__name__):
                return framework, fn
    return None


@dataclass
class AutoInstrument:
    """What `auto_instrument` returns: the runtime, the frameworks found, and `govern(obj)`."""
    rt: Any
    frameworks: list = field(default_factory=list)
    hooks: list = field(default_factory=list)
    local: bool = False
    egress: Any = None  # the installed embedded_egress.Tripwire (None in local mode)
    not_wired: list = field(default_factory=list)  # installed frameworks that have no embedded adapter
    application: Optional[dict] = None  # {name, application_id} this credential is registered as; None when it is not
    proposal: Optional[dict] = None  # {state, name} of the pending application proposal this process sent, if any
    adopted: int = 0  # provider clients created before this call that were governed in place
    enrolment: Any = None  # agent_enrol.Enrolment: the agents this process connected or proposed (None in local mode)
    skipped: dict = field(default_factory=dict)  # framework -> sentence: installed but outside what the adapter supports; left unhooked

    @property
    def bypasses(self) -> int:
        """Provider requests seen outside the governed path since `auto_instrument` (0 when nothing bypassed)."""
        return self.egress.bypasses if self.egress is not None else 0

    def govern(self, obj: Any, **options: Any) -> Any:
        """Govern one framework object (an agent, crew, team, kernel or chat model) through its adapter and return what
        the adapter returns (usually the same object). `ValueError` when no adapter takes the object's type."""
        if self.local:
            return obj
        found = route(obj)
        if found is None:
            raise ValueError(f"no embedded adapter takes {type(obj).__module__}.{type(obj).__name__}")
        framework, fn = found
        module = importlib.import_module(FRAMEWORKS[framework][2])
        governed = getattr(module, fn)(self.rt, obj, **options)
        if self.enrolment is not None and fn != "govern_chat_model":  # a chat model is no agent
            from context_compiler.agent_enrol import agent_name_of
            self.enrolment.enrol(agent_name_of(obj), framework)
        return governed

    def agent(self, name: str, framework: Optional[str] = None) -> str:
        """Enrol one agent by name (for code that does not go through `govern`): `connected | pending | dismissed |
        failed | off`. Never raises."""
        return self.enrolment.enrol(name, framework) if self.enrolment is not None else "off"

    @property
    def agents(self) -> dict:
        """The agents this process enrolled: `{connected: [...], pending: [...]}`."""
        return self.enrolment.status() if self.enrolment is not None else {"connected": [], "pending": []}

    def middleware(self, **options: Any) -> list:
        """LangChain `create_agent(..., middleware=cc.middleware())`: the governed middleware, last in the list."""
        if self.local:
            return []
        from context_compiler.embedded_langchain import GovernedMiddleware
        return [GovernedMiddleware(self.rt, **options)]


def _bind_application(rt: Any, named: Optional[str], framework: Optional[str], names: list,
                      environ: Optional[dict]) -> tuple:
    """(application, proposal): check the named application against the credential's, or propose the detected framework.
    Control-plane outages never stop the process (the check is skipped with a warning); a wrong application does."""
    import os
    env = os.environ if environ is None else environ
    named = (named if named is not None else str(env.get("CC_APPLICATION") or "")).strip() or None
    try:
        cfg = rt.application_config()
    except Exception as exc:  # noqa: BLE001 - 404 means "no application", anything else is an outage or an old server
        if getattr(exc, "status", 0) != 404:
            logger.warning("application check skipped (%s)", getattr(exc, "code", type(exc).__name__))
            return None, None
        cfg = None
    if cfg is not None:
        info = {"name": cfg.get("name"), "application_id": cfg.get("application_id")}
        if named and named not in (info["name"], info["application_id"]):
            raise RuntimeError(f"application_mismatch: CC_APPLICATION/application={named!r} but the credential is "
                               f"application {info['name']!r} ({info['application_id']})")
        return info, None
    if named:
        raise RuntimeError(f"application_not_registered: the credential belongs to no application, so runs cannot be "
                           f"attributed to {named!r}: register it in the dashboard and use its credential")
    if str(env.get("CC_APPLICATION_DISCOVERY") or "").strip().lower() == "off":
        return None, None
    detected = framework or (names[0] if names else None)
    if not detected:
        return None, None
    try:
        proposal = rt.propose_application(detected)
    except Exception as exc:  # noqa: BLE001 - a workspace that does not allow it answers 403: nothing is proposed
        logger.info("no application proposal sent (%s)", getattr(exc, "code", type(exc).__name__))
        return None, None
    logger.warning("this credential belongs to no application; runs are attributed to the workspace only. Proposed %r "
                   "for approval (state %s): an admin approves it in the dashboard, then use its credential",
                   proposal.get("name"), proposal.get("state"))
    return None, proposal


def auto_instrument(framework: Optional[str] = None, *, rt: Any = None, environ: Optional[dict] = None,
                    strict: Optional[bool] = None, extra_hosts: Optional[list] = None,
                    wire_clients: bool = True, application: Optional[str] = None,
                    register_agents: Optional[str] = None) -> AutoInstrument:
    """Detect the installed frameworks (or just `framework`) and apply every process-wide hook their adapters offer.

    `rt`: the runtime to use (default `Runtime.from_env()`: CC_URL + a credential; None in local mode, then every
    later `govern` call is a passthrough). A framework that is named but not installed is a `ModuleNotFoundError` with
    the pip command; with no name, missing frameworks are simply not listed.

    `strict`: refuse (fail closed) a provider request that did not go through a governed client; default
    `CC_EGRESS_STRICT`, else record only. `extra_hosts`: more hosts to treat as model providers (a gateway, a test
    provider), added to the Rust table and to `CC_EGRESS_EXTRA_HOSTS`. `wire_clients=False` leaves provider client
    constructors alone (the tripwire then reports every client you did not wrap yourself).

    `application`: the application (name or id) this process's runs belong to, default env `CC_APPLICATION`. Runs are
    attributed to the application of the runtime's credential (issue one with
    `POST /api/w/<ws>/applications/<id>/credentials`); naming it here checks that the credential really is that
    application and fails loudly (`RuntimeError`) when it is not or when the credential belongs to none. With none
    named and a credential that belongs to no application, the detected framework is reported once as a PENDING
    proposal an admin approves in the dashboard; nothing is registered without that approval
    (`CC_APPLICATION_DISCOVERY=off` sends no report).

    `register_agents`: what happens to each agent `govern` sees (default env `CC_AUTOWIRE_REGISTER_AGENTS`, else
    `"propose"`). `"propose"`: connect it, or when the application does not list its id report it as a pending proposal
    an admin approves in Workspace > Agents (never a registration). `"auto"`: the same, but the proposal asks the server
    to register the id, which it does only when the workspace setting `agents.auto_register` is on. `"off"`: no per-agent
    connect or proposal. Never raises into the host application."""
    found = installed(framework)
    if framework is not None and not found[framework]["installed"]:
        raise ModuleNotFoundError(f"{framework} is not installed: {found[framework]['pip']}")
    names = [n for n, v in found.items() if v["installed"]]
    if rt is None:
        from context_compiler.embedded import Runtime
        rt = Runtime.from_env(environ) if environ is not None else Runtime.from_env()
    if rt is None:
        return AutoInstrument(None, names, [], local=True)
    # the framework that produces the runs (named, else the only one installed): each run is tagged framework:<id>
    run_framework = framework or (names[0] if len(names) == 1 else None)
    if run_framework and hasattr(rt, "set_framework"):
        rt.set_framework(run_framework)
    app_info, proposal = _bind_application(rt, application, framework, names, environ)
    from context_compiler.agent_enrol import MODES, Enrolment
    mode = (register_agents if register_agents is not None
            else str((environ if environ is not None else __import__("os").environ).get("CC_AUTOWIRE_REGISTER_AGENTS") or "propose")).strip().lower()
    if mode not in MODES:
        logger.warning("register_agents %r is not one of %s: using 'propose'", mode, MODES)
        mode = "propose"
    enrolment = Enrolment(rt, mode) if app_info is not None else None  # only a credential that belongs to an application has agents
    hooks = []
    not_wired = []
    for n in names:
        if not _has(FRAMEWORKS[n][2]):  # find_spec only: the adapter is imported when its first object is governed
            not_wired.append(n)
            logger.warning("framework %s is installed but has no embedded adapter (%s): it is not wired", n, FRAMEWORKS[n][2])
    # Check every framework BEFORE patching anything: an unsupported one is skipped (named, with versions), it never
    # costs the application its provider clients.
    skipped = _unsupported(names)
    hooks_langchain = "langchain" in names and "langchain" not in skipped
    adopted = 0
    tripwire = None
    try:
        if wire_clients:
            from context_compiler.embedded_clients import adopt_existing, patch_constructors
            patch_constructors(rt)
            hooks.append("clients.patch_constructors")
            if str((environ if environ is not None else __import__("os").environ).get("CC_AUTOWIRE_ADOPT") or "1").strip().lower()                     not in ("0", "off", "false", "no"):
                adopted = adopt_existing(rt)
                if adopted:
                    hooks.append(f"clients.adopt_existing({adopted})")
        from context_compiler import embedded_egress
        tripwire = embedded_egress.install(rt, strict=strict, extra_hosts=extra_hosts)
        hooks.append("egress.strict" if tripwire.strict else "egress.record")
        if hooks_langchain:
            from context_compiler.embedded_langchain import instrument_exec
            try:
                instrument_exec(rt)
                hooks.append("langchain.instrument_exec")
            except Exception as exc:  # noqa: BLE001 - this framework only; the rest stays wired
                skipped["langchain"] = _unsupported_text("langchain", exc)
        if "claude-agent" in names and "claude-agent" not in skipped and _has(FRAMEWORKS["claude-agent"][2]):
            # the agent loop runs in the CLI subprocess: neither the client patches nor the tripwire see it, so a plain
            # claude_agent_sdk.query() / ClaudeSDKClient is routed through governed options (relay + tool hook)
            from context_compiler.embedded_claude_agent import instrument as _ca_instrument
            try:
                hooks += _ca_instrument(rt)
            except Exception as exc:  # noqa: BLE001 - this framework only; the rest stays wired
                skipped["claude-agent"] = _unsupported_text("claude-agent", exc)
    except BaseException:
        reset()  # a half-wired process refuses every model call: undo all of it, then let the caller report
        raise
    for n, text in skipped.items():
        logger.warning("%s", text)
    return AutoInstrument(rt, names, hooks, egress=tripwire, not_wired=not_wired, application=app_info,
                          proposal=proposal, adopted=adopted, enrolment=enrolment, skipped=skipped)


def _unsupported_text(name: str, exc: Any) -> str:
    """`langchain 0.3.23 is not supported (needs >=1.4.4): <what is missing>; upgrade it or set CC_AUTOWIRE_SKIP=langchain`."""
    from context_compiler import embedded_frameworks as fw
    pkg, window = next(iter((fw.SUPPORTED.get(name) or {}).items()), (name, {}))
    have = fw.installed_version(pkg) or "unknown version"
    need = f" (needs >={window['min']})" if window.get("min") else ""
    missing = getattr(exc, "missing", None) or str(exc)
    return (f"{name} {have} is not supported{need}: {missing}. {name} is left unhooked and every other framework and "
            f"provider client stays governed; upgrade {pkg} to govern it")


def _unsupported(names: list) -> dict:
    """{framework: sentence} for each installed framework with a process-wide hook whose structural assumptions fail."""
    out: dict = {}
    if "langchain" in names:
        from context_compiler import embedded_frameworks as fw
        try:
            from context_compiler.embedded_langchain import INTEGRATION, MIDDLEWARE_REQUIRES
            fw.check_requires(INTEGRATION, MIDDLEWARE_REQUIRES)
        except Exception as exc:  # noqa: BLE001
            out["langchain"] = _unsupported_text("langchain", exc)
    return out


def reset() -> None:
    """Undo everything `auto_instrument` installed process-wide: the egress tripwire (HTTP client patches, import hook),
    the provider client constructors and the LangGraph execution states. For tests and teardown; a production process
    instruments once and keeps it."""
    from context_compiler import embedded_egress
    embedded_egress.uninstall()
    from context_compiler.embedded_clients import unpatch_constructors
    unpatch_constructors()
    import sys
    ca = sys.modules.get("context_compiler.embedded_claude_agent")
    if ca is not None:
        ca.uninstrument()
    lc = sys.modules.get("context_compiler.embedded_langchain")
    if lc is not None:
        lc._STATES.clear()
