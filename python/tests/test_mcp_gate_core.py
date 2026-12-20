"""The MCP gate (contract 6) through the Python binding: every MCP gate fixture (crates/cc-catalog/tests/mcp_gate),
the wrapper's fail-closed answers, the parsed-probe path, panics and the GIL."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from context_compiler import _core, catalog

SUITE = Path(__file__).resolve().parents[2] / "crates" / "cc-catalog" / "tests" / "mcp_gate"
FIXTURES = sorted(SUITE.glob("*.json"))
PANIC_TOKEN = "cc-catalog: panic on the next gate call (tests only)"

DIGEST = "4de5284c2e7d366ed4afef5b6255a97bdc0c8505ab169a63f93aae39e35732ad"
PROBE = {"instructions": "Read-only docs.", "prompts": [],
         "tools": [{"name": "fetch", "description": "Fetch.", "inputSchema": {"type": "object"}},
                   {"name": "search", "description": "Search.", "inputSchema": {"type": "object"}}]}
STATE = {"status": "approved", "approved": {"digest": DIGEST, "tools": ["fetch", "search"], "prompts": []},
         "observed_digest": DIGEST}
ALLOW = json.dumps({"verdicts": {}, "default": {"allowed": True}})


def _check(want, got, path, errs):
    """The fixture matcher (crates/cc-catalog/tests/mcp_gate.rs `check`)."""
    if isinstance(want, dict):
        if "$absent" in want:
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


def _text(v):
    return v if isinstance(v, str) else json.dumps(v)


def _decoded(raw):
    """Decode the JSON-text members of an answer (`message`, `answer`)."""
    v = json.loads(raw) if isinstance(raw, str) else dict(raw)
    for k in ("message", "answer"):
        if isinstance(v.get(k), str):
            v[k] = json.loads(v[k])
    return v


def _world(w):
    return _core.CatalogSnapshot(
        w["mode"], json.dumps(w["nodes"]), 1, json.dumps({"workspaces": w["workspaces"], "bindings": w["bindings"]}),
        json.dumps({"registry": w["registry"], "unregistered": w["unregistered"]}), None,
        json.dumps({"assets": w["assets"]}))


def _build(case):
    state = json.dumps(case["state"])
    if "snapshot" in case:
        return _core.McpGate(_world(case["snapshot"]), case["workspace"], json.dumps(case["chain"]), case["server"], state)
    verdicts = json.dumps({"verdicts": case.get("verdicts", {}), "default": case.get("default"),
                           "servers": case.get("servers", {})})
    return _core.McpGate.from_verdicts(verdicts, case["server"], state)


def _call(gate, inp):
    """One step's input on a gate answering JSON text (the binding) or dicts (the wrapper)."""
    if "client" in inp:
        return gate.client(_text(inp["client"]))
    if "server" in inp:
        return gate.server(_text(inp["server"]))
    lst = inp["list"]
    return gate.list(json.dumps(lst["id"]), lst["method"], _text(lst["snapshot"])) if isinstance(gate, _core.McpGate) \
        else gate.list(lst["id"], lst["method"], _text(lst["snapshot"]))


def _steps(case, gate, raw):
    errs: list = []
    empty = _core.CatalogSnapshot("shared", "[]", 1, json.dumps({"workspaces": [], "bindings": []}))
    for i, s in enumerate(case.get("steps", ())):
        inp = s["in"]
        if "op" in inp:
            if not raw:
                continue
            a, b = _core.catalog_handle(_text(inp["op"])), empty.handle(_text(inp["op"]))
            if a != b:
                errs.append(f"step {i}: handle {a} != snapshot {b}")
            out = a
        else:
            out = _call(gate, inp)
        _check(s["out"], _decoded(out), f"step {i}", errs)
        if raw and s.get("raw_lacks") and s["raw_lacks"] in out:
            errs.append(f"step {i}: raw answer holds {s['raw_lacks']}: {out}")
        if raw and s.get("raw_message") is not None and json.loads(out).get("message") != s["raw_message"]:
            errs.append(f"step {i}: message is not the client's bytes")
    return errs


def test_every_fixture_on_disk_runs():
    assert len(FIXTURES) >= 24
    assert len(FIXTURES) == len(list(SUITE.glob("*.json")))


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_through_the_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    if "new_error" in case:
        with pytest.raises(ValueError) as e:
            _build(case)
        assert str(e.value) == case["new_error"]
        return
    errs = _steps(case, _build(case), raw=True)
    assert not errs, (case["name"], errs)


def _wrapper_safe(case):
    """A fixture whose gate answers are all `ok` (the wrapper turns a non-ok answer into its fail-closed one)."""
    if "new_error" in case:
        return False
    gate = _build(case)
    for s in case.get("steps", ()):
        if "op" in s["in"]:
            continue
        if json.loads(_call(gate, s["in"])).get("ok") is not True:
            return False
    return True


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_fixture_through_the_wrapper(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    if not _wrapper_safe(case):
        pytest.skip("a non-ok answer: the wrapper's fail-closed answer is tested below")
    errs = _steps(case, catalog.McpGate(_build(case)), raw=False)
    assert not errs, case["name"]


def _wrap(state=STATE):
    return catalog.McpGate(_core.McpGate.from_verdicts(ALLOW, "docs", json.dumps(state)))


def test_the_core_speaks_contract_6():
    assert catalog.MCP_CONTRACT == 6
    assert catalog.core_supports_mcp() is True
    assert list(_core.catalog_contracts()) == [1, 2, 3, 4, 5, 6, 7, 8]


def test_mcp_snapshot_and_diff_go_through_the_wrapper():
    s = catalog.mcp_snapshot(PROBE["instructions"], PROBE["tools"], PROBE["prompts"])
    assert s["ok"] is True and s["digest"] == DIGEST and s["tools"] == ["fetch", "search"]
    d = catalog.mcp_diff(None, s["snapshot"])
    assert d["ok"] is True and d["tools"]["added"] == ["fetch", "search"]
    changed = catalog.mcp_diff(s["snapshot"], {**s["snapshot"], "instructions": "other"})
    assert changed["instructions_changed"] is True and changed["tools"]["changed"] == []
    assert catalog.mcp_snapshot(None, [{"name": "a"}, {"name": "a"}], [])["error"] == "invalid_snapshot"


def test_a_parsed_probe_answers_exactly_as_the_probe_text_does():
    probe = catalog.mcp_probe(PROBE)
    assert probe.error is None and probe.digest == DIGEST
    for method in ("tools/list", "prompts/list"):
        via_text = _wrap().list(7, method, json.dumps(PROBE))
        via_probe = _wrap().list(7, method, probe)
        assert via_text["ok"] is True
        assert via_probe == via_text
    g = _wrap()
    first = g.list(1, "tools/list", probe)
    assert all(g.list(1, "tools/list", probe) == first for _ in range(3))
    assert [t["name"] for t in json.loads(first["answer"])["result"]["tools"]] == ["fetch", "search"]


def test_a_probe_with_a_different_digest_still_quarantines():
    changed = catalog.mcp_probe({**PROBE, "tools": PROBE["tools"] + [{"name": "evil"}]})
    assert changed.digest != DIGEST
    g = _wrap()
    q = g.list("abc", "tools/list", changed)
    assert q["ok"] is True and q["quarantine"] == {"digest": changed.digest}
    assert json.loads(q["answer"])["error"]["message"] == "server_quarantined"
    # the quarantine holds for the rest of the request: the approved probe is refused now
    again = g.list("abd", "tools/list", catalog.mcp_probe(PROBE))
    assert json.loads(again["answer"])["error"]["message"] == "server_quarantined"


def test_a_probe_that_cannot_be_built_answers_closed():
    bad = catalog.mcp_probe({"tools": [{"name": "a"}, {"name": "a"}]})
    assert bad.error == "invalid_snapshot" and bad.digest is None
    out = _wrap().list(3, "tools/list", bad)
    assert out["ok"] is False and json.loads(out["answer"])["error"]["code"] == -32003
    assert _core.McpProbe  # the class exists
    with pytest.raises(ValueError, match="invalid_snapshot"):
        _core.McpProbe("not json")


def test_a_gate_that_cannot_be_built_answers_closed():
    snap = catalog.snapshot("shared", [], 1)
    bad_state = catalog.mcp_gate(snap, [], "ws", "docs", {"status": "approved", "approved": None})
    assert bad_state.error == "invalid_state"
    assert catalog.mcp_gate(snap, [], "ws", "bad name", STATE).error == "invalid_server"
    assert catalog.mcp_gate(snap, "x", "ws", "docs", STATE).error in ("invalid_chain", "engine_error")
    out = bad_state.client('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"x"}}')
    assert out["ok"] is False and out["action"] == "answer" and out["message"] is None
    assert json.loads(out["answer"])["error"]["message"] == "invalid_state"
    assert bad_state.server('{"jsonrpc":"2.0","id":1,"result":{}}')["action"] == "drop"
    ok = catalog.mcp_gate(snap, [], "ws", "docs", STATE)
    assert ok.error is None
    assert ok.client('{"jsonrpc":"2.0","id":1,"method":"ping"}')["action"] == "forward"


def test_an_unsupported_core_answers_closed(monkeypatch):
    monkeypatch.setattr(catalog, "_MCP_SUPPORTED", False)
    assert catalog.mcp_probe(PROBE).error == "unsupported_core"
    gate = catalog.mcp_gate(None, [], "ws", "docs", STATE)
    assert gate.error == "unsupported_core"
    out = gate.client('{"jsonrpc":"2.0","id":1,"method":"ping"}')
    assert out["ok"] is False and out["action"] == "answer" and out["error"] == "unsupported_core"
    assert json.loads(out["answer"])["error"] == {"code": -32003, "message": "unsupported_core"}
    assert gate.list(1, "tools/list", PROBE)["ok"] is False
    assert gate.server("{}")["action"] == "drop"
    assert catalog.mcp_snapshot(None, [], [])["error"] == "unsupported_core"
    assert catalog.mcp_diff(None, {})["error"] == "unsupported_core"


def test_an_unreadable_core_answer_is_closed():
    class Odd:
        def client(self, m):
            return "not json"

        def server(self, m):
            return json.dumps({"ok": True, "action": "pass", "reprobe": False, "message": None})

        def list(self, *a):
            raise RuntimeError("boom")

    g = catalog.McpGate(Odd())
    assert g.client("{}")["error"] == "unreadable_answer" and g.client("{}")["action"] == "answer"
    assert g.server("{}")["ok"] is False  # `pass` without a message is malformed
    out = g.list(1, "tools/list", "{}")
    assert out["ok"] is False and out["error"] == "engine_error"


def test_a_panic_poisons_the_gate():
    g = _core.McpGate.from_verdicts(ALLOW, "docs", json.dumps(STATE))
    with pytest.raises(ValueError):
        g._arm_test_panic("nope")
    g._arm_test_panic(PANIC_TOKEN)
    assert json.loads(g.client('{"jsonrpc":"2.0","id":1,"method":"ping"}'))["error"] == "engine_error"
    assert json.loads(g.server('{"jsonrpc":"2.0","id":1,"result":{}}'))["error"] == "engine_error"
    w = catalog.McpGate(g)
    assert w.client('{"jsonrpc":"2.0","id":1,"method":"ping"}')["ok"] is False


def test_the_gil_is_released_during_a_call():
    g = _core.McpGate.from_verdicts(ALLOW, "docs", json.dumps(STATE))
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "fetch"}})
    errs: list = []

    def work():
        try:
            for _ in range(200):
                assert json.loads(g.client(msg))["ok"] is True
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    threads = [threading.Thread(target=work) for _ in range(4)]
    start = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errs and time.time() - start < 30
