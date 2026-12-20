"""The Agentic quality panel body: the Rust core (cc_analytics::agentic_quality) decides group, tone, bar, definition and
drill-down; Python gathers the figures and merges the core's facts. A fake core stands in so this runs on any build."""
import contextlib
import json
import sys
import types

import pytest

from context_compiler import eval_agentic as EA

WS = "ws_default"


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, canned):
        self.canned = canned

    def transaction(self):
        return contextlib.nullcontext()

    def execute(self, sql, args=()):
        for frag, rows in self.canned.items():
            if frag in sql:
                return Cur(rows)
        return Cur([])

    def rollback(self):
        pass


def _fake_core(monkeypatch):
    seen = {}

    def assess(js):
        i = json.loads(js)
        seen["in"] = i
        facts = [{"metric": m["metric"], "group": "measured" if m["n"] else "not_recorded", "tone": "green" if m["n"] else None,
                  "bar_pct": 90 if m["n"] else None, "definition": "d", "produced_by": "p", "drill_to": "/runs", "drill_note": "n"}
                 for m in i["metrics"]]
        return json.dumps({"facts": facts, "banner": None, "nothing_measured": not any(m["n"] for m in i["metrics"]), "empty_line": "e"})

    core = types.SimpleNamespace(agentic_assess=assess)
    monkeypatch.setattr("context_compiler._core", core, raising=False)
    monkeypatch.setitem(sys.modules, "context_compiler._core", core)
    return seen


def test_annotate_merges_the_cores_facts_and_passes_the_mode(monkeypatch):
    seen = _fake_core(monkeypatch)
    ms = [EA.row("tool_success", value=0.9, n=4), EA.row("tool_call_validity", basis="heuristic", reason="none")]
    panel = EA.annotate(ms, "metadata")
    assert seen["in"]["mode"] == "metadata" and set(seen["in"]["metrics"][0]) == {"metric", "value", "n", "reason"}
    assert (ms[0]["group"], ms[0]["tone"], ms[0]["bar_pct"], ms[0]["drill_to"]) == ("measured", "green", 90, "/runs")
    assert ms[1]["group"] == "not_recorded" and ms[1]["tone"] is None
    assert set(panel) == {"banner", "nothing_measured", "empty_line"}


def test_annotate_is_none_when_the_core_is_older(monkeypatch):
    monkeypatch.setitem(sys.modules, "context_compiler._core", types.SimpleNamespace())
    monkeypatch.setattr("context_compiler._core", types.SimpleNamespace(), raising=False)
    ms = [EA.row("tool_success", value=0.9, n=4)]
    assert EA.annotate(ms, "metadata") is None and "group" not in ms[0]


def test_summary_body_shape_with_a_fake_database(monkeypatch):
    _fake_core(monkeypatch)
    conn = Conn({"FROM cc_spans": [(40, 4, 0, 0)], "FROM cc_runs": [(300, 400, 25)], "FROM cc_prompt_scores": [(27, 8.0)], "FROM cc_quality_signals": [(50, 5)]})

    class DB:
        def _system_connection(self):
            return contextlib.nullcontext(conn)

    body = EA.summary(DB(), WS, hours=168, hierarchy=None, mode="metadata")
    ids = [m["metric"] for m in body["metrics"]]
    assert ids[:2] == ["cache_read_share", "tool_success"] and "prompt_clarity" in ids
    assert all("group" in m and "definition" in m for m in body["metrics"])
    assert body["panel"]["empty_line"] == "e"
    clarity = next(m for m in body["metrics"] if m["metric"] == "prompt_clarity")
    assert (clarity["value"], clarity["n"], clarity["judged"]) == (0.08, 27, True)
