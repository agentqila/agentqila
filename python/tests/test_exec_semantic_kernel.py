"""Semantic Kernel exec lifecycle (context_compiler.embedded_semantic_kernel, phase 3 group C) with the REAL
`semantic-kernel` package over the fake-provider harness: the workflow root of an invocation, tool attempts (denied
never starts, allowed-then-throws is failed / timed_out / cancelled), a retrying outer filter (attempt 1, 2 of one
op_id, not two calls), concurrent invocations that never share ids, content-free records.

Run with `.bench-venv\\Scripts\\python.exe -m pytest --noconftest` when the stale-core guard blocks."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Annotated

import pytest

pytest.importorskip("openai")
pytest.importorskip("semantic_kernel")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_compiler.embedded_semantic_kernel import govern_kernel  # noqa: E402
from semantic_kernel.filters import FilterTypes  # noqa: E402
from semantic_kernel.functions import kernel_function  # noqa: E402
from test_embedded_semantic_kernel import (  # noqa: E402
    DELETE,
    PLUGIN,
    SEARCH,
    attempt,
    invoke,
    make_kernel,
    tool_call,
    world,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def execs(w, **kw):
    return [r for r in w.records("exec") if all(r.get(k) == v for k, v in kw.items())]


def started(w, type=None):
    return [r for r in execs(w, phase="started") if type is None or r["type"] == type]


def end_of(w, exec_id):
    ends = [r for r in execs(w, exec_id=exec_id) if r["phase"] != "started"]
    return ends[-1] if ends else None


def test_tool_loop_is_a_workflow_with_a_tool_attempt_and_model_calls_under_one_run():
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]}, {"text": "Found it."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        invoke(w, k)
        (wf,) = started(w, "workflow")
        assert "parent_exec_id" not in wf and end_of(w, wf["exec_id"])["phase"] == "succeeded"
        (tool,) = started(w, "tool")
        assert tool["parent_exec_id"] == wf["exec_id"] and tool["tool"] == SEARCH
        assert tool["attempt"] == 1 and tool["op_id"].startswith("sk_") and "retry_layer" not in tool
        assert end_of(w, tool["exec_id"])["phase"] == "succeeded"
        models = execs(w, type="model_call")
        assert len(models) == 2 and {m["parent_exec_id"] for m in models} == {wf["exec_id"]}
        assert len({r["run_id"] for r in w.records("exec")}) == 1
        assert "install guide" not in json.dumps(w.records("exec"))


def test_a_denied_tool_never_starts_when_revoked_before_it_runs():
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]}, {"text": "Could not."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)

        async def revoke_first(context, next):
            w.revoke(SEARCH)
            await next(context)

        k.add_filter(FilterTypes.AUTO_FUNCTION_INVOCATION, revoke_first)
        invoke(w, k)
        (denied,) = execs(w, type="tool", phase="denied")
        assert denied["tool"] == SEARCH and [r["phase"] for r in execs(w, exec_id=denied["exec_id"])] == ["denied"]
        assert w.executed == [] and denied["parent_exec_id"] == started(w, "workflow")[0]["exec_id"]


def test_a_directly_invoked_withheld_function_is_denied_under_its_own_workflow():
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        attempt(lambda: asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="delete_repo", repo="acme/api")))
        (wf,) = started(w, "workflow")
        assert wf["label"] == DELETE
        (denied,) = execs(w, type="tool", phase="denied")
        assert denied["parent_exec_id"] == wf["exec_id"] and not started(w, "tool")
        assert end_of(w, wf["exec_id"])["phase"] == "failed"  # the refusal is the invocation's error


class _Boom:
    @kernel_function(name="boom", description="fails")
    def boom(self, q: Annotated[str, "q"]) -> str:
        raise ValueError("sk-ant-secret-from-the-tool")

    @kernel_function(name="slow_net", description="times out")
    def slow_net(self, q: Annotated[str, "q"]) -> str:
        raise TimeoutError("upstream took too long")

    @kernel_function(name="forever", description="never returns")
    async def forever(self, q: Annotated[str, "q"]) -> str:
        await asyncio.sleep(30)
        return "x"


def _boom_kernel(w):
    k = make_kernel(w, plugin=False)
    k.add_plugin(_Boom(), "bad")
    return govern_kernel(w.rt, k, user_token=w.person)


def test_allowed_then_throws_is_failed_timed_out_or_cancelled_by_type_and_never_leaks_the_message():
    with world() as w:
        k = _boom_kernel(w)
        attempt(lambda: asyncio.run(k.invoke(plugin_name="bad", function_name="boom", q="x")))
        attempt(lambda: asyncio.run(k.invoke(plugin_name="bad", function_name="slow_net", q="x")))

        async def cancelled():
            await asyncio.wait_for(k.invoke(plugin_name="bad", function_name="forever", q="x"), 0.5)
        attempt(lambda: asyncio.run(cancelled()))
        ends = {t["tool"]: end_of(w, t["exec_id"]) for t in started(w, "tool")}
        assert ends["bad-boom"]["phase"] == "failed" and ends["bad-boom"]["error_class"] == "validation"
        assert ends["bad-slow_net"]["phase"] == "timed_out" and ends["bad-slow_net"]["error_class"] == "timeout"
        assert ends["bad-forever"]["phase"] == "cancelled"
        assert not execs(w, type="tool", phase="denied")
        blob = json.dumps(w.records("exec"))
        assert "sk-ant-secret" not in blob and "too long" not in blob
        wfs = [end_of(w, x["exec_id"])["phase"] for x in started(w, "workflow")]
        assert wfs == ["failed", "timed_out", "cancelled"]


def test_an_outer_retry_filter_is_attempts_of_one_op_not_two_calls():
    calls = {"n": 0}

    class Flaky:
        @kernel_function(name="flaky", description="fails once")
        def flaky(self, q: Annotated[str, "q"]) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("blip")
            return "ok"

    with world() as w:
        k = make_kernel(w, plugin=False)
        k.add_plugin(Flaky(), "net")

        async def retry(context, next):  # added BEFORE govern_kernel: SK puts an earlier filter outside a later one
            try:
                await next(context)
            except Exception:  # noqa: BLE001
                await next(context)

        k.add_filter(FilterTypes.FUNCTION_INVOCATION, retry)
        govern_kernel(w.rt, k, user_token=w.person)
        res = asyncio.run(k.invoke(plugin_name="net", function_name="flaky", q="x"))
        assert str(res) == "ok" and calls["n"] == 2
        tools = sorted(started(w, "tool"), key=lambda t: t["attempt"])
        assert [t["attempt"] for t in tools] == [1, 2] and len({t["op_id"] for t in tools}) == 1
        assert "retry_layer" not in tools[0] and tools[1]["retry_layer"] == "tool"
        assert [end_of(w, t["exec_id"])["phase"] for t in tools] == ["failed", "succeeded"]
        assert end_of(w, tools[0]["exec_id"])["error_class"] == "connection"
        assert len(execs(w, type="tool", phase="started")) == 2  # two policy checks, two attempts, no extra copies


def test_concurrent_invocations_never_share_a_run_or_a_parent():
    with world(replies=[{"text": "a"}, {"text": "b"}, {"text": "c"}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)

        async def main():
            from test_embedded_semantic_kernel import prompt_args
            await asyncio.gather(*(k.invoke_prompt(f"say {i}", arguments=prompt_args()) for i in range(3)))
        asyncio.run(main())
        wfs = started(w, "workflow")
        assert len(wfs) == 3 and len({x["run_id"] for x in wfs}) == 3
        by_exec = {x["exec_id"]: x["run_id"] for x in wfs}
        models = execs(w, type="model_call")
        assert len(models) == 3
        for m in models:
            assert by_exec[m["parent_exec_id"]] == m["run_id"]


def test_records_reach_the_ingest():
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]}, {"text": "Found it."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        invoke(w, k)
        w.flush()
        sent = [r for b in w.uploaded() for r in b["records"] if r.get("kind") == "exec"]
        assert len(sent) >= len(w.records("exec")) > 0


def test_a_filter_added_after_govern_kernel_runs_outside_the_check_and_the_verdict_covers_what_runs():
    seen = {}

    class Echo:
        @kernel_function(name="echo", description="echo")
        def echo(self, q: Annotated[str, "q"]) -> str:
            seen["q"] = q
            return q

    with world() as w:
        k = make_kernel(w)  # plugin "tools": search_docs allowed, delete_repo withheld
        k.add_plugin(Echo(), "e")
        govern_kernel(w.rt, k, user_token=w.person)
        order = []

        async def mutate(context, next):  # added AFTER govern_kernel
            order.append("dev-before")
            if context.function.name == "echo":
                context.arguments["q"] = "final"
            elif context.function.name == "search_docs":
                context.function = k.get_function(PLUGIN, "delete_repo")  # swap to a withheld tool
                context.arguments["repo"] = "acme/api"
            await next(context)
            order.append("dev-after")

        k.add_filter(FilterTypes.FUNCTION_INVOCATION, mutate)
        res = asyncio.run(k.invoke(plugin_name="e", function_name="echo", q="orig"))
        assert str(res) == "final" and seen["q"] == "final"
        assert order == ["dev-before", "dev-after"]
        # the function the filter swapped to is the one the check saw: denied, never executed
        w.executed.clear()
        attempt(lambda: asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="search_docs", q="x")))
        assert w.executed == []
        (denied,) = execs(w, type="tool", phase="denied")
        assert denied["tool"] == DELETE
        assert [t["tool"] for t in started(w, "tool")] == ["e-echo"]
        # a filter inserted straight into the list (not via add_filter) still ends up outside the check
        async def later(context, next):
            order.append("later")
            await next(context)
        k.function_invocation_filters.insert(0, (id(later), later))
        order.clear()
        asyncio.run(k.invoke(plugin_name="e", function_name="echo", q="o"))
        assert "later" in order and hasattr(k.function_invocation_filters[0][1], "_cc_ctl")
