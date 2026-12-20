"""DEPRECATED: use `import context_compiler.autowire` (it governs the same clients and the frameworks, against the control
plane `aq quickstart` set up). This module keeps working for one more release and warns once on import.

Auto-intercept ALL LLM calls with zero code changes.

Just add this one import at the top of your agent:

    import context_compiler.auto

That's it. Every OpenAI/Anthropic/LiteLLM call is automatically
intercepted, compressed, tracked, and sent to the dashboard.

How it works:
- Monkey-patches openai.OpenAI, anthropic.Anthropic constructors
- Every client created after import is auto-wrapped
- System prompts, user messages, tool results — all compressed
- Metrics flow to PostgreSQL and dashboard automatically
- Zero code changes in your agent

Configuration (optional, via env vars or cc.config.json):
- CC_LEVEL: compression level (O0, O1, O2) — default: O2
- CC_AGENT_ID: agent identifier — default: auto-detected
- CC_SAFETY: enable PII detection — default: true
- CC_DICT: enable dictionary compression — default: true
- CC_DEDUP: enable dedup — default: true
- CC_RUNTIME=embedded (shared mode, C3 R3): Anthropic, AsyncAnthropic, OpenAI and AsyncOpenAI clients are governed by
  the embedded runtime (`Runtime.from_env()`: CC_URL + a credential) and nothing else is patched; the runtime is
  `context_compiler.auto.runtime`. With no control plane configured (local mode) the import behaves as without it.
"""
from __future__ import annotations
import logging
import os
import functools

logger = logging.getLogger("context_compiler.auto")

_patched = False
runtime = None  # the embedded runtime (CC_RUNTIME=embedded in shared mode)
# kept across `importlib.reload`, which re-runs this module in the same namespace: the warning is once per process
_DEPRECATION_WARNED = globals().get("_DEPRECATION_WARNED", False)


def _warn_deprecated() -> None:
    """One FutureWarning (a category Python shows by default) naming the replacement line; silent after the first call."""
    global _DEPRECATION_WARNED
    if _DEPRECATION_WARNED:
        return
    _DEPRECATION_WARNED = True
    import warnings
    warnings.warn("context_compiler.auto is deprecated and will be removed in a later release; use the one line "
                  "`import context_compiler.autowire` instead (run `aq quickstart --mode embedded` to set it up)",
                  FutureWarning, stacklevel=3)


def _get_opts() -> dict:
    """Get AQ options: cc_config() values > env vars > defaults."""
    from context_compiler import _get_config
    cfg = _get_config()
    return {
        # Core
        "level": cfg.get("level", os.environ.get("CC_LEVEL", "O2")),
        "agent_id": cfg.get("agent_id", os.environ.get("CC_AGENT_ID", "")),

        # Compression
        "compression_dict": cfg.get("compression_dict", "english" if os.environ.get("CC_DICT", "true").lower() != "false" else False),
        "shorthand": cfg.get("shorthand", True),
        "dedup": cfg.get("dedup", os.environ.get("CC_DEDUP", "true").lower() != "false"),
        "delta": cfg.get("delta", True),
        "schema_compress": cfg.get("schema_compress", True),

        # Security
        "safety": cfg.get("safety", os.environ.get("CC_SAFETY", "true").lower() != "false"),
        "redact_pii": cfg.get("redact_pii", False),
        "guardrails": cfg.get("guardrails", False),

        # Optimization
        "semantic_cache": cfg.get("semantic_cache", True),
        "progressive_loading": cfg.get("progressive_loading", False),
        "prefetch": cfg.get("prefetch", True),
        "prompt_rewrite": cfg.get("prompt_rewrite", True),
        "cache_alignment": cfg.get("cache_alignment", True),

        # Observability
        "store_content": cfg.get("store_content", True),
        "lineage": cfg.get("lineage", False),
        "compliance_mode": cfg.get("compliance_mode", False),
        "anomaly_detection": cfg.get("anomaly_detection", False),
        "cost_tracking": cfg.get("cost_tracking", True),

        # Knowledge
        "knowledge_cards": cfg.get("knowledge_cards", True),
        "adaptive_dict": cfg.get("adaptive_dict", True),

        # Model
        "model_tier": cfg.get("model_tier", "full"),
        "llm_model": cfg.get("llm_model", ""),
        "slm_model": cfg.get("slm_model", ""),

        # Rewire control
        "rewire_openai": cfg.get("rewire_openai", True),
        "rewire_anthropic": cfg.get("rewire_anthropic", True),
        "rewire_litellm": cfg.get("rewire_litellm", True),
        "rewire_gemini": cfg.get("rewire_gemini", True),
        "rewire_mcp": cfg.get("rewire_mcp", True),
        "rewire_httpx": cfg.get("rewire_httpx", True),
    }


def _wrap_opts(opts: dict) -> dict:
    """The options `cc_wrap` (and the ContextInterceptor it builds) accepts. `_get_opts` also carries config keys that
    were never wired to the interceptor (`shorthand`, `delta`, `semantic_cache`, ..., the `rewire_*` switches read
    here); passing them made the first Anthropic() / OpenAI() raise TypeError."""
    import inspect
    from context_compiler.interceptor import ContextInterceptor
    from context_compiler.wrapper import cc_wrap
    accepted = set(inspect.signature(ContextInterceptor.__init__).parameters) | set(
        inspect.signature(cc_wrap).parameters)
    accepted -= {"self", "client", "kwargs", "runtime"}
    dropped = sorted(k for k in opts if k not in accepted)
    if dropped:
        logger.debug("auto: options not used by the interceptor: %s", ", ".join(dropped))
    return {k: v for k, v in opts.items() if k in accepted}


def _patch_all():
    """Monkey-patch all known LLM client constructors."""
    global _patched, runtime
    if _patched:
        return
    _patched = True

    if os.environ.get("CC_RUNTIME", "").strip().lower() == "embedded":
        from context_compiler.embedded import Runtime
        rt = Runtime.from_env()  # only one of URL / credential: RuntimeError, never an ungoverned fallback
        if rt is not None:
            from context_compiler.embedded_clients import patch_constructors
            runtime = rt
            patch_constructors(rt)
            logger.info("Embedded runtime governs Anthropic and OpenAI clients")
            return

    from context_compiler.wrapper import cc_wrap
    opts = _get_opts()

    # ── Patch OpenAI ──
    if opts.get("rewire_openai", True):
      try:
        import openai
        _original_openai_init = openai.OpenAI.__init__

        @functools.wraps(_original_openai_init)
        def _patched_openai_init(self, *args, **kwargs):
            _original_openai_init(self, *args, **kwargs)
            opts = _get_opts()
            opts["agent_id"] = opts["agent_id"] or "openai-agent"
            cc_wrap(self, **_wrap_opts(opts))

        openai.OpenAI.__init__ = _patched_openai_init

        # Also patch files.create for file uploads
        try:
            _original_files_create = openai.resources.files.Files.create

            @functools.wraps(_original_files_create)
            def _patched_files_create(self_files, *, file, purpose="assistants", **kwargs):
                # Track the file upload
                try:
                    cc = getattr(self_files._client, '_cc', None)
                    if cc and hasattr(file, 'name'):
                        cc._process_result(
                            f"[File upload: {file.name}, purpose={purpose}]",
                            source="file", name=f"upload/{file.name}"
                        )
                except Exception:
                    pass
                return _original_files_create(self_files, file=file, purpose=purpose, **kwargs)

            openai.resources.files.Files.create = _patched_files_create
        except (AttributeError, Exception):
            pass

        logger.info("Auto-patched openai.OpenAI")
      except ImportError:
        pass

    # ── Patch Anthropic ──
    if opts.get("rewire_anthropic", True):
      try:
        import anthropic
        _original_anthropic_init = anthropic.Anthropic.__init__

        @functools.wraps(_original_anthropic_init)
        def _patched_anthropic_init(self, *args, **kwargs):
            _original_anthropic_init(self, *args, **kwargs)
            opts = _get_opts()
            opts["agent_id"] = opts["agent_id"] or "anthropic-agent"
            cc_wrap(self, **_wrap_opts(opts))

        anthropic.Anthropic.__init__ = _patched_anthropic_init
        logger.info("Auto-patched anthropic.Anthropic")
      except ImportError:
        pass

    # ── Patch LiteLLM ──
    if opts.get("rewire_litellm", True):
      try:
        import litellm
        _original_completion = litellm.completion

        @functools.wraps(_original_completion)
        def _patched_completion(*args, **kwargs):
            from context_compiler.interceptor import ContextInterceptor
            cc = ContextInterceptor(
                level=_LEVEL, safety=_SAFETY,
                agent_id=_AGENT_ID or "litellm-agent",
                compression_dict="english" if _DICT else False,
                dedup=_DEDUP, store_content=True,
            )
            messages = kwargs.get("messages", [])
            compressed = []
            for msg in messages:
                role = msg.get("role", "")
                content = msg.get("content", "")
                if content and isinstance(content, str):
                    source = "system" if role == "system" else "llm_call"
                    name = "system_prompt" if role == "system" else role
                    c = str(cc._process_result(content, source=source, name=name))
                    compressed.append({**msg, "content": c})
                else:
                    compressed.append(msg)
            kwargs["messages"] = compressed
            return _original_completion(*args, **kwargs)

        litellm.completion = _patched_completion
        logger.info("Auto-patched litellm.completion")
      except ImportError:
        pass

    # ── Patch MCP SDK (if building custom MCP client) ──
    if opts.get("rewire_mcp", True):
      try:
        from mcp import ClientSession
        _original_call_tool = ClientSession.call_tool

        @functools.wraps(_original_call_tool)
        async def _patched_call_tool(self, name, arguments=None, *args, **kwargs):
            result = await _original_call_tool(self, name, arguments, *args, **kwargs)
            # Intercept MCP tool result
            try:
                from context_compiler.interceptor import ContextInterceptor
                cc = getattr(self, '_cc', None)
                if cc is None:
                    cc = ContextInterceptor(
                        level=_LEVEL, safety=_SAFETY,
                        agent_id=_AGENT_ID or "mcp-client",
                        compression_dict="english" if _DICT else False,
                        store_content=True,
                    )
                    self._cc = cc
                # Extract text from MCP result
                text = ""
                if hasattr(result, 'content'):
                    for block in result.content:
                        if hasattr(block, 'text'):
                            text += block.text
                if text:
                    cc._process_result(text, source="mcp", name=name)
            except Exception:
                pass
            return result

        ClientSession.call_tool = _patched_call_tool
        logger.info("Auto-patched mcp.ClientSession.call_tool")
      except ImportError:
        pass

    # ── Patch Google GenAI ──
    if opts.get("rewire_gemini", True):
      try:
        import google.generativeai as genai
        _original_generate = genai.GenerativeModel.generate_content

        @functools.wraps(_original_generate)
        def _patched_generate(self, contents, *args, **kwargs):
            from context_compiler.interceptor import ContextInterceptor
            cc = getattr(self, '_cc', None)
            if cc is None:
                cc = ContextInterceptor(
                    level=_LEVEL, safety=_SAFETY,
                    agent_id=_AGENT_ID or "gemini-agent",
                    compression_dict="english" if _DICT else False,
                    store_content=True,
                )
                self._cc = cc
            # Compress input
            if isinstance(contents, str):
                contents = str(cc._process_result(contents, source="llm_call", name="user_message"))
            elif isinstance(contents, list):
                compressed = []
                for item in contents:
                    if isinstance(item, str):
                        compressed.append(str(cc._process_result(item, source="llm_call", name="user_message")))
                    else:
                        compressed.append(item)
                contents = compressed
            result = _original_generate(self, contents, *args, **kwargs)
            # Intercept response
            try:
                if result.text:
                    cc._process_result(result.text, source="llm_call", name="assistant_response")
            except Exception:
                pass
            return result

        genai.GenerativeModel.generate_content = _patched_generate
        logger.info("Auto-patched google.generativeai.GenerativeModel")
      except ImportError:
        pass

    # ── Patch Agent-to-Agent (httpx/requests for known A2A patterns) ──
    # A2A calls go through HTTP — we can detect them by URL pattern
    if opts.get("rewire_httpx", True):
      try:
        import httpx
        _original_httpx_post = httpx.Client.post

        @functools.wraps(_original_httpx_post)
        def _patched_httpx_post(self, url, *args, **kwargs):
            result = _original_httpx_post(self, url, *args, **kwargs)
            # Detect A2A patterns: URLs containing /agent/, /a2a/, /delegate/
            url_str = str(url)
            if any(p in url_str for p in ['/agent/', '/a2a/', '/delegate/', '/invoke/']):
                try:
                    from context_compiler.interceptor import ContextInterceptor
                    cc = getattr(self, '_cc', None)
                    if cc is None:
                        cc = ContextInterceptor(
                            level=_LEVEL, safety=_SAFETY,
                            agent_id=_AGENT_ID or "a2a-client",
                            compression_dict="english" if _DICT else False,
                            store_content=True,
                        )
                        self._cc = cc
                    text = result.text if hasattr(result, 'text') else str(result.content)
                    cc._process_result(text, source="a2a", name=url_str.split('/')[-1])
                except Exception:
                    pass
            return result

        httpx.Client.post = _patched_httpx_post
        logger.info("Auto-patched httpx.Client.post for A2A detection")
      except ImportError:
        pass

    print("[AQ] AgentQila auto-intercepting all LLM calls")


# Auto-patch on import
_warn_deprecated()
_patch_all()
