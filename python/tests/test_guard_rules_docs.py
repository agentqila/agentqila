"""docs/guard-rules.md cannot drift from the engine: every rule example validates, and the guide names every
trigger, scope, action and metric of the catalogue."""
import json
import re
from pathlib import Path

from context_compiler import _core

DOC = Path(__file__).resolve().parents[2] / "docs" / "guard-rules.md"
SCOPED = ("session.", "subagent.", "day.", "global.")


def _text() -> str:
    return DOC.read_text(encoding="utf-8")


def test_every_rule_example_validates():
    blocks = re.findall(r"<!-- rule -->\s*```json\n(.*?)```", _text(), re.S)
    assert len(blocks) >= 6
    for b in blocks:
        res = _core.rules_validate(b)
        assert res["ok"], (b, res["errors"])


def test_the_guide_covers_the_catalogue():
    text, cat = _text(), json.loads(_core.rules_catalogue())
    names = list(cat["triggers"]) + list(cat["scopes"]) + [a["name"] for a in cat["actions"]]
    for m in cat["metrics"]:
        names.append(m["name"].split(".", 1)[1] if m["name"].startswith(SCOPED) else m["name"])
    missing = sorted({n for n in names if f"`{n}`" not in text})
    assert not missing, f"docs/guard-rules.md does not mention: {missing}"
