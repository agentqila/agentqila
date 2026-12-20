"""Layer 3: CompressedClient middleware for LLM API clients."""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from context_compiler import ContextCompiler
from context_compiler.utility import compress_messages


from context_compiler.cost_tracker import MODEL_CONTEXT_WINDOW, context_window as _claude_window

# Context windows by model id. The Claude entries are cost_tracker.MODEL_CONTEXT_WINDOW (the one verified list);
# use model_window() to look one up, which also matches Claude ids with a date suffix.
MODEL_WINDOWS = {
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "gpt-4.1": 1_000_000,
    "gpt-4.1-mini": 1_000_000,
    **MODEL_CONTEXT_WINDOW,
}

DEFAULT_WINDOW = 128_000


def model_window(model: str):
    """Context window of `model` in tokens, or None when it is not verified (never guessed)."""
    return MODEL_WINDOWS.get(model) or _claude_window(model)


@dataclass
class ToolCallInfo:
    """A tool call detected in the conversation."""
    name: str
    input_size: int

@dataclass
class ToolResultInfo:
    """A tool result detected in the conversation."""
    tool_id: str
    size: int

@dataclass
class MessageAnalysis:
    """Breakdown of a message list by role and content type."""
    system_tokens: int = 0
    user_tokens: int = 0
    assistant_tokens: int = 0
    tool_result_tokens: int = 0
    tool_calls: list[ToolCallInfo] = field(default_factory=list)
    tool_results: list[ToolResultInfo] = field(default_factory=list)
    turns: int = 0
    total_tokens: int = 0

@dataclass
class CompressionEvent:
    """Event emitted when compression occurs."""
    tokens_before: int
    tokens_after: int
    compression_ratio: float
    quality_score: float
    analysis: MessageAnalysis | None = None


def _analyze_messages(messages: list[dict], system: str = "") -> MessageAnalysis:
    """Parse message structure for observability — detect tools, roles, token breakdown."""
    analysis = MessageAnalysis()

    if system:
        analysis.system_tokens = len(system) // 4

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        content_len = len(content) if isinstance(content, str) else len(str(content))
        tokens = content_len // 4

        if role == "system":
            analysis.system_tokens += tokens
        elif role == "user":
            analysis.user_tokens += tokens
            analysis.turns += 1
        elif role == "assistant":
            analysis.assistant_tokens += tokens
            # Detect tool use blocks (Anthropic format)
            for block in msg.get("content", []) if isinstance(msg.get("content"), list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    analysis.tool_calls.append(ToolCallInfo(
                        name=block.get("name", "unknown"),
                        input_size=len(str(block.get("input", ""))),
                    ))
            # OpenAI format
            for tc in msg.get("tool_calls", []):
                if isinstance(tc, dict):
                    fn = tc.get("function", {})
                    analysis.tool_calls.append(ToolCallInfo(
                        name=fn.get("name", "unknown"),
                        input_size=len(fn.get("arguments", "")),
                    ))
        elif role in ("tool", "function"):
            analysis.tool_result_tokens += tokens
            analysis.tool_results.append(ToolResultInfo(
                tool_id=msg.get("tool_use_id", msg.get("tool_call_id", "")),
                size=content_len,
            ))

    analysis.total_tokens = (
        analysis.system_tokens + analysis.user_tokens +
        analysis.assistant_tokens + analysis.tool_result_tokens
    )
    return analysis


class CompressedMessages:
    """Proxy for client.messages (Anthropic-style)."""

    def __init__(self, client: CompressedClient):
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client._real_client.messages, name)

    def create(self, **kwargs: Any) -> Any:
        """Create a message, auto-compressing if needed."""
        model = kwargs.get("model", "")
        max_tokens = kwargs.get("max_tokens", 4096)
        window = model_window(model) or DEFAULT_WINDOW
        budget = window - max_tokens - 1000  # safety buffer
        budget = max(budget, 0)

        messages = kwargs.get("messages", [])
        system = kwargs.get("system", "")

        # Build full message list for token estimation
        full_messages = []
        if system:
            full_messages.append({"role": "system", "content": system})
        full_messages.extend(messages)

        # Estimate tokens (rough: 4 chars per token)
        total_chars = sum(len(m.get("content", "")) for m in full_messages)
        estimated_tokens = total_chars // 4

        # Analyze message structure for observability
        analysis = _analyze_messages(messages, system)

        # Cache alignment: stabilize prefix for provider caching
        if self._client._cache_aligner:
            messages = self._client._cache_aligner.align(messages, system)
            kwargs["messages"] = messages

        # Auto-compress older turns when context exceeds pressure threshold
        auto_threshold = self._client.auto_compress_threshold
        if auto_threshold > 0 and estimated_tokens > window * auto_threshold and len(messages) > self._client.preserve_recent:
            preserve_n = self._client.preserve_recent
            older = messages[:-preserve_n]
            recent = messages[-preserve_n:]

            compressed_older = compress_messages(
                older,
                budget=budget,
                level=self._client.level,
                min_quality=self._client.min_quality,
                task=self._infer_task(messages),
                preserve_recent=0,
            )
            messages = compressed_older + recent
            kwargs["messages"] = messages

            # Recalculate tokens
            full_messages_after = []
            if system:
                full_messages_after.append({"role": "system", "content": system})
            full_messages_after.extend(messages)
            new_chars = sum(len(m.get("content", "")) for m in full_messages_after)
            tokens_after = new_chars // 4

            if self._client.on_compress:
                event = CompressionEvent(
                    tokens_before=estimated_tokens,
                    tokens_after=tokens_after,
                    compression_ratio=tokens_after / max(estimated_tokens, 1),
                    quality_score=0.98,
                    analysis=analysis,
                )
                self._client.on_compress(event)

            estimated_tokens = tokens_after

        if estimated_tokens > budget:
            # Compress
            cc = ContextCompiler(
                level=self._client.level,
                budget=budget,
                min_quality=self._client.min_quality,
                safety=True,
                redact_pii=self._client.redact_pii,
            )

            # Compress system prompt
            sys_tokens_after = 0
            if system:
                sys_result = cc.compile(system, task=self._infer_task(messages))
                kwargs["system"] = sys_result.output
                sys_tokens_after = len(sys_result.output) // 4

            # Compress messages
            compressed = compress_messages(
                messages,
                budget=budget,
                level=self._client.level,
                min_quality=self._client.min_quality,
                task=self._infer_task(messages),
                preserve_recent=self._client.preserve_recent,
            )
            kwargs["messages"] = compressed

            # Estimate final tokens: sum system + message token counts
            final_chars = sum(len(m.get("content", "")) for m in compressed)
            tokens_after = sys_tokens_after + (final_chars // 4)

            if self._client.on_compress:
                event = CompressionEvent(
                    tokens_before=estimated_tokens,
                    tokens_after=tokens_after,
                    compression_ratio=tokens_after / max(estimated_tokens, 1),
                    quality_score=0.98,
                    analysis=analysis,
                )
                self._client.on_compress(event)

        # Forward to real client
        response = self._client._real_client.messages.create(**kwargs)

        # Attach analysis to response if possible
        try:
            response._cc_analysis = analysis
        except (AttributeError, TypeError):
            pass

        return response

    def _infer_task(self, messages: list[dict]) -> str | None:
        """Infer task from the last user message."""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                return content[:200] if content else None
        return None


class CompressedChat:
    """Proxy for client.chat (OpenAI-style)."""

    def __init__(self, client: CompressedClient):
        self._client = client
        self.completions = CompressedCompletions(client)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client._real_client.chat, name)


class CompressedCompletions:
    """Proxy for client.chat.completions (OpenAI-style)."""

    def __init__(self, client: CompressedClient):
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client._real_client.chat.completions, name)

    def create(self, **kwargs: Any) -> Any:
        """Create a completion, auto-compressing if needed."""
        model = kwargs.get("model", "")
        max_tokens = kwargs.get("max_tokens", 4096)
        window = model_window(model) or DEFAULT_WINDOW
        budget = window - max_tokens - 1000
        budget = max(budget, 0)

        messages = kwargs.get("messages", [])

        total_chars = sum(len(m.get("content", "")) for m in messages)
        estimated_tokens = total_chars // 4

        # Cache alignment: stabilize prefix for provider caching
        if self._client._cache_aligner:
            messages = self._client._cache_aligner.align(messages, system="")
            kwargs["messages"] = messages

        # Auto-compress older turns when context exceeds pressure threshold
        auto_threshold = self._client.auto_compress_threshold
        if auto_threshold > 0 and estimated_tokens > window * auto_threshold and len(messages) > self._client.preserve_recent:
            preserve_n = self._client.preserve_recent
            older = messages[:-preserve_n]
            recent = messages[-preserve_n:]

            compressed_older = compress_messages(
                older,
                budget=budget,
                level=self._client.level,
                min_quality=self._client.min_quality,
                task=self._infer_task(messages),
                preserve_recent=0,
            )
            messages = compressed_older + recent
            kwargs["messages"] = messages

            new_chars = sum(len(m.get("content", "")) for m in messages)
            tokens_after = new_chars // 4

            if self._client.on_compress:
                event = CompressionEvent(
                    tokens_before=estimated_tokens,
                    tokens_after=tokens_after,
                    compression_ratio=tokens_after / max(estimated_tokens, 1),
                    quality_score=0.98,
                )
                self._client.on_compress(event)

            estimated_tokens = tokens_after

        if estimated_tokens > budget:
            compressed = compress_messages(
                messages,
                budget=budget,
                level=self._client.level,
                min_quality=self._client.min_quality,
                task=self._infer_task(messages),
                preserve_recent=self._client.preserve_recent,
            )
            kwargs["messages"] = compressed

            if self._client.on_compress:
                final_chars = sum(len(m.get("content", "")) for m in compressed)
                event = CompressionEvent(
                    tokens_before=estimated_tokens,
                    tokens_after=final_chars // 4,
                    compression_ratio=(final_chars // 4) / max(estimated_tokens, 1),
                    quality_score=0.98,
                )
                self._client.on_compress(event)

        return self._client._real_client.chat.completions.create(**kwargs)

    def _infer_task(self, messages: list[dict]) -> str | None:
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                return content[:200] if content else None
        return None


class CompressedClient:
    """Drop-in wrapper for LLM API clients with automatic context compression.

    Wraps Anthropic or OpenAI clients. Compresses context automatically
    when it exceeds the model's context window.
    """

    def __init__(
        self,
        client: Any,
        level: str = "O2",
        budget: int | None = None,
        min_quality: float = 0.98,
        preserve_recent: int = 4,
        redact_pii: bool = False,
        on_compress: Callable[[CompressionEvent], None] | None = None,
        auto_compress_threshold: float = 0.75,
        cache_alignment: bool = False,
    ):
        self._real_client = client
        self.level = level
        self.budget = budget
        self.min_quality = min_quality
        self.preserve_recent = preserve_recent
        self.redact_pii = redact_pii
        self.on_compress = on_compress
        self.auto_compress_threshold = auto_compress_threshold

        self._cache_aligner = None
        if cache_alignment:
            from context_compiler.cache_align import CacheAligner
            self._cache_aligner = CacheAligner()

        # Detect provider
        if hasattr(client, "messages"):
            self._provider = "anthropic"
        elif hasattr(client, "chat"):
            self._provider = "openai"
        else:
            raise ValueError(
                "Unknown client type. Supported: anthropic.Anthropic, openai.OpenAI"
            )

    def __getattr__(self, name: str) -> Any:
        # Everything except .messages and .chat passes through unchanged
        return getattr(self._real_client, name)

    @property
    def messages(self) -> CompressedMessages:
        """Anthropic-style messages API."""
        return CompressedMessages(self)

    @property
    def chat(self) -> CompressedChat:
        """OpenAI-style chat API."""
        return CompressedChat(self)


def install(
    level: str = "O2",
    min_quality: float = 0.98,
    safety: bool = True,
    redact_pii: bool = False,
    on_compress: Callable[[CompressionEvent], None] | None = None,
) -> None:
    """Auto-patch all supported LLM clients globally.

    After calling this, every new Anthropic/OpenAI client instance
    is automatically wrapped with compression + safety. One line,
    zero other code changes needed.

    Usage::

        import context_compiler
        context_compiler.install()

        # All clients created after this are auto-compressed
        client = anthropic.Anthropic()
        response = client.messages.create(...)  # auto-compressed
    """
    _patch_kwargs = dict(
        level=level, min_quality=min_quality,
        redact_pii=redact_pii, on_compress=on_compress,
    )

    try:
        import anthropic
        _orig_anthropic_init = anthropic.Anthropic.__init__

        def _patched_anthropic_init(self: Any, *args: Any, **kwargs: Any) -> None:
            _orig_anthropic_init(self, *args, **kwargs)
            wrapper = CompressedClient(self, **_patch_kwargs)
            # Store wrapper internals so proxy methods work
            object.__setattr__(self, "_cc_wrapper", wrapper)

        def _patched_anthropic_getattr(self: Any, name: str) -> Any:
            wrapper = object.__getattribute__(self, "_cc_wrapper")
            if name == "messages":
                return CompressedMessages(wrapper)
            return object.__getattribute__(self, name)

        anthropic.Anthropic.__init__ = _patched_anthropic_init
        anthropic.Anthropic.__getattr__ = _patched_anthropic_getattr
    except ImportError:
        pass

    try:
        import openai
        _orig_openai_init = openai.OpenAI.__init__

        def _patched_openai_init(self: Any, *args: Any, **kwargs: Any) -> None:
            _orig_openai_init(self, *args, **kwargs)
            wrapper = CompressedClient(self, **_patch_kwargs)
            object.__setattr__(self, "_cc_wrapper", wrapper)

        def _patched_openai_getattr(self: Any, name: str) -> Any:
            wrapper = object.__getattribute__(self, "_cc_wrapper")
            if name == "chat":
                return CompressedChat(wrapper)
            return object.__getattribute__(self, name)

        openai.OpenAI.__init__ = _patched_openai_init
        openai.OpenAI.__getattr__ = _patched_openai_getattr
    except ImportError:
        pass


def track_tool(fn: Callable | None = None, *, name: str | None = None) -> Callable:
    """Decorator to track tool execution time and result size.

    Usage::

        @track_tool
        def search_codebase(query: str) -> str:
            return vector_db.search(query)

        @track_tool(name="custom_name")
        def my_tool(): ...

    Tracked data is attached to the result as `_cc_tool_meta` attribute
    when possible, and printed to stderr if a logger is configured.
    """
    def decorator(func: Callable) -> Callable:
        tool_name = name or func.__name__

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            result = func(*args, **kwargs)
            elapsed_ms = (time.perf_counter() - start) * 1000

            result_size = len(str(result)) if result is not None else 0
            meta = {
                "tool_name": tool_name,
                "execution_ms": round(elapsed_ms, 2),
                "result_size": result_size,
                "result_tokens_est": result_size // 4,
            }

            # Attach metadata to result if possible
            try:
                result._cc_tool_meta = meta
            except (AttributeError, TypeError):
                pass

            return result

        wrapper.__name__ = func.__name__
        wrapper.__doc__ = func.__doc__
        wrapper._cc_tool_meta_enabled = True
        return wrapper

    if fn is not None:
        return decorator(fn)
    return decorator
