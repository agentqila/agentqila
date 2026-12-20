"""The server-side `approval=` filter matches an approval's decision, not any phase in its history."""
from context_compiler import exec_tree as et


def ap(decision, status, resumed, phases):
    return {"type": "approval", "status": status, "decision": decision, "resumed": resumed,
            "approvals": [{"phase": p, "ts": i} for i, p in enumerate(phases)], "attempts": []}


def keep(node, want):
    return et._keep(node, None, None, None, want)


def test_a_rejected_then_resumed_approval_is_rejected_not_approved_and_still_resumed():
    n = ap("rejected", "resumed", True, ["requested", "rejected", "resumed"])
    assert keep(n, "rejected") and keep(n, "resumed")
    assert not keep(n, "approved") and not keep(n, "waiting") and not keep(n, "requested")


def test_an_approved_approval_is_not_rejected():
    n = ap("approved", "resumed", True, ["requested", "approved", "resumed"])
    assert keep(n, "approved") and not keep(n, "rejected")


def test_a_paused_approval_is_waiting_with_the_requested_decision():
    n = ap("requested", "waiting", False, ["requested", "waiting"])
    assert keep(n, "waiting") and keep(n, "requested") and not keep(n, "resumed")


def test_a_non_approval_node_never_matches():
    assert not keep({"type": "tool", "status": "succeeded", "approvals": [], "attempts": []}, "rejected")


def seg(status, terminal):
    return {"type": "workflow", "status": status, "terminal": terminal, "approvals": [], "attempts": []}


def test_a_still_paused_segment_matches_waiting_but_a_continued_one_does_not():
    assert keep(seg("waiting", False), "waiting")
    assert not keep(seg("paused_resumed", True), "waiting")
    assert not keep(seg("succeeded", True), "waiting")
    assert not keep(seg("waiting", False), "rejected")
