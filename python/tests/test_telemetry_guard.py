"""Export guard through _core (Rust) and the HMAC key file (Python host chore). Spec Phase A."""
import hashlib
import hmac
import json
import os
import re
import threading

from context_compiler.telemetry_catalog import CLIENTS, catalog, field
from context_compiler.telemetry_guard import ExportGuard, load_or_create_key, pseudonym

KEY = bytes(range(32))
RID = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"


def test_catalog_reaches_python_with_the_trace_enums():
    from context_compiler.trace import ACTIONS, COMPONENT_IDS
    assert tuple(field("event", "cc.component")["values"]) == COMPONENT_IDS
    assert tuple(field("metric_attr", "cc.action")["values"]) == ACTIONS
    assert "runtime" in CLIENTS and catalog()["catalog_version"] >= 3
    assert field("log_attr", "cc.guard.rule_name")["export_class"] == "local_only"


def test_filter_drops_uncatalogued_and_local_only_and_counts_them():
    g = ExportGuard("debug", KEY)
    out = g.filter("span", {"gen_ai.request.model": "acme-secret-finetune", "user.mail": "alice@example.com",
                            "cc.agent.id": "alice-agent"})
    assert out == {"gen_ai.request.model": "other"}  # Review Focus 5: a fine-tune id never leaves
    assert g.take_dropped() == [("span", "cc.agent.id", "local_only", 1), ("span", "uncatalogued", "uncatalogued", 1)]
    assert g.dropped_total == 2 and g.take_dropped() == []


def test_pseudonym_is_the_python_hmac():
    want = hmac.new(KEY, RID.encode(), hashlib.sha256).hexdigest()[:16]
    assert pseudonym(KEY, RID) == want
    assert ExportGuard("info", KEY).filter("log_attr", {"cc.run.id": RID}) == {"cc.run.id": want}


def test_without_a_key_ids_are_dropped_never_sent_in_clear():
    g = ExportGuard("debug", None)
    assert g.filter("span", {"cc.run.id": RID, "cc.client": "claude_code"}) == {"cc.client": "claude_code"}
    assert g.take_dropped() == [("span", "cc.run.id", "no_key", 1)] and not g.pseudonyms_enabled


def test_builtin_guard_rule_ids_pass_and_others_are_custom():
    from context_compiler.guard_store import builtin_ids
    ids = sorted(builtin_ids())
    assert ids  # the engine always has built-in rules
    g = ExportGuard("debug", KEY)
    assert g.filter("log_attr", {"cc.guard.rule": ids[0]}) == {"cc.guard.rule": ids[0]}
    assert g.filter("log_attr", {"cc.guard.rule": "alice-private-rule"}) == {"cc.guard.rule": "custom"}


def test_conforms_matches_exported_values():
    g = ExportGuard("debug", KEY)
    out = g.filter("log_attr", {"cc.run.id": "abc", "cc.tool": "Bash", "cc.tool.gap_ms": 1200})
    assert all(g.conforms("log_attr", k, v) for k, v in out.items())
    assert not g.conforms("log_attr", "cc.run.id", "abc") and not g.conforms("log_attr", "cc.tool.name", "Bash")


def test_key_is_created_once_and_reused(tmp_path):
    p = tmp_path / "sub" / "telemetry.key"
    k1, k2 = load_or_create_key(p), load_or_create_key(p)
    assert k1 is not None and len(k1) == 32 and k1 == k2
    assert re.fullmatch(r"[0-9a-f]{64}", p.read_text(encoding="ascii"))
    if os.name != "nt":
        assert (p.stat().st_mode & 0o777) == 0o600


def test_key_path_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_TELEMETRY_KEY_PATH", str(tmp_path / "k.key"))
    assert load_or_create_key() is not None and (tmp_path / "k.key").exists()


def test_corrupt_or_unwritable_key_disables_pseudonyms(tmp_path, caplog):  # Review Focus 1
    bad = tmp_path / "telemetry.key"
    bad.write_text("not a key", encoding="ascii")
    assert load_or_create_key(bad) is None and bad.read_text(encoding="ascii") == "not a key"
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="ascii")
    assert load_or_create_key(blocker / "telemetry.key") is None
    assert "not a key" not in caplog.text


def test_concurrent_key_creation_agrees(tmp_path):  # Review Focus 1
    p, keys = tmp_path / "telemetry.key", []
    threads = [threading.Thread(target=lambda: keys.append(load_or_create_key(p))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(keys) == 8 and keys[0] is not None and len(set(keys)) == 1


def test_key_never_appears_in_filtered_output():
    out = ExportGuard("debug", KEY).filter("log_attr", {"cc.run.id": KEY.hex(), "cc.request.id": "r1"})
    assert KEY.hex() not in json.dumps(out)


def test_core_exposes_no_raw_hmac():  # Task 1 review: the guard is the only way to a pseudonym
    from context_compiler import _core
    # telemetry_pseudonymize (rules ruling, Task 7) derives per-workspace, per-epoch pseudonyms inside Rust; no raw HMAC
    assert not [n for n in dir(_core) if ("hmac" in n.lower() or "pseudonym" in n.lower()) and n != "telemetry_pseudonymize"]


def test_pseudonym_needs_a_32_byte_key():
    import pytest
    for bad in (b"", b"short", bytes(31), bytes(33)):
        with pytest.raises(ValueError):
            pseudonym(bad, RID)
    assert pseudonym(KEY, 42) == hmac.new(KEY, b"42", hashlib.sha256).hexdigest()[:16]


def test_wrong_length_hex_key_file_disables_pseudonyms(tmp_path):
    p = tmp_path / "telemetry.key"
    p.write_text("ab" * 16, encoding="ascii")  # valid hex, 16 bytes: never padded or used
    assert load_or_create_key(p) is None
    assert ExportGuard("info", load_or_create_key(p)).pseudonyms_enabled is False
