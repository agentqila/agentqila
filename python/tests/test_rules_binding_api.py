"""_core.rules_validate / rules_describe go through cc_rules::api: one rule object is accepted as a set of one."""
import json

from context_compiler import _core

RULE = {"id": "spend", "on": "before_request", "scope": "session",
        "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 5}]}, "then": [{"action": "warn"}]}


def test_validate_accepts_one_rule_object():
    res = _core.rules_validate(json.dumps(RULE))
    assert res == {"ok": True, "errors": [], "count": 1}


def test_validate_names_field_of_bad_regex():
    bad = {**RULE, "when": {"all": [{"metric": "request.model", "op": "matches", "value": "(x"}]}}
    res = _core.rules_validate(json.dumps([bad]))
    assert res["ok"] is False and res["errors"][0]["field"] == "when.all[0].value"


def test_describe_matches_rust():
    assert _core.rules_describe(json.dumps(RULE)) == "Before each request, if the session has cost more than $5, warn."
