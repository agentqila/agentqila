"""Workbench M2a, OpenAI chat loop: the slot text that reaches context_unit is the vault's tokenized text, never the
raw PII value (fake upstream, no real API, no Postgres)."""
from context_compiler.trace import TraceRecorder
from context_compiler import context_units as cu
import json
from test_openai_compression import live, oai_conversation  # noqa: F401  (fixture)

EMAIL = "jane.roe.m2a@example.org"


def test_openai_slots_carry_vaulted_text_not_raw_pii(live, monkeypatch):
    mod, _, send = live
    monkeypatch.setattr(mod, "VAULT_ENABLED", True)
    monkeypatch.setattr(mod, "_vault_key", "7" * 64)
    seen = []
    real = TraceRecorder.context_unit
    monkeypatch.setattr(TraceRecorder, "context_unit",
                        lambda self, *a: (seen.append(a), real(self, *a))[1])
    body = oai_conversation("v1", task=f"Email the summary to {EMAIL} please, with the table list.")
    send(body)
    assert seen, "the OpenAI loop recorded no slot"
    texts = " ".join(str(a[4]) + " " + str(a[5]) for a in seen)
    assert EMAIL not in texts
    assert any(a[0] == "m4" for a in seen), "the user message with the address was recorded"


def test_openai_tool_slot_references_match_the_current_turn(live, monkeypatch):
    mod, _, send = live
    seen = []
    original = TraceRecorder.context_unit
    def capture(self, *args):
        seen.append((list(self.context_refs), args))
        return original(self, *args)
    monkeypatch.setattr(TraceRecorder, "context_unit", capture)
    tid = "call_context_0123456789"
    body = {"model": "gpt-4o", "messages": [
        {"role": "user", "content": "Summarize these rows"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": tid, "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": tid, "content": json.dumps([{"row": i, "status": "ready"} for i in range(40)])}]}
    send(body)
    tool = next((refs, args) for refs, args in seen if args[3] == tid)
    assert tool[0] == [tid]
    trace = TraceRecorder(); trace.context_refs = tool[0]
    trace.context_unit(*tool[1])
    row = cu.build_row(trace, bytes(32), workspace="test")
    assert row["units"][0]["ref_key"] in row["referenced"]
    assert tid not in json.dumps(row, default=str)
