"""Parity (M13) for span classification and the tool-span lifecycle of demo/cc_runs.RunTracker.

The golden (fixtures/span_parity_golden.json) was captured from the Python code BEFORE the rules moved into
Rust (cc_runs::spans, Task 12). The same inputs must give byte-identical output through the Rust path and
through the Python fallback an old `_core` without the span symbols uses.
Regenerate (only on a deliberate behaviour change): CC_REGEN_SPAN_GOLDEN=1.
"""
import json
import os
import sys
import types
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
if str(_DEMO) not in sys.path:
    sys.path.insert(0, str(_DEMO))

import cc_runs  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "span_parity_golden.json"

CLASSIFY_BLOCKS = [
    {"type": "tool_use", "id": "a", "name": "Task", "input": {"subagent_type": "code-reviewer", "description": "review"}},
    {"type": "tool_use", "id": "b", "name": "Agent", "input": {"description": "explore the repo"}},
    {"type": "tool_use", "id": "c", "name": "Task", "input": {}},
    {"type": "tool_use", "id": "d", "name": "Agent"},
    {"type": "tool_use", "id": "e", "name": "Task", "input": None},
    {"type": "tool_use", "id": "f", "name": "Task", "input": {"subagent_type": "", "description": ""}},
    {"type": "tool_use", "id": "g", "name": "Task", "input": {"subagent_type": "", "description": "desc only"}},
    {"type": "tool_use", "id": "h", "name": "Task", "input": {"subagent_type": 7}},
    {"type": "tool_use", "id": "i", "name": "Bash", "input": {"command": "ls", "subagent_type": "x"}},
    {"type": "tool_use", "id": "j", "input": {}},
    {"type": "tool_use", "id": "k", "name": "task", "input": {"subagent_type": "x"}},
    {"type": "tool_use", "id": "l", "name": "Read", "input": {"file_path": "/a"}},
    {"type": "tool_use", "id": "m", "name": "Task", "input": {"subagent_type": "général ✓"}},
    {"type": "tool_use", "id": "n", "name": None, "input": {}},
    {"type": "tool_use", "id": "o", "name": 5},
    {"type": "tool_use", "id": "q", "name": "Task", "input": {"subagent_type": "L" * 100_000}},
    {"type": "tool_use", "id": "r", "name": "B" * 100_000},
]


class FakeCC:
    def __init__(self, log):
        self.log = log

    def _emit_span_start(self, span_id, name, start, parent, kind, conv, **extra):
        self.log.append(["start", span_id, name, start, parent, kind, conv, sorted(extra.items())])

    def _emit_span_summary(self, span_id, name, start, elapsed, **extra):
        self.log.append(["end", span_id, name, start, elapsed, sorted(extra.items())])


class Clock:
    def __init__(self):
        self.t = 1_700_000_000.0
        self.ns = 5_000_000_000

    def advance(self, s):
        self.t += s
        self.ns += int(round(s * 1e9))


@pytest.fixture
def env(monkeypatch):
    clock = Clock()
    n = [0]

    def uuid4():
        n[0] += 1
        return "00000000-0000-4000-8000-%012d" % n[0]

    monkeypatch.setattr(cc_runs, "time", types.SimpleNamespace(time=lambda: clock.t,
                                                                perf_counter_ns=lambda: clock.ns))
    monkeypatch.setattr(cc_runs, "uuid", types.SimpleNamespace(uuid4=uuid4))
    return clock


def _user(text):
    return {"role": "user", "content": text}


def _asst(*blocks):
    return {"role": "assistant", "content": list(blocks)}


def _tu(tid, name, inp=None):
    b = {"type": "tool_use", "id": tid, "name": name}
    if inp is not None:
        b["input"] = inp
    return b


def _results(*pairs):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": t, "content": "ok"} for t in pairs]}


def _run_scenario(clock):
    log = []
    tr = cc_runs.RunTracker(FakeCC(log))

    def q(*tids):
        for t in tids:
            log.append(["q", t, tr.tool_name(t), tr.tool_source(t), tr.result_span(t), tr.tool_duration_ms(t)])

    h = [_user("fix the bug")]
    run, conv = tr.begin(h)
    log.append(["begin", run, conv])
    clock.advance(0.25)
    # parallel calls issued by one response: plain tool, Task with subagent_type, Agent with description, neither
    resp = [_tu("t1", "Bash", {"command": "ls"}), _tu("t2", "Task", {"subagent_type": "reviewer", "description": "r"}),
            _tu("t3", "Agent", {"description": "explore"}), _tu("t4", "Task", {}), {"type": "text", "text": "x"},
            {"type": "tool_use", "name": "NoId"}]
    tr.mark_issued(resp)
    clock.advance(0.5)
    tr.mark_issued_id("t1")  # first mark wins
    tr.mark_issued_id("")
    tr.mark_issued_id(None)
    q("t1", "t2", "zz")
    clock.advance(1.125)
    h = h + [_asst(*resp), _results("t1", "t2", "t3", "t4")]
    run2, _ = tr.begin(h)
    log.append(["begin", run2, conv])
    q("t1", "t2", "t3", "t4")
    # interleaved closing, errors true/false/missing, unknown id, duplicate close
    clock.advance(0.0625)
    tr.finish_result("t3", True)
    tr.finish_result("t1", None)
    clock.advance(0.03125)
    tr.finish_result("unknown", True)
    tr.finish_result("t2", False)
    tr.finish_result("t2", True)
    clock.advance(2.0)
    tr.finish_result("t4", 0)
    q("t1", "t2", "t3", "t4")
    tr.end_request(conv)
    # the same ids resent later are not reopened; a duplicate id within a request opens once
    clock.advance(3.0)
    h = h + [_asst(_tu("t5", "Read", {"file_path": "/x"}), _tu("t5", "Read", {"file_path": "/y"}),
                   _tu("t6", "Task", {"subagent_type": "", "description": "d6"}))]
    run3, _ = tr.begin(h)
    log.append(["begin", run3, conv])
    clock.advance(0.75)
    tr.finish_result("t6")  # never issued: elapsed from the span start
    tr.mark_issued_id("t5")
    clock.advance(0.5)
    q("t5", "t6")
    tr.finish_result("t5", True)
    q("t5")
    # a new human turn opens a new run; tool spans hang under it
    clock.advance(1.0)
    h = h + [_results("t5", "t6"), _asst({"type": "text", "text": "done"}), _user("now add a test")]
    h = h + [_asst(_tu("t7", "Grep", {})), ]
    run4, _ = tr.begin(h)
    log.append(["begin", run4, conv])
    tr.finish_result("t7", False)
    tr.end_request(conv)
    # a second workspace with the same first message
    run5, conv5 = tr.begin([_user("fix the bug"), _asst(_tu("w1", "Agent", {"subagent_type": "planner"}))], "ws2")
    log.append(["begin", run5, conv5])
    tr.finish_result("w1", True)
    tr.end_request(conv5)
    return log


def _run_odd(clock):
    """Malformed history a client can send: non-string names and ids, very long labels."""
    log = []
    tr = cc_runs.RunTracker(FakeCC(log))

    def q(*tids):
        for t in tids:
            log.append(["q", repr(t), tr.tool_name(t), tr.tool_source(t), tr.result_span(t), tr.tool_duration_ms(t)])

    blocks = [{"type": "tool_use", "id": "n1", "name": None}, {"type": "tool_use", "id": "n2", "name": 5},
              {"type": "tool_use", "id": "n4"},
              {"type": "tool_use", "id": 42, "name": "Bash"}, {"type": "tool_use", "id": None, "name": "Bash"},
              {"type": "tool_use", "id": 0, "name": "Bash"}, {"type": "tool_use", "id": "42", "name": "Read"},
              {"type": "tool_use", "id": "long", "name": "Agent", "input": {"description": "D" * 100_000}},
              {"type": "tool_use", "id": "L" * 300, "name": "W" * 100_000}]
    run, conv = tr.begin([{"role": "user", "content": "go"}, {"role": "assistant", "content": blocks}])
    log.append(["begin", run, conv])
    clock.advance(0.5)
    q("n1", "n2", "n4", 42, "42", None, "long", "L" * 300)
    tr.finish_result("n1", True)
    tr.finish_result("n2")
    tr.finish_result("n4", False)
    tr.finish_result(42, True)
    tr.finish_result("42")
    tr.finish_result("long")
    tr.finish_result("L" * 300, True)
    q("n1", "n2", 42)
    return log


def _output(clock):
    return {"classify": [list(cc_runs._classify(b)) for b in CLASSIFY_BLOCKS], "scenario": _run_scenario(clock), "odd": _run_odd(clock)}


def _dump(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=1)


def _check(clock):
    got = _dump(_output(clock))
    if os.environ.get("CC_REGEN_SPAN_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(got + "\n", encoding="utf-8")
    assert got + "\n" == GOLDEN.read_text(encoding="utf-8")


def test_rust_path_matches_golden(env):
    if not cc_runs._RUST_SPANS:
        pytest.skip("this _core has no span symbols (old .pyd)")
    _check(env)


def test_fallback_path_matches_golden(env, monkeypatch):
    monkeypatch.setattr(cc_runs, "_RUST_SPANS", False, raising=False)
    _check(env)


def test_fallback_when_symbols_missing(monkeypatch):
    """An old _core without runs_classify_span / SpanBook selects the Python code."""
    fake = types.SimpleNamespace()
    assert cc_runs._has_span_core(fake) is False
    assert cc_runs._has_span_core(cc_runs._core) is hasattr(cc_runs._core, "SpanBook")


def test_unhashable_tool_use_id_does_not_crash_rust_path(env):
    """Deliberate difference from the old code: a list/dict tool_use id (`tid in self._tools`) or a list tool
    name (`name in _SUBAGENT_TOOLS`) raised TypeError, and the old Python fallback still does. The Rust path keys it by a tagged repr and opens the span, so a
    malformed history cannot crash the proxy's request handler."""
    if not cc_runs._RUST_SPANS:
        pytest.skip("this _core has no span symbols (old .pyd)")
    log = []
    tr = cc_runs.RunTracker(FakeCC(log))
    tr.begin([{"role": "user", "content": "go"},
              {"role": "assistant", "content": [{"type": "tool_use", "id": ["a"], "name": "Bash"},
                                                {"type": "tool_use", "id": {"k": 1}, "name": "Read"},
                                                {"type": "tool_use", "id": "x", "name": ["Task"]}]}])
    assert [e[2] for e in log if e[0] == "start"][-3:] == ["Bash", "Read", ["Task"]]
    assert tr.tool_name("x") == ["Task"] and tr.tool_source("x") == "tool"
    tr.finish_result(["a"], True)
    assert log[-1][0] == "end" and log[-1][5] == [("is_error", True)]
