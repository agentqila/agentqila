"""The tool_decisions step (spec Phase B) over the Rust classifier: dicts read in place, rows, the trace step,
dedupe and gap, local capture. Classifier semantics are tested in Rust (crates/cc-telemetry/tests/classify.rs)."""
import json
import statistics
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler.runs import RunContext, conversation_key, run_delta
from context_compiler.tool_decisions import (DecisionCapture, DecisionTracker, classify, client_version,
                                             command_class, tool_decisions_step)
from context_compiler.trace import COMPONENT_IDS, COMPONENTS, TraceRecorder

REJECT = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
          "the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you "
          "how to proceed.")
INTERRUPT = "[Request interrupted by user for tool use]"
HDRS = [("User-Agent", "claude-cli/2.1.291 (external, cli)")]
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"


def _use(tid, name="Bash", command="git status"):
    return {"type": "tool_use", "id": tid, "name": name,
            "input": {"command": command} if name == "Bash" else {"q": 1}}


def _result(tid, content="ok", is_error=None):
    b = {"type": "tool_result", "tool_use_id": tid, "content": content}
    if is_error is not None:
        b["is_error"] = is_error
    return b


def _body(uses, results, extra_user=(), history=()):
    return {"model": "claude-opus-5-5", "tools": [{"name": "Bash"}],
            "messages": [{"role": "user", "content": "fix the tests"}, *history,
                         {"role": "assistant", "content": uses},
                         {"role": "user", "content": [*results, *extra_user]}]}


def _outcomes(res):
    return [(d["tool"], d["command_class"], d["outcome"], d["interrupted"]) for d in res["decisions"]]


def _trace():
    t = TraceRecorder(agent_id="claude-code")
    t.policy = {"client": "claude_code", "provider": "anthropic"}
    return t


def test_classify_reads_the_request_dicts():
    res = classify(_body([_use("t1", command="rm -rf build")], [_result("t1", REJECT, True)],
                         [{"type": "text", "text": INTERRUPT}]))
    assert _outcomes(res) == [("Bash", "rm", "rejected_user", True)] and res["interrupted"]
    assert classify(_body([_use("t1")], [_result("t1")]))["unclassified_errors"] == 0


@pytest.mark.parametrize("body", [
    None, [], {"messages": "x"}, {"messages": [1, None, "s"]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result"}]}]},
    {"messages": [{"role": "assistant", "content": "text"},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": 5,
                                                "content": [{"type": "image", "source": {}}, 7]}]}]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": object(), "is_error": 1}]}]},
])
def test_malformed_bodies_never_raise(body):  # Review Focus 2
    assert set(classify(body)) == {"decisions", "unclassified_errors", "interrupted", "unclassified"}


def test_many_results_are_all_classified():  # Review Focus 2
    res = classify(_body([_use(f"t{i}", command="ls") for i in range(500)], [_result(f"t{i}") for i in range(500)]))
    assert len(res["decisions"]) == 500


def test_client_version_and_command_class_through_core():
    assert client_version(HDRS) == "2.1.291"
    assert client_version([("user-agent", "curl/8")]) == "" and client_version(None) == ""
    assert command_class("git push origin main") == "git push" and command_class(None) == "other"


def test_tracker_through_core():
    t = DecisionTracker(max_conversations=2, max_ids=2)
    t.response_done("c1", "r1", at=100.0)
    assert t.lookup("c1", 104.25) == (4250, "r1") and t.lookup("c9", 1.0) == (None, None)
    assert t.seen("c1", "a") is False and t.seen("c1", "a") is True


def test_step_records_rows_and_a_warned_step():
    tr, t = DecisionTracker(), _trace()
    body = _body([_use("t1"), _use("t2", command="rm -rf x")], [_result("t1"), _result("t2", REJECT, True)])
    conv = conversation_key(body["messages"])
    tr.response_done(conv, "11111111-2222-4333-8444-555555555555", at=t.started_at - 2.0)
    tool_decisions_step(t, body, SimpleNamespace(run_id=RUN), HDRS, tr)
    rows = t.tool_decisions
    assert [(r["outcome"], r["command_class"]) for r in rows] == [("approved", "git status"), ("rejected_user", "rm")]
    r = rows[0]
    assert r["run_id"] == RUN and r["client"] == "claude_code" and r["client_version"] == "2.1.291"
    assert r["conversation_id"] == conv and r["request_id"] == t.request_id and r["gap_ms"] == 2000
    assert r["prev_request_id"] == "11111111-2222-4333-8444-555555555555" and r["created_at"] == t.started_at
    (step,) = t.rows()
    assert step["component"] == "tool_decisions" and step["action"] == "warned"
    assert "1 approved, 1 rejected_user" in step["decision"] and "rm -rf" not in json.dumps(rows)
    assert json.loads(step["detail"])["counts"] == {"approved": 1, "rejected_user": 1}
    assert t.decision_conv == conv


def test_step_skips_results_already_recorded():
    tr, body = DecisionTracker(), _body([_use("t1")], [_result("t1")])
    t1, t2 = _trace(), _trace()
    tool_decisions_step(t1, body, None, HDRS, tr)
    tool_decisions_step(t2, body, None, HDRS, tr)
    assert len(t1.tool_decisions) == 1 and t2.tool_decisions == []
    (row,) = t2.rows()
    assert row["action"] == "skipped" and "already recorded" in row["decision"]


def test_step_without_tool_results_is_skipped():
    t = _trace()
    tool_decisions_step(t, {"messages": [{"role": "user", "content": "hi"}], "tools": [{"name": "Bash"}]}, None, HDRS,
                        DecisionTracker())
    assert t.rows()[0]["action"] == "skipped" and t.tool_decisions == [] and t.decision_conv


def test_step_failure_is_an_error_step(monkeypatch):
    import context_compiler.tool_decisions as td

    def boom(*a, **k):
        raise RuntimeError("boom /home/alice")

    monkeypatch.setattr(td, "classify", boom)
    t = _trace()
    td.tool_decisions_step(t, _body([_use("t1")], [_result("t1")]), None, HDRS, DecisionTracker())
    (row,) = t.rows()
    assert row["action"] == "error" and "RuntimeError" in row["decision"] and "alice" not in row["decision"]


def test_capture_writes_redacted_samples(tmp_path):
    cap = DecisionCapture(tmp_path / "samples.jsonl")
    body = _body([_use("t1")], [_result("t1", "Denied: token sk-ant-api03-" + "Z" * 40, True)])
    tool_decisions_step(_trace(), body, None, HDRS, DecisionTracker(), capture=cap)
    (line,) = (tmp_path / "samples.jsonl").read_text(encoding="utf-8").splitlines()
    d = json.loads(line)
    assert d["tool"] == "Bash" and d["client_version"] == "2.1.291" and d["text"].startswith("Denied:")
    assert "Z" * 20 not in line


def test_capture_is_off_by_default_and_lives_outside_the_repo():
    assert DecisionCapture.from_env({}) is None
    cap = DecisionCapture.from_env({"CC_PROXY_CAPTURE_DECISIONS": "1"})
    repo = Path(__file__).resolve().parents[2]
    assert cap is not None and repo not in cap.path.resolve().parents


def test_tool_decisions_is_a_graph_node_after_provider_policy():
    # after the provider policy and the run / turn link, before anything that rewrites tool results
    # (slice 2: the tool filter runs between the run link and the tool decisions; slice 4: the budget check after it)
    # (prompt registry: the prompt step sits between the run link and the tool filter)
    assert COMPONENT_IDS[COMPONENT_IDS.index("provider_policy") + 5] == "tool_decisions"
    assert COMPONENT_IDS[COMPONENT_IDS.index("provider_policy") + 4] == "budget"
    assert COMPONENT_IDS[COMPONENT_IDS.index("provider_policy") + 3] == "tool_filter"
    assert COMPONENT_IDS[COMPONENT_IDS.index("provider_policy") + 2] == "prompt"
    assert COMPONENT_IDS[COMPONENT_IDS.index("provider_policy") + 1] == "run_tracker"
    assert {c[0]: c[2] for c in COMPONENTS}["tool_decisions"] == "observe"


def test_refusals_are_not_safety_warnings_on_the_run():
    ctx = RunContext(run_id=RUN, parent_run_id=None, tool_use_id="", session_id="", turn_seq=1, new_turn=False,
                     first_request=False, title="")
    trace = SimpleNamespace(run=ctx, usage_row=None, policy={}, started_at=1.0, content=[])
    assert run_delta(trace, [{"component": "tool_decisions", "action": "warned"}])["warned"] == 0
    assert run_delta(trace, [{"component": "secret_guard", "action": "warned"}])["warned"] == 1


@pytest.mark.perf
def test_classifier_stays_cheap_on_a_long_conversation():
    history = []
    for i in range(200):
        history += [{"role": "assistant", "content": [_use(f"h{i}", command="ls")]},
                    {"role": "user", "content": [_result(f"h{i}", "x" * 2000)]}]
    body = _body([_use(f"t{i}") for i in range(20)], [_result(f"t{i}") for i in range(20)], history=history)
    for _ in range(20):
        classify(body)
    ts = []
    for _ in range(200):
        t0 = time.perf_counter()
        classify(body)
        ts.append((time.perf_counter() - t0) * 1000)
    assert statistics.median(ts) < 0.5


CLASSIFY_PANIC = "cc-telemetry: panic on the next classify call (tests only)"


def test_a_classifier_panic_is_an_empty_result_counted_and_the_step_goes_on():
    from context_compiler import _core
    with pytest.raises(ValueError):
        _core._telemetry_arm_classify_panic("not the token")
    before = _core.telemetry_binding_panics()
    _core._telemetry_arm_classify_panic(CLASSIFY_PANIC)
    t = _trace()
    tool_decisions_step(t, _body([_use("t1")], [_result("t1")]), None, HDRS, DecisionTracker())  # never raises
    assert _core.telemetry_binding_panics() == before + 1
    assert t.tool_decisions == [] and t.rows()[0]["action"] == "skipped"
    assert len(classify(_body([_use("t1")], [_result("t1")]))["decisions"]) == 1  # one-shot


def test_safety_lists_come_from_rust_and_allow_entry_is_the_gate():
    from context_compiler import _core
    lists = _core.telemetry_safety_lists()
    assert {"classes", "tools", "no_prompt", "mcp_read_verbs", "suggestible_classes", "suggestible_tools",
            "mcp_deny_words"} == set(lists)
    assert lists["suggestible_tools"] == ["WebSearch"] and "git status" in lists["suggestible_classes"]
    assert _core.telemetry_allow_entry("Bash", "git status") == "Bash(git status:*)"
    assert _core.telemetry_allow_entry("Bash", "rm") is None and _core.telemetry_allow_entry("Edit", "") is None


def test_capture_writes_nothing_under_a_client_profile_privacy_floor(tmp_path):
    from context_compiler import privacy_mode as pm
    cap = DecisionCapture(tmp_path / "samples.jsonl")
    body = _body([_use("t1")], [_result("t1", "Denied: nope", True)])
    tok = pm.CURRENT_CLIENT_FLOOR.set("encrypted")
    try:
        tool_decisions_step(_trace(), body, None, HDRS, DecisionTracker(), capture=cap)
    finally:
        pm.CURRENT_CLIENT_FLOOR.reset(tok)
    assert not (tmp_path / "samples.jsonl").exists()
