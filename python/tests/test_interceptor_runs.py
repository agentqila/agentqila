import uuid

from context_compiler import ContextInterceptor, runs
from context_compiler.interceptor import _get_current_run, _set_current_run


def _history(n):
    msgs = [{"role": "system", "content": "be brief"}]
    for i in range(n):
        msgs.append({"role": "user", "content": f"question {i}"})
        if i < n - 1:
            msgs.append({"role": "assistant", "content": f"answer {i}"})
    return msgs


def test_growing_history_same_run_turns_increase():
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request(_history(1))
    first = cc.last_run
    cc.intercept_request(_history(2))
    second = cc.last_run
    assert first.run_id == second.run_id
    assert (first.turn_seq, second.turn_seq) == (1, 2)


def test_conversation_id_is_the_key():
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request(_history(1), conversation_id="conv-42")
    assert cc.last_run.run_id == runs.fallback_run_id("conv-42")


def test_uuid_session_id_is_the_run():
    sid = str(uuid.uuid4())
    cc = ContextInterceptor(agent_id="a", session_id=sid)
    cc.intercept_request(_history(1))
    assert cc.last_run.run_id == sid


def test_current_run_is_set_after_call():
    _set_current_run(None, None)
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request(_history(1))
    assert _get_current_run() == (cc.last_run.run_id, cc.last_run.turn_seq)


def test_tracker_failure_never_breaks_intercept_request():
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request(_history(1))
    assert cc.last_run is not None

    def boom(*a, **k):
        raise RuntimeError("tracker down")

    cc._run_identity.resolve = boom
    system, msgs = cc.intercept_request(_history(2), system="s")
    assert msgs is not None
    assert cc.last_run is None


def test_same_system_prompt_different_first_user_message_are_different_runs():
    """Runtime key (ruling FW-5): the first non-system message, so a shared system prompt never merges conversations."""
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request([{"role": "system", "content": "be brief"}, {"role": "user", "content": "fix the bug"}])
    a = cc.last_run
    cc.intercept_request([{"role": "system", "content": "be brief"}, {"role": "user", "content": "write a poem"}])
    b = cc.last_run
    assert a.run_id != b.run_id and (a.turn_seq, b.turn_seq) == (1, 1)
    assert a.run_id == runs.fallback_run_id(runs.conversation_key([{"role": "user", "content": "fix the bug"}]))
    # The proxy's key stays messages[0]: both conversations share it.
    assert runs.conversation_key([{"role": "system", "content": "be brief"}]) == runs.conversation_key(
        [{"role": "system", "content": "be brief"}, {"role": "user", "content": "x"}])


def test_the_tracker_is_created_with_the_interceptor():
    cc = ContextInterceptor(agent_id="a")
    assert isinstance(cc._run_identity, runs.RunIdentity)


def test_a_stale_core_fails_the_runs_import_with_a_clear_error(monkeypatch):
    import importlib
    import sys

    import pytest

    from context_compiler import _core
    monkeypatch.delattr(_core, "runs_conversation_key_for_runtime")
    saved = sys.modules.pop("context_compiler.runs")
    try:
        with pytest.raises(ImportError, match="dev_build_core.py"):
            importlib.import_module("context_compiler.runs")
    finally:
        sys.modules["context_compiler.runs"] = saved
