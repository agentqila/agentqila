"""Tokenizer adapter -- use the correct tokenizer per model for accurate token counting.

Different models use different tokenizers:
- OpenAI (GPT-4o, o3): tiktoken (cl100k_base or o200k_base)
- Anthropic (Claude): SentencePiece-based
- Google (Gemini): SentencePiece
- Local (Llama, Phi): various

This adapter tries to use the real tokenizer when available,
falling back to Rust cc-hir estimation or char/4.
"""
from __future__ import annotations
import logging
from typing import Optional

logger = logging.getLogger("context_compiler.tokenizer")

# Try importing real tokenizers
_tiktoken = None
_sentencepiece = None

try:
    import tiktoken
    _tiktoken = tiktoken
except ImportError:
    pass

try:
    import sentencepiece
    _sentencepiece = sentencepiece
except ImportError:
    pass

# Model -> tokenizer mapping
MODEL_TOKENIZER = {
    # OpenAI - tiktoken
    "gpt-4o": ("tiktoken", "o200k_base"),
    "gpt-4o-mini": ("tiktoken", "o200k_base"),
    "gpt-4-turbo": ("tiktoken", "cl100k_base"),
    "gpt-4.1": ("tiktoken", "o200k_base"),
    "gpt-4.1-mini": ("tiktoken", "o200k_base"),
    "gpt-4.1-nano": ("tiktoken", "o200k_base"),
    "o3": ("tiktoken", "o200k_base"),
    "o3-mini": ("tiktoken", "o200k_base"),
    "o4-mini": ("tiktoken", "o200k_base"),
    # Anthropic - approximate with cl100k_base or char-based
    "claude-opus": ("char_based", None),
    "claude-sonnet": ("char_based", None),
    "claude-haiku": ("char_based", None),
    # Google
    "gemini-2.5-pro": ("char_based", None),
    "gemini-2.5-flash": ("char_based", None),
}


class TokenizerAdapter:
    """Count tokens using the correct tokenizer for each model.

    Usage:
        ta = TokenizerAdapter(model="gpt-4o")
        count = ta.count_tokens("Hello world")  # Exact count via tiktoken

        ta2 = TokenizerAdapter(model="claude-sonnet")
        count2 = ta2.count_tokens("Hello world")  # Estimated via char/4
    """

    def __init__(self, model: str = ""):
        self.model = model
        self._encoder = None
        self._method = "char_based"

        # Try Rust first (fastest)
        self._rust_available = False
        try:
            from context_compiler._core import memory_ops
            self._rust_estimate = lambda text: memory_ops("estimate", text, None)["tokens"]
            self._rust_available = True
            self._method = "rust_hir"
        except ImportError:
            pass

        # Try model-specific tokenizer
        if model:
            self._setup_tokenizer(model)

    def _setup_tokenizer(self, model: str) -> None:
        """Set up the correct tokenizer for the model."""
        # Find tokenizer config
        config = None
        for key, conf in MODEL_TOKENIZER.items():
            if key in model.lower() or model.lower() in key:
                config = conf
                break

        if not config:
            return  # Use default

        tok_type, tok_name = config

        if tok_type == "tiktoken" and _tiktoken and tok_name:
            try:
                self._encoder = _tiktoken.get_encoding(tok_name)
                self._method = f"tiktoken:{tok_name}"
                logger.debug("Using tiktoken %s for %s", tok_name, model)
            except Exception as e:
                logger.debug("Failed to load tiktoken %s: %s", tok_name, e)

    def count_tokens(self, text: str) -> int:
        """Count tokens using the best available method."""
        if not text:
            return 0

        # Use real tokenizer if available
        if self._encoder:
            return len(self._encoder.encode(text))

        # Use Rust estimation
        if self._rust_available:
            return self._rust_estimate(text)

        # Fallback: char/4
        return max(1, len(text) // 4)

    def count_tokens_batch(self, texts: list) -> list:
        """Count tokens for multiple texts efficiently."""
        return [self.count_tokens(t) for t in texts]

    @property
    def method(self) -> str:
        """Which counting method is being used."""
        return self._method

    def info(self) -> dict:
        """Get tokenizer info."""
        return {
            "model": self.model,
            "method": self._method,
            "tiktoken_available": _tiktoken is not None,
            "sentencepiece_available": _sentencepiece is not None,
            "rust_available": self._rust_available,
        }


def count_tokens(text: str, model: str = "") -> int:
    """Quick helper: count tokens for text with optional model-specific counting."""
    adapter = TokenizerAdapter(model=model)
    return adapter.count_tokens(text)


def compare_estimators(text: str) -> dict:
    """Compare different token estimation methods on the same text."""
    results = {}

    # Char/4
    results["char_div_4"] = max(1, len(text) // 4)

    # Word * 1.33
    results["word_x_1.33"] = max(1, round(len(text.split()) * 1.33))

    # Rust cc-hir
    try:
        from context_compiler._core import memory_ops
        results["rust_hir"] = memory_ops("estimate", text, None)["tokens"]
    except ImportError:
        pass

    # tiktoken
    if _tiktoken:
        try:
            enc = _tiktoken.get_encoding("o200k_base")
            results["tiktoken_o200k"] = len(enc.encode(text))
        except Exception:
            pass
        try:
            enc = _tiktoken.get_encoding("cl100k_base")
            results["tiktoken_cl100k"] = len(enc.encode(text))
        except Exception:
            pass

    return results
