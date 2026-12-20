#!/usr/bin/env python3
r"""Governed handoff showcase (milestone M1): two agents in one project, three transfers, one decision record each.

    cd python && C:\python312\python.exe ..\demo\showcases\governed_handoff.py

Runs on the real Rust extension (context_compiler._core). No network and no database: decisions go to an in-memory
sink. The project key is a fixed key written to a temporary directory (never the home directory) and removed at the
end. Each transfer prints the verdict, the reasons with the rule and rule version that produced them, what the
recipient received, and a statement that the decision record holds no content.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "python"))

from context_compiler.handoff_governance import HandoffGovernance  # noqa: E402
from context_compiler.interceptor import ContextInterceptor  # noqa: E402

RELEASE_NOTE = ("Release checklist for build 4812. All three platform builds passed, the migration ran on staging "
                "without errors, and the changelog has been reviewed by the docs team. The rollout starts on "
                "Monday with ten percent of workspaces and widens daily if error rates stay flat.")
CRM_NOTE = ("Customer escalation summary for the weekly review. Exports time out after ten minutes on large "
            "workspaces. Reach the account owner at alice.smith@acme-corp.example before Thursday's call. "
            "Engineering has a candidate fix behind a flag and wants a volunteer workspace to try it.")
FORECAST = ("Q3 forecast for the board pack. Revenue is tracking at 4.2M against a plan of 4.0M, gross margin is "
            "31 percent, and two enterprise renewals are at risk. Hiring stays frozen until the renewals close.")
SECRETS = ("alice.smith@acme-corp.example", "acme-corp", "Q3 forecast", "4.2M", "Release checklist",
           "Customer escalation")


class MemorySink:
    """Keeps decision records in memory (the default sink for this demo)."""

    def __init__(self):
        self.records: list = []

    def emit_handoff_decision(self, record: dict) -> None:
        self.records.append(record)

    def handoff_records(self, project: str, now: int | None = None):
        """Nothing is persisted: a fresh run starts with empty replay and blocked sets."""
        return "[]", 0


def _transfer(gov: HandoffGovernance, title: str, text: str, recipient: str, labels=()) -> dict:
    """The researcher records `text`, seals it for `recipient` and the writer imports it."""
    researcher = ContextInterceptor(level="O1", context_sharing=True, agent_id="researcher", handoff_governance=gov)
    writer = ContextInterceptor(level="O1", context_sharing=True, agent_id="writer", handoff_governance=gov)
    researcher.intercept_value(text, source="tool", name="notes")
    package = researcher.export_context(recipients=[recipient], labels=labels)
    decision = writer.import_context(package)
    return {"title": title, "decision": decision, "received": writer._imported_contexts}


def run(print_fn=print) -> list[dict]:
    """Run the three transfers and return their decision records."""
    with tempfile.TemporaryDirectory(prefix="cc-handoff-demo-") as tmp:
        key_path = Path(tmp) / "handoff.key"
        sink = MemorySink()
        gov = HandoffGovernance("demo-project", deployment="local", key_path=key_path,
                                roles={"analyst": ["finance"]}, sink=sink)
        transfers = [
            _transfer(gov, "1. Allowed: a release note to the writer", RELEASE_NOTE, "writer"),
            _transfer(gov, "2. Redacted: a CRM note with an email address", CRM_NOTE, "writer"),
            _transfer(gov, "3. Blocked: a finance forecast to an agent without the finance role", FORECAST, "writer",
                      labels=["finance"]),
        ]
        print_fn(f"Policy {gov.policy['id']} v{gov.policy['version']} ({gov.policy['digest']})")
        print_fn(f"Project key: fixed, in a temporary directory ({key_path.name}), removed at the end\n")
        for t in transfers:
            d, record = t["decision"], t["decision"]["record"]
            print_fn(t["title"])
            print_fn(f"   verdict: {d['verdict'].upper()}")
            if not record["reasons"]:
                print_fn("   reasons: none (no control fired)")
            for r in record["reasons"]:
                print_fn(f"   reason:  {r['code']} ({r['effect']}) by {r['rule_id']} v{r['rule_version']} "
                         f"[{r['tier']}]")
            received = t["received"][0].to_prompt() if t["received"] else "(nothing)"
            print_fn(f"   writer received: {received.replace(chr(10), ' ')[:160]}")
            print_fn(f"   record {record['decision_id']}: holds no content (ids, verdict, reasons, rule versions, "
                     f"digests only)\n")
        records = [t["decision"]["record"] for t in transfers]
        assert sink.records == records
        return records


if __name__ == "__main__":
    out = run()
    leaked = [s for s in SECRETS if any(s in json.dumps(r) for r in out)]
    print("Content in any decision record:", "NONE" if not leaked else leaked)
    sys.exit(1 if leaked else 0)
