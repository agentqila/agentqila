"""Golden datasets for outcome evaluation (plan 2026-11-07, Task 4).

Rust owns the canonical item, validation and every hash (`cc_observe::eval::dataset`, reached through
`_core.eval_op`). This module only reads and writes files, renames the fields of other tools' formats (a table of
names, no maths) and hands JSON to Rust. A dataset item is a plain dict in the canonical shape
(`item_id`, `input`, `expected_output`, `context`, `context_ids`, ...); unknown fields of an imported row land in
`metadata`, so a round trip keeps them.

Dataset versions are content-derived (`v-<16 hex of the set hash>`); a changed set is a new version of the same name.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from context_compiler import _core

FORMATS = ("deepeval", "ragas", "langsmith", "openai_evals")
#: Export-only shapes for DeepEval's conversational goldens and Confident AI's dataset upload (never read back by `import`).
EXPORT_ONLY_FORMATS = ("deepeval_conversational", "confident")
EXPORT_FORMATS = FORMATS + EXPORT_ONLY_FORMATS
#: Largest dataset file read into memory (the Rust call takes at most 64 MiB of JSON text).
MAX_FILE_BYTES = 48 << 20
_SINGLE_INPUT_KEYS = ("input", "question", "query", "prompt", "user_input")
_SINGLE_OUTPUT_KEYS = ("output", "answer", "expected_output", "response", "reference", "ground_truth")


class DatasetError(ValueError):
    """The data is not a valid eval dataset (carries Rust's typed, content-free errors)."""

    def __init__(self, message: str, errors: Optional[list] = None):
        super().__init__(message)
        self.errors = errors or []


class DatasetHashMismatch(DatasetError):
    """The loaded items do not hash to the set hash the caller pinned."""


def rust(op: str, payload: dict) -> dict:
    """One call into the Rust eval maths (the only implementation of hashes, scores and statistics)."""
    fn = getattr(_core, "eval_op", None)
    if fn is None:
        raise RuntimeError("the native extension predates outcome evaluation: run `cd python && python dev_build_core.py`")
    return json.loads(fn(op, json.dumps(payload)))


@dataclass(frozen=True)
class Dataset:
    name: str
    version: str
    items: list
    set_hash: str
    source: str = ""
    meta: dict = field(default_factory=dict, compare=False)

    def __len__(self) -> int:
        return len(self.items)


def _validated(name: str, raw_items: Sequence[dict], source: str = "") -> Dataset:
    """Validate through Rust and attach the set hash and version. Raises DatasetError."""
    res = rust("validate", {"items": list(raw_items)})
    if not res["ok"]:
        raise DatasetError(f"{len(res['errors'])} invalid item(s)" + (" (more not shown)" if res["errors_truncated"] else ""),
                           res["errors"])
    hashed = rust("set_hash", {"items": res["items"]})
    items = sorted(res["items"], key=lambda i: i["item_id"])  # the order Rust writes; a set has no order
    return Dataset(name, hashed["version_id"], items, hashed["set_hash"], source)


def from_items(name: str, raw_items: Sequence[dict], source: str = "") -> Dataset:
    return _validated(name, raw_items, source)


# --------------------------------------------------------------------------- canonical JSONL

def load(path, expected_set_hash: Optional[str] = None) -> Dataset:
    """Load a canonical JSONL dataset (header line, then one item per line). `expected_set_hash` pins the content
    (a run stores it): a different hash raises DatasetHashMismatch instead of silently scoring other items."""
    p = Path(path)
    _check_size(p)
    text = p.read_text(encoding="utf-8")
    res = rust("validate", {"jsonl": text})
    if not res["ok"]:
        raise DatasetError(f"{p.name}: {len(res['errors'])} invalid line(s)", res["errors"])
    hashed = rust("set_hash", {"items": res["items"]})
    if expected_set_hash and hashed["set_hash"] != expected_set_hash:
        raise DatasetHashMismatch(f"{p.name}: set hash {hashed['set_hash'][:12]} does not match the pinned {expected_set_hash[:12]}")
    head = _first_json_line(text)
    name = head.get("name") if isinstance(head.get("name"), str) and head.get("name") else p.stem
    items = sorted(res["items"], key=lambda i: i["item_id"])
    return Dataset(name, hashed["version_id"], items, hashed["set_hash"], str(head.get("source") or ""))


def _check_size(p: Path) -> None:
    try:
        n = p.stat().st_size
    except OSError as e:
        raise DatasetError(f"{p.name}: cannot be read") from e
    if n > MAX_FILE_BYTES:
        raise DatasetError(f"{p.name}: {n} bytes is over the {MAX_FILE_BYTES} byte limit")


def _first_json_line(text: str) -> dict:
    line = text.lstrip("﻿").split("\n", 1)[0]
    try:
        v = json.loads(line)
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def save(ds: Dataset, path) -> Path:
    """Write canonical JSONL; header and ordering come from Rust."""
    header = {"name": ds.name}
    if ds.source:
        header["source"] = ds.source
    res = rust("to_jsonl", {"items": ds.items, "header": header})
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(res["jsonl"], encoding="utf-8", newline="\n")
    return p


# --------------------------------------------------------------------------- other tools' formats (renames only)

def _text_of(v: Any) -> Any:
    """A reference answer that may be a list of acceptable answers: the first string; the rest goes to metadata."""
    if isinstance(v, list):
        return v[0] if v and isinstance(v[0], str) else None
    return v if isinstance(v, str) else None


def _tool(t: Any) -> Optional[dict]:
    if isinstance(t, str):
        return {"name": t}
    if isinstance(t, dict) and isinstance(t.get("name"), str):
        out = {"name": t["name"]}
        args = t.get("args", t.get("input_parameters", t.get("arguments")))
        if args is not None:
            out["args"] = args
        return out
    return None


def _deepeval_row(r: dict) -> dict:
    r = dict(r)
    out: dict = {}
    if "retrieval_context" in r:
        out["context"] = r.pop("retrieval_context")
        if "context" in r:
            out["deepeval_context"] = r.pop("context")
    elif "context" in r:
        out["context"] = r.pop("context")
    if "additional_metadata" in r:
        meta = r.pop("additional_metadata")
        if isinstance(meta, dict):
            out["metadata"] = {**(r.pop("metadata", None) or {}), **meta}
    if "name" in r and "item_id" not in r and isinstance(r["name"], str) and r["name"]:
        out["item_id"] = r.pop("name")
    if "expected_tools" in r and isinstance(r["expected_tools"], list):
        tools = [_tool(t) for t in r.pop("expected_tools")]
        out["expected_tools"] = [t for t in tools if t]
    return {**r, **out}


def _ragas_row(r: dict) -> dict:
    r = dict(r)
    out: dict = {}
    for src, dst in (("user_input", "input"), ("question", "input"), ("retrieved_contexts", "context"),
                     ("contexts", "context"), ("reference", "expected_output"), ("ground_truth", "expected_output"),
                     ("ground_truths", "expected_output")):
        if src in r and dst not in out and dst not in r:
            out[dst] = r.pop(src)
    if isinstance(out.get("expected_output"), list):
        allv = out["expected_output"]
        out["expected_output"] = _text_of(allv)
        r["metadata"] = {**(r.get("metadata") or {}), "ground_truths": allv}
    return {**r, **out}


def _single(d: dict, keys: Sequence[str]) -> Any:
    if len(d) == 1:
        (k, v), = d.items()
        if k in keys:
            return v
    return d


def _langsmith_row(r: dict) -> dict:
    r = dict(r)
    out: dict = {}
    if isinstance(r.get("inputs"), dict):
        out["input"] = _single(r.pop("inputs"), _SINGLE_INPUT_KEYS)
    if isinstance(r.get("outputs"), dict):
        o = r.pop("outputs")
        v = _single(o, _SINGLE_OUTPUT_KEYS)
        if isinstance(v, str):
            out["expected_output"] = v
        else:
            r["metadata"] = {**(r.get("metadata") or {}), "langsmith_outputs": o}
    return {**r, **out}


def _openai_row(r: dict) -> dict:
    r = dict(r)
    out: dict = {}
    if "ideal" in r:
        ideal = r.pop("ideal")
        out["expected_output"] = _text_of(ideal)
        if isinstance(ideal, list) and len(ideal) > 1:
            r["metadata"] = {**(r.get("metadata") or {}), "ideal_all": ideal}
    return {**r, **out}


_ROW = {"deepeval": _deepeval_row, "ragas": _ragas_row, "langsmith": _langsmith_row, "openai_evals": _openai_row}


def _read_rows(path: Path) -> tuple[list, Optional[str]]:
    """Rows of a JSON or JSONL file, plus 'deepeval' when the container is DeepEval-shaped."""
    _check_size(path)
    text = path.read_text(encoding="utf-8").lstrip("﻿")
    stripped = text.strip()
    if not stripped:
        return [], None
    try:
        doc = json.loads(stripped)
    except (ValueError, RecursionError):  # deep nesting: not one JSON document
        doc = None
    if doc is not None:
        if isinstance(doc, dict):
            for k in ("goldens", "test_cases", "examples", "data", "items"):
                if isinstance(doc.get(k), list):
                    return doc[k], "deepeval" if k in ("goldens", "test_cases") else None
            return [doc], None
        if isinstance(doc, list):
            return doc, None
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except (ValueError, RecursionError) as e:
            raise DatasetError(f"{path.name}: line {n} is not valid JSON") from e
    return rows, None


def detect_format(rows: Sequence[dict]) -> str:
    keys = set().union(*(r.keys() for r in rows if isinstance(r, dict))) if rows else set()
    if "inputs" in keys:
        return "langsmith"
    if "ideal" in keys:
        return "openai_evals"
    if keys & {"user_input", "question", "retrieved_contexts", "contexts", "ground_truth", "reference"}:
        return "ragas"
    if keys & {"actual_output", "retrieval_context", "expected_tools", "tools_called", "additional_metadata"}:
        return "deepeval"
    if "input" in keys:
        return "deepeval"  # a bare {input, expected_output, ...} row is also DeepEval's golden shape
    raise DatasetError("cannot detect the dataset format; pass fmt= one of " + ", ".join(FORMATS))


def _ensure_ids(rows: list) -> list:
    """Imported rows without an id get a content-derived one (stable under reordering); a repeat gets -2, -3."""
    seen: dict = {}
    out = []
    for r in rows:
        r = dict(r)
        if not (isinstance(r.get("item_id"), str) and r["item_id"]):
            basis = json.dumps(r.get("input"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            from context_compiler.quality_ab import rust as qa_rust
            base = "h-" + qa_rust("pin", {"prompt": basis})["hash"][:12]
            seen[base] = seen.get(base, 0) + 1
            r["item_id"] = base if seen[base] == 1 else f"{base}-{seen[base]}"
        out.append(r)
    return out


def import_file(path, fmt: str = "auto", name: Optional[str] = None) -> Dataset:
    p = Path(path)
    rows, container = _read_rows(p)
    bad = [i for i, r in enumerate(rows) if not isinstance(r, dict)]
    if bad:
        raise DatasetError(f"{p.name}: row {bad[0] + 1} is not an object")
    if rows and rows[0].get("schema") == "cc-eval-dataset":
        return load(p)
    return import_rows(rows, fmt, name or p.stem, container)


def import_rows(rows: list, fmt: str = "auto", name: str = "dataset", container: Optional[str] = None) -> Dataset:
    """Rows of another tool format (already parsed) as a validated dataset. A canonical header row is skipped."""
    bad = [i for i, r in enumerate(rows) if not isinstance(r, dict)]
    if bad:
        raise DatasetError(f"row {bad[0] + 1} is not an object")
    rows = [r for r in rows if r.get("schema") != "cc-eval-dataset"]
    if not rows:
        raise DatasetError("no rows to import")
    use = fmt if fmt != "auto" else ("deepeval" if container == "deepeval" else detect_format(rows))
    if use not in _ROW:
        raise DatasetError(f"unknown format '{use}'; use one of {', '.join(FORMATS)}")
    return _validated(name, _ensure_ids([_ROW[use](r) for r in rows]), source=use)


def export_rows(items: Iterable[dict], fmt: str) -> list:
    """Items as rows of another tool's format. The shapes are decided in Rust (`eval::interop::export_row`)."""
    if fmt not in EXPORT_FORMATS:
        raise DatasetError(f"unknown format '{fmt}'; use one of {', '.join(EXPORT_FORMATS)}")
    try:
        return rust("export_rows", {"items": list(items), "format": fmt})["rows"]
    except (RuntimeError, ValueError) as e:
        raise DatasetError(str(e)) from None


def export(ds: Dataset, fmt: str, path) -> Path:
    """Write the dataset in another tool's shape (DeepEval: one JSON file with `goldens`; the others JSONL).
    Fields the format has no name for keep their canonical names, so export then import loses nothing."""
    rows = export_rows(ds.items, fmt)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if fmt in ("deepeval", "confident", "deepeval_conversational"):
        key = "conversational_goldens" if fmt == "deepeval_conversational" else "goldens"
        p.write_text(json.dumps({key: rows}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    else:
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8", newline="\n")
    return p


# --------------------------------------------------------------------------- promotion of existing datasets

def from_cc_dataset(conn, dataset_id: Any, name: Optional[str] = None) -> Dataset:
    """Promote a Datasets-page dataset (`cc_datasets` / `cc_dataset_rows`) into an eval dataset. The rows are read,
    not migrated; each row's `input_text` becomes the item input and its metadata is kept."""
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM cc_datasets WHERE id = %s", (str(dataset_id),))
        head = cur.fetchone()
        if head is None:
            raise DatasetError(f"no dataset {dataset_id}")
        cur.execute("SELECT row_index, input_text, metadata FROM cc_dataset_rows WHERE dataset_id = %s ORDER BY row_index",
                    (str(dataset_id),))
        rows = cur.fetchall()
    items = []
    for idx, text, meta in rows:
        if isinstance(meta, str):
            meta = json.loads(meta or "{}")
        items.append({"item_id": f"row-{idx}", "input": text, "metadata": dict(meta or {})})
    return _validated(name or head[0], items, source="cc_datasets")


def from_quality_goldens(set_name: str = "synthetic-v1") -> Dataset:
    """The compression harness's goldens as an eval dataset: keeps each task's `check`, reference answer and kind.
    The goldens are verified against their own pins first (`quality_goldens.load`)."""
    from context_compiler import quality_goldens as qg
    path = qg.GOLDEN_DIR / f"{set_name}.json"
    if not path.exists():
        raise DatasetError(f"no golden set '{set_name}'")
    items = []
    for g in qg.load(path):
        item = {"item_id": g.task_id, "input": g.prompt, "tags": [g.kind, g.size_tag],
                "metadata": {"kind": g.kind, "size_tag": g.size_tag, "source": g.source, "prompt_hash": g.prompt_hash}}
        if g.reference:
            item["expected_output"] = g.reference
        if g.check:
            item["check"] = g.check
        items.append(item)
    return _validated(set_name, items, source="quality_goldens")
