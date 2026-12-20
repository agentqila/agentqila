"""Layer 2: Context-type-aware compression helpers."""
from __future__ import annotations
import json
from pathlib import Path
from context_compiler import ContextCompiler, CompileResult


def compress_messages(
    messages: list[dict],
    budget: int | None = None,
    level: str = "O2",
    min_quality: float = 0.98,
    task: str | None = None,
    preserve_recent: int = 4,
    preserve_system: bool = False,
) -> list[dict]:
    """Compress a conversation message list.

    Older turns are compressed; recent turns and optionally the system
    prompt are preserved verbatim.
    """
    if not messages:
        return []

    cc = ContextCompiler(level=level, budget=budget, min_quality=min_quality)

    # Separate system, older, recent
    system_msgs = [m for m in messages if m.get("role") == "system"]
    non_system = [m for m in messages if m.get("role") != "system"]

    if preserve_recent > 0 and len(non_system) > preserve_recent:
        older = non_system[:-preserve_recent]
        recent = non_system[-preserve_recent:]
    else:
        older = []
        recent = non_system

    result_messages = []

    # System prompt
    for msg in system_msgs:
        if preserve_system:
            result_messages.append(msg)
        else:
            compressed = cc.compile(msg["content"], task=task)
            result_messages.append({**msg, "content": compressed.output})

    # Older turns — compress into a summary
    if older:
        history_text = "\n".join(
            f"[{m.get('role', 'unknown')}]: {m.get('content', '')}" for m in older
        )
        compressed = cc.compile(history_text, task=task)
        result_messages.append({
            "role": "system",
            "content": f"[Conversation history (compressed)]:\n{compressed.output}",
        })

    # Recent turns — preserved verbatim
    result_messages.extend(recent)

    return result_messages


def compress_files(
    files: list[str] | dict[str, str],
    budget: int | None = None,
    min_quality: float = 0.98,
    task: str | None = None,
) -> CompileResult:
    """Compress multiple source files into optimized context.

    Accepts file paths (reads from disk) or a dict of {filename: content}.
    """
    cc = ContextCompiler(budget=budget, min_quality=min_quality)

    if isinstance(files, dict):
        parts = []
        for path, content in files.items():
            ext = Path(path).suffix.lstrip(".")
            lang = ext if ext else "text"
            parts.append(f"```{lang}\n# {path}\n{content}\n```")
        combined = "\n\n".join(parts)
    else:
        parts = []
        for path in files:
            content = Path(path).read_text(encoding="utf-8", errors="replace")
            ext = Path(path).suffix.lstrip(".")
            lang = ext if ext else "text"
            parts.append(f"```{lang}\n# {path}\n{content}\n```")
        combined = "\n\n".join(parts)

    return cc.compile(combined, task=task)


def compress_rag(
    chunks: list[str] | list[dict],
    budget: int | None = None,
    min_quality: float = 0.98,
    task: str | None = None,
) -> CompileResult:
    """Compress retrieved RAG chunks."""
    cc = ContextCompiler(budget=budget, min_quality=min_quality)

    parts = []
    if chunks and isinstance(chunks[0], dict):
        # Sort by score if available
        scored = sorted(chunks, key=lambda c: c.get("score", 0), reverse=True)
        for chunk in scored:
            source = chunk.get("metadata", {}).get("source", "unknown")
            parts.append(f"[Source: {source}]\n{chunk.get('content', '')}")
    else:
        for i, chunk in enumerate(chunks):
            parts.append(f"[Chunk {i+1}]\n{chunk}")

    combined = "\n\n".join(parts)
    return cc.compile(combined, task=task)


def compress_tool_result(
    output: str | dict | list,
    budget: int | None = None,
    min_quality: float = 0.98,
    tool_name: str | None = None,
) -> CompileResult:
    """Compress a tool call result."""
    cc = ContextCompiler(budget=budget, min_quality=min_quality)

    if isinstance(output, (dict, list)):
        text = json.dumps(output, indent=2, default=str)
    else:
        text = str(output)

    return cc.compile(text, task=tool_name)


def score_for_rag(
    chunks: list[str],
    relevance_scores: list[float],
    level: str = "O2",
) -> list[dict]:
    """Re-rank RAG chunks by relevance * compressibility.

    Chunks that are both relevant AND compress well score highest --
    they deliver more information per token to the LLM.
    """
    from context_compiler._core import ContextCompiler
    compiler = ContextCompiler(level=level, safety=True)
    scored = []
    for chunk, rel in zip(chunks, relevance_scores):
        result = compiler.compile(chunk)
        original_tokens = result.stats.input_tokens
        compressed_tokens = result.stats.output_tokens
        compressibility = 1.0 - (compressed_tokens / max(original_tokens, 1))
        info_density = rel * (1.0 + compressibility)
        scored.append({
            "chunk": chunk,
            "relevance": round(rel, 4),
            "compressibility": round(compressibility, 4),
            "score": round(info_density, 4),
            "compressed_tokens": compressed_tokens,
            "original_tokens": original_tokens,
        })
    return sorted(scored, key=lambda x: x["score"], reverse=True)
