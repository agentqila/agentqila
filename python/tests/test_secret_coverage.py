"""Request secret guard and PII coverage for every text slot (C3 R3 wider context types, Task 2; plan
docs/superpowers/plans/2026-10-23-c3-r3-context-types.md, CT5-CT8): both families (Anthropic Messages, OpenAI Chat
Completions), both placements (the proxy, proxy/cc_proxy.py, and embedded Python on the cc-embed runtime).

The leak corpus (`_leak_corpus.COVERAGE_CASES`): every CT6 / CT7 place x {secret, PII, both, neither} x {block,
warn}. In block mode no secret reaches the provider, in either placement; warn mode forwards it and records
`warned`; PII is redacted one way (no vault); a "neither" case forwards its slot (OpenAI: the whole body) byte for
byte. The two placements forward the same slot text. Then: fail closed (a guard error writes the marker, a stale
_core is refused 503 `secret_guard_unavailable` in block mode and logged once), nothing secret in the trace or the
log, and the CT8 stub-fold case (a secret in a region a later fold drops is blocked before the fold)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

import _leak_corpus as lc
from context_compiler import ContextInterceptor, _core
from context_compiler import embedded_core as ec
from context_compiler.metrics.memory import InMemorySink
from test_proxy_guard import _Up, _post, _settled, _steps, _wait, live, proxy  # noqa: F401

MARKER = "[BLOCKED by guardrail 'secrets/detected']"
RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
OAI_REPLY = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
             "choices": [{"index": 0, "message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}}
CASES = lc.COVERAGE_CASES
IDS = [c["id"] for c in CASES]


def expected_slot(case) -> str:
    """What the provider gets in the case's slot (no vault, one-way PII redaction, as both placements are set)."""
    kind, mode = case["kind"], case["mode"]
    if kind in ("secret", "both") and mode == "block":
        return MARKER
    return {"secret": case["text"], "neither": case["text"], "pii": "mail [EMAIL_1] today",
            "both": f"mail [EMAIL_1] with {lc.AWS}"}[kind]


def expected_guard(case) -> str:
    if case["kind"] in ("secret", "both"):
        return "blocked" if case["mode"] == "block" else "warned"
    return "passed"


def _compact(v) -> bytes:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False).encode()


# ---- the corpus itself ----

def test_the_corpus_covers_every_place_kind_and_mode():
    assert len(CASES) >= 40 and len(set(IDS)) == len(IDS)
    places = {c["place"] for c in CASES}
    assert len(places) == len(lc.PLACES) == 26
    for place in places:
        assert {(c["kind"], c["mode"]) for c in CASES if c["place"] == place} == {
            (k, m) for k in ("secret", "pii", "both", "neither") for m in ("block", "warn")}
    for c in CASES:  # each case's text sits in the slot it names
        assert lc.slot_text(c["body"], c["at"]) == c["text"], c["id"]


def test_every_corpus_place_is_a_cc_shape_slot():
    for name, family, at, build in lc.PLACES:
        body = build("probe text")
        fam = "openai_chat" if family == "openai" else "anthropic"
        slots = json.loads(_core.shape_slots(fam, json.dumps(body)))
        assert any(s["text"] == "probe text" for s in slots), name
        if family == "anthropic":  # CT7 places are scan-only, never compressed
            assert any(s["text"] == "probe text" for s in json.loads(_core.shape_scan_only_slots(fam, json.dumps(body)))), name


# ---- the proxy ----

@pytest.fixture
def proxy_run(live, monkeypatch):
    proxy, addr, sink, pg, push = live

    # the guard is under test, not compression: at O0 a clean slot's bytes are the client's (OpenAI chat slots are
    # compressed since C3 R3 Task 7, and the compiler adds a newline to a user string at O1+)
    monkeypatch.setattr(proxy.cc, "level", "O0")

    def run(case):
        mode = case["mode"]
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
        if case["family"] == "openai":
            _Up.replies.append(OAI_REPLY)
        n = len(_Up.bodies)
        sent = json.dumps(case["body"]).encode()  # the bytes _post sends
        before = len(proxy._test_handled)
        status, _ = _post(addr, case["body"], path=case["path"])
        assert status == 200, (case["id"], status)
        assert _settled(proxy, before + 1)
        assert len(_Up.bodies) == n + 1, case["id"]
        return sent, _Up.bodies[-1], _steps(sink, "secret_guard")[-1]
    return run


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_proxy_scans_every_slot(proxy_run, case):
    sent, fwd, step = proxy_run(case)
    assert lc.slot_text(json.loads(fwd), case["at"]) == expected_slot(case), case["id"]
    if case["mode"] == "block":
        assert lc.AWS.encode() not in fwd, "a secret reached the provider"
    if case["kind"] in ("pii", "both"):
        assert lc.EMAIL.encode() not in fwd
    if case["kind"] == "neither" and case["family"] == "openai":
        assert fwd == sent, "a clean OpenAI body is forwarded byte for byte"
    assert step is not None and step["action"] == expected_guard(case), (case["id"], step and step["action"])
    assert lc.AWS not in json.dumps(step) and lc.EMAIL not in json.dumps(step)


def test_an_unchanged_arguments_string_keeps_its_bytes_when_another_slot_is_blocked(proxy_run):
    args = '{"b": 1,  "a": "x", "n": 1.50}'
    body = lc._oai({"role": "user", "content": f"key {lc.AWS}"},
                   {"role": "assistant", "content": None, "tool_calls": [
                       {"id": "c1", "type": "function", "function": {"name": "f", "arguments": args}}]},
                   {"role": "tool", "tool_call_id": "c1", "content": "ok"})
    case = {"id": "args", "family": "openai", "mode": "block", "path": lc.OAI_PATH, "body": body}
    _, fwd, step = proxy_run(case)
    out = json.loads(fwd)
    assert out["messages"][0]["content"] == MARKER and out["messages"][1]["tool_calls"][0]["function"]["arguments"] == args
    assert step["action"] == "blocked"


def test_a_secret_inside_arguments_is_replaced_in_that_value_only(proxy_run):
    args = json.dumps({"z": "first", "cmd": f"echo {lc.AWS}", "n": 2})
    body = lc._oai({"role": "user", "content": "hi"},
                   {"role": "assistant", "content": None, "tool_calls": [
                       {"id": "c1", "type": "function", "function": {"name": "f", "arguments": args}}]},
                   {"role": "tool", "tool_call_id": "c1", "content": "ok"})
    _, fwd, _ = proxy_run({"id": "args2", "family": "openai", "mode": "block", "path": lc.OAI_PATH, "body": body})
    a = json.loads(fwd)["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert a == json.dumps({"z": "first", "cmd": MARKER, "n": 2}, separators=(",", ":"))  # key order kept


# ---- embedded Python (the cc-embed runtime through the Python binding) ----

def _runtime(mode: str):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["vault"]["enabled"] = False
    bundle["body"]["provider"]["redact_pii"] = True
    bundle["body"]["provider"]["on_secrets"] = mode
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    return rt, world["config"]["now"]


@pytest.fixture(scope="module")
def runtimes():
    return {m: _runtime(m) for m in ("block", "warn")}


def embedded_pre(runtimes, case, fold=None):
    rt, now = runtimes[case["mode"]]
    call = rt.call("req-cov", now)
    sent = _compact(case["body"])
    pre = call.pre(case["path"], {}, sent)
    assert pre["action"] == "forward", (case["id"], pre["refuse"])
    out = pre["body"] or sent
    if fold is not None:  # the host's compression, after pre
        out = _compact(fold(json.loads(out)))
    admit = call.admit(out)
    assert admit["action"] == "forward", (case["id"], admit["refuse"])
    fwd = admit["body"] or out
    steps = {(s["component"] if isinstance(s, dict) else s[0]): (s["action"] if isinstance(s, dict) else s[1])
             for s in call.close()["steps"]}
    return sent, pre["body"], fwd, steps


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_embedded_python_scans_every_slot(runtimes, case):
    sent, changed, fwd, steps = embedded_pre(runtimes, case)
    assert lc.slot_text(json.loads(fwd), case["at"]) == expected_slot(case), case["id"]
    if case["mode"] == "block":
        assert lc.AWS.encode() not in fwd, "a secret reached the provider"
    if case["kind"] in ("pii", "both"):
        assert lc.EMAIL.encode() not in fwd
    if case["kind"] == "neither":
        assert changed is None and fwd == sent, "a clean body is forwarded byte for byte"
    assert steps.get("secret_guard") == expected_guard(case), (case["id"], steps)


@pytest.mark.parametrize("case", [c for c in CASES if c["mode"] == "block"], ids=[c["id"] for c in CASES if c["mode"] == "block"])
def test_both_placements_forward_the_same_slot_text(proxy_run, runtimes, case):
    _, fwd_proxy, _ = proxy_run(case)
    _, _, fwd_embedded, _ = embedded_pre(runtimes, case)
    assert lc.slot_text(json.loads(fwd_proxy), case["at"]) == lc.slot_text(json.loads(fwd_embedded), case["at"])


def _stub_fold(v):
    """A fold as a code or diff pass does it: a string of more than two lines keeps its first and last line."""
    if isinstance(v, str) and v.count("\n") >= 2:
        lines = v.split("\n")
        return f"{lines[0]}\n[cc: {len(lines) - 2} lines folded]\n{lines[-1]}"
    if isinstance(v, list):
        return [_stub_fold(x) for x in v]
    if isinstance(v, dict):
        return {k: _stub_fold(x) for k, x in v.items()}
    return v


@pytest.mark.parametrize("name,family,at,build", lc.PLACES, ids=[p[0] for p in lc.PLACES])
def test_ct8_a_secret_in_a_region_a_later_fold_drops_is_blocked(runtimes, name, family, at, build):
    """CT8, against a stub fold (re-run with the real code and diff folds in Task 11): the guard reads each slot
    before the host's compression, so the secret in the folded-away middle still blocks the slot."""
    text = f"def main():\n    a = 1\n    key = '{lc.AWS}'\n    b = 2\n    return a + b"
    assert lc.AWS not in _stub_fold(text)  # the fold alone would hide it
    case = {"id": name, "mode": "block", "path": lc.OAI_PATH if family == "openai" else lc.ANT_PATH,
            "body": build(text)}
    _, _, fwd, steps = embedded_pre(runtimes, case, fold=_stub_fold)
    assert lc.AWS.encode() not in fwd and steps.get("secret_guard") == "blocked", name
    assert MARKER in fwd.decode("utf-8") or "BLOCKED by guardrail" in fwd.decode("utf-8"), name


# ---- fail closed ----

def _cc():
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False, guardrails=True,
                              redact_pii=True, on_secrets="block", agent_id="t", context_window=0,
                              metrics_sink=InMemorySink())


def test_scan_value_guards_redacts_and_keeps_clean_text():
    cc = _cc()
    steps = []
    assert cc.scan_value("all good here", source="system", steps=steps) == "all good here"
    assert cc.scan_value(f"key {lc.AWS}", source="tool", steps=steps) == MARKER
    assert cc.scan_value(f"key {lc.AWS}", source="tool", on_secrets="warn", steps=steps) == f"key {lc.AWS}"
    assert cc.scan_value(f"mail {lc.EMAIL}", source="llm_call", steps=steps) == "mail [EMAIL_1]"
    assert cc.scan_value(f"mail {lc.EMAIL}", source="llm_call", redact_pii=False) == f"mail {lc.EMAIL}"
    assert cc.scan_value("") == ""
    assert [r.scan_only for r in steps] == [True] * 4
    from context_compiler.trace_content import item_outcomes
    assert [item_outcomes(r)["secret_guard"][0] for r in steps] == ["passed", "blocked", "warned", "passed"]
    assert set(item_outcomes(steps[0])) == {"secret_guard", "pii_vault"}  # no compression rows for a scanned slot
    assert lc.AWS not in repr(steps) and lc.EMAIL not in repr(steps)


def test_a_guard_error_writes_the_marker(monkeypatch):
    class PanicException(BaseException):
        pass

    def boom(*a, **k):
        raise PanicException("detect")
    monkeypatch.setattr(_core, "secret_guard_detect", boom)
    cc = _cc()
    assert cc.scan_value("clean text, but unscanned", source="tool") == MARKER  # fail strict: an unscanned text
    assert cc.scan_value("unscanned", source="tool", on_secrets="warn") == "unscanned"  # the relaxation stands
    monkeypatch.delattr(_core, "secret_guard_detect")
    assert cc.scan_value("stale core", source="tool") == MARKER


@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_a_stale_core_is_refused_503_in_block_mode_and_logged_once(live, monkeypatch, caplog, family):
    proxy, addr, sink, pg, push = live
    monkeypatch.delattr(proxy._core, "shape_scan_only_slots")
    monkeypatch.setattr(proxy, "_scan_only_logged", False)
    # block mode (Claude Code's own provider policy warns on secrets instead)
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))
    case = next(c for c in CASES if c["family"] == family and c["kind"] == "neither" and c["mode"] == "block")
    n = len(_Up.bodies)
    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            status, raw = _post(addr, case["body"], path=case["path"])
            assert status == 503 and b"secret_guard_unavailable" in raw
    assert len(_Up.bodies) == n, "nothing is forwarded unscanned"
    assert sum("secret_guard_unavailable" in r.getMessage() for r in caplog.records) == 1
    # warn mode: forwarded (the policy forwards secrets anyway), with an error step
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "warn"))
    if family == "openai":
        _Up.replies.append(OAI_REPLY)
    status, _ = _post(addr, case["body"], path=case["path"])
    assert status == 200 and len(_Up.bodies) == n + 1
    assert _settled(proxy, len(proxy._test_handled))
    assert _steps(sink, "secret_guard")[-1]["action"] == "error"


def test_nothing_secret_reaches_the_trace_or_the_log(proxy_run, caplog):
    with caplog.at_level(logging.DEBUG):
        for case in CASES:
            if case["kind"] != "neither":
                proxy_run(case)
    for bad in (lc.AWS, lc.EMAIL):
        assert bad not in caplog.text


# ---- fix round 1 ----

RAISE_POINTS = {
    "before the loop": "_prefetch_items",  # nothing guarded yet
    "after the loop": "_vault_tokenize_rest",  # the loop's places guarded, the scan-only ones not
    "in the scan-only pass": "_scan_only",  # a failure other than SecretGuardUnavailable
}
ANT_SECRET = [c for c in CASES if c["family"] == "anthropic" and c["kind"] in ("secret", "both") and c["mode"] == "block"]


@pytest.mark.parametrize("where", list(RAISE_POINTS))
@pytest.mark.parametrize("case", ANT_SECRET, ids=[c["id"] for c in ANT_SECRET])
def test_a_failing_compression_loop_still_guards_every_slot(proxy_run, live, monkeypatch, case, where):
    """I-1: the loop (or the scan after it) raises: the original body is parsed again and every slot guarded."""
    proxy = live[0]

    def boom(*a, **k):
        raise RuntimeError("forced failure")
    monkeypatch.setattr(proxy, RAISE_POINTS[where], boom)
    _, fwd, step = proxy_run(case)
    assert lc.AWS.encode() not in fwd, "a secret reached the provider"
    assert lc.slot_text(json.loads(fwd), case["at"]) == MARKER
    assert step["action"] == "blocked"


def test_a_failing_loop_without_a_working_guard_is_refused_503(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))

    def boom(*a, **k):
        raise RuntimeError("forced failure")
    monkeypatch.setattr(proxy, "_prefetch_items", boom)
    monkeypatch.delattr(proxy._core, "shape_guard_pieces")
    n = len(_Up.bodies)
    case = ANT_SECRET[0]
    status, raw = _post(addr, case["body"], path=case["path"])
    assert status == 503 and b"secret_guard_unavailable" in raw and len(_Up.bodies) == n


def test_an_unparsed_body_with_a_secret_is_refused_and_a_clean_one_forwarded(live, monkeypatch):
    import http.client
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))

    def raw_post(payload: bytes):
        c = http.client.HTTPConnection(*addr, timeout=30)
        c.request("POST", "/v1/messages", body=payload, headers={"Content-Type": "application/json",
                                                                 "anthropic-version": "2023-06-01"})
        r = c.getresponse()
        return r.status, r.read()
    n = len(_Up.bodies)
    status, raw = raw_post(f'{{"messages": [{{"role": "user", "content": "key {lc.AWS}"'.encode())
    assert status == 503 and len(_Up.bodies) == n, "an unparsed body with a secret is never forwarded"
    clean = b'{"messages": [{"role": "user", "content": "all good"'
    status, _ = raw_post(clean)
    assert len(_Up.bodies) == n + 1 and _Up.bodies[-1] == clean


def test_withheld_arguments_carry_the_rust_marker(proxy_run, live, monkeypatch):
    """M-4: arguments the guard cannot rewrite are withheld with cc_safety's own marker."""
    proxy = live[0]
    assert proxy._withheld_marker() == _core.secret_guard_fail_strict(1, None)["marker"] == MARKER

    def boom(*a, **k):
        raise RuntimeError("forced failure")
    monkeypatch.setattr(proxy._core, "shape_set_slots", boom)
    case = next(c for c in CASES if c["place"] == "openai tool_calls arguments" and c["kind"] == "secret"
                and c["mode"] == "block")
    _, fwd, _ = proxy_run(case)
    assert json.loads(fwd)["messages"][1]["tool_calls"][0]["function"]["arguments"] == MARKER
    assert lc.AWS.encode() not in fwd


def _real_fold(v):
    """The host's compression with the real Rust folds: each string goes through `process` as a tool output."""
    if isinstance(v, str):
        return _core.process(v, "tool", "Bash", budgets=json.dumps({"tool": {"*": 200}}))["output"]
    if isinstance(v, list):
        return [_real_fold(x) for x in v]
    if isinstance(v, dict):
        return {k: _real_fold(x) for k, x in v.items()}
    return v


def _ct8_diff() -> str:
    ctx = [f" unchanged line {i} of the module" for i in range(300)]
    ctx[150] = f" key = '{lc.AWS}'"
    tail = [f" trailing line {i}" for i in range(300)]
    return "\n".join(["diff --git a/src/app.py b/src/app.py", "index 1a2b3c4..5d6e7f8 100644", "--- a/src/app.py",
                      "+++ b/src/app.py", "@@ -1,601 +1,601 @@", *ctx, "-old = 1", "+new = 2", *tail]) + "\n"


def test_ct8_real_fold_drops_the_secret_but_the_count_and_the_guard_see_it():
    text = _ct8_diff()
    res = _core.process(text, "tool", "Bash", budgets=json.dumps({"tool": {"*": 200}}))
    assert lc.AWS not in res["output"], "the real diff fold must drop the context line"
    assert "unchanged lines folded" in res["output"] and "-old = 1" in res["output"]
    assert res["secrets_count"] >= 1


@pytest.mark.parametrize("name,family,at,build", lc.PLACES, ids=[p[0] for p in lc.PLACES])
def test_ct8_fold_real_diff_fold_secret_is_blocked_before_it(runtimes, name, family, at, build):
    text = _ct8_diff()
    case = {"id": name, "mode": "block", "path": lc.OAI_PATH if family == "openai" else lc.ANT_PATH,
            "body": build(text)}
    _, _, fwd, steps = embedded_pre(runtimes, case, fold=_real_fold)
    assert lc.AWS.encode() not in fwd and steps.get("secret_guard") == "blocked", name


# ---- C3 R4 Task 3: Responses (RM2), the proxy and embedded Python ----

RESP_REPLY = {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o",
              "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": "Done.", "annotations": []}]}],
              "usage": {"input_tokens": 9, "output_tokens": 2, "total_tokens": 11}}
RCASES = lc.RESPONSES_CASES
RIDS = [c["id"] for c in RCASES]


def test_the_responses_corpus_covers_every_place_kind_and_mode():
    assert len(RCASES) >= 60 and len(set(RIDS)) == len(RIDS)  # RM2: at least 60 cases
    for place in {c["place"] for c in RCASES}:
        assert {(c["kind"], c["mode"]) for c in RCASES if c["place"] == place} == {
            (k, m) for k in ("secret", "pii", "both", "neither") for m in ("block", "warn")}
    for c in RCASES:  # each case's text sits in the slot it names
        assert lc.slot_text(c["body"], c["at"]) == c["text"], c["id"]


def test_every_responses_place_is_a_cc_shape_slot():
    for name, at, build in lc.RESPONSES_PLACES:
        body = build("probe text")
        assert json.loads(_core.shape_try_slots("openai_responses", json.dumps(body)))["ok"], name
        slots = json.loads(_core.shape_slots("openai_responses", json.dumps(body)))
        assert any(s["text"] == "probe text" for s in slots), name


@pytest.fixture
def responses_run(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy.cc, "level", "O0")

    def run(case):
        mode = case["mode"]
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
        _Up.replies.append(RESP_REPLY)
        n = len(_Up.bodies)
        sent = json.dumps(case["body"]).encode()
        before = len(proxy._test_handled)
        status, _ = _post(addr, case["body"], path=case["path"])
        assert status == 200, (case["id"], status)
        assert _settled(proxy, before + 1)
        assert len(_Up.bodies) == n + 1, case["id"]
        return sent, _Up.bodies[-1], _steps(sink, "secret_guard")[-1]
    return run


@pytest.mark.parametrize("case", RCASES, ids=RIDS)
def test_the_proxy_scans_every_responses_slot(responses_run, case):
    sent, fwd, step = responses_run(case)
    assert lc.slot_text(json.loads(fwd), case["at"]) == expected_slot(case), case["id"]
    if case["mode"] == "block":
        assert lc.AWS.encode() not in fwd, "a secret reached the provider"
    if case["kind"] in ("pii", "both"):
        assert lc.EMAIL.encode() not in fwd
    if case["kind"] == "neither" or (case["kind"] == "secret" and case["mode"] == "warn"):
        assert fwd == sent, "a body in which no slot changed is forwarded byte for byte"
    assert step is not None and step["action"] == expected_guard(case), (case["id"], step and step["action"])
    assert lc.AWS not in json.dumps(step) and lc.EMAIL not in json.dumps(step)


@pytest.mark.parametrize("case", RCASES, ids=RIDS)
def test_embedded_python_scans_every_responses_slot(runtimes, case):
    sent, changed, fwd, steps = embedded_pre(runtimes, case)
    assert lc.slot_text(json.loads(fwd), case["at"]) == expected_slot(case), case["id"]
    if case["mode"] == "block":
        assert lc.AWS.encode() not in fwd, "a secret reached the provider"
    if case["kind"] in ("pii", "both"):
        assert lc.EMAIL.encode() not in fwd
    if case["kind"] == "neither" or (case["kind"] == "secret" and case["mode"] == "warn"):
        assert changed is None and fwd == sent, "a body in which no slot changed is forwarded byte for byte"
    assert steps.get("secret_guard") == expected_guard(case), (case["id"], steps)


@pytest.mark.parametrize("case", [c for c in RCASES if c["mode"] == "block"],
                         ids=[c["id"] for c in RCASES if c["mode"] == "block"])
def test_both_placements_forward_the_same_responses_slot_text(responses_run, runtimes, case):
    _, fwd_proxy, _ = responses_run(case)
    _, _, fwd_embedded, _ = embedded_pre(runtimes, case)
    assert lc.slot_text(json.loads(fwd_proxy), case["at"]) == lc.slot_text(json.loads(fwd_embedded), case["at"])


def test_a_responses_arguments_string_keeps_its_bytes_when_another_slot_is_blocked(responses_run):
    args = '{"b": 1,  "a": "x", "n": 1.50}'
    body = lc._resp([{"role": "user", "content": f"key {lc.AWS}"},
                     {"type": "function_call", "call_id": "c1", "name": "f", "arguments": args},
                     {"type": "function_call_output", "call_id": "c1", "output": "ok"}])
    case = {"id": "resp-args", "mode": "block", "path": lc.RESP_PATH, "body": body}
    _, fwd, step = responses_run(case)
    out = json.loads(fwd)
    assert out["input"][0]["content"] == MARKER and out["input"][1]["arguments"] == args
    assert step["action"] == "blocked"


# ---- RA7: unknown types, RA1: other subpaths ----

UNKNOWN = [
    ("item", lc._resp([{"role": "user", "content": "hi"}, {"type": "quantum_call", "text": f"key {lc.AWS}"}]), "quantum_call"),
    ("part", lc._resp([{"role": "user", "content": [{"type": "input_hologram", "text": f"key {lc.AWS}"}]}]), "input_hologram"),
    ("tool output part", lc._resp([{"type": "function_call_output", "call_id": "c",
                                    "output": [{"type": "input_x", "text": f"key {lc.AWS}"}]}]), "input_x"),
    ("odd name", lc._resp([{"type": "Bad Name!", "text": "x"}]), "other"),
]


@pytest.mark.parametrize("mode", ["block", "warn"])
@pytest.mark.parametrize("path", [lc.RESP_PATH, lc.RESP_PATH + "/input_tokens"])
@pytest.mark.parametrize("name,body,kind", UNKNOWN, ids=[u[0] for u in UNKNOWN])
def test_the_proxy_refuses_an_unknown_item_or_part_type_before_forwarding(live, monkeypatch, name, body, kind, path, mode):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
    n, handled, before = len(_Up.bodies), len(proxy._test_handled), len(sink.rows)
    status, raw = _post(addr, body, path=path)
    assert status == 400 and len(_Up.bodies) == n, "never forwarded"
    err = json.loads(raw)["error"]
    assert err["code"] == "responses_item_unsupported" and err["type"] == "invalid_request_error"
    assert lc.AWS.encode() not in raw
    assert _settled(proxy, handled + 1)
    assert _wait(lambda: any(r["component"] == "secret_guard" for r in sink.rows[before:]))
    step = [r for r in sink.rows[before:] if r["component"] == "secret_guard"][-1]
    detail = json.loads(step["detail"]) if isinstance(step["detail"], str) else step["detail"]
    assert step["action"] == "blocked" and detail["type"] == kind, step
    assert detail["reason"] == "responses_item_unsupported"


@pytest.mark.parametrize("mode", ["block", "warn"])
@pytest.mark.parametrize("name,body,kind", UNKNOWN, ids=[u[0] for u in UNKNOWN])
def test_embedded_python_refuses_an_unknown_item_or_part_type(runtimes, name, body, kind, mode):
    rt, now = runtimes[mode]
    for path in (lc.RESP_PATH, lc.RESP_PATH + "/input_tokens"):
        pre = rt.call("req-unk", now).pre(path, {}, _compact(body))
        assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400, (name, path)
        assert pre["refuse"]["code"] == "responses_item_unsupported"
        assert pre["body"] is None
        assert kind in pre["refuse"]["body"]["error"]["message"]
        assert lc.AWS not in json.dumps(pre["refuse"])


@pytest.mark.parametrize("sub", ["compact/x", "resp_1/cancel_all", "a/b/c"])
def test_the_proxy_refuses_compact_subpaths_and_other_subpaths(live, sub):
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    status, raw = _post(addr, lc._resp("hi"), path=f"/v1/responses/{sub}")
    assert status == 400 and len(_Up.bodies) == n
    assert json.loads(raw)["error"]["code"] == "responses_path_unsupported"


@pytest.mark.parametrize("path", ["/v1/responses/compact", "/v1/%72esponses/compact"])
def test_native_compaction_is_governed_not_refused_and_never_sends_a_secret(live, path):
    """`POST /v1/responses/compact` is a governed route since native compaction (cfcb7571, cc-shape Route::Compact):
    its history goes through the request guard, so a secret in it never reaches the provider (it used to be refused)."""
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    status, raw = _send(addr, "POST", path, lc._resp(f"key {lc.AWS}"))
    assert lc.AWS.encode() not in b"".join(_Up.bodies[n:]), path
    assert lc.AWS.encode() not in raw, path
    assert status != 400 or json.loads(raw)["error"]["code"] != "responses_path_unsupported", path


@pytest.mark.parametrize("redact", [True, False])
@pytest.mark.parametrize("path", [lc.RESP_PATH, lc.RESP_PATH + "/input_tokens"])
def test_embedded_python_with_the_vault_on_never_sends_responses_pii_in_clear(redact, path):
    """Fix round 1 (C1): no Responses vault until Task 4, so with the vault on the runtime redacts PII one way."""
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["vault"]["enabled"] = True
    bundle["body"]["provider"]["redact_pii"] = redact
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    for name, _at, build in lc.RESPONSES_PLACES:
        call = rt.call("req-vault", world["config"]["now"])
        pre = call.pre(path, {}, _compact(build(lc.PII_ONLY)))
        assert pre["action"] == "forward", (name, pre["refuse"])
        assert pre["body"] is not None and lc.EMAIL.encode() not in pre["body"], name
        call.close()


def _send(addr, method, path, body):
    import http.client
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request(method, path, body=None if body is None else json.dumps(body).encode(),
              headers={"Content-Type": "application/json", "User-Agent": "openai-python/1.0"})
    r = c.getresponse()
    return r.status, r.read()


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/responses/compact/x"), ("POST", "/v1/responses/a/b/c"), ("POST", "/v1/%72esponses/compact/x"),
    ("POST", "/v1/responses/resp_1/input_items/x")])
def test_the_proxy_refuses_every_ungoverned_responses_path(live, method, path):
    """Fix round 1 (I1), kept since Tasks 6 / 12 governed the stored and Conversations routes: whatever is still not
    governed (subpaths of compact, unknown subpaths, a percent-encoded spelling of one) is refused 400 `responses_path_unsupported`
    and nothing reaches the upstream."""
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    status, raw = _send(addr, method, path, lc._resp(f"key {lc.AWS}"))
    assert status == 400 and len(_Up.bodies) == n, (method, path, status)
    assert json.loads(raw)["error"]["code"] == "responses_path_unsupported"


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/v1/responses/resp_1/cancel", "stored"), ("POST", "/v1/%72esponses/resp_1/cancel", "stored"),
    ("GET", "/v1/responses/resp_1", "stored"), ("GET", "/v1/responses/resp_1/input_items", "stored"),
    ("DELETE", "/v1/responses/resp_1", "stored"), ("GET", "/v1/conversations/conv_1/items", "stored"),
    ("DELETE", "/v1/conversations/conv_1/items/msg_1", "stored"),
    ("POST", "/v1/conversations", "items"), ("POST", "/v1/conversations/conv_1/items", "items")])
def test_the_governed_responses_and_conversations_paths_never_send_a_secret_or_charge(live, method, path, body):
    """Tasks 6 / 12: the stored-response routes take no body (one with a body is refused, nothing forwarded) and are
    never charged; a Conversations write goes through the request guard: its items reach the provider with the
    guard's marker, never the secret, and nothing is charged."""
    proxy, addr, sink, pg, push = live
    n, rows = len(_Up.bodies), len(pg.usage)
    sent = (lc._resp(f"key {lc.AWS}") if body == "stored" else
            {"items": [{"type": "message", "role": "user", "content": f"key {lc.AWS}"}]})
    status, raw = _send(addr, method, path, sent)
    assert lc.AWS.encode() not in b"".join(_Up.bodies[n:]), (method, path)
    assert lc.AWS.encode() not in raw, (method, path)
    if body == "stored":  # a body on a stored route: refused 400 invalid_body, nothing forwarded (Task 13 follow-up)
        assert status == 400 and len(_Up.bodies) == n, (method, path, status)
        assert json.loads(raw)["error"]["code"] == "invalid_body", (method, path, raw[:200])
    else:
        assert status == 200 and len(_Up.bodies) == n + 1 and MARKER.encode() in _Up.bodies[-1], (method, path)
    assert len(pg.usage) == rows, "never charged"


@pytest.mark.parametrize("path,body", [
    ("/v1/conversations", {"model": "gpt-4o", "input": "key SECRET"}),
    ("/v1/conversations", {"items": [], "instructions": "key SECRET"}),
    ("/v1/conversations/conv_1/items", {"items": [], "metadata": {"k": "key SECRET"}}),
    ("/v1/conversations/conv_1", {"metadata": {}, "name": "key SECRET"}),
    ("/v1/conversations", {"metadata": {"key SECRET": "v"}}),
    ("/v1/conversations", {"metadata": {"k": {"nested": "key SECRET"}}})])
def test_a_conversations_write_never_forwards_a_secret_outside_its_slots(live, runtimes, path, body):
    """C3 R4 Task 13 (fail closed): a field a Conversations write does not take is refused 400
    `responses_item_unsupported` (a metadata key or value that cannot be a scanned string: 400 `invalid_body`), in
    both placements, nothing forwarded."""
    body = json.loads(json.dumps(body).replace("SECRET", lc.AWS))
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    status, raw = _send(addr, "POST", path, body)
    assert status == 400 and len(_Up.bodies) == n and lc.AWS.encode() not in raw, (path, status)
    code = json.loads(raw)["error"]["code"]
    assert code in ("responses_item_unsupported", "invalid_body"), code
    rt, now = runtimes["block"]
    pre = rt.call("req-conv", now).pre(path, {}, _compact(body))
    assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400 and pre["refuse"]["code"] == code, pre


def test_a_clean_conversation_metadata_is_forwarded_unchanged(live, runtimes):
    proxy, addr, sink, pg, push = live
    body = {"items": [], "metadata": {"topic": "release planning"}}
    n = len(_Up.bodies)
    status, _ = _send(addr, "POST", "/v1/conversations", body)
    assert status == 200 and json.loads(_Up.bodies[n]) == body
    rt, now = runtimes["block"]
    pre = rt.call("req-conv-ok", now).pre("/v1/conversations", {}, _compact(body))
    assert pre["action"] == "forward" and pre["body"] is None


@pytest.mark.parametrize("sub", ["resp_1", "resp_1/input_items", "resp_1/cancel"])
def test_embedded_python_refuses_a_body_on_the_stored_response_calls(runtimes, sub):
    """A retrieve, its input_items and a cancel are governed (RA16 / RA17) and carry no body: one that does is refused
    invalid_body, never forwarded ungoverned. (`compact` is governed too since cc-shape Route::Compact, with a body.)"""
    rt, now = runtimes["block"]
    pre = rt.call("req-sub", now).pre(f"/v1/responses/{sub}", {}, _compact(lc._resp("hi")))
    assert pre["action"] == "refuse" and pre["refuse"]["code"] == "invalid_body"
    assert pre["refuse"]["status"] == 400


def test_input_tokens_is_scanned_in_the_proxy_and_never_charged(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))
    n, rows = len(_Up.bodies), len(pg.usage)
    status, _ = _post(addr, lc._resp(f"key {lc.AWS}"), path=lc.RESP_PATH + "/input_tokens")
    assert status == 200 and len(_Up.bodies) == n + 1
    assert lc.AWS.encode() not in _Up.bodies[-1] and MARKER.encode() in _Up.bodies[-1]
    assert _settled(proxy, len(proxy._test_handled))
    assert len(pg.usage) == rows, "a count is never charged"


def test_unknown_top_level_fields_are_forwarded_unchanged(responses_run):
    body = {**lc._resp("hi"), "brand_new_option": {"x": [1, 2]}, "store": False}
    _, fwd, step = responses_run({"id": "unk-field", "mode": "block", "path": lc.RESP_PATH, "body": body})
    assert json.loads(fwd) == body and step["action"] == "passed"


def test_a_non_object_input_is_an_invalid_body(live):
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    status, raw = _post(addr, {"model": "gpt-4o", "input": 7}, path=lc.RESP_PATH)
    assert status == 400 and json.loads(raw)["error"]["code"] == "invalid_body" and len(_Up.bodies) == n


_DUP_BODIES = {
    "first_wins_input": '{"model":"gpt-4o","input":"key %s","input":"hi"}',
    "escaped_key": '{"model":"gpt-4o","input":"hi","\u0069nput":"key %s"}',
    "nested_in_array": '{"model":"gpt-4o","input":[{"role":"user","content":"key %s","content":"hi"}]}',
}


@pytest.mark.parametrize("name", sorted(_DUP_BODIES))
def test_duplicate_key_first_wins_is_refused_by_the_proxy(live, name):
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    for path in (lc.RESP_PATH, lc.RESP_PATH + "/input_tokens", "/v1/conversations"):
        status, raw = _post_raw(addr, (_DUP_BODIES[name] % lc.AWS).encode(), path)
        assert status == 400 and json.loads(raw)["error"]["code"] == "invalid_body", (path, raw)
        assert lc.AWS.encode() not in raw
    assert len(_Up.bodies) == n, "a body with a repeated key is never forwarded"


@pytest.mark.parametrize("name", sorted(_DUP_BODIES))
def test_duplicate_key_first_wins_is_refused_by_embedded_python(runtimes, name):
    rt, now = runtimes["block"]
    raw = (_DUP_BODIES[name] % lc.AWS).encode()
    pre = rt.call("req-dup", now).pre(lc.RESP_PATH, {}, raw)
    assert pre["action"] == "refuse" and pre["refuse"]["code"] == "invalid_body"


def test_a_stale_core_refuses_a_responses_request_503(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.delattr(proxy._core, "shape_try_slots")
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "warn"))
    n = len(_Up.bodies)
    for path in (lc.RESP_PATH, lc.RESP_PATH + "/compact"):
        status, raw = _post(addr, lc._resp("hi"), path=path)
        assert status == 503 and b"secret_guard_unavailable" in raw, path
    assert len(_Up.bodies) == n, "nothing is forwarded ungoverned"


def test_the_chat_and_anthropic_bytes_are_unchanged(proxy_run):
    for case in [c for c in CASES if c["kind"] == "neither" and c["mode"] == "block"][:6]:
        sent, fwd, step = proxy_run(case)
        assert step["action"] == "passed"
        if case["family"] == "openai":
            assert fwd == sent


# ---- final review I-1: a chat body that is not a JSON object is scanned, never forwarded unscanned ----

def _post_raw(addr, raw: bytes, path):
    import http.client
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", path, body=raw, headers={"Content-Type": "application/json", "Authorization": "Bearer k"})
    r = c.getresponse()
    return r.status, r.read()


def _unparsed_bodies(text):
    msg = '{"role":"user","content":"%s"}' % text
    return {
        "trailing_comma": ('{"model":"gpt-4o","messages":[%s],}' % msg).encode(),
        "invalid_utf8": ('{"model":"gpt-4o","messages":[%s]}' % msg).encode() + b"\xff",
        "array": ('[%s]' % msg).encode(),
        "scalar": b'"%s"' % text.encode(),
    }


@pytest.mark.parametrize("kind", ["trailing_comma", "invalid_utf8", "array", "scalar"])
def test_an_unparseable_chat_body_with_a_secret_is_refused_in_block_mode(live, monkeypatch, kind):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))
    n = len(_Up.bodies)
    status, raw = _post_raw(addr, _unparsed_bodies("key " + lc.AWS)[kind], lc.OAI_PATH)
    assert status == 503 and b"secret_guard_unavailable" in raw
    assert len(_Up.bodies) == n, "the secret never reaches the provider"


@pytest.mark.parametrize("kind", ["trailing_comma", "array"])
def test_a_clean_unparseable_chat_body_is_forwarded_unchanged_but_scanned(live, monkeypatch, kind):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))
    scanned = []
    orig = proxy.cc.scan_value
    monkeypatch.setattr(proxy.cc, "scan_value", lambda *a, **k: (scanned.append(k.get("name")), orig(*a, **k))[1])
    raw = _unparsed_bodies("hello there")[kind]
    n = len(_Up.bodies)
    _Up.replies.append(OAI_REPLY)
    _post_raw(addr, raw, lc.OAI_PATH)
    assert len(_Up.bodies) == n + 1 and _Up.bodies[-1] == raw
    assert "unparsed_body" in scanned


def test_an_unparseable_chat_body_is_refused_when_the_scan_is_unavailable(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None))
    monkeypatch.delattr(proxy._core, "secret_guard_detect")
    n = len(_Up.bodies)
    status, raw = _post_raw(addr, _unparsed_bodies("hello there")["trailing_comma"], lc.OAI_PATH)
    assert status == 503 and b"secret_guard_unavailable" in raw and len(_Up.bodies) == n


# ---- Task 13 follow-up: metadata keys, JSON serde rejects ----

KEY_PLACES = [("responses create", "/v1/responses", lambda k: lc._resp("hi", metadata={k: "v"})),
              ("conversation create", "/v1/conversations", lambda k: {"items": [], "metadata": {k: "v"}}),
              ("conversation update", "/v1/conversations/conv_1", lambda k: {"metadata": {k: "v"}})]
KEY_TEXTS = {"secret": lc.AWS, "pii": lc.EMAIL, "neither": "topic"}
KEY_CASES = [(p, path, build, kind, mode) for p, path, build in KEY_PLACES for kind in KEY_TEXTS
             for mode in ("block", "warn")]


@pytest.mark.parametrize("place,path,build,kind,mode", KEY_CASES,
                         ids=[f"{c[0]} key / {c[3]} / {c[4]}" for c in KEY_CASES])
def test_a_metadata_key_is_guarded_in_both_placements(live, runtimes, monkeypatch, place, path, build, kind, mode):
    """A `metadata` key is text the provider stores and cannot be masked in place: one the secret guard would change
    (a secret in block mode, PII under redaction) refuses 400 `responses_metadata_key_refused` (a Conversations key
    that is not a plain identifier: 400 `invalid_body`), nothing forwarded; a clean key, or a secret warn mode
    forwards, is forwarded unchanged."""
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
    monkeypatch.setattr(proxy.cc, "level", "O0")  # the guard is under test, not compression (as responses_run)
    body = build(KEY_TEXTS[kind])
    refused = kind == "pii" or (kind == "secret" and mode == "block")
    code = "invalid_body" if kind == "pii" and place.startswith("conversation") else "responses_metadata_key_refused"
    _Up.replies.append(RESP_REPLY)
    n = len(_Up.bodies)
    status, raw = _send(addr, "POST", path, body)
    if refused:
        _Up.replies.clear()
        assert status == 400 and len(_Up.bodies) == n, (status, raw[:200])
        assert json.loads(raw)["error"]["code"] == code
        assert KEY_TEXTS[kind].encode() not in raw
    else:
        assert status == 200 and len(_Up.bodies) == n + 1 and json.loads(_Up.bodies[n]) == body
    rt, now = runtimes[mode]
    call = rt.call("req-key", now)
    pre = call.pre(path, {}, _compact(body))
    if refused:
        assert pre["action"] == "refuse" and pre["refuse"]["status"] == 400 and pre["refuse"]["code"] == code, pre
    else:
        assert pre["action"] == "forward" and (pre["body"] is None or json.loads(pre["body"]) == body), pre
    steps = {(x["component"] if isinstance(x, dict) else x[0]): (x["action"] if isinstance(x, dict) else x[1])
             for x in call.close()["steps"]}
    if kind == "secret" and mode == "warn":
        assert steps.get("secret_guard") == "warned", steps


@pytest.mark.parametrize("path,raw", [
    ("/v1/responses", b'{"model": "gpt-4o", "input": "hi", "temperature": NaN}'),
    ("/v1/responses", b'{"model": "gpt-4o", "input": "hi", "top_p": Infinity}'),
    ("/v1/responses", b'{"model": "gpt-4o", "input": "\ud800 lone"}'),
    ("/v1/conversations", b'{"items": [], "metadata": {"k": "\ud800"}}')])
def test_json_the_core_rejects_is_invalid_body_in_both_placements(live, runtimes, path, raw):
    import http.client
    proxy, addr, sink, pg, push = live
    n = len(_Up.bodies)
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", path, body=raw, headers={"Content-Type": "application/json", "User-Agent": "openai-python/1.0"})
    r = c.getresponse()
    out = r.read()
    assert r.status == 400 and len(_Up.bodies) == n, (r.status, out[:200])
    assert json.loads(out)["error"]["code"] == "invalid_body"
    rt, now = runtimes["block"]
    pre = rt.call("req-nan", now).pre(path, {}, raw)
    assert pre["action"] == "refuse" and pre["refuse"]["code"] == "invalid_body", pre
