"""AgentQila -- compress, protect, and observe LLM context."""
from __future__ import annotations

# AQ_<NAME> settings are aliases of CC_<NAME>: applied first, so the core and every reader see them.
from context_compiler import env_aliases as _env_aliases

_env_aliases.apply()

from context_compiler._core import (
    __version__,
    ContextCompiler,
    CompileResult,
    CompileStats,
    ScanResult,
    CompilationManifest,
    ManifestSummary,
    HotList,
)

from context_compiler import versioning as _versioning

# The package and the loaded core must be one version: loud on a mismatch, an ImportError under CC_CORE_STRICT=1.
_versioning.check()

from context_compiler import _build

#: The build/load handshake result (context_compiler._build): an incompatible _core already raised ImportError.
BUILD = _build.check()

# Symbols added in later Rust builds — gracefully absent on older binaries
try:
    from context_compiler._core import (
        SourceInput,
        select_relevant,
        summarize_conversation,
        to_toon,
        to_tsv,
        fold_and_render,
        compile_v2,
        compile_hybrid,
    )
except ImportError:
    SourceInput = None  # type: ignore[assignment,misc]
    select_relevant = None  # type: ignore[assignment]
    summarize_conversation = None  # type: ignore[assignment]
    to_toon = None  # type: ignore[assignment]
    to_tsv = None  # type: ignore[assignment]
    fold_and_render = None  # type: ignore[assignment]
    compile_v2 = None  # type: ignore[assignment]
    compile_hybrid = None  # type: ignore[assignment]
from context_compiler.utility import (
    compress_messages,
    compress_files,
    compress_rag,
    compress_tool_result,
    score_for_rag,
)
from context_compiler.middleware import (
    CompressedClient,
    CompressionEvent,
    MessageAnalysis,
    ToolCallInfo,
    ToolResultInfo,
    install,
    track_tool,
)
from context_compiler.interceptor import ContextInterceptor
from context_compiler.runtime_guard import GuardBlocked, GuardedRequest, RuntimeGuard
from context_compiler.wrapper import cc_wrap
try:
    from context_compiler.guardrails import GuardrailEngine, GuardrailResult
except ImportError:
    GuardrailEngine = None  # type: ignore[assignment,misc]
    GuardrailResult = None  # type: ignore[assignment,misc]
from context_compiler.metrics import (
    TelemetryPacket,
    InterceptionMeta,
    MetricsSink,
    InMemorySink,
)

import os as _os

def load_preset(name: str) -> HotList:
    """Load a regional/industry PII hotlist preset.

    Available presets: india, eu, us, healthcare

    Usage::

        hl = load_preset("india")  # PAN, Aadhaar, passport, phone
        cc = ContextCompiler(hotlist=hl)
        result = cc.compile("My PAN is ALVPP6033A")
        # result.safety.pii_count == 1

    Presets can be combined::

        hl = load_preset("india")
        hl2 = load_preset("healthcare")
        # merge by loading both and passing to compiler
    """
    preset_dir = _os.path.join(_os.path.dirname(__file__), "hotlists")
    path = _os.path.join(preset_dir, f"{name}.yaml")
    if not _os.path.exists(path):
        available = [f.replace(".yaml", "") for f in _os.listdir(preset_dir) if f.endswith(".yaml")]
        raise ValueError(f"Unknown preset '{name}'. Available: {available}")
    return HotList.from_file(path)


# ── Global configuration ──────────────────────────────────────
_CC_CONFIG: dict = {}

def cc_config(**kwargs) -> None:
    """Configure AgentQila globally. Call BEFORE importing auto.

    Basic usage::
        from context_compiler import cc_config
        cc_config(agent_id="my-agent", level="O2")
        import context_compiler.auto

    Granular control — enable/disable individual features::
        cc_config(
            agent_id="my-agent",
            level="O2",

            # Compression
            compression_dict="english",  # or False to disable
            shorthand=True,
            dedup=True,
            delta=True,              # Delta compression for history
            schema_compress=True,    # JSON key dedup

            # Security
            safety=True,
            redact_pii=False,
            encryption_key="",       # AES-256-GCM key (64 hex chars)
            guardrails=False,

            # Optimization
            semantic_cache=True,     # Skip LLM calls for similar queries
            progressive_loading=False,  # Lazy-load context
            prefetch=True,           # Predictive pre-compression
            prompt_rewrite=True,     # Auto-shorten prompts
            cache_alignment=True,    # Reorder for provider cache hits

            # Observability
            store_content=True,
            lineage=True,
            compliance_mode=False,
            anomaly_detection=True,
            cost_tracking=True,

            # Knowledge
            knowledge_cards=True,    # Cross-agent knowledge sharing
            adaptive_dict=True,      # Learn new patterns at runtime

            # Model
            llm_model="gpt-4o",
            slm_model="gpt-4o-mini",
            model_tier="full",
        )

    Rewire control — specify what auto patches::
        cc_config(
            # What auto patches (all True by default)
            rewire_openai=True,      # Patch OpenAI client
            rewire_anthropic=True,   # Patch Anthropic client
            rewire_litellm=True,     # Patch LiteLLM
            rewire_gemini=True,      # Patch Google Gemini
            rewire_mcp=True,         # Patch MCP ClientSession
            rewire_httpx=True,       # Patch httpx for A2A detection
        )
    """
    global _CC_CONFIG
    _CC_CONFIG.update(kwargs)


def _get_config() -> dict:
    """Get the global AQ config (used by auto.py and cc_wrap)."""
    return dict(_CC_CONFIG)


def cc_tool(fn=None, *, name=None):
    """Decorator to intercept a tool's return value through AQ.

    Works exactly like @cc_node but for tools — tracks as source="tool".

    Usage::

        @cc_tool
        def read_file(path):
            return open(path).read()

        @cc_tool(name="vector_search")
        def search(query):
            return db.query(query)

        # That's it — every call to read_file() is tracked
    """
    import functools

    def decorator(func):
        tool_name = name or func.__name__

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            result = func(*args, **kwargs)
            try:
                cc = _get_node_cc()
                result_str = str(result) if not isinstance(result, str) else result
                cc._process_result(result_str, source="tool", name=tool_name)
            except Exception:
                pass
            return result
        return wrapper

    if fn is not None:
        return decorator(fn)
    return decorator


def cc_node(fn=None, *, name=None):
    """Wrap a graph node so its input/output state is intercepted by AQ.

    Works with ANY graph engine — LangGraph, custom, etc.
    Intercepts the state dict/object flowing between nodes.

    Usage::

        # Wrap individual nodes:
        @cc_node
        def researcher(state):
            ...
            return state

        @cc_node(name="security_auditor")
        def audit(state):
            ...
            return state

        # Or wrap a dict of nodes:
        nodes = {"research": researcher, "audit": auditor}
        nodes = {k: cc_node(v, name=k) for k, v in nodes.items()}
    """
    import functools
    import json as _json

    def decorator(func):
        node_name = name or func.__name__

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # Find state — first arg that's a dict or has __dict__
            state = args[0] if args else kwargs.get("state", None)
            state_text = ""
            if isinstance(state, dict):
                state_text = _json.dumps(state, default=str)[:5000]
            elif hasattr(state, "__dict__"):
                state_text = _json.dumps(vars(state), default=str)[:5000]

            # Intercept input state
            if state_text:
                try:
                    from context_compiler.interceptor import ContextInterceptor
                    cc = _get_node_cc()
                    cc._process_result(state_text, source="agent", name=f"{node_name}/state_in")
                except Exception:
                    pass

            # Run the node
            result = func(*args, **kwargs)

            # Intercept output state
            result_text = ""
            if isinstance(result, dict):
                result_text = _json.dumps(result, default=str)[:5000]
            elif isinstance(result, str):
                result_text = result
            elif hasattr(result, "__dict__"):
                result_text = _json.dumps(vars(result), default=str)[:5000]

            if result_text:
                try:
                    cc = _get_node_cc()
                    cc._process_result(result_text, source="agent", name=f"{node_name}/state_out")
                except Exception:
                    pass

            return result

        return wrapper

    if fn is not None:
        return decorator(fn)
    return decorator


def _get_node_cc():
    """Get or create a shared AQ interceptor for node wrapping."""
    if not hasattr(_get_node_cc, '_cc'):
        from context_compiler.interceptor import ContextInterceptor
        _get_node_cc._cc = ContextInterceptor(
            level=_CC_CONFIG.get("level", "O2"),
            safety=_CC_CONFIG.get("safety", True),
            compression_dict=_CC_CONFIG.get("compression_dict", "english"),
            dedup=_CC_CONFIG.get("dedup", True),
            agent_id=_CC_CONFIG.get("agent_id", "graph-nodes"),
        )
    return _get_node_cc._cc


def cc_tools(tools_dict: dict) -> dict:
    """Wrap a tools dictionary so every tool result is intercepted by AQ.

    ONE line to intercept ALL tool results — works with any framework.

    Usage::

        TOOLS = {"read_file": read_file, "search": search}
        TOOLS = cc_tools(TOOLS)  # That's it — all results tracked

    How it works: wraps each function so its return value goes through
    AQ's process() pipeline (compression, dedup, PII scan, telemetry).
    """
    import functools

    def _wrap_tool(name, fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            result = fn(*args, **kwargs)
            # Find the auto-patched AQ interceptor
            try:
                from context_compiler.auto import _get_opts
                from context_compiler.interceptor import ContextInterceptor
                # Use a shared interceptor
                if not hasattr(wrapper, '_cc'):
                    opts = _get_opts()
                    wrapper._cc = ContextInterceptor(
                        level=opts.get("level", "O2"),
                        safety=opts.get("safety", True),
                        compression_dict=opts.get("compression_dict", "english"),
                        dedup=opts.get("dedup", True),
                        agent_id=opts.get("agent_id", "tools"),
                    )
                result_str = str(result) if not isinstance(result, str) else result
                wrapper._cc._process_result(result_str, source="tool", name=name)
            except Exception:
                pass
            return result
        return wrapper

    return {name: _wrap_tool(name, fn) for name, fn in tools_dict.items()}


# Span SDK: @trace_step records a non-LLM step of your own code (docs/span-sdk.md).
from context_compiler.tracing import trace_step

__all__ = [
    # Core
    "__version__",
    "trace_step",
    "ContextCompiler",
    "CompileResult",
    "CompileStats",
    "ScanResult",
    "CompilationManifest",
    "ManifestSummary",
    "HotList",
    "SourceInput",
    "select_relevant",
    "summarize_conversation",
    "to_toon",
    "to_tsv",
    "fold_and_render",
    "compile_v2",
    "compile_hybrid",
    "load_preset",
    # Utility
    "compress_messages",
    "compress_files",
    "compress_rag",
    "compress_tool_result",
    "score_for_rag",
    # Middleware
    "CompressedClient",
    "CompressionEvent",
    "MessageAnalysis",
    "ToolCallInfo",
    "ToolResultInfo",
    "install",
    "track_tool",
    # Interceptor
    "ContextInterceptor",
    "GuardBlocked",
    "GuardedRequest",
    "RuntimeGuard",
    # Wrapper
    "cc_wrap",
    "cc_config",
    "cc_tools",
    "cc_tool",
    "cc_node",
    "_get_config",
    # Guardrails
    "GuardrailEngine",
    "GuardrailResult",
    # Metrics
    "TelemetryPacket",
    "InterceptionMeta",
    "MetricsSink",
    "InMemorySink",
]


_LAZY_EMBEDDED = ("embedded", "Runtime", "Refused")


def __getattr__(name):
    """The embedded runtime (`context_compiler.embedded`, `Runtime`, `Refused`) is imported on first use only, so
    importing the package never starts it nor imports a provider SDK."""
    if name in _LAZY_EMBEDDED:
        import importlib
        mod = importlib.import_module("context_compiler.embedded")
        return mod if name == "embedded" else getattr(mod, name)
    if name == "autowire":
        # `context_compiler.autowire()`: the explicit call, so importing the module here must not also wire (the call does)
        import importlib
        globals()["_AUTOWIRE_EXPLICIT"] = True
        try:
            return importlib.import_module("context_compiler.autowire")
        finally:
            globals()["_AUTOWIRE_EXPLICIT"] = False
    raise AttributeError(f"module 'context_compiler' has no attribute {name!r}")
