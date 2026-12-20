"""The embedded SDK through the Python binding.

Shared fixtures, replayed byte for byte as in Rust and Node:

- crates/cc-identity/tests/conformance/runtime/*.json: identity contract 4 (runtime signing), exact match;
- crates/cc-embed/tests/conformance/bundle/*.json, crates/cc-embed/tests/conformance/ingest/*.json,
  crates/cc-embed/tests/conformance/lease/*.json, crates/cc-embed/tests/conformance/tool_execute/*.json and
  crates/cc-embed/tests/conformance/conversation/*.json: cc-embed contract 1 (`{name, why, op, in, out, exact,
  absent?}`); the tool_execute and conversation cases also through `Runtime.tool_execute` / `conversation_id`;
- crates/cc-embed/tests/runtime/*.json: the proxy goldens through the runtime's per-call sequence (`Runtime`, `Call`).

Plus the wrappers' fail-closed answers (`context_compiler.embedded_core`)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core, embedded_core as ec
from embedded_golden import named_request_id

ROOT = Path(__file__).resolve().parents[2]
IDENTITY_RUNTIME = ROOT / "crates" / "cc-identity" / "tests" / "conformance" / "runtime"
EMBED = ROOT / "crates" / "cc-embed" / "tests"
RUNTIME_DIR = EMBED / "runtime"


def _cases(path: Path) -> list:
    return sorted(p for p in path.glob("*.json") if p.name != "world.json")


def test_the_core_answers_the_embedded_contracts():
    assert list(_core.identity_contracts()) == [1, 2, 3, 4, 5, 6, 7]
    assert list(_core.embed_contracts()) == [1]
    assert ec.core_supports_embedded()


def test_presence_contract_shared_with_rust_and_node():
    cases = [case for name in ('presence', 'application') for case in json.loads((EMBED / 'conformance' / f'{name}.json').read_text())]
    for case in cases:
        request = dict(case['request'])
        op = request.pop('op')
        request.pop('v')
        assert ec.handle(op, **request) == case['response']


def test_presence_has_no_python_fallback_when_core_is_unavailable(monkeypatch):
    from context_compiler import agent_presence
    monkeypatch.setattr(ec, 'handle', lambda *args, **kwargs: {'ok': False, 'error': 'unknown_op'})
    with pytest.raises(RuntimeError, match='presence_core_unavailable'):
        agent_presence.decide('status', instances=[], expected_config_version=1, expected_workspace_config_version=0)


def test_the_fixtures_exist():
    assert len(_cases(IDENTITY_RUNTIME)) >= 25
    assert len(_cases(EMBED / "conformance" / "bundle")) >= 40
    assert len(_cases(EMBED / "conformance" / "ingest")) >= 20
    assert len(_cases(EMBED / "conformance" / "lease")) >= 20
    # one fixture per proxy golden (45 once e07-e25 are recorded, scripts/goldens_to_fixtures.py)
    goldens = json.loads((ROOT / "python" / "tests" / "data" / "embedded_golden" / "proxy.json").read_text(encoding="utf-8"))
    assert sorted(p.stem for p in _cases(RUNTIME_DIR)) == sorted(g["id"] for g in goldens["entries"])
    assert len(_cases(EMBED / "conformance" / "tool_execute")) >= 30
    assert len(_cases(EMBED / "conformance" / "conversation")) >= 10


# ---- identity contract 4 ----

@pytest.mark.parametrize("path", _cases(IDENTITY_RUNTIME), ids=lambda p: p.stem)
def test_runtime_signing_case_exact(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    pairs = [(case["op"], case["in"], case["out"])]
    pairs += [(a.get("op", case["op"]), a["in"], a["out"]) for a in case.get("also") or ()]
    for op, fields, out in pairs:
        req = {"v": 4, "op": op, **fields}
        assert json.loads(_core.identity_handle(json.dumps(req))) == out, case["name"]


def test_the_runtime_ops_through_the_wrapper():
    key = ec.runtime_keygen("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    assert key == {"ok": True, "kid": "rk_56475aa75463474c", "public_b64": "A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="}
    assert ec.runtime_handle("jwt_validate")["refuse"] == "unknown_op"
    assert ec.runtime_keygen("not base64")["ok"] is False


# ---- cc-embed contract 1 ----

def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    return got == want


def _embed_case(path: Path):
    case = json.loads(path.read_text(encoding="utf-8"))
    text = _core.embed_handle(json.dumps({"v": 1, "op": case["op"], **case["in"]}))
    got = json.loads(text)
    want = case["out"]
    ok = got == want if case.get("exact") is True else _contains(got, want)
    assert ok, (case["name"], got)
    lower = text.lower()
    assert not [s for s in case.get("absent") or () if s.lower() in lower], case["name"]
    wrapped = ec.handle(case["op"], **case["in"])  # the wrapper adds nothing and drops nothing
    assert wrapped == got, case["name"]


@pytest.mark.parametrize("path", _cases(EMBED / "conformance" / "bundle"), ids=lambda p: p.stem)
def test_bundle_case(path):
    _embed_case(path)


@pytest.mark.parametrize("path", _cases(EMBED / "conformance" / "ingest"), ids=lambda p: p.stem)
def test_ingest_case(path):
    _embed_case(path)


@pytest.mark.parametrize("path", _cases(EMBED / "conformance" / "lease"), ids=lambda p: p.stem)
def test_lease_case(path):
    _embed_case(path)


@pytest.mark.parametrize("path", _cases(EMBED / "conformance" / "tool_execute"), ids=lambda p: p.stem)
def test_tool_execute_case(path):
    _embed_case(path)
    case = json.loads(path.read_text(encoding="utf-8"))
    fields = case["in"]
    rt, answer = ec.runtime_from_payload(fields["payload"], CONFIG)
    if rt is None:  # the payload is not a bundle: no runtime starts
        assert case["out"] == {"ok": False, "error": "invalid_bundle"}, answer
        return
    args = {k: fields.get(k) for k in ("request_id", "now", "key", "run_id", "server")}
    if not all(isinstance(args[k], t) for k, t in (("request_id", str), ("now", float), ("key", str)))             or set(fields) - {"payload", *args} or None in (fields.get("run_id", ""), fields.get("server", "")):
        return  # a field shape the typed method cannot take (the stateless op refuses it)
    got = rt.tool_execute(args["request_id"], args["now"], args["key"], args["run_id"], args["server"])
    if case["out"]["ok"]:
        assert got == case["out"], case["name"]
    else:  # never an allow
        assert (got["ok"], got["outcome"], got["records"]) == (False, "withheld", []), case["name"]


@pytest.mark.parametrize("path", _cases(EMBED / "conformance" / "conversation"), ids=lambda p: p.stem)
def test_conversation_case(path):
    _embed_case(path)


def test_the_runtime_conversation_id_is_the_ops_under_its_vault_key():
    rt = _runtime()
    want = ec.handle("conversation_id", key=CONFIG["vault_key"], framework="langgraph", thread="t-1")["conversation"]
    assert rt.conversation_id("langgraph", "t-1") == want
    assert rt.conversation_id("langgraph", "") is None and rt.conversation_id("Lang", "t") is None
    assert rt.conversation_id("langgraph", "t" * 1025) is None


def test_a_tool_execute_the_core_cannot_answer_is_withheld():
    class Boom:
        def tool_execute(self, *a):
            raise RuntimeError("x")
    for native in (Boom(), _Fake()):
        out = ec.Runtime(native).tool_execute("r1", 1.0, "search")
        assert (out["ok"], out["outcome"], out["records"]) == (False, "withheld", [])

    class Odd:
        def __init__(self, raw):
            self.raw = raw

        def tool_execute(self, *a):
            return self.raw
    for raw in ("not json", '{"ok": true}', '{"ok": true, "outcome": "maybe", "reason": "x", "records": []}',
                '{"ok": false, "error": "invalid_request"}'):
        out = ec.Runtime(Odd(raw)).tool_execute("r1", 1.0, "search")
        assert (out["ok"], out["outcome"]) == (False, "withheld"), raw
    assert ec.Runtime(_Fake()).conversation_id("langgraph", "t") is None


# ---- the runtime, held to the proxy goldens ----

def _world() -> dict:
    return json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))


def _compact(v) -> str:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False)


def _start(world: dict, setup: dict):
    bundle = json.loads(json.dumps(world["bundle"]))
    if "guard_rules" in setup:
        bundle["body"]["guard"]["rules"] = setup["guard_rules"]
    if "budget" in setup:
        bundle["body"]["budget"] = setup["budget"]
    if "responses" in setup:  # r15 / r16: the workspace's Responses API policy
        bundle["body"]["responses"] = setup["responses"]
    c = world["config"]
    cfg = {"vault_key": c["vault_key"], "workspace_name": c["workspace_name"],
           "lexicon": (RUNTIME_DIR / c["lexicon"]).read_text(encoding="utf-8")}
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), cfg, setup.get("lease"))
    assert rt is not None, answer
    return rt


def _drive(rt, world: dict, case: dict, turn: dict, k: int) -> None:
    """An earlier turn of the case's conversation (e24) through `rt`, its answers unchecked: the runtime keeps what a
    call leaves behind between a client's turns."""
    call = rt.call(f"req-{case['id']}-t{k}", world["config"]["now"])
    body = _compact(turn["request"]).encode("utf-8")
    pre = call.pre(case["route"], case["headers"], body)
    if pre["action"] == "forward" and call.admit(pre["body"] or body)["refuse"] is None:
        call.reply(turn["provider_reply"]["status"], _compact(turn["provider_reply"]["body"]).encode("utf-8"))
    call.close()


def _replay(world: dict, case: dict) -> list:
    exp, bad = case["expect"], []
    rt = _start(world, case["setup"] or {})
    for k, turn in enumerate(case.get("earlier") or ()):
        _drive(rt, world, case, turn, k)
    call = rt.call(f"req-{case['id']}", world["config"]["now"])
    body = b"" if case["request"] is None else _compact(case["request"]).encode("utf-8")  # a GET carries no body
    period = world["period"]
    text = _compact(exp["client_reply"]).replace("<period_end>", period["end"]).replace("<period>", period["key"])
    expected_client = json.loads(text)
    pre = call.pre(case["route"], case["headers"], body)
    forwarded, refused = pre["body"] or body, pre["refuse"]
    if pre["action"] == "forward":
        admit = call.admit(forwarded)
        forwarded = admit["body"] or forwarded
        refused = admit["refuse"]
    if refused is not None:
        if exp["forwarded_body"] is not None:
            bad.append("refused, the proxy forwarded")
        client = {"status": refused["status"], "body": named_request_id(refused["body"])}
        got = {"status": refused["status"], "component": refused["component"], "code": refused["code"]}
        if got != exp["refused"]:
            bad.append(f"refused {got} != {exp['refused']}")
    else:
        if (json.loads(forwarded) if forwarded else "") != exp["forwarded_body"]:  # a GET forwards no body ("")
            bad.append("forwarded body differs")
        if exp["refused"] is not None:
            bad.append("forwarded, the proxy refused")
        p = case["provider_reply"]
        if p["status"] == 200 and isinstance(p["body"], list):
            frames = []
            for f in p["body"]:
                data = f["data"] if isinstance(f["data"], str) else _compact(f["data"])
                out = call.event(data, f.get("event"))
                assert out["ok"], out
                frames += out["frames"]
            out = call.finish()
            assert out["ok"], out
            frames += out["frames"]

            def one(fr):
                try:
                    d = json.loads(fr["data"])
                except ValueError:
                    d = fr["data"]
                return {"event": fr["event"], "data": d}
            client = {"status": 200, "body": [one(f) for f in frames]}
        else:
            raw = _compact(p["body"]).encode("utf-8")
            r = call.reply(p["status"], raw)
            assert r["ok"] and r["refuse"] is None, (case["id"], r)
            client = {"status": p["status"], "body": json.loads(r["body"] or raw)}
    if client != expected_client:
        bad.append(f"client reply {client} != {expected_client}")
    closed = call.close()
    assert closed["ok"], closed
    steps = [[s["component"], s["action"]] for s in closed["steps"]]
    if steps != exp["steps"]:
        bad.append(f"steps {steps} != {exp['steps']}")
    if closed["decision_summary"] != exp["decision_summary"]:
        bad.append("decision summary differs")
    return [f"{case['id']}: {b}" for b in bad]


@pytest.mark.parametrize("path", _cases(RUNTIME_DIR), ids=lambda p: p.stem)
def test_golden_through_the_runtime(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    assert _replay(_world(), case) == []


# ---- the signed path and the runtime's own misuse ----

def _signed_bundle() -> dict:
    return json.loads((EMBED / "conformance" / "bundle" / "39-open-valid.json").read_text(encoding="utf-8"))


CONFIG = {"vault_key": "7" * 64}


def test_a_signed_bundle_opens_a_runtime():
    case = _signed_bundle()
    f = case["in"]
    rt, answer = ec.open_runtime(f["token"], f["keys"], f["iss"], f["aud"], CONFIG, now_server=f["now_server"])
    assert answer == {"ok": True, "ttl_s": case["out"]["ttl_s"]}, answer
    assert rt.ttl_s == case["out"]["ttl_s"]
    facts = rt.facts()
    assert facts["workspace"] == case["out"]["facts"]["workspace"]
    assert rt.lease_status(f["now_server"]) == {"ok": True, "verdict": None}


def test_a_token_that_does_not_verify_starts_nothing():
    f = _signed_bundle()["in"]
    rt, answer = ec.open_runtime(f["token"], f["keys"], f["iss"], ["tok_someone_else"], CONFIG, now_server=f["now_server"])
    assert rt is None and answer["ok"] is False and answer["refuse"] == "wrong_audience"
    rt, answer = ec.open_runtime(f["token"][:-4] + "AAAA", f["keys"], f["iss"], f["aud"], CONFIG, now_server=f["now_server"])
    assert rt is None and answer["ok"] is False and answer["refuse"] == "invalid_bundle"
    rt, answer = ec.open_runtime(f["token"], f["keys"], f["iss"], f["aud"], CONFIG, now_server=f["now_server"] + 10_000)
    assert rt is None and answer["refuse"] == "bundle_expired"
    rt, answer = ec.open_runtime(f["token"], [], f["iss"], f["aud"], CONFIG)
    assert rt is None and answer["ok"] is False
    rt, answer = ec.open_runtime(f["token"], f["keys"], f["iss"], f["aud"], {"vault_key": "zz"}, now_server=f["now_server"])
    assert rt is None and answer["error"] == "invalid_key"
    rt, answer = ec.open_runtime(f["token"], f["keys"], f["iss"], f["aud"], CONFIG, lease={"workspace": "ws_other"},
                                 now_server=f["now_server"])
    assert rt is None and answer["error"] == "invalid_lease"


def test_a_payload_that_does_not_parse_starts_nothing():
    for payload in ("{}", "not json", json.dumps({"v": 9})):
        rt, answer = ec.runtime_from_payload(payload, CONFIG)
        assert rt is None and answer["ok"] is False, payload
    assert ec.runtime_from_payload(json.dumps({"v": 9}), CONFIG)[1]["error"] == "unsupported_contract"


def _runtime():
    return _start(_world(), {})


def test_a_bad_request_id_refuses_every_method():
    call = _runtime().call("not an id!", 1793000000.0)
    out = call.pre("/v1/messages", [], b"{}")
    assert out["action"] == "refuse" and out["code"] == "invalid_request" and out["ok"] is False
    assert call.admit(b"{}")["action"] == "refuse"
    assert call.reply(200, b"{}")["ok"] is False and call.reply(200, b"{}")["refuse"]["status"] >= 400
    assert call.event("{}") == {"ok": False, "error": "invalid_request", "frames": []}
    assert call.close()["records"] == []


def test_calls_out_of_order_and_odd_inputs_never_forward():
    call = _runtime().call("req-1", 1793000000.0)
    assert call.admit(b"{}")["action"] == "refuse"  # admit before pre
    call = _runtime().call("req-2", 1793000000.0)
    assert call.pre("/v1/messages", {"x": "y"}, 5)["action"] == "refuse"  # a body that is not bytes
    assert call.pre(5, {}, b"{}")["action"] == "refuse"
    assert call.usage({"a": object()}, 1.0)["ok"] is False
    assert call.reply("200", b"{}")["ok"] is False


# ---- the wrappers fail closed ----

class _Fake:
    """A core stand-in; each attribute is set per test."""


def test_an_old_core_refuses_everything(monkeypatch):
    monkeypatch.setattr(ec, "_SUPPORTED", False)
    assert ec.handle("lease_size")["refuse"] == ec.UNSUPPORTED_CORE and ec.handle("lease_size")["ok"] is False
    assert ec.runtime_verify()["refuse"] == ec.UNSUPPORTED_CORE
    rt, answer = ec.open_runtime("t", [], "i", [], CONFIG)
    assert rt is None and answer["refuse"] == ec.UNSUPPORTED_CORE
    assert ec.runtime_from_payload("{}", CONFIG)[0] is None


def test_unknown_ops_are_refused_without_a_call(monkeypatch):
    fake = _Fake()
    fake.embed_handle = lambda r: pytest.fail("sent")
    fake.identity_handle = lambda r: pytest.fail("sent")
    monkeypatch.setattr(ec, "_core", fake)
    assert ec.handle("jwt_validate")["refuse"] == "unknown_op"
    assert ec.runtime_handle("gateway_inbound")["refuse"] == "unknown_op"


def test_a_throwing_or_odd_binding_is_a_refusal(monkeypatch):
    fake = _Fake()

    def boom(_):
        raise RuntimeError("x")
    fake.embed_handle = boom
    fake.identity_handle = lambda r: "[1]"
    monkeypatch.setattr(ec, "_core", fake)
    out = ec.handle("lease_size")
    assert (out["ok"], out["refuse"]) == (False, "engine_error")
    assert ec.runtime_keygen("x")["refuse"] == "unreadable_answer"
    fake.identity_handle = lambda r: "not json"
    assert ec.runtime_keygen("x")["refuse"] == "invalid_request"


def test_the_versions_are_the_wrappers_not_the_callers(monkeypatch):
    seen = []
    fake = _Fake()
    fake.embed_handle = lambda r: (seen.append(json.loads(r)), '{"ok":true}')[1]
    fake.identity_handle = fake.embed_handle
    monkeypatch.setattr(ec, "_core", fake)
    ec.handle("lease_size", v=99, op="x", a=1)
    ec.runtime_verify(v=99, op="x")
    assert [(s["v"], s["op"]) for s in seen] == [(1, "lease_size"), (4, "runtime_verify")]


class _Native:
    """A native call whose methods answer or throw as set."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def _do(self, name):
        self.calls.append(name)
        a = self.answers[name]
        if isinstance(a, Exception):
            raise a
        return a

    def pre(self, *args): return self._do("pre")
    def admit(self, *args): return self._do("admit")
    def reply(self, *args): return self._do("reply")
    def event(self, *args): return self._do("event")
    def finish(self): return self._do("finish")
    def usage(self, *args): return self._do("usage")
    def close(self): return self._do("close")


def test_a_throwing_call_is_a_refusal_and_poisoned():
    native = _Native(pre=RuntimeError("x"), admit=('{"ok":true,"action":"forward","refuse":null}', None), close="{}")
    call = ec.Call(native)
    out = call.pre("/v1/messages", [], b"{}")
    assert (out["action"], out["code"], out["ok"]) == ("refuse", "engine_error", False)
    assert call.admit(b"{}")["action"] == "refuse"  # poisoned: not even asked
    assert native.calls == ["pre"]
    assert call.event("x") == {"ok": False, "error": "engine_error", "frames": []}
    assert call.close()["records"] == []


def test_an_unreadable_answer_never_forwards():
    for meta in ("not json", "[1]", '{"ok":true}', '{"action":"forward"}', "null"):
        call = ec.Call(_Native(pre=(meta, None), reply=(meta, None), event=meta))
        assert call.pre("/v1/messages", [], b"{}")["action"] == "refuse", meta
        r = call.reply(200, b"{}")
        assert r["ok"] is False and r["refuse"] and r["body"] is None, meta
        assert call.event("x")["frames"] == [], meta


def test_a_refusal_the_core_gives_passes_through():
    meta = json.dumps({"ok": True, "action": "refuse", "refuse": {"status": 403, "code": "tool_not_permitted",
                                                                  "component": "tool_filter", "body": {}, "headers": []},
                       "wait_ms": 0, "steps": []})
    out = ec.Call(_Native(pre=(meta, None))).pre("/v1/messages", {}, b"{}")
    assert (out["ok"], out["action"], out["refuse"]["code"], out["body"]) == (True, "refuse", "tool_not_permitted", None)
    meta = json.dumps({"ok": True, "action": "forward", "refuse": None, "wait_ms": 0, "steps": []})
    out = ec.Call(_Native(pre=(meta, b"{}"))).pre("/v1/messages", {}, b"{}")
    assert (out["action"], out["body"]) == ("forward", b"{}")
