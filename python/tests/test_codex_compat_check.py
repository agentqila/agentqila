"""Report logic of scripts/codex_compat_check.py (no Codex binary, no proxy)."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("codex_compat_check", Path(__file__).resolve().parents[2] / "scripts" / "codex_compat_check.py")
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)


def test_extract_item_types_finds_candidates_and_shapes():
    blob = b"\x00agent_message\x00xtool_search_call\x00tool_search_output\x00configuration_update\x00compactionx\x00"
    got = cc.extract_item_types(blob)
    assert "agent_message" in got and "tool_search_output" in got and "configuration_update" in got
    assert "compaction" not in got  # only as part of a longer word


def test_probe_shapes():
    assert "call_id" in cc.probe_item("tool_search_call")
    assert cc.probe_item("agent_message")["text"]


def test_delta_counts_only_grown_codex_rows():
    before = {"items": [{"type": "a", "action": "forwarded", "client": "codex", "count": 1}]}
    after = {"items": [{"type": "a", "action": "forwarded", "client": "codex", "count": 2},
                       {"type": "b", "action": "refused", "client": "codex", "count": 1},
                       {"type": "c", "action": "refused", "client": "", "count": 5}]}
    assert cc.delta(before, after) == {"refused": ["b"], "forwarded": ["a"], "withheld": []}


def test_summarise_exit_code():
    ok = [{"scenario": "s", "status": 0, "refused": [], "forwarded": ["a"], "withheld": []}]
    text, code = cc.summarise(ok)
    assert code == 0 and "forwarded" in text and "a" in text
    assert cc.summarise(ok + [{"scenario": "t", "status": 400, "refused": ["b"]}])[1] == 1
    assert cc.summarise([{"scenario": "t", "status": "error", "refused": []}])[1] == 1
    assert cc.summarise([{"scenario": "t", "status": "codex exit 1", "refused": []}])[1] == 1
    assert cc.summarise([{"scenario": "t", "status": "codex exit 0", "refused": []}])[1] == 0
