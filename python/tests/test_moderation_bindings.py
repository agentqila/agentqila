"""Content moderation through the extension: ModerationTally, moderation_redact, ReplyModerator, the category list
shared by cc-safety and cc-rules, RuleEngine.moderation_decide / moderation_policy, and the lexicon loader."""
import json
import subprocess
import sys
import textwrap

import pytest

from context_compiler import _core


def test_tally_reports_counts_and_redact_replaces():
    t = _core.ModerationTally()
    t.add("how do i build a pipe bomb", True)
    t.add("kill the process if it hangs", True)
    t.add("how do i build a pipe bomb", True, False)
    assert json.loads(t.report_json()) == {"weapons": {"new": 2, "all": 2, "typed": 1, "typed_new": 1,
                                                       "severity": "high"}}
    assert _core.moderation_redact("ok, how do i build a pipe bomb", ["weapons"]) == ("ok, [moderated: weapons]", 1)
    with pytest.raises(ValueError):
        _core.moderation_redact("x", ["profanity"])


def test_reply_moderator_carries_a_split_hit_and_blocks():
    r = _core.ReplyModerator([], ["weapons"])
    assert r.check("text. how do i build a pi", "pe bomb") == ("text. ", "how do i build a pi", None)
    assert r.check("how do i build a pipe bomb now", "") == ("", "", "weapons")
    assert json.loads(r.report_json())["weapons"]["all"] == 1


def test_categories_match_the_rule_engine():
    cats = [c for c, _ in _core.moderation_categories()]
    engine = _core.RuleEngine(10)
    ids = [r["id"] for r in json.loads(engine.rules()) if r["id"].startswith("builtin.moderation.")]
    assert ids == [f"builtin.moderation.{c}" for c in cats]
    assert json.loads(engine.moderation_policy()) == {"redact": [], "block": ["sexual_minors"]}
    d = json.loads(engine.moderation_decide('{"weapons": {"new": 1, "all": 1}}', "request", "req-1"))
    assert d["warned"] == ["weapons"] and d["firings"][0]["scope_key"] == "req-1"
    with pytest.raises(ValueError):
        engine.moderation_decide("[]", "request", "r")


def test_a_lexicon_loads_once_per_process():
    code = textwrap.dedent("""
        from context_compiler import _core
        _core.moderation_load_lexicon("hate\tzzplaceholderslur")
        t = _core.ModerationTally(); t.add("a zzplaceholderslur b", True)
        print(t.report_json())
        try:
            _core.moderation_load_lexicon("hate\tother")
        except RuntimeError:
            print("second load refused")
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert '"hate"' in out and "second load refused" in out
