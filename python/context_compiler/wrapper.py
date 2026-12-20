"""Universal LLM client wrapper -- zero-config AQ integration.

Wraps any LLM client (OpenAI, Anthropic, Google, LiteLLM, Ollama) and
automatically intercepts every request and response. No decorators,
no intercept_value calls, no code changes.

Usage::

    from context_compiler import cc_wrap

    # OpenAI
    client = cc_wrap(openai.OpenAI())
    response = client.chat.completions.create(model="gpt-4o", messages=[...])

    # Anthropic
    client = cc_wrap(anthropic.Anthropic())
    response = client.messages.create(model="claude-sonnet-4-20250514", messages=[...])

    # With options
    client = cc_wrap(openai.OpenAI(), level="O2", safety=True, agent_id="my-agent")

    # That's it. Everything is intercepted:
    # - System prompt compressed
    # - User messages compressed
    # - Tool results compressed
    # - History deduplicated
    # - PII detected
    # - Metrics sent to dashboard
"""
from __future__ import annotations

import functools
import json
import logging
import time
import warnings
import weakref
from typing import Any

#: Extensions treated as binary even when their first bytes do not say so (the header sniff catches the rest).
_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".pdf", ".doc", ".docx", ".xls",
    ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".zip", ".tar", ".gz", ".7z", ".mp3", ".mp4", ".wav", ".mov",
})

logger = logging.getLogger("context_compiler.wrapper")


def cc_wrap(
    client: Any,
    *,
    level: str = "O2",
    safety: bool = True,
    agent_id: str = "",
    compression_dict: str | bool = "english",
    dedup: bool = True,
    store_content: bool = True,
    redact_pii: bool = False,
    guardrails: bool = False,
    compliance_mode: bool = False,
    lineage: bool = False,
    anomaly_detection: bool = False,
    runtime: Any = None,
    **kwargs: Any,
) -> Any:
    """Wrap any LLM client with AgentQila.

    ``runtime=`` (an ``embedded.Runtime``, shared mode): the client is governed by the embedded runtime instead
    (``runtime.wrap(client)``: the proxy's decisions in-process, compression at the workspace's level from the
    policy bundle); the other options do not apply. Anthropic and OpenAI clients only (anything else: TypeError).

    Supported clients:
    - openai.OpenAI / openai.AsyncOpenAI
    - anthropic.Anthropic / anthropic.AsyncAnthropic
    - google.generativeai (Gemini)
    - litellm
    - Any client with chat.completions.create or messages.create

    ``rules=[...]`` (or True for cc.config.json) guards ``client.messages.create`` (including ``stream=True``)
    of a sync Anthropic client with the guard rules (see docs/guard-rules.md); a blocked call raises
    GuardBlocked. A streamed request is released when the stream ends; streamed usage is not counted.
    NOT guarded: ``messages.stream()``, ``messages.batches``, ``client.beta.*`` and any other path (the wrapper
    warns once on first use of ``messages.stream`` / ``messages.batches``), and other clients (AsyncAnthropic,
    OpenAI, litellm, generic), which are wrapped without the guard and a warning.

    Returns a wrapped client that behaves identically but intercepts all data.
    """
    if runtime is not None:
        return runtime.wrap(client)

    from context_compiler.interceptor import ContextInterceptor

    # Auto-detect client type
    client_type = _detect_client_type(client)
    resolved_agent_id = agent_id or client_type or "cc-agent"

    if kwargs.get("rules") not in (None, False) and not _guards_messages(client, client_type):
        warnings.warn(
            "cc_wrap(rules=...) guards only the sync Anthropic client's messages.create; this client "
            f"({type(client).__name__}) is wrapped without the guard and the rules are not enforced.",
            stacklevel=2,
        )
        kwargs.pop("rules", None)
        kwargs.pop("rule_channels", None)

    # Create AQ interceptor
    cc = ContextInterceptor(
        level=level,
        safety=safety,
        agent_id=resolved_agent_id,
        compression_dict=compression_dict,
        dedup=dedup,
        store_content=store_content,
        redact_pii=redact_pii,
        guardrails=guardrails,
        compliance_mode=compliance_mode,
        lineage=lineage,
        anomaly_detection=anomaly_detection,
        **kwargs,
    )

    if client_type == "openai":
        return _wrap_openai(client, cc)
    elif client_type == "anthropic":
        return _wrap_anthropic(client, cc)
    elif client_type == "litellm":
        return _wrap_litellm(client, cc)
    else:
        # Generic -- try to wrap known methods
        return _wrap_generic(client, cc)


# ── AQ Helper (attached to client.cc) ──────────────────────────

def _file_label(file_name: str) -> str:
    """What is recorded instead of a file name: ``<8 hex of the keyed name digest>[.<ext>]`` (same name, same label,
    so repeats stay visible). ``file`` when the key or an older core is unavailable: never the name."""
    try:
        from context_compiler import _core
        from context_compiler.attachments import default_key_path
        from context_compiler.telemetry_guard import load_or_create_key
        key = load_or_create_key(default_key_path())
        label = _core.attach_file_label(key, file_name or "") if key else ""
        return label or "file"
    except Exception:
        return "file"


class CCHelper:
    """Helper methods attached to wrapped client as `client.cc`.

    Provides easy interception for tools, MCP, A2A, skills, memory —
    everything that happens OUTSIDE the LLM client call.

    Usage::

        client = cc_wrap(openai.OpenAI())

        # Register static content (compressed once, cached)
        client.cc.system("skills", open("skills.md").read())
        client.cc.system("claude_md", open("CLAUDE.md").read())

        # Wrap tool execution
        result = client.cc.tool("read_file")(read_file, path)
        # or as context manager:
        with client.cc.tool("read_file") as t:
            result = read_file(path)
            t.set(result)

        # MCP tool call
        result = client.cc.mcp("search")(mcp_client.call_tool, "search", query)

        # Agent-to-agent call
        result = client.cc.agent("researcher")(researcher.run, task)

        # Memory read/write
        result = client.cc.memory_read("recall")(memory.recall, topic)
        client.cc.memory_write("store")(memory.store, key, value)

        # Get stats
        print(client.cc.stats())
    """

    def __init__(self, interceptor):
        self._cc = interceptor
        self._registered_system: dict = {}
        self._current_span = None

    def new_run(self, name: str = "") -> None:
        """Start a new run (span). Call before each agent execution.

        Each run gets a unique ID in the dashboard.
        If a previous run was open, it's automatically closed.
        """
        # Close previous span
        if self._current_span:
            try:
                self._current_span.__exit__(None, None, None)
            except Exception:
                pass
        # Start new span
        run_name = name or self._cc.agent_id
        self._current_span = self._cc.span(run_name)
        self._current_span.__enter__()

    def end_run(self) -> None:
        """End the current run."""
        if self._current_span:
            try:
                self._current_span.__exit__(None, None, None)
            except Exception:
                pass
            self._current_span = None

    def system(self, name: str, content: str) -> str:
        """Register and compress a system-level content block.

        Use for skills.md, CLAUDE.md, AGENTS.md, tool definitions, etc.
        Content is compressed once and cached — subsequent calls with
        same name skip re-compression.

        Returns compressed content.
        """
        if name in self._registered_system:
            # Already registered — check if content changed
            prev_hash = hash(self._registered_system[name])
            if hash(content) == prev_hash:
                return self._registered_system[name]  # Cache hit

        compressed = str(self._cc._process_result(
            content, source="system", name=name
        ))
        self._registered_system[name] = compressed
        if self._cc._memory:
            self._cc._memory.mark_compressed(compressed)
        return compressed

    def file(self, path_or_content: str, name: str = "", source_name: str = "") -> str:
        """Intercept a file upload / file content.

        Text files (CSV, code, logs, JSON, YAML, Markdown) are compressed. Binary files (images, PDFs, Office
        documents, archives: a known header, a NUL byte, or a binary extension) go through as-is; only their
        extension and size are recorded. No file name is recorded for any file, text or binary: the trace gets
        ``upload/<8 hex of the keyed name digest>[.<ext>]``, because a name may itself be sensitive. Attachment
        optimization is separate work (docs/superpowers/specs/2026-10-17-attachment-aware-compilation-design.md).

        Usage::
            # From file path
            compressed = client.cc.file("path/to/document.md")

            # From content directly
            compressed = client.cc.file(csv_content, name="data.csv")
        """
        import os
        from context_compiler import _core
        content = path_or_content
        file_name = name

        # If it looks like a file path, read it
        if len(path_or_content) < 500 and os.path.exists(path_or_content):
            file_name = name or os.path.basename(path_or_content)
            ext = os.path.splitext(path_or_content)[1].lower()
            try:
                with open(path_or_content, "rb") as f:
                    head = f.read(65536)
            except Exception:
                return path_or_content
            sniff = getattr(_core, "attach_sniff", None)  # an older core has no sniff: judge by NUL byte alone
            binary = sniff(head)[2] if sniff is not None else b"\0" in head[:8192]
            if binary or ext in _BINARY_EXTENSIONS:
                size = os.path.getsize(path_or_content)
                label = ext.lstrip(".") if ext[1:].isalnum() and len(ext) <= 9 else "bin"
                self._cc._process_result(f"[Binary file: .{label}, {size:,} bytes]", source="file",
                                         name=f"upload/{_file_label(file_name)}")
                return path_or_content

            try:
                content = open(path_or_content, 'r', encoding='utf-8', errors='replace').read()
            except Exception as e:
                return path_or_content

        compressed = str(self._cc._process_result(
            content, source="file", name=f"upload/{_file_label(file_name)}"
        ))
        return compressed

    def tool(self, name: str, agent_prefix: str = ""):
        """Intercept a tool execution.

        Usage (call style)::
            result = client.cc.tool("read_file")(read_file, path)

        Usage (context manager)::
            with client.cc.tool("read_file") as t:
                result = read_file(path)
                t.set(result)
                # compressed result in t.compressed
        """
        full_name = f"{agent_prefix}/{name}" if agent_prefix else name
        return _ToolContext(self._cc, "tool", full_name)

    def mcp(self, name: str, agent_prefix: str = ""):
        """Intercept an MCP server tool call."""
        full_name = f"{agent_prefix}/{name}" if agent_prefix else name
        return _ToolContext(self._cc, "mcp", full_name)

    def agent(self, name: str, parent: str = ""):
        """Intercept a sub-agent or delegate call."""
        full_name = f"{parent}/{name}" if parent else name
        return _ToolContext(self._cc, "agent", full_name)

    def a2a(self, name: str, parent: str = ""):
        """Intercept an agent-to-agent call."""
        full_name = f"{parent}/{name}" if parent else name
        return _ToolContext(self._cc, "a2a", full_name)

    def rag(self, name: str = "retrieve"):
        """Intercept a RAG retrieval."""
        return _ToolContext(self._cc, "rag", name)

    def memory_read(self, name: str = "recall"):
        """Intercept a memory read."""
        return _ToolContext(self._cc, "memory_read", name)

    def memory_write(self, name: str = "store"):
        """Intercept a memory write."""
        return _ToolContext(self._cc, "memory_write", name)

    def callback(self, name: str = "callback"):
        """Intercept a callback/webhook result."""
        return _ToolContext(self._cc, "callback", name)

    def stats(self) -> dict:
        """Get AQ stats for this client."""
        result = {"features": {k: v for k, v in self._cc.features.items() if v}}
        if hasattr(self._cc, 'memory_summary'):
            result["memory"] = self._cc.memory_summary()
        result["registered_system"] = list(self._registered_system.keys())
        return result

    def close(self) -> None:
        """Stop the interceptor's guard rules threads (``client.cc_close()`` does this and also ends the span)."""
        self._cc.close()

    @property
    def interceptor(self):
        """Access the underlying ContextInterceptor."""
        return self._cc


class _ToolContext:
    """Context manager + callable for intercepting tool/MCP/agent calls.

    Two usage patterns:

    1. Call style: result = ctx(fn, *args, **kwargs)
    2. Context manager: with ctx as t: ... t.set(result)
    """

    def __init__(self, cc, source: str, name: str):
        self._cc = cc
        self._source = source
        self._name = name
        self.result = None
        self.compressed = None

    def __call__(self, fn, *args, **kwargs):
        """Call the function and intercept its result."""
        self.result = fn(*args, **kwargs)
        text = self.result if isinstance(self.result, str) else str(self.result)
        self.compressed = str(self._cc._process_result(text, source=self._source, name=self._name))
        return self.compressed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # If set() was called, result is already intercepted
        pass

    def set(self, result):
        """Set the result to intercept (for context manager usage)."""
        self.result = result
        text = result if isinstance(result, str) else str(result)
        self.compressed = str(self._cc._process_result(text, source=self._source, name=self._name))
        return self.compressed


# ── Detection ───────────────────────────────────────────────────


def _guards_messages(client: Any, client_type: str) -> bool:
    """True for a sync Anthropic client: the only one whose create the guard wraps."""
    if client_type != "anthropic":
        return False
    import inspect
    if type(client).__name__.startswith("Async"):
        return False
    create = getattr(getattr(client, "messages", None), "create", None)
    return create is not None and not inspect.iscoroutinefunction(create)


def _detect_client_type(client: Any) -> str:
    """Detect the LLM client type."""
    module = type(client).__module__ or ""
    name = type(client).__name__ or ""

    if "openai" in module or name in ("OpenAI", "AsyncOpenAI"):
        return "openai"
    if "anthropic" in module or name in ("Anthropic", "AsyncAnthropic"):
        return "anthropic"
    if "litellm" in module:
        return "litellm"
    if "google" in module or "genai" in module:
        return "google"

    # Check for known attributes
    if hasattr(client, "chat") and hasattr(client.chat, "completions"):
        return "openai"  # OpenAI-compatible
    if hasattr(client, "messages") and hasattr(client.messages, "create"):
        return "anthropic"

    return "generic"


# ── OpenAI Wrapper ──────────────────────────────────────────────


class _CCOpenAICompletions:
    """Wraps client.chat.completions with AQ interception."""

    def __init__(self, original_completions: Any, cc: Any) -> None:
        self._original = original_completions
        self._cc = cc

    def create(self, **kwargs: Any) -> Any:
        """Intercept chat.completions.create — compresses EVERYTHING."""
        messages = kwargs.get("messages", [])
        _call_count = getattr(self, '_call_count', 0) + 1
        self._call_count = _call_count
        is_first_call = _call_count == 1

        # ── 0. Cache alignment — reorder for maximum cache hits ──
        # Stable content (system, tool defs) goes FIRST, dynamic (user, tool results) AFTER
        if len(messages) > 2:
            stable = []    # system messages — cacheable
            dynamic = []   # everything else — changes per call
            last_user = None

            for msg in messages:
                role = msg.get("role", "")
                if role == "system":
                    stable.append(msg)
                elif role == "user" and msg == messages[-1]:
                    last_user = msg  # Keep current user message last
                else:
                    dynamic.append(msg)

            if stable and last_user:
                # Track cache alignment
                cached_tokens = sum(len(m.get("content", "")) // 4 for m in stable if isinstance(m.get("content"), str))
                total_tokens = sum(len(m.get("content", "")) // 4 for m in messages if isinstance(m.get("content", ""), str))

                # Check if this is a cache hit (same stable prefix as last call)
                stable_hash = hash(tuple(m.get("content", "") for m in stable))
                prev_hash = getattr(self, '_prev_stable_hash', None)
                is_cache_hit = prev_hash == stable_hash
                self._prev_stable_hash = stable_hash

                # Reorder: stable first, then dynamic, then current user message last
                messages = stable + dynamic + [last_user]

                # Track cache metrics
                self._cc._process_result(
                    f"[Cache: {cached_tokens} tokens stable, {'HIT' if is_cache_hit else 'MISS'}, {round(cached_tokens/max(total_tokens,1)*100)}% cacheable]",
                    source="system", name="cache_alignment"
                )

                if not hasattr(self, '_cache_hits'):
                    self._cache_hits = 0
                    self._cache_misses = 0
                if is_cache_hit:
                    self._cache_hits += 1
                else:
                    self._cache_misses += 1

        # ── 1. Intercept tool/function SCHEMAS (definitions) ──
        tools = kwargs.get("tools", None)
        if tools and is_first_call:
            schemas_text = json.dumps(tools, separators=(',', ':'))
            self._cc._process_result(schemas_text, source="system", name="tool_schemas")

        # ── 2. Compress all messages ──
        compressed_messages = []
        system_count = 0
        user_count = 0
        history_count = 0

        for i, msg in enumerate(messages):
            role = msg.get("role", "")
            content = msg.get("content", "")

            # Handle non-string content (multimodal, tool_calls, etc.)
            if not content or not isinstance(content, str):
                # Check for list content (Anthropic-style blocks in OpenAI)
                if isinstance(content, list):
                    compressed_blocks = []
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                            c = str(self._cc._process_result(block["text"], source="llm_call", name=role))
                            compressed_blocks.append({**block, "text": c})
                        else:
                            compressed_blocks.append(block)
                    compressed_messages.append({**msg, "content": compressed_blocks})
                else:
                    compressed_messages.append(msg)
                continue

            # Determine source type with fine-grained tracking
            if role == "system":
                system_count += 1
                if system_count == 1:
                    source, name = "system", "system_prompt"
                else:
                    # Additional system messages = skills, instructions, CLAUDE.md
                    source, name = "system", f"system_instructions_{system_count}"
            elif role == "user":
                user_count += 1
                if user_count == len([m for m in messages if m.get("role") == "user"]):
                    source, name = "llm_call", "user_message"  # Current/latest user msg
                else:
                    history_count += 1
                    source, name = "history", f"user_history_{history_count}"
            elif role == "assistant":
                # Check if this is history (not the last assistant msg)
                remaining_assistant = sum(1 for m in messages[i+1:] if m.get("role") == "assistant")
                if remaining_assistant > 0:
                    history_count += 1
                    source, name = "history", f"assistant_history_{history_count}"
                else:
                    source, name = "llm_call", "assistant_response"
            elif role in ("tool", "function"):
                source = "tool"
                name = msg.get("name", "") or msg.get("tool_call_id", "tool_result")
            else:
                source, name = "history", role

            compressed = str(self._cc._process_result(content, source=source, name=name))
            compressed_messages.append({**msg, "content": compressed})

        # ── 3. Call original with compressed messages ──
        kwargs["messages"] = compressed_messages
        start = time.perf_counter()
        try:
            response = self._original.create(**kwargs)
        except Exception as api_error:
            # Track failed/retried calls
            self._cc._process_result(
                f"[API Error: {type(api_error).__name__}: {str(api_error)[:200]}]",
                source="llm_call", name="error"
            )
            raise
        elapsed_ms = (time.perf_counter() - start) * 1000

        # ── 4. Intercept response (text + tool_calls) ──
        if hasattr(response, "choices") and response.choices:
            choice = response.choices[0]
            msg = getattr(choice, "message", None)
            if msg:
                # Text response
                if msg.content:
                    self._cc._process_result(msg.content, source="llm_call", name="assistant_response")

                # Tool calls in response (track what LLM wants to call)
                if hasattr(msg, "tool_calls") and msg.tool_calls:
                    for tc in msg.tool_calls:
                        fn = getattr(tc, "function", None)
                        if fn:
                            call_info = f"{fn.name}({fn.arguments[:200] if fn.arguments else ''})"
                            self._cc._process_result(call_info, source="llm_call", name=f"tool_call/{fn.name}")

        # ── 5. Track thinking/reasoning tokens ──
        if hasattr(response, 'usage') and response.usage:
            usage = response.usage
            thinking_tokens = getattr(usage, 'completion_tokens_details', None)
            if thinking_tokens and hasattr(thinking_tokens, 'reasoning_tokens'):
                reasoning = thinking_tokens.reasoning_tokens or 0
                if reasoning > 0:
                    self._cc._process_result(
                        f"[Reasoning: {reasoning} tokens used for chain-of-thought]",
                        source="llm_call", name="thinking_tokens"
                    )

        # ── 6. Track structured output schema ──
        response_format = kwargs.get("response_format", None)
        if response_format and isinstance(response_format, dict) and response_format.get("type") == "json_schema":
            schema_str = json.dumps(response_format.get("json_schema", {}), separators=(',', ':'))
            self._cc._process_result(schema_str, source="system", name="response_schema")

        # ── 7. Track caching (Anthropic-style cache_control in messages) ──
        cache_hits = sum(1 for m in messages if isinstance(m.get("content"), list)
                        and any(isinstance(b, dict) and b.get("cache_control") for b in m["content"]))
        if cache_hits > 0:
            self._cc._process_result(
                f"[Cache control: {cache_hits} blocks marked for caching]",
                source="system", name="cache_control"
            )

        logger.debug("OpenAI call completed in %.1fms", elapsed_ms)
        return response


class _CCOpenAIChat:
    """Wraps client.chat with AQ interception."""

    def __init__(self, original_chat: Any, cc: Any) -> None:
        self.completions = _CCOpenAICompletions(original_chat.completions, cc)


class _CCOpenAIEmbeddings:
    """Wraps client.embeddings with AQ tracking."""

    def __init__(self, original_embeddings, cc):
        self._original = original_embeddings
        self._cc = cc

    def create(self, **kwargs):
        """Track embedding API calls."""
        input_data = kwargs.get("input", "")
        model = kwargs.get("model", "")

        # Track input text
        if isinstance(input_data, str):
            self._cc._process_result(input_data, source="embedding", name=f"embed/{model}")
        elif isinstance(input_data, list):
            total_chars = sum(len(t) for t in input_data if isinstance(t, str))
            self._cc._process_result(
                f"[Embedding batch: {len(input_data)} texts, {total_chars} chars, model={model}]",
                source="embedding", name=f"embed_batch/{model}"
            )

        start = time.perf_counter()
        response = self._original.create(**kwargs)
        elapsed = (time.perf_counter() - start) * 1000

        # Track usage
        if hasattr(response, 'usage') and response.usage:
            self._cc._process_result(
                f"[Embedding result: {response.usage.total_tokens} tokens, {elapsed:.0f}ms]",
                source="embedding", name=f"embed_result/{model}"
            )

        return response


class _CCOpenAIAudio:
    """Wraps client.audio with AQ tracking."""

    def __init__(self, original_audio, cc):
        self._original = original_audio
        self._cc = cc
        # Proxy transcriptions and translations
        if hasattr(original_audio, 'transcriptions'):
            self.transcriptions = _CCOpenAITranscriptions(original_audio.transcriptions, cc)
        if hasattr(original_audio, 'translations'):
            self.translations = original_audio.translations
        if hasattr(original_audio, 'speech'):
            self.speech = original_audio.speech


class _CCOpenAITranscriptions:
    """Wraps client.audio.transcriptions."""

    def __init__(self, original, cc):
        self._original = original
        self._cc = cc

    def create(self, **kwargs):
        response = self._original.create(**kwargs)
        # Track transcription output
        text = getattr(response, 'text', str(response))
        if text:
            self._cc._process_result(text, source="audio", name="transcription")
        return response


def _wrap_openai(client: Any, cc: Any) -> Any:
    """Wrap an OpenAI client."""
    original_chat = client.chat
    client.chat = _CCOpenAIChat(original_chat, cc)
    client._cc = cc
    client._cc_original_chat = original_chat

    # Wrap embeddings
    if hasattr(client, 'embeddings'):
        original_embeddings = client.embeddings
        client.embeddings = _CCOpenAIEmbeddings(original_embeddings, cc)

    # Wrap audio (transcription)
    if hasattr(client, 'audio'):
        original_audio = client.audio
        client.audio = _CCOpenAIAudio(original_audio, cc)

    # Auto-start span
    span_ctx = cc.span(cc.agent_id)
    span_ctx.__enter__()
    client._cc_span = span_ctx

    # Add cleanup method
    def close_cc() -> None:
        try:
            span_ctx.__exit__(None, None, None)
        except Exception:
            pass
        cc.close()  # the interceptor is ours: stop its guard rules' threads

    client.cc_close = close_cc
    client.cc = CCHelper(cc)

    logger.info("Wrapped OpenAI client with AQ (agent=%s, level=%s)", cc.agent_id, cc.level)
    return client


# ── Anthropic Wrapper ───────────────────────────────────────────


class _ReleaseOnce:
    """Runs a release callable at most once; a failure is logged, never raised. Holds no reference to the stream,
    so a weakref.finalize on the stream can call it."""

    def __init__(self, fn: Any) -> None:
        self._fn = fn
        self._done = False

    def __call__(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            self._fn()
        except Exception:
            logger.warning("guard release failed", exc_info=True)


class _GuardedStream:
    """A provider stream that releases its guard request exactly once: when iteration ends or fails (also via
    next()), is broken off (the for loop drops its iterator; CPython finalizes the generator at once), or the
    stream is closed, its context exits, or it is collected unused. Everything else delegates to the stream."""

    def __init__(self, stream: Any, release: Any) -> None:
        self._stream = stream
        self._release = _ReleaseOnce(release)
        self._it = None
        self._finalizer = weakref.finalize(self, self._release)

    def _step(self) -> Any:
        try:
            if self._it is None:
                self._it = iter(self._stream)
            return next(self._it)
        except BaseException:  # StopIteration (the end) or a stream error
            self._release()
            raise

    def __next__(self) -> Any:
        return self._step()

    def __iter__(self):
        try:
            while True:
                try:
                    item = self._step()
                except StopIteration:
                    return
                yield item
        finally:
            self._release()

    def __enter__(self):
        entered = self._stream.__enter__() if hasattr(self._stream, "__enter__") else self._stream
        if entered is not self._stream:
            self._stream = entered
        return self

    def __exit__(self, *exc: Any) -> Any:
        try:
            if hasattr(self._stream, "__exit__"):
                return self._stream.__exit__(*exc)
        finally:
            self._release()

    def close(self) -> None:
        try:
            close = getattr(self._stream, "close", None)
            if close is not None:
                close()
        finally:
            self._release()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._stream, name)


class _CCAnthropicMessages:
    """Wraps client.messages with AQ interception."""

    def __init__(self, original_messages: Any, cc: Any) -> None:
        self._original = original_messages
        self._cc = cc
        self._warned: set = set()

    #: messages paths the guard does not cover; first use warns when a guard is active.
    _UNGUARDED = ("stream", "batches")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        attr = getattr(self._original, name)
        if (name in self._UNGUARDED and getattr(self._cc, "_rules_guard", None) is not None
                and name not in self._warned):
            self._warned.add(name)
            warnings.warn(
                f"client.messages.{name} bypasses the AgentQila guard rules: only messages.create "
                "(including stream=True) is guarded.", stacklevel=2)
        return attr

    def create(self, **kwargs: Any) -> Any:
        """Intercept messages.create -- compresses system + messages."""
        system = kwargs.get("system", "")
        messages = kwargs.get("messages", [])

        # Compress system prompt
        if system and isinstance(system, str):
            compressed_system = str(
                self._cc._process_result(
                    system, source="system", name="system_prompt"
                )
            )
            kwargs["system"] = compressed_system

        # Compress messages
        compressed_messages = []
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")

            if isinstance(content, str) and content:
                if role == "user":
                    source, name = "llm_call", "user_message"
                elif role == "assistant":
                    source, name = "llm_call", "assistant_response"
                else:
                    source, name = "tool", role

                compressed = str(
                    self._cc._process_result(content, source=source, name=name)
                )
                compressed_messages.append({**msg, "content": compressed})
            elif isinstance(content, list):
                # Anthropic multi-part content blocks
                compressed_blocks = self._compress_content_blocks(content)
                compressed_messages.append({**msg, "content": compressed_blocks})
            else:
                compressed_messages.append(msg)

        kwargs["messages"] = compressed_messages

        guard = getattr(self._cc, "_rules_guard", None)
        decision = None
        if guard is not None:
            kwargs, decision = self._cc._guard_call(kwargs)  # GuardBlocked propagates: nothing is sent
        try:
            response = self._original.create(**kwargs)
        except Exception:
            if decision is not None:
                _ReleaseOnce(lambda: guard.done(decision.run_id, decision.root_run_id, decision.request_id))()
            raise
        if decision is not None:
            if kwargs.get("stream"):
                # Released when the stream ends (usage arrives in the stream and is not counted).
                return _GuardedStream(response, lambda: guard.done(decision.run_id, decision.root_run_id,
                                                                   decision.request_id))
            guard.after(getattr(response, "usage", None), request_id=decision.request_id, run_id=decision.run_id,
                        root_run_id=decision.root_run_id, model=getattr(response, "model", None),
                        content=getattr(response, "content", None))

        # Intercept response
        if hasattr(response, "content") and response.content:
            for block in response.content:
                if hasattr(block, "text") and block.text:
                    self._cc._process_result(
                        block.text,
                        source="llm_call",
                        name="assistant_response",
                    )

            # Track thinking tokens (Claude extended thinking)
            if hasattr(response, 'usage'):
                cache_read = getattr(response.usage, 'cache_read_input_tokens', 0) or 0
                cache_create = getattr(response.usage, 'cache_creation_input_tokens', 0) or 0
                if cache_read > 0 or cache_create > 0:
                    self._cc._process_result(
                        f"[Cache: {cache_read} tokens read, {cache_create} tokens created]",
                        source="system", name="anthropic_cache"
                    )

        return response

    def _compress_content_blocks(self, blocks: list) -> list:
        """Compress Anthropic multi-part content blocks."""
        compressed_blocks = []
        for block in blocks:
            if not isinstance(block, dict):
                compressed_blocks.append(block)
                continue

            if block.get("type") == "text" and block.get("text"):
                compressed_text = str(
                    self._cc._process_result(
                        block["text"],
                        source="tool",
                        name=block.get("name", "content"),
                    )
                )
                compressed_blocks.append({**block, "text": compressed_text})
            elif block.get("type") == "tool_result":
                if isinstance(block.get("content"), str):
                    compressed_text = str(
                        self._cc._process_result(
                            block["content"],
                            source="tool",
                            name=block.get("tool_use_id", "tool"),
                        )
                    )
                    compressed_blocks.append(
                        {**block, "content": compressed_text}
                    )
                else:
                    compressed_blocks.append(block)
            else:
                compressed_blocks.append(block)

        return compressed_blocks


def _wrap_anthropic(client: Any, cc: Any) -> Any:
    """Wrap an Anthropic client."""
    original_messages = client.messages
    client.messages = _CCAnthropicMessages(original_messages, cc)
    client._cc = cc
    client._cc_original_messages = original_messages

    span_ctx = cc.span(cc.agent_id)
    span_ctx.__enter__()
    client._cc_span = span_ctx

    def close_cc() -> None:
        try:
            span_ctx.__exit__(None, None, None)
        except Exception:
            pass
        cc.close()  # the interceptor is ours: stop its guard rules' threads

    client.cc_close = close_cc
    client.cc = CCHelper(cc)

    logger.info("Wrapped Anthropic client with AQ (agent=%s, level=%s)", cc.agent_id, cc.level)
    return client


# ── LiteLLM Wrapper ─────────────────────────────────────────────


def _wrap_litellm(module: Any, cc: Any) -> Any:
    """Wrap the litellm module's completion function."""
    original_completion = module.completion

    @functools.wraps(original_completion)
    def wrapped_completion(**kwargs: Any) -> Any:
        messages = kwargs.get("messages", [])
        compressed = []
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if content and isinstance(content, str):
                if role == "system":
                    source = "system"
                elif role in ("user", "assistant"):
                    source = "llm_call"
                else:
                    source = "tool"
                name = "system_prompt" if role == "system" else role
                c = str(cc._process_result(content, source=source, name=name))
                compressed.append({**msg, "content": c})
            else:
                compressed.append(msg)
        kwargs["messages"] = compressed
        return original_completion(**kwargs)

    module.completion = wrapped_completion
    module._cc = cc
    return module


# ── Generic Wrapper ─────────────────────────────────────────────


def _wrap_generic(client: Any, cc: Any) -> Any:
    """Best-effort wrapping for unknown clients."""
    # Try OpenAI-compatible pattern
    if hasattr(client, "chat") and hasattr(client.chat, "completions"):
        return _wrap_openai(client, cc)
    # Try Anthropic-compatible pattern
    if hasattr(client, "messages") and hasattr(client.messages, "create"):
        return _wrap_anthropic(client, cc)
    logger.warning(
        "Unknown client type %s -- wrapping may not work. "
        "Use cc.intercept_request() manually.",
        type(client).__name__,
    )
    client._cc = cc
    return client
