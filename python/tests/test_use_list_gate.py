"""The application use list through the real tool gate (cc_catalog::use_list via the native extension): observe is
byte-identical except the extra `observed` finding, enforce withholds, no application identity changes nothing."""
import json

import pytest

from context_compiler import catalog
from test_tool_gate_core import ANALYST, NODES, REGISTRY

pytestmark = pytest.mark.skipif(not catalog.core_supports_contract(), reason="core without contract 3")

REG = REGISTRY + [{"asset_id": "asset_00000000000000000000000002", "kind": "tool", "name": "lookup",
                   "namespace": "ns_payroll"}]


def _snap():
    return catalog.snapshot("shared", NODES, 2, workspaces=[{"id": "ws_fin", "name": "Finance", "status": "active"}],
                            bindings=[{"workspace": "ws_fin", "catalog": "cat_finance"}], registry=REG)


def _list(mode, names=("refund_payment",), agents=None):
    return {"application": "app_1", "workspace": "ws_fin", "org": "org_default", "mode": mode, "version": 3,
            "grants": [{"kind": "tool", "name": n, "workspace": "ws_fin", "org": "org_default"} for n in names],
            "agents": agents or {}}


FIELDS = json.dumps({"tools": [{"name": "refund_payment"}, {"name": "lookup"}]})


def test_observe_is_identical_but_for_the_finding():
    snap = _snap()
    base = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages").filter_request(FIELDS)
    got = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=_list("observe")).filter_request(FIELDS)
    observed = got.pop("observed")
    assert got == base
    assert [(o["key"], o["reason"]) for o in observed] == [("lookup", "not_in_use_list")]


def test_enforce_withholds_off_list_and_inner_deny_still_wins():
    snap = _snap()
    got = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=_list("enforce")).filter_request(FIELDS)
    assert got["changed"] is True
    assert [(w["key"], w["reason"]) for w in got["report"]["withheld"]] == [("lookup", "not_in_use_list")]
    # a principal without the grant is withheld by the existing gate whatever the list says
    nobody = catalog.principal2("eve", "operator", memberships=[{"workspace": "ws_fin"}])
    got = catalog.tool_gate(snap, nobody, "ws_fin", "anthropic_messages", use_list=_list("enforce")).filter_request(FIELDS)
    assert {w["reason"] for w in got["report"]["withheld"]} != {"not_in_use_list"}


def test_agent_narrowing_and_empty_list_in_enforce():
    snap = _snap()
    narrowed = _list("enforce", names=("refund_payment", "lookup"), agents={"bot": ["tool:lookup"]})
    got = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=narrowed,
                            agent="bot").filter_request(FIELDS)
    assert [(w["key"], w["reason"]) for w in got["report"]["withheld"]] == [("refund_payment", "agent_narrowed")]
    empty = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=_list("enforce", names=()))
    assert {w["reason"] for w in empty.filter_request(FIELDS)["report"]["withheld"]} == {"use_list_empty"}


def _unavailable(mode):
    return {**_list(mode, names=()), "facts_unavailable": True}


def test_unreadable_facts_observe_skips_and_enforce_fails_closed_tool_gate():
    snap = _snap()
    base = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages").filter_request(FIELDS)
    skip = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=_unavailable("observe"))
    assert skip.filter_request(FIELDS) == base  # identical, no observed finding
    closed = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=_unavailable("enforce"))
    assert {w["reason"] for w in closed.filter_request(FIELDS)["report"]["withheld"]} == {"use_list_unavailable"}


def test_unreadable_facts_observe_skips_and_enforce_fails_closed_mcp_gate():
    from test_mcp_gate_core import PROBE, STATE
    reg = REG + [{"asset_id": "asset_00000000000000000000000003", "kind": "mcp_server", "name": "docs",
                  "namespace": "ns_payroll"}]
    snap = catalog.snapshot("shared", NODES, 2, workspaces=[{"id": "ws_fin", "name": "Finance", "status": "active"}],
                            bindings=[{"workspace": "ws_fin", "catalog": "cat_finance"}], registry=reg)
    call = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "fetch", "arguments": {}}})

    def run(use):
        g = catalog.mcp_gate(snap, ANALYST, "ws_fin", "docs", STATE, use_list=use)
        return g.list(1, "tools/list", json.dumps(PROBE)), g.client(call)
    base = run(None)
    assert run(_unavailable("observe")) == base
    listed, called = run(_unavailable("enforce"))
    assert (listed, called) != base
    assert "use_list_unavailable" in json.dumps([listed, called])


def test_the_cache_never_raises_on_a_cut_link_and_keeps_only_an_enforce_mode():
    from context_compiler import tool_access

    class Down:
        def connection(self, timeout=None):
            raise OSError("link cut")
    c = tool_access.UseListCache(Down(), None)
    assert c.get("user_x") is None  # nothing known: skipped, no PolicyUnavailable
    c._last["sp_obs"], c._last["sp_enf"] = _list("observe"), _list("enforce")
    assert c.get("sp_obs") is None
    got = c.get("sp_enf")
    assert got["facts_unavailable"] is True and got["mode"] == "enforce" and got["grants"] == []
    assert c.unavailable == 3


def test_a_bad_list_fails_closed_and_no_list_is_unchanged():
    snap = _snap()
    bad = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list={"application": "x y"})
    assert bad.error == "invalid_use_list"
    plain = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages", use_list=None)
    assert plain.filter_request(FIELDS) == catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages").filter_request(FIELDS)
