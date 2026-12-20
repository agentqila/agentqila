"""Eval datasets (plan 2026-11-07, Task 4): format import and export, hashes from Rust, promotion of existing sets.
Offline; the native extension (`_core.eval_op`) does validation and hashing."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import eval_datasets as ed

FX = Path(__file__).parent / "fixtures" / "eval"


def by_id(ds):
    return {i["item_id"]: i for i in ds.items}


def only(ds, **match):
    hits = [i for i in ds.items if all(i.get(k) == v for k, v in match.items())]
    assert len(hits) == 1, (match, [i["item_id"] for i in ds.items])
    return hits[0]


def test_deepeval_fixture_imports_to_canonical_items():
    ds = ed.import_file(FX / "deepeval.json")
    assert len(ds) == 3 and ds.source == "deepeval"
    paris = only(ds, input="What is the capital of France?")
    assert paris["expected_output"] == "Paris" and paris["context"] == ["Paris is the capital of France."]
    assert paris["metadata"] == {"topic": "geo", "actual_output": "Paris"}
    assert paris["item_id"].startswith("h-")
    w = by_id(ds)["weather-1"]
    assert w["expected_tools"] == [{"name": "get_weather", "args": {"city": "Oslo"}}, {"name": "log", "args": None}]
    assert w["metadata"]["tools_called"] == [{"name": "get_weather"}] and w["metadata"]["comments"] == "tool task"


def test_ragas_fixture_imports_to_canonical_items():
    ds = ed.import_file(FX / "ragas.jsonl")
    assert len(ds) == 3
    h = only(ds, input="Who wrote Hamlet?")
    assert h["expected_output"] == "William Shakespeare" and h["context"] == ["Hamlet is a play by Shakespeare."]
    assert h["metadata"] == {"response": "Shakespeare", "score_hint": 3}
    two = only(ds, input="2+2?")
    assert two["expected_output"] == "4" and two["metadata"] == {"answer": "4"} and two["context"] == ["Arithmetic basics."]
    ocean = only(ds, input="Largest ocean?")
    assert ocean["expected_output"] == "Pacific" and ocean["metadata"]["ground_truths"] == ["Pacific", "The Pacific Ocean"]


def test_langsmith_fixture_imports_to_canonical_items():
    ds = ed.import_file(FX / "langsmith.jsonl")
    assert len(ds) == 3
    a = only(ds, input="Capital of Japan?")
    assert a["expected_output"] == "Tokyo" and a["metadata"] == {"split": "dev", "id": "ex-1"}
    b = only(ds, input={"a": 1, "b": 2})
    assert b["expected_output"] is None and b["metadata"]["langsmith_outputs"] == {"sum": 3}
    assert only(ds, input="Hello")["expected_output"] is None


def test_openai_evals_fixture_imports_to_canonical_items():
    ds = ed.import_file(FX / "openai_evals.jsonl")
    assert len(ds) == 3
    r = only(ds, expected_output="Rome")
    assert r["input"][1] == {"role": "user", "content": "Capital of Italy?"}
    s = only(ds, expected_output="Blue")
    assert s["metadata"]["ideal_all"] == ["Blue", "Azure"]
    assert only(ds, expected_output=None)["metadata"] == {"extra_field": "kept"}


@pytest.mark.parametrize("fixture,fmt", [("deepeval.json", "deepeval"), ("ragas.jsonl", "ragas"),
                                         ("langsmith.jsonl", "langsmith"), ("openai_evals.jsonl", "openai_evals")])
def test_auto_detect_picks_the_right_format(fixture, fmt):
    auto = ed.import_file(FX / fixture)
    explicit = ed.import_file(FX / fixture, fmt=fmt)
    assert auto.set_hash == explicit.set_hash and auto.source == fmt


@pytest.mark.parametrize("fixture,fmt", [("deepeval.json", "deepeval"), ("ragas.jsonl", "ragas"),
                                         ("langsmith.jsonl", "langsmith"), ("openai_evals.jsonl", "openai_evals")])
@pytest.mark.parametrize("target", ["deepeval", "ragas", "langsmith", "openai_evals"])
def test_export_then_import_is_identity(tmp_path, fixture, fmt, target):
    ds = ed.import_file(FX / fixture)
    out = ed.export(ds, target, tmp_path / f"out-{target}")
    back = ed.import_file(out, fmt=target)
    assert back.set_hash == ds.set_hash, "round trip must keep every field (input, expected_output, context, metadata)"
    for a, b in zip(sorted(ds.items, key=lambda i: i["item_id"]), sorted(back.items, key=lambda i: i["item_id"])):
        for k in ("input", "expected_output", "context", "metadata"):
            assert a[k] == b[k], (target, k)


def test_canonical_jsonl_round_trip_and_hash_pin(tmp_path):
    ds = ed.import_file(FX / "ragas.jsonl", name="rag")
    p = ed.save(ds, tmp_path / "d.jsonl")
    first = p.read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(first)["schema"] == "cc-eval-dataset" and json.loads(first)["name"] == "rag"
    back = ed.load(p)
    assert (back.name, back.set_hash, back.version, back.items) == ("rag", ds.set_hash, ds.version, ds.items)
    assert ed.import_file(p).set_hash == ds.set_hash, "import_file recognises the canonical header"
    assert ed.load(p, expected_set_hash=ds.set_hash).set_hash == ds.set_hash


def test_hash_mismatch_on_load_raises(tmp_path):
    ds = ed.import_file(FX / "ragas.jsonl")
    p = ed.save(ds, tmp_path / "d.jsonl")
    pinned = ds.set_hash
    p.write_text(p.read_text(encoding="utf-8").replace("William Shakespeare", "Someone Else"), encoding="utf-8")
    with pytest.raises(ed.DatasetHashMismatch):
        ed.load(p, expected_set_hash=pinned)
    assert ed.load(p).set_hash != pinned, "unpinned load reads the edited file as a new version"


def test_invalid_items_raise_with_typed_errors_and_no_content():
    with pytest.raises(ed.DatasetError) as e:
        ed.from_items("x", [{"item_id": "a", "input": "SECRET-TEXT"}, {"item_id": "a", "input": "dup"}, {"item_id": "b", "input": ""}])
    assert e.value.errors and "SECRET-TEXT" not in json.dumps(e.value.errors) and "SECRET-TEXT" not in str(e.value)


def test_unknown_format_and_undetectable_are_errors(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"foo": 1}\n', encoding="utf-8")
    with pytest.raises(ed.DatasetError):
        ed.import_file(p)
    with pytest.raises(ed.DatasetError):
        ed.import_file(p, fmt="nope")
    with pytest.raises(ed.DatasetError):
        ed.export(ed.from_items("x", [{"item_id": "a", "input": "q"}]), "nope", tmp_path / "o")


def test_generated_ids_are_stable_under_reordering_and_unique_for_repeats(tmp_path):
    rows = [{"question": "q1"}, {"question": "q2"}, {"question": "q1"}]
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    b.write_text("".join(json.dumps(r) + "\n" for r in reversed(rows)), encoding="utf-8")
    assert ed.import_file(a).set_hash == ed.import_file(b).set_hash
    assert len({i["item_id"] for i in ed.import_file(a).items}) == 3


def test_from_quality_goldens_keeps_checks_and_hash_is_stable():
    ds = ed.from_quality_goldens("synthetic-v1")
    assert len(ds) == 180 and all(i.get("check") and i.get("expected_output") for i in ds.items)
    assert ds.set_hash == ed.from_quality_goldens("synthetic-v1").set_hash
    first = ds.items[0]
    assert first["item_id"].startswith("syn1-") and first["metadata"]["source"] == "synthetic"
    with pytest.raises(ed.DatasetError):
        ed.from_quality_goldens("no-such-set")


class _Cur:
    def __init__(self, rows):
        self.rows, self.last = rows, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.last = sql

    def fetchone(self):
        return ("My set",) if "cc_datasets" in self.last else None

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return _Cur(self.rows)


def test_from_cc_dataset_promotes_rows_without_migrating():
    conn = _Conn([(0, "first prompt", {"lang": "en"}), (1, "second prompt", '{"k": 2}')])
    ds = ed.from_cc_dataset(conn, "00000000-0000-0000-0000-000000000001")
    assert ds.name == "My set" and ds.source == "cc_datasets"
    assert [i["item_id"] for i in ds.items] == ["row-0", "row-1"]
    assert ds.items[0]["metadata"] == {"lang": "en"} and ds.items[1]["metadata"] == {"k": 2}
    assert ds.items[1]["input"] == "second prompt"


def test_an_oversize_dataset_file_is_refused_before_it_is_read(tmp_path, monkeypatch):
    p = tmp_path / "big.jsonl"
    p.write_text('{"schema":"cc-eval-dataset","version":1}\n', encoding="utf-8")
    monkeypatch.setattr(ed, "MAX_FILE_BYTES", 10)
    with pytest.raises(ed.DatasetError, match="limit"):
        ed.load(p)
    with pytest.raises(ed.DatasetError, match="limit"):
        ed.import_file(p)


def test_deeply_nested_json_is_a_dataset_error_not_a_crash(tmp_path):
    p = tmp_path / "deep.jsonl"
    p.write_text("[" * 200_000 + "]" * 200_000 + "\n", encoding="utf-8")
    with pytest.raises(ed.DatasetError):
        ed.import_file(p)
    q = tmp_path / "deep2.jsonl"
    q.write_text('{"schema":"cc-eval-dataset","version":1}\n' + '{"item_id":"a","input":' + "[" * 100_000 + "]" * 100_000 + "}\n",
                 encoding="utf-8")
    with pytest.raises(ed.DatasetError):
        ed.load(q)
