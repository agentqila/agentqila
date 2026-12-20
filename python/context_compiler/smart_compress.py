"""Smart Compress — auto-detect format and apply best compression strategy.

One function: smart_compress(text) → compressed text.
Detects JSON, YAML, XML, HTML, logs, code, natural language and applies
the optimal compression for each.
"""
from __future__ import annotations
import json
import re
import math


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return math.ceil(len(text.split()) * 1.33)


def _detect_format(text: str) -> str:
    """Auto-detect content format."""
    trimmed = text.strip()
    if trimmed.startswith("<!") or trimmed.startswith("<html") or "<body" in trimmed[:500].lower():
        return "html"
    if trimmed.startswith("<") and trimmed.endswith(">"):
        return "xml"
    if trimmed.startswith("{") or trimmed.startswith("["):
        try:
            json.loads(trimmed)
            return "json"
        except (json.JSONDecodeError, ValueError):
            pass
    if re.search(r'^\w+:\s*\n\s+\w+:', trimmed[:200], re.MULTILINE):
        return "yaml"
    if re.search(r'\d{4}[-/]\d{2}[-/]\d{2}.*(?:INFO|WARN|ERROR|DEBUG)', trimmed[:300]):
        return "logs"
    if re.search(r'(?:def |class |function |import |from |const |let |var )', trimmed[:300]):
        return "code"
    return "text"


def _compress_json(text: str) -> str:
    """Compress JSON: strip schema overhead, tabularize arrays."""
    try:
        data = json.loads(text.strip())
    except (json.JSONDecodeError, ValueError):
        return text

    if isinstance(data, list) and data and isinstance(data[0], dict):
        return _json_array_to_compact(data)
    if isinstance(data, dict):
        return _json_object_to_compact(data)
    return json.dumps(data, separators=(",", ":"))


def _json_array_to_compact(arr: list[dict]) -> str:
    """Convert JSON array of objects to compact table."""
    if not arr:
        return "[]"

    # Collect all keys
    all_keys = []
    seen = set()
    for item in arr:
        for k in item.keys():
            if k not in seen:
                all_keys.append(k)
                seen.add(k)

    # Find common values (same across all items)
    common = {}
    varying = []
    for key in all_keys:
        values = [item.get(key) for item in arr]
        if len(set(str(v) for v in values)) == 1 and len(arr) > 1:
            common[key] = values[0]
        else:
            varying.append(key)

    lines = []
    if common:
        pairs = [f"{k}={_compact_value(v)}" for k, v in common.items()]
        lines.append(f"[common] {', '.join(pairs)}")

    # Header
    cols = varying if varying else all_keys
    lines.append(" | ".join(cols))

    # Rows
    for item in arr:
        vals = [_compact_value(item.get(k, "-")) for k in cols]
        lines.append(" | ".join(vals))

    return "\n".join(lines)


def _json_object_to_compact(obj: dict, prefix: str = "") -> str:
    """Convert JSON object to compact key=value notation."""
    parts = []
    for k, v in obj.items():
        full_key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            parts.append(_json_object_to_compact(v, full_key))
        elif isinstance(v, list):
            if v and isinstance(v[0], dict):
                parts.append(f"{full_key}[{len(v)}]:\n{_json_array_to_compact(v)}")
            else:
                parts.append(f"{full_key}=[{', '.join(str(i) for i in v)}]")
        else:
            parts.append(f"{full_key}={_compact_value(v)}")
    return "\n".join(parts)


def _compact_value(v) -> str:
    """Render a value compactly."""
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "T" if v else "F"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and v == int(v):
            v = int(v)
        if isinstance(v, int) and abs(v) >= 1000:
            if abs(v) >= 1_000_000_000:
                return f"{v/1e9:.1f}B".replace(".0B", "B")
            if abs(v) >= 1_000_000:
                return f"{v/1e6:.1f}M".replace(".0M", "M")
            if abs(v) >= 1_000:
                return f"{v/1e3:.1f}k".replace(".0k", "k")
        return str(v)
    if isinstance(v, str):
        if len(v) > 50:
            return v[:47] + "..."
        return v
    return str(v)


def _compress_yaml(text: str) -> str:
    """Compress YAML: flatten nested structures to dot notation."""
    lines = text.strip().split("\n")
    result = []
    stack = []  # (indent_level, key)

    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(stripped)
        level = indent // 2

        # Pop stack to current level
        while len(stack) > level:
            stack.pop()

        if ":" in stripped:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()

            if value:
                # key: value pair
                path = ".".join([s[1] for s in stack] + [key])
                result.append(f"{path}={value}")
            else:
                # Nested key
                stack.append((level, key))
        elif stripped.startswith("- "):
            # List item
            item = stripped[2:].strip()
            parent = ".".join(s[1] for s in stack) if stack else "items"
            result.append(f"{parent}[]={item}")

    return "\n".join(result)


def _compress_xml(text: str) -> str:
    """Compress XML: strip tags, extract content in dot notation."""
    # Remove XML declaration and comments
    text = re.sub(r'<\?xml[^>]*\?>', '', text)
    text = re.sub(r'<!--[\s\S]*?-->', '', text)

    # Extract tag=content pairs
    parts = []
    for m in re.finditer(r'<(\w+)[^>]*>(.*?)</\1>', text, re.DOTALL):
        tag = m.group(1)
        content = m.group(2).strip()
        if "<" not in content:  # leaf node
            parts.append(f"{tag}={content}")
        else:
            # Nested — recurse (simple depth-1)
            for inner in re.finditer(r'<(\w+)[^>]*>(.*?)</\1>', content):
                parts.append(f"{tag}.{inner.group(1)}={inner.group(2).strip()}")

    if parts:
        return "\n".join(parts)
    # Fallback: strip all tags
    return re.sub(r'<[^>]+>', ' ', text).strip()


def _compress_logs(text: str) -> str:
    """Compress logs: normalize, group, count."""
    lines = text.strip().split("\n")
    if not lines:
        return text

    # Normalize: replace timestamps and variable parts
    def normalize(line: str) -> str:
        # Timestamps
        n = re.sub(r'\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}:\d{2}[.\d]*', '<TS>', line)
        # UUIDs
        n = re.sub(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', '<ID>', n)
        # IDs in paths: /users/123 → /users/<N>
        n = re.sub(r'/\d+', '/<N>', n)
        # Trailing numbers: 200 10ms → <N> <N>ms
        n = re.sub(r'\b\d+ms\b', '<N>ms', n)
        n = re.sub(r'\b\d{3}\b', '<N>', n)  # HTTP status codes
        # Large numbers
        n = re.sub(r'\b\d{4,}\b', '<N>', n)
        return n

    # Group by normalized form
    groups: dict[str, list[str]] = {}
    errors: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        if re.search(r'ERROR|FATAL|WARN|CRITICAL', line, re.IGNORECASE):
            errors.append(line)  # always keep errors
            continue
        norm = normalize(line)
        if norm not in groups:
            groups[norm] = []
        groups[norm].append(line)

    result = []
    # Errors first (always kept)
    for e in errors:
        result.append(f"! {e}")

    # Grouped patterns
    for norm, instances in sorted(groups.items(), key=lambda x: len(x[1]), reverse=True):
        if len(instances) == 1:
            result.append(instances[0])
        else:
            result.append(f"[{len(instances)}x] {instances[0]}")

    return "\n".join(result)


def _compress_text(text: str) -> str:
    """Compress natural language: shorthand + notation."""
    try:
        from context_compiler.shorthand import compress_shorthand
        result = compress_shorthand(text, "light")
    except ImportError:
        result = text

    try:
        from context_compiler.cc_notation import to_notation
        result2 = to_notation(result)
        if len(result2) < len(result):
            result = result2
    except ImportError:
        pass

    return result


def smart_compress(text: str) -> str:
    """Auto-detect format and apply best compression.

    Detects: JSON, YAML, XML, HTML, logs, code, natural language.
    Returns compressed text that LLMs understand perfectly.
    """
    if not text or len(text) < 30:
        return text

    fmt = _detect_format(text)

    if fmt == "html":
        # Use Rust HTML parser if available
        try:
            from context_compiler._core import ContextCompiler
            cc = ContextCompiler(level="O2", safety=True)
            result = cc.compile(text)
            compressed = result.output
            if len(compressed) < len(text):
                return _compress_text(compressed)  # apply text compression on top
            return compressed
        except ImportError:
            pass
        return _compress_text(re.sub(r'<[^>]+>', ' ', text))

    if fmt == "json":
        compressed = _compress_json(text)
        if len(compressed) < len(text) * 0.9:
            return compressed
        return text

    if fmt == "yaml":
        compressed = _compress_yaml(text)
        if len(compressed) < len(text):
            return compressed
        return text

    if fmt == "xml":
        compressed = _compress_xml(text)
        if len(compressed) < len(text) * 0.9:
            return compressed
        return text

    if fmt == "logs":
        compressed = _compress_logs(text)
        if len(compressed) < len(text):
            return compressed
        return text

    if fmt == "code":
        return text  # code is already dense

    # Natural language
    return _compress_text(text)


def smart_compress_with_info(text: str) -> dict:
    """Compress with detailed info about what was done."""
    fmt = _detect_format(text)
    compressed = smart_compress(text)
    original_tokens = _estimate_tokens(text)
    compressed_tokens = _estimate_tokens(compressed)
    savings = (1 - len(compressed) / max(len(text), 1)) * 100

    return {
        "original": text,
        "compressed": compressed,
        "format": fmt,
        "original_chars": len(text),
        "compressed_chars": len(compressed),
        "original_tokens": original_tokens,
        "compressed_tokens": compressed_tokens,
        "savings_pct": round(savings, 1),
        "strategy": {
            "html": "Rust HTML parser + text shorthand",
            "json": "schema dedup + tabularize",
            "yaml": "dot notation flatten",
            "xml": "tag extraction",
            "logs": "normalize + group + count",
            "code": "passthrough (already dense)",
            "text": "shorthand + AQ notation",
        }.get(fmt, "unknown"),
    }
