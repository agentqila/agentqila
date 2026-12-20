"""The Guard page's rule store knows the moderation built-ins: they are listed at their defaults, an override of one
is kept (not dropped as an unknown builtin.* id), and a stored rule that lowers the floor shows the engine's error."""
from context_compiler import guard_store as g

MOD = [f"builtin.moderation.{c}" for c in ("hate", "harassment", "sexual", "sexual_minors", "violence", "self_harm",
                                         "extremism", "weapons", "drugs")]


def _row(rule):
    return {"id": rule["id"], "rule": rule, "version": 2, "builtin": True, "updated_at": None, "updated_by": "t"}


def test_moderation_rules_are_built_ins():
    assert set(MOD) <= g.builtin_ids()
    assert [r["id"] for r in g.default_builtin_rules() if r["id"].startswith("builtin.moderation.")] == MOD


def test_effective_rules_list_the_defaults_and_keep_an_override():
    entries = g.effective_rules([], [], [])
    assert [e["rule"]["id"] for e in entries if e["rule"]["id"].startswith("builtin.moderation.")] == MOD
    hate = next(e["rule"] for e in entries if e["rule"]["id"] == "builtin.moderation.hate")
    override = {**hate, "then": [{"action": "redact"}]}
    entries = g.effective_rules([], [], [_row(override)])
    got = next(e for e in entries if e["rule"]["id"] == "builtin.moderation.hate")
    assert got["source"] == "db" and got["rule"]["then"] == [{"action": "redact"}] and not got["errors"]


def test_an_override_that_lowers_the_floor_keeps_the_default_and_shows_why():
    floor = next(r for r in g.default_builtin_rules() if r["id"] == "builtin.moderation.sexual_minors")
    entries = g.effective_rules([], [], [_row({**floor, "then": [{"action": "warn"}]})])
    got = next(e for e in entries if e["rule"]["id"] == "builtin.moderation.sexual_minors")
    assert got["rule"]["then"] == [{"action": "block"}], "the default stays when the override does not load"
    assert got["errors"] and "always blocked" in got["errors"][0]["message"]
