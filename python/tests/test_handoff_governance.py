"""HandoffGovernance (host chores around _core.HandoffGovernor) and the interceptor's governed export/import."""
from __future__ import annotations

import json
import logging

import pytest

from context_compiler.context_package import ContextPackage, ImportedContext
from context_compiler.handoff_governance import (HandoffGovernance, HandoffRefused, default_governance,
                                                 deployment_from_env)
from context_compiler.interceptor import ContextInterceptor

EMAIL = "alice.smith@acme-corp.example"
NOTE = ("Customer escalation summary for the weekly review. The customer reported that exports time out after "
        f"ten minutes on large workspaces. Reach the account owner at {EMAIL} before Thursday's call. "
        "Engineering has a candidate fix behind a flag and wants a volunteer workspace to try it.")
CLEAN = ("Release checklist for build 4812. All three platform builds passed, the migration ran on staging "
         "without errors, and the changelog has been reviewed by the docs team. The rollout starts on Monday "
         "with ten percent of workspaces and widens daily if error rates stay flat.")


class Clock:
    def __init__(self, t: float = 1_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Sink:
    def __init__(self, fail: bool = False):
        self.rows, self.fail = [], fail

    def emit_handoff_decision(self, record):
        if self.fail:
            raise ConnectionError("database down")
        self.rows.append(record)


def _gov(**kw) -> HandoffGovernance:
    kw.setdefault("deployment", "local")
    return HandoffGovernance.ephemeral(**kw)


def _item(i: str, content: str, labels=()) -> dict:
    return {"id": i, "source_type": "tool", "source_name": "crm", "content": content,
            "restrictions": {"labels": list(labels)}}


def test_seal_and_import_round_trip_through_rust_and_the_record_reaches_the_sink():
    sink = Sink()
    gov = _gov(sink=sink)
    d = gov.import_package(gov.seal("agent-a", ["agent-b"], [_item("i1", NOTE)]), "agent-b")
    assert d["verdict"] == "redact"
    assert EMAIL not in d["items"][0]["content"] and "[EMAIL_1]" in d["items"][0]["content"]
    assert sink.rows == [d["record"]] and list(gov.records) == [d["record"]]
    assert EMAIL not in json.dumps(d["record"])
    assert gov.policy["id"] == "default" and len(gov.policy["digest"]) == 32


def test_a_failing_sink_never_changes_the_decision(caplog):
    gov = _gov(sink=Sink(fail=True))
    with caplog.at_level(logging.WARNING, logger="context_compiler.handoff"):
        d = gov.import_package(gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)]), "agent-b")
    assert d["verdict"] == "allow"
    assert "not stored (ConnectionError)" in caplog.text
    assert "database down" not in caplog.text


def test_expiry_follows_the_host_clock():
    clock = Clock()
    gov = _gov(clock=clock)
    pkg = gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)], ttl_s=60)
    clock.t += 61
    d = gov.import_package(pkg, "agent-b")
    assert [r["code"] for r in d["record"]["reasons"]] == ["expired"]


def test_seal_refusals_carry_the_rust_code():
    gov = _gov()
    got = gov.import_package(gov.seal("agent-a", ["agent-b"], [
        {**_item("i1", CLEAN), "restrictions": {"labels": [], "export": False}}]), "agent-b")
    with pytest.raises(HandoffRefused) as e:
        gov.seal("agent-b", ["agent-c"], got["items"])
    assert e.value.code == "export_not_permitted"
    with pytest.raises(HandoffRefused) as e:
        gov.seal("agent-a", [], [_item("i1", CLEAN)])
    assert e.value.code == "no_recipients"


def test_a_compressed_copy_keeps_its_labels():
    gov = _gov(roles={"analyst": ["finance"]})
    got = gov.import_package(gov.seal("agent-a", ["analyst"], [_item("f1", CLEAN, ["finance"])]), "analyst")
    copy = gov.compress_item(got["items"][0], "O2")
    assert copy["restrictions"]["labels"] == ["finance"] and copy["parent_ids"] == ["f1"]
    d = gov.import_package(gov.seal("analyst", ["writer"], [copy]), "writer")
    assert d["verdict"] == "block" and d["record"]["reasons"][0]["code"] == "control.label.finance"


def test_mode_comes_from_the_environment_and_unknown_values_mean_shared(monkeypatch):
    monkeypatch.delenv("CC_HANDOFF_MODE", raising=False)
    assert deployment_from_env() == "local"
    monkeypatch.setenv("CC_HANDOFF_MODE", "shared")
    assert deployment_from_env() == "shared"
    monkeypatch.setenv("CC_HANDOFF_MODE", "team")
    assert deployment_from_env() == "shared"


def test_the_key_file_is_created_once_and_reused(tmp_path):
    path = tmp_path / "handoff.key"
    a = HandoffGovernance(key_path=path, deployment="local")
    pkg = a.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)])
    b = HandoffGovernance(key_path=path, deployment="local")
    assert b.import_package(pkg, "agent-b")["verdict"] == "allow", "same key file, same project key"
    assert len(path.read_text().strip()) == 64


def test_no_key_means_no_governor(tmp_path):
    bad = tmp_path / "handoff.key"
    bad.write_text("not a key")
    with pytest.raises(RuntimeError, match="no handoff key"):
        HandoffGovernance(key_path=bad, deployment="local")


def test_interceptors_hand_over_a_governed_package():
    gov = _gov()
    a = ContextInterceptor(level="O1", context_sharing=True, agent_id="researcher", handoff_governance=gov)
    b = ContextInterceptor(level="O1", context_sharing=True, agent_id="writer", handoff_governance=gov)
    a.intercept_value(NOTE, source="tool", name="crm")
    pkg = a.export_context(recipients=["writer"])
    assert isinstance(pkg, str) and json.loads(pkg)["version"] == 2
    d = b.import_context(pkg)
    assert d["verdict"] == "redact"
    kept = b._imported_contexts[0]
    assert isinstance(kept, ImportedContext) and kept.source_agent_id == "researcher"
    assert EMAIL not in kept.to_prompt() and "[EMAIL_1]" in kept.to_prompt()


def test_a_blocked_import_keeps_nothing():
    gov = _gov()
    a = ContextInterceptor(level="O1", context_sharing=True, agent_id="researcher", handoff_governance=gov)
    c = ContextInterceptor(level="O1", context_sharing=True, agent_id="intruder", handoff_governance=gov)
    a.intercept_value(CLEAN, source="tool", name="ci")
    d = c.import_context(a.export_context(recipients=["writer"]))
    assert d["verdict"] == "block" and c._imported_contexts == []


def test_legacy_context_package_still_imports_on_a_local_install(monkeypatch):
    monkeypatch.delenv("CC_HANDOFF_MODE", raising=False)
    a = ContextInterceptor(level="O1", context_sharing=True)
    a.intercept_value(CLEAN, source="tool", name="ci")
    legacy = a.export_context("span-1")
    assert isinstance(legacy, ContextPackage)
    b = ContextInterceptor(level="O1", context_sharing=True, handoff_governance=_gov())
    d = b.import_context(legacy)
    assert d["verdict"] == "allow" and d["record"]["verified"] is False
    assert d["record"]["reasons"][0]["effect"] == "warn"


def test_legacy_context_package_is_blocked_on_a_shared_install():
    a = ContextInterceptor(level="O1", context_sharing=True)
    a.intercept_value(CLEAN, source="tool", name="ci")
    b = ContextInterceptor(level="O1", context_sharing=True, handoff_governance=_gov(deployment="shared"))
    d = b.import_context(a.export_context("span-1"))
    assert d["verdict"] == "block" and b._imported_contexts == []


def test_default_governance_is_one_per_process_and_writes_no_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_HANDOFF_KEY_PATH", str(tmp_path / "never.key"))
    assert default_governance() is default_governance()
    assert not (tmp_path / "never.key").exists()


def test_non_ascii_content_survives_python_reserialization():
    gov = _gov()
    text = "Résumé for the Tōkyō launch — naïve café plan \U0001F680 and 東京 notes."
    pkg = gov.seal("agent-a", ["agent-b"], [_item("i1", text)])
    rewritten = json.dumps(json.loads(pkg), ensure_ascii=True, indent=2, sort_keys=False)
    d = gov.import_package(rewritten, "agent-b")
    assert d["verdict"] == "allow" and d["items"][0]["content"] == text


def test_packages_may_be_given_as_str_bytes_dict_or_contextpackage():
    gov = _gov()
    for n, wrap in enumerate((lambda s: s, lambda s: s.encode("utf-8"), json.loads)):
        pkg = gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)], package_id=f"p{n}")
        assert gov.import_package(wrap(pkg), "agent-b")["verdict"] == "allow"
    legacy = ContextPackage(package_id="old-1", source_agent_id="default", span_id="", created_at=1.0,
                            entries=[{"packet_id": "k1", "source_type": "tool", "source_name": "x",
                                      "compressed_text": CLEAN, "tokens": 9}],
                            total_tokens=9, compression_summary={})
    assert gov.import_package(legacy, "agent-b")["record"]["verified"] is False


KEY = bytes(range(32))


class StateSink(Sink):
    """A sink that also hands back the stored records, like PostgresSink.handoff_records."""

    def __init__(self, records=(), total=None, fail=False):
        super().__init__()
        self.stored, self.total, self.broken = list(records), total, fail

    def handoff_records(self, project):
        if self.broken:
            raise ConnectionError("database down")
        return json.dumps(self.stored), len(self.stored) if self.total is None else self.total


def test_a_restarted_governance_restores_replay_and_blocked_sets(tmp_path):
    clock = Clock()
    first = HandoffGovernance(key=KEY, deployment="local", roles={"analyst": ["finance"]}, clock=clock)
    ok = first.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)], package_id="p-ok")
    fin = first.seal("agent-a", ["agent-b"], [_item("f1", NOTE, ["finance"])], package_id="p-fin")
    allowed = first.import_package(ok, "agent-b")
    blocked = first.import_package(fin, "agent-b")
    assert (allowed["verdict"], blocked["verdict"]) == ("allow", "block")
    sink = StateSink([allowed["record"], blocked["record"]])
    second = HandoffGovernance(key=KEY, deployment="local", sink=sink, clock=clock)
    assert second.blocked() == first.blocked(), "restored set equals the live one"
    assert [r["code"] for r in second.import_package(ok, "agent-b")["record"]["reasons"]] == ["replayed"]
    again = second.import_package(second.seal("agent-a", ["agent-b"], [_item("other", NOTE, [])], package_id="p3"),
                                  "agent-b")
    assert again["verdict"] == "block" and again["record"]["reasons"][0]["code"] == "previously_blocked"
    ids = {allowed["record"]["decision_id"], blocked["record"]["decision_id"]}
    assert again["record"]["decision_id"] not in ids


def test_unreadable_handoff_state_means_no_governor():
    with pytest.raises(RuntimeError, match="handoff state unreadable"):
        HandoffGovernance(key=KEY, deployment="local", sink=StateSink(fail=True))

    class Garbage(Sink):
        def handoff_records(self, project):
            return "{not json", 0

    with pytest.raises(RuntimeError, match="handoff state unreadable"):
        HandoffGovernance(key=KEY, deployment="local", sink=Garbage())


def test_clear_blocked_needs_an_actor_and_reason_and_is_audited(caplog):
    gov = _gov(roles={"analyst": ["finance"]})
    gov.import_package(gov.seal("agent-a", ["agent-b"], [_item("f1", NOTE, ["finance"])]), "agent-b")
    assert gov.blocked()
    for actor, reason in (("", "r"), ("op", ""), ("  ", "r"), ("op", "   ")):
        with pytest.raises(ValueError):
            gov.clear_blocked(actor, reason)
    assert gov.blocked(), "a refused clear changes nothing"
    with caplog.at_level(logging.WARNING, logger="context_compiler.handoff"):
        gov.clear_blocked("operator-1", "reviewed ticket 42")
    assert gov.blocked() == [] and "operator-1" in caplog.text and "reviewed ticket 42" in caplog.text

    class Audited(Sink):
        def __init__(self):
            super().__init__()
            self.events = []

        def emit_handoff_operator_event(self, record):
            self.events.append(record)

    sink = Audited()
    g2 = _gov(sink=sink)
    g2.import_package(g2.seal("agent-a", ["agent-b"], [_item("f1", NOTE, ["finance"])]), "agent-b")
    g2.clear_blocked("operator-1", "reviewed")
    assert [(e["action"], e["actor"], e["reason"]) for e in sink.events] == [("clear_blocked", "operator-1", "reviewed")]


def test_an_engine_error_warns_once_per_governor(caplog, monkeypatch):
    monkeypatch.setenv("CC_HANDOFF_TEST_HOOKS", "1")
    gov = _gov()
    pkgs = [gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)]) for _ in range(3)]  # a panic poisons seal too
    with caplog.at_level(logging.WARNING, logger="context_compiler.handoff"):
        gov._gov._arm_test_panic(__import__("context_compiler._core", fromlist=["x"]).HANDOFF_TEST_PANIC_TOKEN)
        for pkg in pkgs:
            assert gov.import_package(pkg, "agent-b")["verdict"] == "block"
    assert caplog.text.count("until an operator restores or clears the set") == 1


def test_tests_never_use_the_real_home_key():
    from context_compiler.handoff_governance import default_key_path
    assert default_key_path().parent.name != ".context-compiler"


# --- the shared replay hook (C3 R4 AG25) ---------------------------------------------------------------------------

def test_a_replay_hook_admits_only_a_package_id_it_inserted_and_is_asked_only_for_verified_packages():
    answers, asked = ["inserted", "conflict", "error", "timeout"], []

    def replay(package_id):
        asked.append(package_id)
        return answers.pop(0)
    sink = Sink()
    gov = _gov(replay=replay, sink=sink)
    sender = _gov()
    first = gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)])
    d = gov.import_package(first, "agent-b", annotate={"a2a_task": "a2at_x", "bad": {"nested": 1}})
    assert d["verdict"] == "allow" and asked == [json.loads(first)["package_id"]]
    assert sink.rows[-1]["a2a_task"] == "a2at_x" and "bad" not in sink.rows[-1]
    assert "a2a_task" not in d["record"]  # only the stored copy is annotated
    for code in ("replayed", "replay_unavailable", "replay_unavailable"):
        d = gov.import_package(gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)]), "agent-b")
        assert d["verdict"] == "block" and d["items"] == [] and d["vault_entries"] == []
        assert [r["code"] for r in d["record"]["reasons"]] == [code]
        assert all(it["action"] == "blocked" for it in d["record"]["items"])
    # a package the governor blocks itself never reaches the hook (its id is not a verified one)
    n = len(asked)
    assert gov.import_package(sender.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)]), "agent-b")["verdict"] \
        == "block"
    assert len(asked) == n


def test_a_raising_replay_hook_blocks(caplog):
    def replay(_):
        raise ConnectionError("db at 10.0.0.5 down")
    gov = _gov(replay=replay)
    with caplog.at_level(logging.WARNING, logger="context_compiler.handoff"):
        d = gov.import_package(gov.seal("agent-a", ["agent-b"], [_item("i1", CLEAN)]), "agent-b")
    assert d["verdict"] == "block" and d["record"]["reasons"][0]["code"] == "replay_unavailable"
    assert "10.0.0.5" not in caplog.text
