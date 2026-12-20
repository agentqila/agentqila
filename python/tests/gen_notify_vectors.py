"""Golden vectors for notification formatting, recorded from the Python code in rule_actions (message_fields,
render, webhook_payload) BEFORE it moves to Rust (cc_rules::notify). crates/cc-rules/tests/notify.rs compares the
Rust port with this file. Refuses to run once rule_actions no longer formats messages itself (the vectors are frozen).

    cd python && /c/python312/python.exe tests/gen_notify_vectors.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from context_compiler import rule_actions as ra  # noqa: E402

OUT = Path(__file__).with_name("fixtures") / "notify_vectors.json"
SECRET = "sk-ant-" "api03-" + "A" * 30
URL = "http://localhost:8741/runs/{run_id}"

BASE = {"rule_id": "spend", "rule_name": "Session over $5", "run_id": "child-1", "root_run_id": "root-1",
        "message": "AgentQila guard: session spend $5.43 — raise the limit on the Safety page",
        "template": None, "format": "slack", "run_url": URL, "at": 1791779400.5,
        "matched": {"request.model": "claude-opus-5-5", "session.cost_usd": 5.4321, "session.turns": 12.0}}
ALL = "{rule}|{session}|{cost_usd}|{turns}|{metric_values}|{run_url}|{message}"

CASES = [
    BASE,
    {**BASE, "format": "teams", "rule_name": "R" * 140},
    {**BASE, "format": "json"},
    {**BASE, "template": "{rule} hit {cost_usd} after {turns} turns; see {run_url} {unknown}", "format": "json"},
    {**BASE, "matched": {}, "root_run_id": "", "rule_name": ""},
    {**BASE, "matched": {"request.is_subagent": True, "subagent.cost_usd": 0.004, "tool.loop_repeats": 3}},
    {**BASE, "message": f"token {SECRET} leaked", "format": "json"},
    {**BASE, "message": "x" * 1200, "template": "{message}{message}"},
    {**BASE, "rule_name": "Ünïcode ✓ rule", "matched": {"day.cost_usd": 100.0, "global.turns": 7}},
    {**BASE, "matched": {"session.cost_usd": 12345678.125, "request.cache_loss_cause": "model changed (a → b)"}},
    # Python repr(float) / format(.2f) edge cases: exponent switch points, shortest round-trip, ties, signs.
    {**BASE, "template": ALL, "format": "json",
     "matched": {"a.big": 1e16, "b.below_big": 9999999999999998.0, "c.tiny": 1e-05, "d.small": 0.0001,
                 "e.sum": 0.1 + 0.2, "f.huge": 1.7976931348623157e308, "g.denormal": 5e-324, "h.neg_zero": -0.0,
                 "i.exp": 1.5e-07, "j.int_float": 100.0, "session.cost_usd": 2.675, "session.turns": 7.9}},
    {**BASE, "template": ALL, "format": "json",
     "matched": {"a.e20": 1e20, "b.e22": 1.2345e22, "c.neg": -3.0e-10, "d.null": None, "e.false": False,
                 "f.str": "has {rule} braces", "global.cost_usd": 0.125, "global.turns": -2.5}},
    {**BASE, "template": ALL, "format": "json",
     "matched": {"x.cost_usd": True, "x.turns": True, "y.big_int": 2 ** 53 + 1, "z.neg_int": -42}},
    {**BASE, "template": ALL, "format": "json",
     "matched": {"session.cost_usd": 2 ** 53 + 1, "session.turns": 2 ** 40 + 0.5, "w.secret": f"k={SECRET}"}},
    {**BASE, "template": ALL, "format": "teams",
     "matched": {"session.cost_usd": -0.001, "session.turns": 0.999, "a": 0.375, "b": 1234.5678e-3}},
    {**BASE, "template": ALL, "format": "slack",
     "matched": {f"k{i:02d}.v": i * 1.1 for i in range(14)}},
    {**BASE, "template": "", "format": "weird", "run_url": "https://dash.example/{run_id}/x?r={run_id}",
     "message": "Authorization: Bearer abc.def-ghi", "rule_name": "ä" * 120},
    {**BASE, "template": "{} {1} {rule.x} {Ü} {turns}{turns} {{rule}}", "format": "json", "root_run_id": "",
     "run_id": "", "matched": {"request.turns": 0.0}},
]


def python_side(c: dict) -> dict:
    """What RuleActionRunner._send and webhook delivery produce today for this input."""
    name = c["rule_name"] or c["rule_id"]
    fields = ra.message_fields(name, {"matched": c["matched"]}, {"run_id": c["run_id"], "root_run_id": c["root_run_id"]},
                               ra._clean(c["message"]), c["run_url"])
    fields = {k: ra._clean(v) if isinstance(v, str) else v for k, v in fields.items()}
    text = ra.render(str(c["template"] or ra.DEFAULT_TEMPLATE), fields)[:1000]
    payload = ra.webhook_payload(c["format"], text, fields, c["rule_id"])
    if "at" in payload:
        payload["at"] = c["at"]
    return {"text": text, "payload": payload}


def main() -> None:
    if not hasattr(ra, "message_fields"):
        sys.exit("rule_actions no longer formats messages in Python: the vectors are frozen")
    out = []
    for c in CASES:
        c = json.loads(json.dumps(c, sort_keys=True))  # the engine hands hosts `matched` in sorted key order
        out.append({"input": c, "expect": python_side(c)})
    OUT.write_text(json.dumps({"cases": out}, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(out)} vectors to {OUT}")


if __name__ == "__main__":
    main()
