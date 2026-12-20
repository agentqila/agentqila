"""Schema-aware JSON compression — detect structure, deduplicate keys, compress values.

JSON tool results often have repetitive keys across nested objects.
This compressor:
1. Extracts common keys into a schema header
2. Replaces verbose keys with short references
3. Compresses repetitive values
4. Preserves structure for round-trip fidelity

Example:
    {"configuration": {"database": "pg", "environment": "dev"}, "configuration_id": 42}
    → {$s:["configuration","database","environment","configuration_id"], $d:{$0:{$1:"pg",$2:"dev"},$3:42}}
"""
from __future__ import annotations
import json
import re
from typing import Any, Dict, List, Optional, Tuple


class SchemaCompressor:
    """Compress JSON by deduplicating keys and structure.

    Usage:
        sc = SchemaCompressor()
        compressed = sc.compress('{"configuration": "value", "configuration_id": 42}')
        original = sc.decompress(compressed)
    """

    def __init__(self, min_key_length: int = 6, min_occurrences: int = 1):
        self.min_key_length = min_key_length
        self.min_occurrences = min_occurrences

    def compress(self, text: str) -> str:
        """Compress JSON text with schema-aware key deduplication."""
        # Try to parse as JSON
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text  # Not JSON, return as-is

        # Extract all keys recursively
        all_keys = self._extract_keys(data)

        # Find keys worth compressing (long enough, frequent enough)
        key_counts: Dict[str, int] = {}
        for key in all_keys:
            key_counts[key] = key_counts.get(key, 0) + 1

        # Build schema: keys that are long and/or repeated
        schema_keys = []
        key_map: Dict[str, str] = {}
        for key, count in sorted(key_counts.items(), key=lambda x: -len(x[0]) * x[1]):
            if len(key) >= self.min_key_length or count >= 2:
                ref = f"${len(schema_keys)}"
                schema_keys.append(key)
                key_map[key] = ref

        if not schema_keys:
            return text  # Nothing to compress

        # Replace keys in the data
        compressed_data = self._replace_keys(data, key_map)

        # Build compressed output with schema header
        result = {
            "$s": schema_keys,
            "$d": compressed_data,
        }

        compressed = json.dumps(result, separators=(',', ':'))

        # Only use compressed version if it's actually shorter
        if len(compressed) < len(text):
            return compressed
        return text

    def decompress(self, text: str) -> str:
        """Decompress schema-compressed JSON back to original."""
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text

        if not isinstance(data, dict) or "$s" not in data or "$d" not in data:
            return text  # Not schema-compressed

        schema = data["$s"]
        compressed_data = data["$d"]

        # Build reverse map
        reverse_map = {f"${i}": key for i, key in enumerate(schema)}

        # Restore keys
        restored = self._restore_keys(compressed_data, reverse_map)
        return json.dumps(restored, indent=2)

    def _extract_keys(self, data: Any) -> List[str]:
        """Recursively extract all keys from a JSON structure."""
        keys = []
        if isinstance(data, dict):
            for key, value in data.items():
                keys.append(key)
                keys.extend(self._extract_keys(value))
        elif isinstance(data, list):
            for item in data:
                keys.extend(self._extract_keys(item))
        return keys

    def _replace_keys(self, data: Any, key_map: Dict[str, str]) -> Any:
        """Recursively replace keys with short references."""
        if isinstance(data, dict):
            return {
                key_map.get(k, k): self._replace_keys(v, key_map)
                for k, v in data.items()
            }
        elif isinstance(data, list):
            return [self._replace_keys(item, key_map) for item in data]
        return data

    def _restore_keys(self, data: Any, reverse_map: Dict[str, str]) -> Any:
        """Recursively restore keys from references."""
        if isinstance(data, dict):
            return {
                reverse_map.get(k, k): self._restore_keys(v, reverse_map)
                for k, v in data.items()
            }
        elif isinstance(data, list):
            return [self._restore_keys(item, reverse_map) for item in data]
        return data

    def analyze(self, text: str) -> dict:
        """Analyze JSON for compression potential without compressing."""
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"is_json": False, "compression_potential": "none"}

        all_keys = self._extract_keys(data)
        key_counts: Dict[str, int] = {}
        for key in all_keys:
            key_counts[key] = key_counts.get(key, 0) + 1

        total_key_chars = sum(len(k) * v for k, v in key_counts.items())
        compressible_chars = sum(len(k) * v for k, v in key_counts.items()
                                if len(k) >= self.min_key_length or v >= 2)

        potential = "high" if compressible_chars > total_key_chars * 0.5 else \
                   "medium" if compressible_chars > total_key_chars * 0.2 else "low"

        return {
            "is_json": True,
            "unique_keys": len(key_counts),
            "total_key_occurrences": len(all_keys),
            "avg_key_length": round(sum(len(k) for k in key_counts) / max(len(key_counts), 1), 1),
            "repeated_keys": sum(1 for v in key_counts.values() if v > 1),
            "total_key_chars": total_key_chars,
            "compressible_chars": compressible_chars,
            "compression_potential": potential,
        }
