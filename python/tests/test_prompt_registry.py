"""The prompt registry through the catalog binding (`_core.catalog_handle`, contract 7): the logic is Rust
(`cc_catalog::prompts`); these tests check the wire shape, the policy decision on the prompt asset and that the
audit event names the principal."""
from __future__ import annotations

import json

import pytest

from context_compiler import _core

NODES = [{"id": "org_default", "name": "Acme"},
         {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"}]
WORLD = {"v": 8, "mode": "shared", "nodes": NODES,
         "workspaces": [{"id": "ws_fin", "name": "Finance"}],
         "bindings": [{"workspace": "ws_fin", "catalog": "cat_finance"}],
         "assets": [{"id": "asset_p1", "namespace": "ns_payroll"}],
         "workspace": "ws_fin", "asset": "asset_p1"}
ADMIN = {"sub": "ann", "role": "admin", "grants": [], "memberships": [{"workspace": "ws_fin"}]}
READER = {"sub": "rae", "role": "operator", "grants": [{"scope": "cat_finance", "privilege": "content"}],
          "memberships": [{"workspace": "ws_fin"}]}


PROMPT_ASSET = {"id": "asset_p1", "namespace": "ns_payroll"}


def call(op: str, who: dict, **fields) -> dict:
    return json.loads(_core.catalog_handle(json.dumps({**WORLD, "op": op, "chain": [who], **fields})))


def test_create_label_resolve_render_and_rollback():
    st = {"kind": "prompt", "name": "greeter", "asset": PROMPT_ASSET}
    r = call("prompt_version", ADMIN, state=st, template="Hi {{name}}", base=0)
    assert r["ok"] and r["allowed"] and r["event"]["actor"] == "ann"
    st = r["state"]
    st = call("prompt_version", ADMIN, state=st, template="Yo {{name}}", base=1)["state"]
    st = call("prompt_label", ADMIN, state=st, label="prod", base=0, version=2)["state"]
    r = call("prompt_rollback", ADMIN, state=st, label="prod", base=2, to=1)
    assert r["event"]["action"] == "prompt_rollback" and r["state"]["labels"] == {"prod": 1}
    assert len(r["state"]["versions"]) == 2
    r = call("prompt_render", READER, state=r["state"], selector="greeter@prod", vars={"name": "Ann"})
    assert r["allowed"] and r["text"] == "Hi Ann"


def test_reader_cannot_change_and_nothing_is_computed():
    r = call("prompt_version", READER, state={"name": "greeter", "asset": PROMPT_ASSET}, template="x", base=0)
    assert r["ok"] is True and r["allowed"] is False and "state" not in r


def test_named_errors_cross_the_boundary():
    r = call("prompt_version", ADMIN, state={"name": "greeter", "asset": PROMPT_ASSET}, template="{{ x }}", base=0)
    assert (r["ok"], r["error"]) == (False, "bad_placeholder")
    r = call("prompt_label", ADMIN, state={"name": "greeter", "asset": PROMPT_ASSET}, label="latest", base=0, version=1)
    assert r["error"] == "reserved_label"
    r = call("prompt_render", READER, state={"name": "greeter", "asset": PROMPT_ASSET}, selector="greeter@latest", vars={})
    assert r["error"] == "unknown_version"
    r = call("prompt_version", ADMIN, state={"name": "greeter", "asset": PROMPT_ASSET}, template="x", base=0, actor="mallory")
    assert r["error"] == "invalid_request"


def test_a_core_without_contract_8_is_detected_loudly(monkeypatch, caplog):
    import importlib
    import sys

    from context_compiler import catalog
    assert catalog.PROMPT_CONTRACT == 8 and catalog.core_supports_prompts() is True
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4, 5, 6, 7])
    import context_compiler
    monkeypatch.setattr(context_compiler, "catalog", catalog)
    monkeypatch.delitem(sys.modules, "context_compiler.catalog")
    monkeypatch.setenv("CC_CORE_STRICT", "1")  # strict (the suite's setting): the import itself fails, like the other probes
    with pytest.raises(ImportError, match="contract 8"):
        importlib.import_module("context_compiler.catalog")
    monkeypatch.delitem(sys.modules, "context_compiler.catalog", raising=False)
    monkeypatch.setenv("CC_CORE_STRICT", "0")  # not strict: loud, and the registry is refused
    with caplog.at_level("WARNING"):
        old = importlib.import_module("context_compiler.catalog")
    assert old.core_supports_prompts() is False
    assert "contract 8" in caplog.text


def test_the_shared_conformance_cases_through_the_binding():
    from pathlib import Path
    d = Path(__file__).resolve().parents[2] / "crates" / "cc-catalog" / "tests" / "conformance" / "prompts"
    files = sorted(d.glob("*.json"))
    assert len(files) >= 16

    def contains(got, want):
        if isinstance(want, dict):
            return isinstance(got, dict) and all(k in got and contains(got[k], v) for k, v in want.items())
        return got == want
    for f in files:
        case = json.loads(f.read_text(encoding="utf-8"))
        got = json.loads(_core.catalog_handle(json.dumps(case["request"])))
        assert contains(got, case["expect"]), f"{f.name}: {got}"


def test_stale_base_and_required_base_over_the_binding():
    st = {"kind": "prompt", "name": "greeter", "asset": PROMPT_ASSET}
    one = call("prompt_version", ADMIN, state=st, template="a", base=0)["state"]
    assert call("prompt_version", ADMIN, state=one, template="b", base=0)["error"] == "stale_base"
    assert call("prompt_version", ADMIN, state=one, template="b")["error"] == "base_required"
    other = {**one, "asset": {"id": "asset_p2", "namespace": "ns_payroll"}}
    assert call("prompt_resolve", READER, state=other, selector="greeter@latest")["error"] == "state_asset_mismatch"
