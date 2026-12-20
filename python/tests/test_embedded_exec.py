"""Embedded execution lifecycle (context_compiler.embedded_exec): scopes, propagation, tool attempts, model-call links,
dedup, telemetry isolation, privacy, and end-to-end validation by the real Rust ingest (via the fake control plane).
Phase 2 of 2026-11-13-embedded-auto-instrumentation (H1-H4, T1-T3, A3, F1, C3)."""
from __future__ import annotations

import asyncio
import contextvars
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded, embedded_exec as xe  # noqa: E402
from context_compiler.embedded import _ACTING, Runtime  # noqa: E402
from test_embedded_runtime import BODY, HEADERS, PATH, REPLY, Clock  # noqa: E402


@pytest.fixture
def cp():
    return FakeControlPlane()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def rt(cp, clock):
    r = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, clock=clock.m, wall=clock.w, background=False)
    yield r
    r.close()


def execs(rt):
    return [r for _, r in list(rt._usage) + list(rt._telemetry) if r.get("kind") == "exec"]


def by_phase(rt, phase, **kw):
    return [r for r in execs(rt) if r["phase"] == phase and all(r.get(k) == v for k, v in kw.items())]


def flush(cp, rt, clock):
    clock.mono += 3
    rt.tick()


# ---- scopes ----

def test_scope_emits_started_then_succeeded_and_sets_the_current_exec(rt):
    with rt.exec_scope("agent", "planner") as s:
        assert _ACTING.get().exec == s.exec_id and _ACTING.get().run == s.run
    assert _ACTING.get().exec is None
    ev = execs(rt)
    assert [e["phase"] for e in ev] == ["started", "succeeded"]
    assert all(e["exec_id"] == s.exec_id and e["run_id"] == s.run and e["label"] == "planner" for e in ev)
    assert "parent_exec_id" not in ev[0] and ev[1]["duration_ms"] >= 0


def test_nested_scopes_set_the_parent_and_siblings_stay_siblings(rt):
    with rt.exec_scope("workflow") as w:
        with rt.exec_scope("agent", "a") as a:
            with rt.exec_scope("tool", "t") as t:
                pass
        with rt.exec_scope("agent", "b") as b:
            pass
    parent = {e["exec_id"]: e.get("parent_exec_id") for e in by_phase(rt, "started")}
    assert parent == {w.exec_id: None, a.exec_id: w.exec_id, t.exec_id: a.exec_id, b.exec_id: w.exec_id}
    assert {e["run_id"] for e in execs(rt)} == {w.run}  # one minted root run for the whole tree


def test_a_run_in_scope_is_used_not_replaced(rt):
    with rt.acting_as(run="run_given"):
        with rt.exec_scope("workflow") as w:
            pass
    assert w.run == "run_given" and {e["run_id"] for e in execs(rt)} == {"run_given"}


def test_exception_is_failed_with_a_class_and_is_never_swallowed(rt):
    class BoomError(ValueError):
        pass
    with pytest.raises(BoomError):
        with rt.exec_scope("agent"):
            raise BoomError("secret prompt text sk-ant-123")
    (end,) = by_phase(rt, "failed")
    assert end["error_class"] == "validation"
    assert "secret" not in json.dumps(execs(rt)) and "sk-ant" not in json.dumps(execs(rt))


def test_timeout_is_timed_out_not_failed(rt):
    with pytest.raises(TimeoutError):
        with rt.exec_scope("tool"):
            raise TimeoutError("slow")
    assert [e["phase"] for e in execs(rt)] == ["started", "timed_out"]
    assert execs(rt)[1]["error_class"] == "timeout"


def test_async_scope_and_cancellation_is_cancelled_not_success(rt):
    async def main():
        started = asyncio.Event()

        async def work():
            async with rt.exec_scope("agent", "slow"):
                started.set()
                await asyncio.sleep(30)
        t = asyncio.create_task(work())
        await started.wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(main())
    assert [e["phase"] for e in execs(rt)] == ["started", "cancelled"]
    assert not by_phase(rt, "succeeded")


def test_concurrent_async_tasks_never_inherit_each_others_exec_or_run(rt):
    seen = {}

    async def one(name):
        async with rt.exec_scope("workflow", name) as s:
            await asyncio.sleep(0.01)
            async with rt.exec_scope("agent", name + "-agent") as a:
                await asyncio.sleep(0.01)
                seen[name] = (s.exec_id, s.run, a.exec_id, _ACTING.get().exec, _ACTING.get().run)

    async def main():
        await asyncio.gather(*(one(f"w{i}") for i in range(5)))
    asyncio.run(main())
    assert len({v[1] for v in seen.values()}) == 5  # five roots, five runs
    parents = {e["exec_id"]: e.get("parent_exec_id") for e in by_phase(rt, "started")}
    for sid, run, aid, cur, cur_run in seen.values():
        assert cur == aid and cur_run == run and parents[aid] == sid and parents[sid] is None


def test_executor_threads_carry_the_context_when_it_is_copied_and_do_not_when_it_is_not(rt):
    """The AutoGen regression pattern: a tool run on an executor thread keeps the run/exec only through
    contextvars.copy_context(); a bare thread does not inherit (and must not inherit another run's)."""
    got = {}
    with rt.exec_scope("agent", "caller") as a:
        ctx = contextvars.copy_context()

        def tool(tag):
            got[tag] = (_ACTING.get().exec, _ACTING.get().run)
            with rt.exec_scope("tool", tag):
                pass
        with ThreadPoolExecutor(2) as ex:
            ex.submit(ctx.run, tool, "copied").result()
            ex.submit(tool, "bare").result()
    assert got["copied"] == (a.exec_id, a.run)
    assert got["bare"] == (None, None)
    child = [e for e in by_phase(rt, "started") if e.get("label") == "copied"][0]
    assert child["parent_exec_id"] == a.exec_id and child["run_id"] == a.run
    assert by_phase(rt, "started", label="bare")[0]["run_id"] != a.run  # its own root, not a wrong parent


def test_acting_as_keeps_the_exec(rt):
    with rt.exec_scope("agent") as a:
        with rt.acting_as(project="p1"):
            assert _ACTING.get().exec == a.exec_id


def test_bad_arguments_are_a_value_error_before_anything_runs(rt):
    for kw in ({"type": "nap"}, {"type": "agent", "label": "bad\nlabel"}, {"type": "agent", "op_id": "has space"},
               {"type": "agent", "retry_layer": "network"}, {"type": "agent", "attempt": -1}):
        with pytest.raises(ValueError):
            rt.exec_scope(**kw)
    assert execs(rt) == []


def test_links_are_deduped_and_capped(rt):
    with rt.exec_scope("agent", links=["x1", "x1", "x2"]):
        pass
    assert execs(rt)[0]["links"] == ["x1", "x2"]
    with pytest.raises(ValueError):
        rt.exec_scope("agent", links=[f"l{i}" for i in range(17)])


# ---- explicit events ----

def test_exec_event_is_explicit_with_the_current_parent_and_unverified(rt):
    with rt.exec_scope("agent") as a:
        eid = rt.exec_event("approval", "requested", label="refund")
        rt.exec_event("approval", "approved", exec_id=eid)
    ev = by_phase(rt, "requested")[0]
    assert ev["basis"] == "explicit" and ev["parent_exec_id"] == a.exec_id and ev["exec_id"] == eid
    assert all("decision_verified" not in e for e in execs(rt))  # A3: telemetry never vouches for a decision
    assert by_phase(rt, "approved")[0]["exec_id"] == eid


# ---- model calls link usage to the current exec (F1) ----

def one_call(rt):
    call = rt.begin(PATH, HEADERS, BODY)
    out = call.reply(200, REPLY)
    assert out["ok"]
    call.close()
    return call


def test_a_model_call_inside_a_scope_emits_a_model_call_naming_its_usage_row(rt):
    with rt.exec_scope("agent") as a:
        call = one_call(rt)
    (mc,) = [e for e in execs(rt) if e["type"] == "model_call"]
    assert mc["request_id"] == call.request_id and mc["parent_exec_id"] == a.exec_id and mc["phase"] == "succeeded"
    usage = [r for _, r in rt._usage if r.get("kind") == "usage"]
    assert usage and usage[0]["request_id"] == call.request_id


def test_a_model_call_outside_any_scope_emits_no_exec_record(rt):
    one_call(rt)
    assert execs(rt) == []


def test_two_hooks_reporting_one_model_call_count_once(rt):
    with rt.exec_scope("agent"):
        call = one_call(rt)
        again = rt.exec_event("model_call", "succeeded", request_id=call.request_id)
    assert len([e for e in execs(rt) if e["type"] == "model_call"]) == 1
    assert again == [e for e in execs(rt) if e["type"] == "model_call"][0]["exec_id"]


# ---- tool attempts (T1-T3) ----

def test_denied_tool_never_starts(rt):
    with rt.acting_as(run="r1"):
        v = rt.tool_call("delete_repo")
    assert not v.allowed and not v.attempt.allowed
    assert [e["phase"] for e in execs(rt)] == ["denied"]
    assert execs(rt)[0]["policy_request_id"] == v.request_id and execs(rt)[0]["tool"] == "delete_repo"
    assert v.attempt.succeeded() is False and v.attempt.failed(ValueError()) is False
    assert [e["phase"] for e in execs(rt)] == ["denied"]  # a denied tool has no execution to report on


def test_allowed_then_throws_is_failed_not_denied(rt):
    with rt.exec_scope("agent") as a:
        v = rt.tool_call("search_docs")
        try:
            with v.attempt:
                raise ConnectionError("db down: password=hunter2")
        except ConnectionError:
            pass
    ev = [e for e in execs(rt) if e["type"] == "tool"]
    assert [e["phase"] for e in ev] == ["started", "failed"]
    assert ev[1]["error_class"] == "connection" and ev[0]["parent_exec_id"] == a.exec_id
    assert ev[0]["policy_request_id"] == v.request_id
    assert "hunter2" not in json.dumps(ev) and not by_phase(rt, "denied")


def test_attempt_outcomes_and_first_terminal_wins(rt):
    with rt.acting_as(run="r1"):
        s, f, c, t = (rt.tool_call("search_docs").attempt for _ in range(4))
    assert s.succeeded() and not s.failed("timeout")  # the second report is ignored
    assert f.failed(RuntimeError("x")) and c.cancelled() is True and t.timed_out()
    got = {e["exec_id"]: (e["phase"], e.get("error_class")) for e in execs(rt) if e["phase"] != "started"}
    assert got == {s.exec_id: ("succeeded", None), f.exec_id: ("failed", "other"),
                   c.exec_id: ("cancelled", "cancelled"), t.exec_id: ("timed_out", "timeout")}


def test_an_unreported_attempt_stays_started_never_succeeded(rt):
    with rt.acting_as(run="r1"):
        rt.tool_call("search_docs")
    assert [e["phase"] for e in execs(rt)] == ["started"]


def test_error_class_allow_list():
    class RateLimitError(Exception):
        pass

    class MyTimeout(TimeoutError):
        pass
    assert xe.error_class(RateLimitError("x")) == "rate_limited"
    assert xe.error_class(MyTimeout()) == "timeout" and xe.error_class(KeyError("k")) == "other"
    assert xe.error_class("permission") == "permission" and xe.error_class("secret text here") == "other"
    assert xe.error_class(asyncio.CancelledError()) == "cancelled"
    assert set(xe._NAMES.values()) <= set(xe.ERROR_CLASSES)


def test_a_framework_loop_cap_is_the_loop_cap_class():
    """Gap 10: the exceptions frameworks raise at their own cap (by type name), and the public `LoopCapReached` for an
    application's own loop, end an execution `failed` with error class `loop_cap`."""
    class GraphRecursionError(RecursionError):
        pass

    class LlmCallsLimitExceededError(Exception):
        pass

    class MaxTurnsExceeded(Exception):
        pass
    assert "loop_cap" in xe.ERROR_CLASSES
    for exc in (GraphRecursionError("x"), LlmCallsLimitExceededError("x"), MaxTurnsExceeded("x"), xe.LoopCapReached("x")):
        assert xe.classify_exit(exc) == ("failed", "loop_cap"), type(exc).__name__
    assert xe.classify_exit(RecursionError("deep python stack")) == ("failed", "other")


def test_a_scope_can_be_ended_with_an_outcome_it_was_not_raised_with(rt):
    """A framework that stops quietly at its cap raises nothing: the adapter names the outcome on the open scope."""
    with rt.exec_scope("workflow") as s:
        s.outcome(xe.LoopCapReached("cap"))
    [end] = by_phase(rt, "failed", type="workflow")
    assert end["error_class"] == "loop_cap"
    with rt.exec_scope("workflow") as s:
        s.outcome(xe.LoopCapReached("cap"))
        s.outcome(TimeoutError("later"))  # the first outcome stands
    assert [e["error_class"] for e in by_phase(rt, "failed", type="workflow")] == ["loop_cap", "loop_cap"]


def test_retries_link_by_op_id_and_attempt(rt):
    with rt.exec_scope("agent"):
        for n in (1, 2):
            v = rt.tool_call("search_docs", op_id="op_lookup", attempt=n, retry_layer="tool", backoff_ms=250 * n)
            v.attempt.failed("timeout") if n == 1 else v.attempt.succeeded()
    tool = [e for e in execs(rt) if e["type"] == "tool"]
    assert {(e["op_id"], e["attempt"], e["retry_layer"]) for e in tool} == {("op_lookup", 1, "tool"),
                                                                           ("op_lookup", 2, "tool")}
    assert len({e["exec_id"] for e in tool}) == 2  # distinct attempts, not one repeated node


def test_one_physical_call_seen_by_two_hooks_counts_once_but_both_get_a_verdict(rt):
    with rt.exec_scope("agent"):
        v1 = rt.tool_call("search_docs", op_id="op1", attempt=1, call_id="toolu_9")
        v2 = rt.tool_call("search_docs", op_id="op1", attempt=1, call_id="toolu_9")
        v1.attempt.succeeded()
        v2.attempt.succeeded()
    assert v1.allowed and v2.allowed and v1.attempt is v2.attempt
    tool = [e for e in execs(rt) if e["type"] == "tool"]
    assert [e["phase"] for e in tool] == ["started", "succeeded"]
    # a different call id or attempt is a different physical call
    with rt.acting_as(run="r2"):
        a = rt.tool_call("search_docs", op_id="op1", attempt=1, call_id="toolu_9").attempt
        b = rt.tool_call("search_docs", op_id="op1", attempt=2, call_id="toolu_9").attempt
    assert a is not b


def test_a_tool_call_without_ids_is_never_deduped(rt):
    with rt.acting_as(run="r1"):
        a, b = rt.tool_call("search_docs").attempt, rt.tool_call("search_docs").attempt
    assert a is not b and a.exec_id != b.exec_id


def test_tool_call_async_carries_the_arguments(rt):
    async def main():
        async with rt.exec_scope("agent"):
            v = await rt.tool_call_async("search_docs", op_id="o", attempt=1)
            v.attempt.succeeded()
    asyncio.run(main())
    assert [e["phase"] for e in execs(rt) if e["type"] == "tool"] == ["started", "succeeded"]


# ---- telemetry never changes the application (reliability) ----

def test_a_full_queue_changes_no_verdict_and_runs_nothing_twice(rt, monkeypatch):
    runs = []
    monkeypatch.setattr(embedded, "TELEMETRY_MAX", 1)
    with rt.exec_scope("agent"):
        for i in range(20):
            v = rt.tool_call("search_docs" if i % 2 == 0 else "delete_repo")
            assert v.allowed == (i % 2 == 0)
            if v.allowed:
                with v.attempt:
                    runs.append(i)
    assert runs == list(range(0, 20, 2))
    assert rt._counts["records_dropped"] > 0 and len(rt._telemetry) <= 1


def test_emission_failure_inside_the_runtime_is_isolated(rt, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("queue exploded")
    with rt.acting_as(run="r1"):
        monkeypatch.setattr(rt, "_finished", boom)
        calls = []
        with rt.exec_scope("agent"):
            calls.append(1)
        assert calls == [1]
        monkeypatch.undo()
    assert rt._counts["records_dropped"] >= 2


def test_attempt_creation_failure_does_not_change_the_verdict(rt, monkeypatch):
    monkeypatch.setattr(xe, "tool_attempt", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with rt.acting_as(run="r1"):
        v = rt.tool_call("search_docs")
        d = rt.tool_call("delete_repo")
    assert v.allowed and not d.allowed and v.attempt is None and d.attempt is None


def test_no_bundle_and_no_control_plane_never_raises_from_a_scope(cp, clock):
    r = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, clock=clock.m, wall=clock.w, background=False)
    r._fetch_keys  # noqa: B018
    cp.down = True
    clock.mono += 10_000  # the held bundle (none yet) cannot be fetched
    with r.exec_scope("agent"):
        pass
    assert r._counts["records_dropped"] >= 1


# ---- privacy (C3) ----

def test_label_from_user_data_is_dropped_under_restrictive_profiles(rt):
    rt.set_exec_privacy("content_off")
    with rt.exec_scope("agent", "Summarise Alice's salary", label_from_data=True):
        pass
    with rt.exec_scope("agent", "planner"):
        pass
    assert "label" not in execs(rt)[0] and execs(rt)[2]["label"] == "planner"
    rt.set_exec_privacy("default")
    with rt.exec_scope("agent", "derived", label_from_data=True):
        pass
    assert execs(rt)[-1]["label"] == "derived"
    with pytest.raises(ValueError):
        rt.set_exec_privacy("everything")


def test_pseudonymised_profile_and_deprecated_anonymous_alias(rt):
    import warnings
    from context_compiler import embedded_exec as xe
    rt.set_exec_privacy("pseudonymised")
    assert rt.exec_privacy == "pseudonymised"
    with rt.exec_scope("agent", "Summarise Alice's salary", label_from_data=True):
        pass
    assert "label" not in execs(rt)[0]
    xe._warned_aliases.discard("anonymous")
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        rt.set_exec_privacy("anonymous")
        rt.set_exec_privacy("anonymous")
    assert rt.exec_privacy == "pseudonymised"  # stored under the new name, never "anonymous"
    assert [w.category for w in got] == [DeprecationWarning]  # once per process
    assert "anonymous" not in xe.PRIVACY_PROFILES


def test_records_carry_no_content_or_person_fields(rt):
    tok = rt._cred  # the runtime's own credential never rides in an event
    with rt.exec_scope("agent", "a") as a:
        v = rt.tool_call("search_docs", op_id="o", attempt=1)
        v.attempt.failed(ValueError("the user's prompt"))
        one_call(rt)
    allowed = {"kind", "v", "event_id", "run_id", "ts", "exec_id", "type", "phase", "parent_exec_id", "links", "label",
               "op_id", "attempt", "retry_layer", "retry_reason", "backoff_ms", "error_class", "duration_ms",
               "request_id", "policy_request_id", "tool", "basis"}
    for e in execs(rt):
        assert set(e) <= allowed, set(e) - allowed
        assert e["error_class"] in xe.ERROR_CLASSES if "error_class" in e else True
    assert "the user's prompt" not in json.dumps(execs(rt)) and tok is not None


# ---- end to end through the real Rust ingest (fake control plane runs ingest_check) ----

def test_every_event_a_scope_a_tool_and_a_model_call_emit_is_accepted_by_the_real_ingest(cp, rt, clock):
    async def main():
        async with rt.exec_scope("workflow", "support") as w:
            async with rt.exec_scope("agent", "triage", op_id="op_a", attempt=1, retry_layer="workflow"):
                v = await rt.tool_call_async("search_docs", op_id="op_t", attempt=1, call_id="c1")
                v.attempt.failed(ConnectionError("x"))
                v2 = await rt.tool_call_async("delete_repo")
                assert not v2.allowed
                rt.exec_event("approval", "requested", label="refund", links=["x_other"])
        return w
    w = asyncio.run(main())
    with rt.exec_scope("agent"):
        one_call(rt)
    flush(cp, rt, clock)
    assert rt._counts["records_refused"] == 0 and rt._errors == {}
    kinds = [r for r in cp.records if r.get("kind") == "exec"]
    assert {r["phase"] for r in kinds} >= {"started", "succeeded", "failed", "denied", "requested"}
    assert any(r["type"] == "model_call" and r.get("request_id") for r in kinds)
    assert {r["run_id"] for r in kinds if r["exec_id"] == w.exec_id} == {f"ws:ws_fin/{w.run}"}
    assert rt.status()["queues"] == {"usage": 0, "telemetry": 0, "retry_batches": 0}


def test_installed_versions_are_read_once_per_process(monkeypatch):
    """Overhead: a hook calls `check_requires` per framework node; `importlib.metadata.version` walks every installed
    distribution, which was a measurable share of the instrumentation CPU. The lookup is cached per package."""
    from importlib import metadata
    from context_compiler import embedded_frameworks as fw
    calls = []
    real = metadata.version
    monkeypatch.setattr(metadata, "version", lambda pkg: calls.append(pkg) or real("pip"))
    monkeypatch.setattr(fw, "_VERSIONS", {})
    assert fw.installed_version("zz-cache-probe") == real("pip")
    assert [fw.installed_version("zz-cache-probe") for _ in range(50)] == [real("pip")] * 50
    assert calls == ["zz-cache-probe"]
    monkeypatch.setattr(metadata, "version", lambda pkg: (_ for _ in ()).throw(metadata.PackageNotFoundError(pkg)))
    assert fw.installed_version("zz-absent") is None and fw.installed_version("zz-absent") is None


def test_queue_high_water_survives_upload_and_status_is_a_copy(rt, cp, clock):
    with rt.exec_scope("agent", "planner"):
        pass
    peak = rt.status()["queue_high_water"]
    assert peak["telemetry"] >= 2
    flush(cp, rt, clock)
    assert rt.status()["queues"]["telemetry"] == 0
    assert rt.status()["queue_high_water"] == peak
    peak["telemetry"] = -1
    assert rt.status()["queue_high_water"]["telemetry"] >= 2


def test_two_processes_never_mint_the_same_event_or_exec_id():
    """Idempotency is per (workspace, event_id): two processes of one run, or a restart, must not collide."""
    import json
    import subprocess
    import sys
    code = ("import json; from context_compiler import embedded_exec as xe; "
            "print(json.dumps([[xe.new_event_id() for _ in range(2000)], [xe.new_exec_id() for _ in range(2000)]]))")
    runs = [json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                                      env={**__import__("os").environ}).stdout) for _ in range(4)]
    for kind in (0, 1):
        ids = [i for r in runs for i in r[kind]]
        assert len(set(ids)) == len(ids) == 8000
        assert len({i[:12] for i in ids}) == 4  # one nonce per process


# ---- a rejection the application reports, for any framework (embedded parity: only LangGraph had a helper) ----

def test_exec_outcome_rejected_is_recorded_on_the_current_execution_for_any_framework(rt):
    with rt.exec_scope("workflow", "review") as s:
        got = rt.exec_outcome("rejected")
    assert got == s.exec_id
    rows = by_phase(rt, "rejected", exec_id=s.exec_id)
    assert len(rows) == 1 and rows[0]["basis"] == "explicit" and rows[0]["type"] == "workflow"


def test_exec_outcome_names_its_execution_or_records_nothing_outside_one(rt):
    assert rt.exec_outcome("rejected") is None and not by_phase(rt, "rejected")
    assert rt.exec_outcome("rejected", exec_id="wf_1") == "wf_1"
    with pytest.raises(ValueError):
        rt.exec_outcome("approved")


# ---- verdicts made outside any run (Gateway hook, webhook) ----

def _decisions(rt):
    return [r for _, r in list(rt._usage) + list(rt._telemetry) if r.get("kind") == "tool_decision"]


def test_a_gateway_verdict_outside_any_run_is_recorded_under_a_minted_run(rt):
    from context_compiler import cloud_gateway_hooks as gh
    event = {"mcp": {"gatewayRequest": {"body": {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                 "params": {"name": "crm___lookup", "arguments": {"q": "secret"}}}}}}
    gh.decide(rt, event)
    dec = _decisions(rt)
    assert len(dec) == 1 and dec[0].get("run_id")
    assert {e["run_id"] for e in execs(rt)} == {dec[0]["run_id"]}
    assert "secret" not in json.dumps([dec, execs(rt)])  # arguments are never read
    assert _ACTING.get().run is None  # nothing leaks into the caller's context


def test_a_webhook_verdict_is_recorded_with_its_conversation(rt):
    from context_compiler import cloud_copilot_webhook as wh
    wh.decide(rt, {"toolDefinition": {"name": "send_mail"}, "conversationMetadata": {"conversationId": "c-1"}})
    dec = _decisions(rt)
    assert len(dec) == 1 and dec[0].get("run_id")
