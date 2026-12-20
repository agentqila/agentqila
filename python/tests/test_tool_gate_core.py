"""The tool gate (contract 3) through the Python binding: every tool-gate fixture (crates/cc-catalog/tests/tool_gate),
a snapshot gate that agrees with `tool_filter`, the wrapper's fail-closed answers, panics and the GIL."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from context_compiler import _core, catalog

CRATE = Path(__file__).resolve().parents[2] / "crates" / "cc-catalog" / "tests"
FIXTURES = sorted((CRATE / "tool_gate").glob("*.json"))
CASES = sorted((CRATE / "conformance").glob("*.json"))
PANIC_TOKEN = "cc-catalog: panic on the next gate call (tests only)"


def _check(want, got, path, errs):
    """The fixture matcher (crates/cc-catalog/tests/tool_gate.rs `check`)."""
    if isinstance(want, dict):
        if "$contains" in want:
            if not (isinstance(got, list) and any(not _errs(want["$contains"], g) for g in got)):
                errs.append(f"{path}: no element matches {want['$contains']!r}; got {got!r}")
        elif "$absent" in want:
            if got is not None:
                errs.append(f"{path}: want absent, got {got!r}")
        elif not isinstance(got, dict):
            errs.append(f"{path}: want an object, got {got!r}")
        else:
            for k, w in want.items():
                _check(w, got.get(k), f"{path}.{k}", errs)
    elif isinstance(want, list):
        if isinstance(got, list) and len(got) == len(want):
            for i, (w, g) in enumerate(zip(want, got)):
                _check(w, g, f"{path}[{i}]", errs)
        else:
            errs.append(f"{path}: want {want!r}, got {got!r}")
    elif want != got or isinstance(want, bool) != isinstance(got, bool):
        errs.append(f"{path}: want {want!r}, got {got!r}")


def _errs(want, got):
    e: list = []
    _check(want, got, "$", e)
    return e


def _text(v):
    return v if isinstance(v, str) else json.dumps(v)


def _decoded(raw):
    """Decode the JSON-text members of an answer (`body`, `events[].data`)."""
    v = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if isinstance(v.get("body"), str):
        v["body"] = json.loads(v["body"])
    for e in v.get("events") or ():
        if isinstance(e.get("data"), str):
            e["data"] = json.loads(e["data"])
    return v


def _verdicts(case):
    return json.dumps({"verdicts": case.get("verdicts", {}), "default": case.get("default")})


def _run(case, gate, raw):
    """One fixture on one gate. `raw`: the gate answers JSON text (the binding), else dicts (the wrapper)."""
    errs: list = []
    if "request" in case:
        r = case["request"]
        out = gate.filter_request(_text(r["fields"]))
        _check(r["expect"], _decoded(out), "request", errs)
        if raw and r.get("raw_contains") and r["raw_contains"] not in out:
            errs.append(f"request: raw answer lacks {r['raw_contains']}: {out}")
    if "reply" in case:
        _check(case["reply"]["expect"], _decoded(gate.reply(_text(case["reply"]["body"]))), "reply", errs)
    for i, e in enumerate(case.get("events") or (), 1):
        _check(e["expect"], _decoded(gate.event(_text(e["payload"]))), f"event {i}", errs)
    if "finish" in case:
        _check(case["finish"], _decoded(gate.finish()), "finish", errs)
    return errs


def test_every_fixture_on_disk_runs():
    assert len(FIXTURES) >= 22
    ran = [p for p in FIXTURES if json.loads(p.read_text(encoding="utf-8")).get("shape")]
    assert len(ran) == len(FIXTURES) == len(list((CRATE / "tool_gate").glob("*.json")))


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_through_the_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    errs = _run(case, _core.ToolGate.from_verdicts(case["shape"], _verdicts(case)), raw=True)
    assert not errs, (case["name"], errs)


def _wrapper_safe(case):
    """A fixture whose answers are all `ok` (the wrapper turns a non-ok answer into its fail-closed one)."""
    gate = _core.ToolGate.from_verdicts(case["shape"], _verdicts(case))
    outs = []
    if "request" in case:
        outs.append(gate.filter_request(_text(case["request"]["fields"])))
    if "reply" in case:
        outs.append(gate.reply(_text(case["reply"]["body"])))
    outs += [gate.event(_text(e["payload"])) for e in case.get("events") or ()]
    return all(json.loads(o).get("ok") is True for o in outs)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_through_the_wrapper(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    if not _wrapper_safe(case):
        pytest.skip("a non-ok answer: the wrapper's fail-closed answer is tested below")
    gate = catalog.ToolGate(_core.ToolGate.from_verdicts(case["shape"], _verdicts(case)))
    assert not _run(case, gate, raw=False), case["name"]


def _tool_filter_requests():
    for path in CASES:
        case = json.loads(path.read_text(encoding="utf-8"))
        for req in [case["request"]] + [a["request"] for a in case.get("also") or ()]:
            if req.get("v") == 3 and req.get("op") == "tool_filter":
                yield path.stem, req


def test_a_snapshot_gate_agrees_with_tool_filter():
    seen = 0
    for name, req in _tool_filter_requests():
        try:
            snap = catalog.snapshot(req["mode"], req["nodes"], 1, workspaces=req.get("workspaces", []),
                                    bindings=req.get("bindings", []), registry=req.get("registry", []),
                                    unregistered=req.get("unregistered", "allow"))
        except catalog.CatalogError:
            continue
        chain = req["chain"] if "chain" in req else [req["principal"]]
        want = catalog.tool_filter(snap, chain, req["workspace"], req["tools"])
        assert "error" not in want, name
        got = catalog.tool_gate(snap, chain, req["workspace"], "anthropic_messages").filter_request(
            {"tools": [{"name": k} for k in req["tools"]]})
        assert got["ok"] is True and got["refuse"] is None, name
        assert [(w["key"], w["reason"]) for w in got["report"]["withheld"]] == \
            [(w["key"], w["reason"]) for w in want["withheld"]], name
        assert got["report"]["unregistered"] == want["unregistered"], name
        seen += 1
    assert seen >= 10


NODES = [{"id": "org_default", "name": "Acme"},
         {"id": "cat_legacy", "parent": "org_default", "name": "Legacy"},
         {"id": "ns_unassigned", "parent": "cat_legacy", "name": "Unassigned"},
         {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"}]
REGISTRY = [{"asset_id": "asset_00000000000000000000000001", "kind": "tool", "name": "refund_payment",
             "namespace": "ns_payroll"}]
ANALYST = catalog.principal2("ana", "operator", grants=[{"scope": "cat_finance", "privilege": "read"}],
                             memberships=[{"workspace": "ws_fin"}])


def _snap(**kw):
    return catalog.snapshot("shared", NODES, 2, workspaces=[{"id": "ws_fin", "name": "Finance", "status": "active"}],
                            bindings=[{"workspace": "ws_fin", "catalog": "cat_finance"}], registry=REGISTRY, **kw)


def test_the_wrapper_filters_and_withholds():
    snap = _snap(unregistered="withhold")
    assert catalog.tool_filter(snap, ANALYST, "ws_fin", ["refund_payment", "web_search"]) == {
        "allowed": ["refund_payment"], "unregistered": [],
        "withheld": [{"key": "web_search", "reason": "unregistered", "asset_id": None, "chain_failed": None}]}
    nobody = catalog.tool_filter(snap, [], "ws_fin", ["refund_payment"])
    assert nobody["allowed"] == [] and nobody["withheld"][0]["reason"] == "no_principal"
    gate = catalog.tool_gate(snap, [], "ws_fin", "anthropic_messages")
    out = gate.filter_request(json.dumps({"tools": [{"name": "refund_payment"}]}))
    assert out["ok"] is True and out["remove"] == ["tools", "tool_choice"]
    reply = gate.reply(json.dumps({"stop_reason": "tool_use", "content": [
        {"type": "tool_use", "id": "t1", "name": "refund_payment", "input": {"secret": "s3cr3t"}}]}))
    assert reply["changed"] is True and "s3cr3t" not in reply["body"]
    assert json.loads(reply["body"])["stop_reason"] == "end_turn"
    assert gate.finish()["replaced"] == 1


def test_server_filter_decides_whole_servers_and_skipped_is_rusts():
    reg = REGISTRY + [
        {"asset_id": "asset_00000000000000000000000002", "kind": "mcp_server", "name": "github",
         "namespace": "ns_payroll"},
        {"asset_id": "asset_00000000000000000000000003", "kind": "mcp_server", "name": "My Server",
         "namespace": "ns_payroll"}]
    snap = catalog.snapshot("shared", NODES, 2, workspaces=[{"id": "ws_fin", "name": "Finance", "status": "active"}],
                            bindings=[{"workspace": "ws_fin", "catalog": "cat_finance"}], registry=reg)
    assert catalog.skipped(snap) == ["asset_00000000000000000000000003"]
    assert catalog.skipped(_snap()) == []
    assert catalog.server_filter(snap, ANALYST, "ws_fin", ["github"]) == {
        "allowed": ["github"], "withheld": [], "unregistered": []}
    nobody = catalog.server_filter(snap, [], "ws_fin", ["github"])
    assert nobody["allowed"] == [] and nobody["withheld"][0]["key"] == "github"
    # fail closed: a bad snapshot withholds every server with the code, and skipped raises
    bad = catalog.server_filter(None, ANALYST, "ws_fin", ["github", "github"])
    assert bad["error"] == "engine_error" and [w["key"] for w in bad["withheld"]] == ["github"]
    with pytest.raises(catalog.CatalogError) as e:
        catalog.skipped(None)
    assert e.value.code == "engine_error"


def test_a_bad_registry_is_refused():
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", NODES, 1, registry=[{"asset_id": "asset_x", "kind": "tool", "name": "a",
                                                       "namespace": "ns_nowhere"}])
    assert e.value.code == "invalid_registry"


def _closed_everywhere(gate, code):
    req = gate.filter_request({"tools": [{"name": "a"}]})
    assert (req["ok"], req["error"], req["refuse"], req["changed"]) == (False, code, "gate_error", False)
    rep = gate.reply('{"content": [{"type": "tool_use", "name": "a"}]}')
    assert (rep["ok"], rep["error"], rep["body"], rep["changed"]) == (False, code, None, True)
    ev = gate.event('{"type": "content_block_start", "index": 0}')
    assert (ev["ok"], ev["error"], ev["action"], ev["events"]) == (False, code, "drop", [])
    fin = gate.finish()
    assert (fin["ok"], fin["error"], fin["withheld"]) == (False, code, [])


def test_a_core_without_contract_3_denies_tool_calls(monkeypatch):
    snap = _snap()
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2])
    monkeypatch.setattr(catalog, "_SUPPORTED", catalog._handshake())
    assert catalog.core_supports_contract() is False
    got = catalog.tool_filter(snap, ANALYST, "ws_fin", ["refund_payment", "x"])
    assert got["allowed"] == [] and {w["reason"] for w in got["withheld"]} == {"unsupported_core"}
    assert [w["key"] for w in got["withheld"]] == ["refund_payment", "x"]
    gate = catalog.tool_gate(snap, ANALYST, "ws_fin", "anthropic_messages")
    assert gate.error == "unsupported_core"
    _closed_everywhere(gate, "unsupported_core")
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", NODES, 1, registry=REGISTRY)
    assert e.value.code == "unsupported_core"


def test_a_gate_that_cannot_be_built_is_closed():
    snap = _snap()
    _closed_everywhere(catalog.tool_gate(snap, ANALYST, "ws_fin", "gemini"), "invalid_shape")
    group = catalog.principal2("grp_x", "viewer", kind="group")
    _closed_everywhere(catalog.tool_gate(snap, [group], "ws_fin", "openai_chat"), "invalid_chain")
    _closed_everywhere(catalog.tool_gate(snap, [ANALYST] * 9, "ws_fin", "openai_chat"), "invalid_chain")
    _closed_everywhere(catalog.tool_gate(None, ANALYST, "ws_fin", "openai_chat"), "engine_error")
    with pytest.raises(ValueError, match="invalid_verdicts"):
        _core.ToolGate.from_verdicts("openai_chat", "[]")


def test_unreadable_answers_and_odd_inputs_are_closed():
    class Odd:
        def filter_request(self, _):
            return "not json"

        def reply(self, _):
            return json.dumps({"ok": 1, "body": "{}"})

        def event(self, _):
            raise RuntimeError("boom")

        def finish(self):
            return json.dumps({"withheld": "all"})

    class Malformed:
        def filter_request(self, _):
            return json.dumps({"ok": True, "changed": True})

        def reply(self, _):
            return json.dumps({"ok": True, "changed": True, "body": None, "withheld": []})

        def event(self, _):
            return json.dumps({"ok": True, "action": "forward", "events": [], "withheld": []})

        def finish(self):
            return json.dumps({"withheld": [], "replaced": 0})

    bad = catalog.ToolGate(Malformed())
    assert bad.filter_request({})["refuse"] == "gate_error"
    assert (bad.reply("{}")["ok"], bad.reply("{}")["body"]) == (False, None)
    assert bad.event("{}")["action"] == "drop"
    gate = catalog.ToolGate(Odd())
    assert gate.filter_request({})["refuse"] == "gate_error"
    assert gate.reply("{}")["body"] is None
    assert gate.event("{}")["action"] == "drop"
    assert gate.finish()["ok"] is False
    real = catalog.ToolGate(_core.ToolGate.from_verdicts("anthropic_messages", "{}"))
    assert real.event(b"\xff\xfe")["error"] == "engine_error"  # undecodable bytes never reach the core
    ok = real.event(b'{"type": "ping"}')
    assert ok["ok"] is True and ok["action"] == "pass"


def test_a_gate_panic_is_a_denial():
    raw = _core.ToolGate.from_verdicts("anthropic_messages", "{}")
    with pytest.raises(ValueError):
        raw._arm_test_panic("please")
    raw._arm_test_panic(PANIC_TOKEN)
    assert json.loads(raw.filter_request('{"tools": [{"name": "a"}]}')) == {"ok": False, "error": "engine_error"}
    # The gate stays closed: its state may be half-written.
    assert json.loads(raw.event('{"type": "content_block_start", "index": 0, "content_block": '
                                '{"type": "tool_use", "name": "a"}}')) == {"ok": False, "error": "engine_error"}
    gate = catalog.ToolGate(_core.ToolGate.from_verdicts("openai_chat", "{}"))
    gate._inner._arm_test_panic(PANIC_TOKEN)
    out = gate.reply('{"choices": []}')
    assert (out["ok"], out["error"], out["body"]) == (False, "engine_error", None)
    assert gate.filter_request({"tools": []})["refuse"] == "gate_error"


def test_the_gate_releases_the_gil():
    gate = _core.ToolGate.from_verdicts("anthropic_messages", '{"verdicts": {"t1": {"allowed": false}}}')
    # A reply (no entry cap, unlike filter_request) with many tool calls, grown until one call is long enough to
    # tell, however fast the gate gets.
    n = 8_000
    while True:
        body = json.dumps({"type": "message", "role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{i}", "name": f"t{i}", "input": {"q": "x" * 32}} for i in range(n)]})
        t = time.perf_counter()
        gate.reply(body)
        if time.perf_counter() - t > 0.06 or n >= 2_000_000:
            break
        n *= 2
    ticks: list[float] = []
    done = threading.Event()

    def spin():
        while not done.is_set():
            ticks.append(time.perf_counter())

    th = threading.Thread(target=spin, daemon=True)
    th.start()
    time.sleep(0.02)
    t0 = time.perf_counter()
    out = gate.reply(body)
    t1 = time.perf_counter()
    done.set()
    th.join()
    assert json.loads(out)["changed"] is True
    assert t1 - t0 > 0.03, "gate call too short to tell"
    margin = 0.005
    inside = [t for t in ticks if t0 + margin < t < t1 - margin]
    assert len(inside) > 100, (len(inside), t1 - t0)


def test_one_gate_is_safe_between_threads():
    gate = _core.ToolGate.from_verdicts("openai_chat", '{"verdicts": {"bad": {"allowed": false, "reason": "no_grant"}}}')
    errors: list = []

    def hammer():
        for _ in range(200):
            out = json.loads(gate.filter_request('{"tools": [{"type": "function", "function": {"name": "bad"}}, '
                                                 '{"type": "function", "function": {"name": "ok"}}]}'))
            if out.get("ok") is not True or len(out["set"]["tools"]) != 1:
                errors.append(out)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_the_gate_allows_a_tool_through_an_asset_grant_and_withholds_its_sibling():
    refund, export = REGISTRY[0]["asset_id"], "asset_00000000000000000000000009"
    reg = REGISTRY + [{"asset_id": export, "kind": "tool", "name": "export_ledger", "namespace": "ns_payroll"}]
    who = catalog.principal2("ana", "operator", grants=[{"scope": refund, "privilege": "read"}],
                             memberships=[{"workspace": "ws_fin"}])
    snap = catalog.snapshot("shared", NODES, 2, workspaces=[{"id": "ws_fin", "name": "Finance", "status": "active"}],
                            bindings=[{"workspace": "ws_fin", "catalog": "cat_finance"}], registry=reg,
                            assets=[{"id": refund, "namespace": "ns_payroll"}, {"id": export, "namespace": "ns_payroll"}])
    out = catalog.tool_gate(snap, who, "ws_fin", "anthropic_messages").filter_request(
        {"tools": [{"name": "refund_payment"}, {"name": "export_ledger"}]})
    assert out["ok"] is True and out["refuse"] is None
    assert [(w["key"], w["reason"]) for w in out["report"]["withheld"]] == [("export_ledger", "no_grant")]
    assert out["report"]["allowed"] == 1
