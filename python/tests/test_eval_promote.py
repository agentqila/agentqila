"""Promote a production trace into a golden item (plan 2026-11-07, Task 13)."""
from __future__ import annotations

import json
import uuid

import pytest

from context_compiler import eval_datasets as ed
from context_compiler import eval_traces as et

KEY = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"
VIEWER = {"actor": "alice", "permissions": {"read", "content"}}


def trace(**kw):
    base = dict(ref=str(uuid.UUID(int=7)), client="codex", agent="agent-a", protection="redacted", input="How do I reset it?",
                output="Hold the button for ten seconds.", context=("Manual: hold the button 10 s.",))
    base.update(kw)
    return et.Trace(**base)


def dataset():
    return ed.from_items("support", [{"item_id": "seed", "input": "q", "expected_output": "a"}])


def promote(reader=None, ds=None, viewer=VIEWER, **kw):
    log = []
    r = et.promote(reader or et.MemoryTraceReader([trace()]), trace().ref, ds or dataset(), viewer,
                   audit=lambda *a: log.append(a), **kw)
    return r, log


def test_promotion_needs_the_content_privilege_and_writes_nothing_without_it():
    log = []
    for perms in (set(), {"read"}, {"config"}):
        with pytest.raises(et.PromoteRefused) as e:
            et.promote(et.MemoryTraceReader([trace()]), trace().ref, dataset(), {"actor": "bob", "permissions": perms},
                       audit=lambda *a: log.append(a))
        assert e.value.code == "content_privilege_required"
    assert log == []


def test_a_promotion_is_audited_with_ids_and_counts_only():
    r, log = promote(reader=et.MemoryTraceReader([trace(input=f"key {KEY}")]))
    assert len(log) == 1
    actor, action, resource, detail = log[0]
    assert (actor, action, resource) == ("alice", "eval_promote_trace", f"support/{r['item_id']}")
    assert detail["trace"] == trace().ref and detail["secrets_redacted"] == 1
    blob = json.dumps(log)
    assert KEY not in blob and "reset it" not in blob and "button" not in blob, "no content in the audit row"


def test_the_new_item_gets_a_new_dataset_version_and_the_old_one_is_unchanged():
    ds = dataset()
    r, _ = promote(ds=ds)
    new = r["dataset"]
    assert new.version != ds.version and new.set_hash != ds.set_hash and len(new) == 2 and len(ds) == 1
    item = next(i for i in new.items if i["item_id"] == r["item_id"])
    assert item["input"] == "How do I reset it?" and item["context"] == ["Manual: hold the button 10 s."]
    assert item["expected_output"] is None, "the production answer is not promoted as the expected answer"
    assert item["metadata"]["production_output"] == "Hold the button for ten seconds."
    assert (item["metadata"]["client"], item["metadata"]["agent"]) == ("codex", "agent-a")


def test_promoting_the_same_trace_twice_is_refused():
    r, _ = promote()
    with pytest.raises(et.PromoteRefused) as e:
        et.promote(et.MemoryTraceReader([trace()]), trace().ref, r["dataset"], VIEWER)
    assert e.value.code == "already_in_dataset"


def test_sealed_mode_and_sealed_content_are_refused():
    with pytest.raises(et.PromoteRefused) as e:
        promote(privacy_mode="sealed")
    assert e.value.code == "promote_refused_sealed"
    with pytest.raises(et.PromoteRefused) as e:
        promote(reader=et.MemoryTraceReader([trace(protection="sealed")]))
    assert e.value.code == "promote_refused_sealed"
    for prot in ("encrypted",):
        with pytest.raises(et.PromoteRefused) as e:
            promote(reader=et.MemoryTraceReader([trace(protection=prot)]))
        assert e.value.code == "trace_content_unreadable"


def test_the_secret_guard_runs_on_every_copied_text():
    t = trace(input=f"use {KEY}", output=f"answer {KEY}", context=(f"doc {KEY}",))
    r, _ = promote(reader=et.MemoryTraceReader([t]))
    assert r["secrets_redacted"] == 3
    assert KEY not in json.dumps(r["dataset"].items)
    item = next(i for i in r["dataset"].items if i["item_id"] == r["item_id"])
    assert "REDACTED" in item["input"] and "REDACTED" in item["metadata"]["production_output"] and "REDACTED" in item["context"][0]


def test_an_unknown_trace_is_refused_and_a_missing_user_message_is_labelled():
    with pytest.raises(et.PromoteRefused) as e:
        et.promote(et.MemoryTraceReader([]), "nope", dataset(), VIEWER)
    assert e.value.code == "trace_not_found"
    r, _ = promote(reader=et.MemoryTraceReader([trace(input="")]))
    assert next(i for i in r["dataset"].items if i["item_id"] == r["item_id"])["input"] == "(no user message stored)"
