"""_core.HandoffGovernor: the binding is glue only, and it fails closed."""
from __future__ import annotations

import json

import pytest

from context_compiler import _core

CFG = json.dumps({"project": "local", "deployment": "local"})


def _sealed(g, package_id="p1"):
    return g.seal(json.dumps({"package_id": package_id, "sender": "a", "recipients": ["b"], "ttl_s": 60,
                              "items": [{"id": "i1", "content": "hello"}]}), 100)


def test_seal_and_import_round_trip():
    g = _core.HandoffGovernor(CFG, bytes(32))
    d = json.loads(g.import_package(_sealed(g), "b", 101))
    assert d["verdict"] == "allow" and d["items"][0]["content"] == "hello"
    assert d["record"]["schema"] == "cc.handoff.decision/1"
    assert json.loads(g.policy_ref())["id"] == "default"


def test_the_panic_hook_is_off_unless_the_test_env_is_set(monkeypatch):
    monkeypatch.delenv("CC_HANDOFF_TEST_HOOKS", raising=False)
    g = _core.HandoffGovernor(CFG, bytes(32))
    with pytest.raises(RuntimeError, match="test hooks"):
        g._arm_test_panic(_core.HANDOFF_TEST_PANIC_TOKEN)
    pkg = _sealed(g)
    assert json.loads(g.import_package(pkg, "b", 101))["verdict"] == "allow", "nothing was armed"


def test_a_panic_inside_an_import_blocks_and_releases_nothing(monkeypatch):
    monkeypatch.setenv("CC_HANDOFF_TEST_HOOKS", "1")
    g = _core.HandoffGovernor(CFG, bytes(32))
    pkg = _sealed(g)
    g._arm_test_panic(_core.HANDOFF_TEST_PANIC_TOKEN)
    d = json.loads(g.import_package(pkg, "b", 101))
    assert d["verdict"] == "block" and d["items"] == []
    assert [r["code"] for r in d["record"]["reasons"]] == ["engine_error"]
    with pytest.raises(ValueError):
        g._arm_test_panic("wrong")


def test_a_panic_poisons_the_governor_so_later_imports_stay_blocked(monkeypatch):
    # The replay and blocked sets may be half written after a panic: nothing is released from them again (as Node).
    monkeypatch.setenv("CC_HANDOFF_TEST_HOOKS", "1")
    g = _core.HandoffGovernor(CFG, bytes(32))
    pkg = _sealed(g)
    g._arm_test_panic(_core.HANDOFF_TEST_PANIC_TOKEN)
    assert json.loads(g.import_package(pkg, "b", 101))["verdict"] == "block"
    later = json.loads(g.import_package(pkg, "b", 102))
    assert later["verdict"] == "block" and later["items"] == []
    assert [r["code"] for r in later["record"]["reasons"]] == ["engine_error"]
    for call in (g.blocked, g.replayed, g.policy_ref, g.clear_blocked, lambda: g.restore_blocked("[]"),
                 lambda: g.restore_replayed("[]", 1), lambda: g.restore_from_records("[]", 1, 0),
                 lambda: g.compress_item(json.dumps({"id": "i1", "content": "hello"}), "O1"),
                 lambda: _sealed(g, "p2")):
        with pytest.raises(RuntimeError):
            call()


def test_bad_keys_configs_and_policies_are_refused():
    with pytest.raises(ValueError, match="32 bytes"):
        _core.HandoffGovernor(CFG, b"short")
    with pytest.raises(ValueError, match="32 bytes"):
        _core.HandoffGovernor(CFG, bytes(32), None, b"short")
    with pytest.raises(ValueError):
        _core.HandoffGovernor(json.dumps({"project": "local", "deployment": "everywhere"}), bytes(32))
    with pytest.raises(ValueError, match="unknown metric"):
        _core.HandoffGovernor(CFG, bytes(32), json.dumps({"id": "p", "version": 1, "rules": [
            {"id": "r", "version": 1, "tier": "org", "control": "pii",
             "when": {"metric": "request.model", "op": "==", "value": "x"}, "then": "block"}]}))


def test_seal_errors_start_with_their_code_and_never_echo_content():
    g = _core.HandoffGovernor(CFG, bytes(32))
    with pytest.raises(ValueError) as e:
        g.seal(json.dumps({"package_id": "p1", "sender": "a", "recipients": [], "ttl_s": 60, "items": []}), 1)
    assert str(e.value).startswith("no_recipients:")
    with pytest.raises(ValueError) as e:
        g.seal('{"package_id": "p1", "secret": "alice@example.com"', 1)
    assert "alice" not in str(e.value)


def test_the_blocked_set_round_trips_through_json():
    g = _core.HandoffGovernor(CFG, bytes(32))
    g.import_package(_sealed(g), "intruder", 101)
    saved = g.blocked()
    fresh = _core.HandoffGovernor(CFG, bytes(32))
    fresh.restore_blocked(saved)
    assert json.loads(fresh.blocked()) == json.loads(saved)
    assert "hello" not in saved


def test_vault_key_tokenizes_instead_of_redacting():
    g = _core.HandoffGovernor(CFG, bytes(32), None, bytes(range(32)))
    pkg = g.seal(json.dumps({"package_id": "p1", "sender": "a", "recipients": ["b"], "ttl_s": 60,
                             "items": [{"id": "i1", "content": "Mail bob@example.org today"}]}), 100)
    d = json.loads(g.import_package(pkg, "b", 101))
    assert d["verdict"] == "redact" and "bob@example.org" not in d["items"][0]["content"]
    assert "EMAIL_" in d["items"][0]["content"] and d["vault_entries"][0][1] == "bob@example.org"
    assert "bob@example.org" not in json.dumps(d["record"])


def test_the_blocked_set_rejects_invalid_entries_and_clear_empties_it():
    g = _core.HandoffGovernor(CFG, bytes(32))
    with pytest.raises(ValueError, match="invalid"):
        g.restore_blocked(json.dumps([{"recipient": "b", "kind": "digest", "value": "nothex"}]))
    with pytest.raises(ValueError):
        g.restore_blocked("not json")
    assert json.loads(g.blocked()) == []
    ok = [{"recipient": "b", "kind": "package", "value": "p9"}]
    g.restore_blocked(json.dumps(ok))
    assert json.loads(g.blocked()) == ok
    g.clear_blocked()
    assert json.loads(g.blocked()) == []


def test_the_replay_set_round_trips_and_rejects_bad_entries():
    g = _core.HandoffGovernor(CFG, bytes(32))
    pkg = _sealed(g)
    assert json.loads(g.import_package(pkg, "b", 101))["verdict"] == "allow"
    saved = g.replayed()
    entries = json.loads(saved)
    assert entries == [{"package_id": "p1", "recipient": "b", "expires_at": 160}]
    fresh = _core.HandoffGovernor(CFG, bytes(32))
    fresh.restore_replayed(saved, 102)
    d = json.loads(fresh.import_package(pkg, "b", 103))
    assert [r["code"] for r in d["record"]["reasons"]] == ["replayed"]
    with pytest.raises(ValueError):
        fresh.restore_replayed(json.dumps([{"package_id": "bad id", "recipient": "b", "expires_at": 160}]), 102)
    with pytest.raises(ValueError):
        fresh.restore_replayed("[", 102)


def test_restore_from_records_rebuilds_both_sets_and_raises_errors():
    g = _core.HandoffGovernor(CFG, bytes(32))
    pkg = _sealed(g)
    allow = json.loads(g.import_package(pkg, "b", 101))["record"]
    blocked = json.loads(g.import_package(_sealed(g, "p2"), "c", 102))["record"]
    # "c" is not a listed recipient, which is a routing failure: nothing enters the blocked set.
    records = json.dumps([allow, blocked])
    fresh = _core.HandoffGovernor(CFG, bytes(32))
    summary = json.loads(fresh.restore_from_records(records, 103, 5))
    assert summary == {"records": 2, "replay_entries": 1, "blocked_entries": 0, "clamped_replay": 0}
    assert json.loads(fresh.import_package(pkg, "b", 104))["record"]["reasons"][0]["code"] == "replayed"
    with pytest.raises(ValueError):
        fresh.restore_from_records("{", 103, 0)
    other = _core.HandoffGovernor(json.dumps({"project": "elsewhere", "deployment": "local"}), bytes(32))
    with pytest.raises(ValueError, match="another project"):
        other.restore_from_records(records, 103, 0)


def test_restore_from_records_restores_content_blocks():
    g = _core.HandoffGovernor(CFG, bytes(32))
    pkg = g.seal(json.dumps({"package_id": "pf", "sender": "a", "recipients": ["b"], "ttl_s": 60,
                             "items": [{"id": "f1", "content": "Q3", "restrictions": {"labels": ["finance"]}}]}), 100)
    rec = json.loads(g.import_package(pkg, "b", 101))["record"]
    assert rec["verdict"] == "block"
    fresh = _core.HandoffGovernor(CFG, bytes(32))
    summary = json.loads(fresh.restore_from_records(json.dumps([rec]), 102, 0))
    assert summary["blocked_entries"] > 0
    assert json.loads(fresh.blocked()) == json.loads(g.blocked())


def test_instance_nonce_is_16_bytes_and_separates_decision_ids():
    ids = []
    for nonce in (b"a" * 16, b"b" * 16, None):
        g = _core.HandoffGovernor(CFG, bytes(32), None, None, nonce)
        ids.append(json.loads(g.import_package("{", "agent-b", 5))["record"]["decision_id"])
    assert len(set(ids)) == 3
    with pytest.raises(ValueError, match="instance_nonce must be exactly 16 bytes"):
        _core.HandoffGovernor(CFG, bytes(32), None, None, b"short")
    with pytest.raises(ValueError, match="handoff key must be exactly 32 bytes"):
        _core.HandoffGovernor(CFG, b"short")
