"""Streaming compression -- compress tokens as they stream in.

Instead of waiting for the full response, compresses incrementally.
Useful for real-time agent loops where latency matters.
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional


@dataclass
class StreamChunk:
    """A chunk of streamed content."""
    text: str
    tokens: int
    compressed_text: str
    compressed_tokens: int
    cumulative_tokens: int
    cumulative_saved: int
    latency_ms: float


class StreamingCompressor:
    """Compress content as it streams in, chunk by chunk.

    Usage:
        sc = StreamingCompressor(dict_compress=True, shorthand=True)

        for chunk in response_stream:
            compressed = sc.feed(chunk)
            yield compressed.compressed_text

        stats = sc.finalize()
    """

    def __init__(self, buffer_size: int = 256, dict_compress: bool = True,
                 shorthand: bool = True):
        self._buffer = ""
        self._buffer_size = buffer_size
        self._dict_compress = dict_compress
        self._shorthand = shorthand
        self._total_input = 0
        self._total_output = 0
        self._chunks: list[StreamChunk] = []
        self._start_time = time.perf_counter()

        # Load compressors
        self._rust_available = False
        try:
            from context_compiler._core import dict_compress as _dc, shorthand_compress as _sc
            self._dc = _dc
            self._sc = _sc
            self._rust_available = True
        except ImportError:
            pass

    def feed(self, text: str) -> StreamChunk:
        """Feed a chunk of text. Returns compressed chunk.

        Buffers small chunks and flushes when buffer is full,
        to avoid compressing single words (shorthand needs word boundaries).
        """
        self._buffer += text

        # Flush when buffer is large enough or contains sentence boundaries
        if len(self._buffer) >= self._buffer_size or self._buffer.rstrip().endswith(('.', '!', '?', '\n')):
            return self._flush()

        # Return passthrough for small chunks
        input_tokens = max(1, len(text) // 4)
        self._total_input += input_tokens
        self._total_output += input_tokens
        return StreamChunk(
            text=text, tokens=input_tokens,
            compressed_text=text, compressed_tokens=input_tokens,
            cumulative_tokens=self._total_output,
            cumulative_saved=self._total_input - self._total_output,
            latency_ms=0.0,
        )

    def _flush(self) -> StreamChunk:
        """Compress and emit the buffer."""
        if not self._buffer:
            return StreamChunk("", 0, "", 0, self._total_output, self._total_input - self._total_output, 0.0)

        start = time.perf_counter()
        text = self._buffer
        self._buffer = ""

        input_tokens = max(1, len(text) // 4)
        compressed = text

        if self._rust_available:
            if self._dict_compress:
                compressed = self._dc(compressed)
            if self._shorthand:
                compressed = self._sc(compressed)

        output_tokens = max(1, len(compressed) // 4)
        elapsed = (time.perf_counter() - start) * 1000

        self._total_input += input_tokens
        self._total_output += output_tokens

        chunk = StreamChunk(
            text=text, tokens=input_tokens,
            compressed_text=compressed, compressed_tokens=output_tokens,
            cumulative_tokens=self._total_output,
            cumulative_saved=self._total_input - self._total_output,
            latency_ms=elapsed,
        )
        self._chunks.append(chunk)
        return chunk

    def finalize(self) -> dict:
        """Flush remaining buffer and return final stats."""
        if self._buffer:
            self._flush()

        elapsed = (time.perf_counter() - self._start_time) * 1000
        return {
            "total_input_tokens": self._total_input,
            "total_output_tokens": self._total_output,
            "tokens_saved": self._total_input - self._total_output,
            "savings_pct": round((1 - self._total_output / max(self._total_input, 1)) * 100, 1),
            "chunks_processed": len(self._chunks),
            "total_latency_ms": round(elapsed, 2),
            "avg_chunk_latency_ms": round(sum(c.latency_ms for c in self._chunks) / max(len(self._chunks), 1), 2),
        }

    def wrap_stream(self, stream: Iterator[str]) -> Iterator[str]:
        """Wrap a text stream with compression. Drop-in replacement."""
        for chunk in stream:
            result = self.feed(chunk)
            yield result.compressed_text
        # Final flush
        if self._buffer:
            result = self._flush()
            yield result.compressed_text
