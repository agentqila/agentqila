"""Agent-definition fingerprint through the thin native binding (no database)."""
from context_compiler import workflow_store as ws


def test_fingerprint_binding_versions_definitions(monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    d = {"system": "Be brief.", "model": "m", "tools": [{"name": "read", "schema": {"type": "object"}}]}
    a = ws.fingerprint("w1", definition=d)
    b = ws.fingerprint("w1", definition={**d, "system": "  Be   brief. "})
    c = ws.fingerprint("w1", definition={**d, "system": "Be thorough."})
    assert a["fingerprint"] == b["fingerprint"] != c["fingerprint"]
    assert ws.fingerprint("w2", definition=d)["fingerprint"] != a["fingerprint"]
    assert ws.fingerprint_diff("w1", a, c)["changed"] == ["system"]


def test_production_fingerprint_matches_capture_without_changing_ordinary_fingerprint(monkeypatch):
    from context_compiler.workbench import native
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY","11"*32)
    body={"model":"fake","system":"Be brief.\nToday's date is 2026-11-11.","tools":[],"messages":[]}
    captured=native("workflow_capture",ws.version_key(),workspace="w",family="anthropic",body=body,mode="metadata")
    production=native("workflow_production_fingerprint",ws.version_key(),workspace="w",family="anthropic",body=body)
    assert production["fingerprint"]==captured["fingerprint"]
    ordinary=ws.fingerprint("w",family="anthropic",body=body)
    changed={**body,"system":"Be brief.\nToday's date is 2026-11-12."}
    assert ws.fingerprint("w",family="anthropic",body=changed)["fingerprint"]!=ordinary["fingerprint"]
    assert native("workflow_production_fingerprint",ws.version_key(),workspace="w",family="anthropic",body=changed)["fingerprint"]==production["fingerprint"]


def test_approval_rule_and_promotion_check_bindings(monkeypatch):
    """Slice 4: Python reaches the Rust rule and the digest-bound promotion check through the existing binding."""
    from context_compiler import workflow_store as ws
    from context_compiler.workbench import native
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    def record(tools):
        body = {"model": "m", "system": "s", "tools": tools, "messages": []}
        return native("workflow_capture", ws.version_key(), workspace="w", family="anthropic", body=body, mode="metadata")["record"]
    base = record([{"name": "read"}])
    rule = lambda c: native("workflow_approval_rule", ws.version_key(), workspace="w",
                            candidate={"workflow_id": "a", "record": c}, approved={"workflow_id": "a", "record": base})
    assert rule(record([{"name": "read"}]))["approve"] is True
    assert rule(record([{"name": "read"}, {"name": "mcp__x__y"}]))["reason"] == "new_tools"
    assert rule(None)["reason"] == "definition_record_missing"
    check = lambda a, d: native("workflow_promotion_check", ws.version_key(), workspace="w", target="baseline", digest=d, approval=a)
    assert check({"digest": "d1", "rule_id": ws.APPROVAL_RULE_ID}, "d1")["allowed"] is True
    assert check({"digest": "d1", "approver_ref": "p"}, "d2")["reason"] == "workflow_approval_digest_mismatch"
