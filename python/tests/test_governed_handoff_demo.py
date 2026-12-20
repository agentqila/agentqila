"""The M1 showcase (demo/showcases/governed_handoff.py) runs end to end on the real extension, as a subprocess:
allow, redact, block, each with a record that names reasons and rule versions and holds no content."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

DEMO = Path(__file__).resolve().parents[2] / "demo" / "showcases" / "governed_handoff.py"


def _load():
    spec = importlib.util.spec_from_file_location("governed_handoff_demo", DEMO)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_demo_script_prints_three_outcomes_and_exits_clean():
    proc = subprocess.run([sys.executable, str(DEMO)], capture_output=True, text=True, timeout=120,
                          cwd=str(DEMO.parents[2] / "python"))
    out = proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "verdict: ALLOW" in out and "verdict: REDACT" in out and "verdict: BLOCK" in out
    assert "control.pii (redact) by client_default.pii v1" in out
    assert "control.label.finance (block) by org.finance_needs_role v1" in out
    assert "[EMAIL_1]" in out and "alice.smith" not in out
    assert "writer received: (nothing)" in out
    assert out.count("holds no content") == 3
    assert "Content in any decision record: NONE" in out


def test_three_transfers_allow_redact_block_with_clean_records():
    demo = _load()
    lines: list[str] = []
    records = demo.run(print_fn=lines.append)
    assert [r["verdict"] for r in records] == ["allow", "redact", "block"]
    assert [[x["code"] for x in r["reasons"]] for r in records] == [[], ["control.pii"], ["control.label.finance"]]
    assert records[2]["reasons"][0]["rule_id"] == "org.finance_needs_role" and records[2]["reasons"][0]["rule_version"] == 1
    for r in records:
        assert r["schema"] == "cc.handoff.decision/1" and r["verified"] is True
        assert r["policy"]["digest"] and r["decision_id"]
        for s in demo.SECRETS:
            assert s not in json.dumps(r)
    out = "\n".join(lines)
    assert "[EMAIL_1]" in out and "alice.smith" not in out
    assert "writer received: (nothing)" in out
