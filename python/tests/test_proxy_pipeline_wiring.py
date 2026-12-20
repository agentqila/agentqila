"""Every proxy stage is traced, with few rows: run / turn, rule actions, auto cache, tool calls and the recording stages.

Auto cache is tested end to end against a fake upstream with request bodies in the shapes the proxy receives
(fixtures/auto_cache_requests.json). Advisory (the default) leaves the bytes unchanged and reports what it would add
and the estimated saving; apply (opt-in per provider+client in "policies") adds breakpoints only for a client that
sets none (never Claude Code), at most four, never below the model's minimum, never on a one-shot call, and stably:
turn N+1's previous-user breakpoint is turn N's tail. Decisions carry counts, never content. No real API is called.
"""
import copy
import json
import time
from pathlib import Path

import pytest

from context_compiler import pipeline_steps
from context_compiler.trace import COMPONENT_IDS, RECORDING_COMPONENTS, SUB_STAGE_HOSTS, TraceRecorder
from context_compiler.trace_content import ContentRecord
from test_proxy_trace import _post, _Upstream, live, proxy  # noqa: F401  (fixtures)

FIX = json.loads((Path(__file__).parent / "fixtures" / "auto_cache_requests.json").read_text(encoding="utf-8"))
SECRET_WORD = "zebracorn"  # appears only in prompt text: it must never reach a trace decision
LONG = "".join(f"Guideline {i}: answers cite document {i * 7} of the {SECRET_WORD} handbook, section {i % 13}.\n"
               for i in range(160))
SDK = {"User-Agent": "anthropic-python/1.2.0"}
AQ = {"User-Agent": "claude-cli/2.1.291 (external, cli)"}
APPLY = {"anthropic+sdk": {"auto_cache": "apply"}}
#: Rows per request of a Claude Code request through this fixture on the base commit (d4501a84): provider_policy,
#: tool_decisions, prompt_scoring, ask_first, the nine content rows, cache_check, runaway_guard, forward,
#: response_scan, usage_record.
BASE_ROWS = 18
#: Rows response-safety adds to every request: content_moderation, pii_vault (the vault is on by default),
#: reply_moderation and vault_restore.
SAFETY_ROWS = 4


def _body(name):
    b = copy.deepcopy(FIX[name])
    return json.loads(json.dumps(b).replace("@@LONG@@", json.dumps(LONG)[1:-1]))


def _wait(fn, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


def _settled(proxy, n):
    return _wait(lambda: len(proxy._test_handled) >= n and proxy.trace_writer.drain(0))


def _rows(sink, component):
    return [r for r in sink.rows if r["component"] == component]


def _stage(sink, stage):
    """A sub-stage's entries, from its host rows' detail["stages"]."""
    host = SUB_STAGE_HOSTS[stage]
    return [json.loads(r["detail"])["stages"][stage] for r in _rows(sink, host)
            if stage in json.loads(r["detail"]).get("stages", {})]


def _markers(raw):
    return raw.count(b'"cache_control"')


# ── auto cache: advisory by default ──

def test_advisory_by_default_leaves_the_bytes_and_prices_the_plan(live, monkeypatch):
    proxy, addr, sink, _ = live
    body = _body("sdk_agent")
    assert _post(addr, body, SDK)[0] == 200
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", {"anthropic+sdk": {"auto_cache": "off"}})
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[0] == _Upstream.bodies[1] and _markers(_Upstream.bodies[0]) == 0  # advisory: unchanged
    rows = _rows(sink, "auto_cache")
    assert len(rows) == 1  # off by config: no row
    row = rows[0]
    assert row["action"] == "passed"
    assert row["decision"].startswith("advisory: would add 3 breakpoint(s); est. prefix read ≈")
    assert "tok/turn after turn 1, ≈$" in row["decision"] and row["decision"].endswith(" saved/turn")
    d = json.loads(row["detail"])
    assert d["mode"] == "advisory" and d["est_read_tokens"] > 1024 and d["est_usd_saved_per_turn"] > 0


def test_saving_uses_the_model_prices():
    from context_compiler.llm_usage import cost_parts
    m = "claude-sonnet-5-5"
    usd = pipeline_steps.cache_saving_per_turn(m, 10_000, 1_000)
    want = (cost_parts(m, 10_000, 0)["input"] - cost_parts(m, 0, 0, cache_read=10_000)["cache_read"]
            - (cost_parts(m, 0, 0, cache_write=1_000)["cache_write"] - cost_parts(m, 1_000, 0)["input"]))
    assert usd == pytest.approx(want) and usd > 0


# ── auto cache: apply mode, end to end ──

def test_apply_adds_breakpoints_on_system_and_the_turns(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    assert _post(addr, _body("sdk_agent"), SDK)[0] == 200
    assert _settled(proxy, 1)
    sent = json.loads(_Upstream.bodies[0])
    # The system prompt string became one text block carrying the marker; the previous user turn and the last
    # message carry one each. The tools come first and are far below the minimum: no marker there.
    assert isinstance(sent["system"], list) and sent["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert all("cache_control" not in t for t in sent["tools"])
    assert sent["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert _markers(_Upstream.bodies[0]) == 3
    row = _rows(sink, "auto_cache")[0]
    assert row["action"] == "applied"
    assert row["decision"].startswith("apply: added 3 breakpoint(s) (3 breakpoint(s): system, message, message)")
    d = json.loads(row["detail"])
    assert d["mode"] == "apply" and d["min_tokens"] == 1024 and len(d["breakpoints"]) == 3
    assert all(bp["prefix_tokens"] >= d["min_tokens"] for bp in d["breakpoints"])
    assert sent["system"][0]["text"].startswith("Guideline 0:")  # the text itself is untouched


def test_apply_long_tools_get_a_marker_and_four_is_the_most(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    body = _body("sdk_agent")
    body["tools"][0]["description"] = LONG.replace(SECRET_WORD, "x")
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 1)
    sent = json.loads(_Upstream.bodies[0])
    assert sent["tools"][-1]["cache_control"] == {"type": "ephemeral"} and "cache_control" not in sent["tools"][0]
    assert _markers(_Upstream.bodies[0]) == 4
    assert "4 breakpoint(s): tools, system, message, message" in _rows(sink, "auto_cache")[0]["decision"]


def test_apply_skips_a_one_shot_call(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    body = {"model": "claude-sonnet-5-5", "max_tokens": 64, "system": LONG,
            "messages": [{"role": "user", "content": "one question"}]}
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 0
    row = _rows(sink, "auto_cache")[0]
    assert row["action"] == "skipped" and row["decision"].startswith("apply: one-shot call")


def test_apply_breakpoints_are_stable_across_turns(live, monkeypatch):
    """Turn N+1's previous-user breakpoint is turn N's tail (same message and block): the entry turn N wrote is the
    one turn N+1 reads."""
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    msgs = [{"role": "user", "content": "What changed in the release notes?"}]
    turns = []
    for i in range(4):
        msgs = msgs + [
            {"role": "assistant", "content": [{"type": "text", "text": f"Step {i}."},
                                              {"type": "tool_use", "id": f"toolu_{i}", "name": "search",
                                               "input": {"q": f"query {i}"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}",
                                          "content": f"result {i}: document {i * 3}"}]}]
        turns.append({"model": "claude-sonnet-5-5", "max_tokens": 64, "system": LONG,
                      "messages": copy.deepcopy(msgs)})
    for t in turns:
        assert _post(addr, t, SDK)[0] == 200
    assert _settled(proxy, len(turns))
    plans = [json.loads(r["detail"])["breakpoints"] for r in _rows(sink, "auto_cache")]
    assert len(plans) == len(turns) and all(r["action"] == "applied" for r in _rows(sink, "auto_cache"))
    for prev, cur in zip(plans, plans[1:]):
        tail = prev[-1]
        prev_user = [b for b in cur if b["kind"] == "message"][-2]
        assert (prev_user["index"], prev_user["block"]) == (tail["index"], tail["block"])
    # and the marker is where the plan says, on the bytes sent
    for raw, plan in zip(_Upstream.bodies, plans):
        sent = json.loads(raw)
        for b in plan:
            if b["kind"] == "message":  # block None: string content, sent as one marked text block
                block = sent["messages"][b["index"]]["content"][b["block"] or 0]
                assert block["cache_control"] == {"type": "ephemeral"}


def test_claude_code_is_never_given_markers_and_writes_no_row(live):
    proxy, addr, sink, _ = live
    body = _body("claude_code")
    assert _post(addr, body, AQ)[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == _markers(json.dumps(body).encode()) == 3
    assert _rows(sink, "auto_cache") == []  # off by policy for anthropic+claude_code


def test_a_client_with_its_own_markers_is_left_alone(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    body = _body("sdk_agent")
    body["messages"][-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 1
    row = _rows(sink, "auto_cache")[0]
    assert (row["action"], row["decision"]) == ("skipped", "apply: client sets its own cache_control (1 marker(s))")


def test_a_short_prompt_is_not_cached(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    body = _body("sdk_short")
    body["messages"] = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                        {"role": "user", "content": "What is 2 + 2?"}]
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 0
    row = _rows(sink, "auto_cache")[0]
    assert row["action"] == "skipped" and row["decision"].startswith("apply: nothing long enough")


def test_a_non_anthropic_request_writes_no_auto_cache_row(live):
    proxy, addr, sink, _ = live
    import http.client
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", "/v1/messages", body=json.dumps(_body("sdk_agent")).encode(),
              headers={"Content-Type": "application/json", **SDK})  # no anthropic-version: provider generic
    assert c.getresponse().status == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 0 and _rows(sink, "auto_cache") == []


def test_count_tokens_is_not_given_markers(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES", APPLY)
    assert _post(addr, _body("sdk_agent"), SDK, path="/v1/messages/count_tokens")[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 0
    assert _rows(sink, "auto_cache") == []  # count_tokens is no Anthropic Messages call to the policy: off


def test_an_old_extension_is_a_skip_checked_once(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(pipeline_steps, "_PLANNER", False)  # as found missing by the first request
    assert _post(addr, _body("sdk_agent"), SDK)[0] == 200
    assert _settled(proxy, 1)
    row = _rows(sink, "auto_cache")[0]
    assert (row["action"], row["decision"]) == ("skipped", "extension too old (rebuild the Rust extension)")


def test_an_auto_cache_failure_forwards_the_bytes_unchanged(live, monkeypatch):
    proxy, addr, sink, _ = live

    def boom(*a, **k):
        raise RuntimeError("planner broke")
    monkeypatch.setattr(pipeline_steps, "auto_cache_step", boom)
    assert _post(addr, _body("sdk_agent"), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _markers(_Upstream.bodies[0]) == 0
    row = _rows(sink, "auto_cache")[0]
    assert row["action"] == "error" and "forwarded unchanged" in row["decision"]


def test_the_temp_cache_control_diagnostic_is_gone():
    src = (Path(__file__).resolve().parents[2] / "proxy" / "cc_proxy.py").read_text(encoding="utf-8")
    assert "TEMP diagnostic" not in src and "cache_control present in request body" not in src


# ── every stage is traced, in few rows ──

def test_one_request_records_every_stage_in_few_rows(live):
    proxy, addr, sink, _ = live
    assert _post(addr, _body("sdk_agent"), SDK)[0] == 200
    assert _settled(proxy, 1)
    comps = [r["component"] for r in sink.rows]
    assert len(comps) == len(set(comps))  # one row per component
    for c in ("provider_policy", "tool_decisions", "cache_check", "runaway_guard", "auto_cache", "forward",
              "response_scan", "usage_record", "recording"):
        assert c in comps, c
    for c in ("run_tracker", "tool_calls", "rule_actions", *RECORDING_COMPONENTS):
        assert c not in comps, c  # in a host row's detail, or no row when nothing acted
    assert all(SECRET_WORD not in r["decision"] and SECRET_WORD not in r["detail"] for r in sink.rows)
    rt = _stage(sink, "run_tracker")
    assert len(rt) == 1 and rt[0]["state"] == "passed" and rt[0]["note"].startswith("turn 1: ")
    assert _stage(sink, "tool_calls") == [{"state": "passed", "count": 0, "note": "no tool calls"}]
    # live fixture: a trace writer with a sink (stores), no exporter, no pusher; content storage and debug log off:
    # those are off by config and have no entry
    stages = json.loads(_rows(sink, "recording")[0]["detail"])["stages"]
    assert set(stages) == {"cbe_eval", "runs_db"} or set(stages) == {"cbe_eval", "runs_db", "live_feed"}
    assert stages["runs_db"]["state"] == "queued" and stages["runs_db"]["note"].startswith("trace steps")
    assert stages["cbe_eval"] == {"state": "skipped", "count": 0, "note": "CBE unavailable (Rust extension)"}
    # rows come out in pipeline order
    order = [COMPONENT_IDS.index(c) for c in comps]
    assert order == sorted(order)


def test_rows_per_request(live, monkeypatch):
    """Claude Code (auto cache off): one row over the base (recording). An SDK client (auto cache advisory): two."""
    proxy, addr, sink, _ = live
    assert _post(addr, _body("claude_code"), AQ)[0] == 200
    assert _settled(proxy, 1)
    cc_rows = len(sink.rows)
    assert _post(addr, _body("sdk_agent"), SDK)[0] == 200
    assert _settled(proxy, 2)
    sdk_rows = len(sink.rows) - cc_rows
    print(f"rows per request: claude_code {cc_rows}, sdk {sdk_rows} (base {BASE_ROWS} + safety {SAFETY_ROWS})")
    assert cc_rows <= BASE_ROWS + SAFETY_ROWS + 1 and sdk_rows <= BASE_ROWS + SAFETY_ROWS + 2


def test_guard_off_writes_no_rule_actions_row(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    assert _post(addr, _body("sdk_short"), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _rows(sink, "rule_actions") == [] and _rows(sink, "runaway_guard")[0]["action"] == "skipped"


def test_an_unparsed_body_skips_the_run_tracker(live):
    proxy, addr, sink, _ = live
    assert _post(addr, None, SDK, raw=b"{not json")[0] in (200, 400, 502)
    assert _settled(proxy, 1)
    assert _stage(sink, "run_tracker") == [{"state": "skipped", "count": 0, "note": "request body not parsed"}]


def test_streamed_tool_calls_are_counted(proxy):
    trace = TraceRecorder()
    obs = proxy.StreamObserver(t0=time.monotonic(), trace=trace)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "Bash"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t2", "name": "Task"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_stop"},
    ]
    for e in events:
        obs.feed(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
    obs.finish()
    row = next(r for r in trace.rows() if r["component"] == "response_scan")
    tc = json.loads(row["detail"])["stages"]["tool_calls"]
    assert tc["count"] == 2 and tc["note"].startswith("2 tool call(s) issued, 1 subagent spawn(s)")


# ── helpers, without the proxy ──

def test_apply_cache_plan_turns_strings_into_marked_blocks():
    data = {"system": "S", "tools": [{"name": "a"}], "messages": [{"role": "user", "content": "q"},
                                                                  {"role": "user", "content": [{"type": "text",
                                                                                                "text": "x"}]}]}
    n = pipeline_steps.apply_cache_plan(data, [
        {"kind": "tools", "index": 0, "block": None}, {"kind": "system", "index": None, "block": None},
        {"kind": "message", "index": 0, "block": None}, {"kind": "message", "index": 1, "block": 0},
        {"kind": "bogus", "index": 0, "block": None}])
    assert n == 4
    assert data["system"] == [{"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}}]
    assert data["messages"][0]["content"] == [{"type": "text", "text": "q", "cache_control": {"type": "ephemeral"}}]
    assert data["messages"][1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert data["tools"][0]["cache_control"] is not data["messages"][1]["content"][0]["cache_control"]


def test_policy_modes():
    from context_compiler.provider_policy import resolve_policy
    h = [("anthropic-version", "2023-06-01")]
    sdk = h + [("User-Agent", "anthropic-python/1")]
    mode = pipeline_steps.auto_cache_mode
    assert mode(resolve_policy("claude-opus-5-5", "/v1/messages", sdk)) == "advisory"
    assert mode(resolve_policy("claude-opus-5-5", "/v1/messages", h + [("User-Agent", "claude-cli/2")])) == "off"
    assert mode(resolve_policy("claude-opus-5-5", "/v1/messages", sdk, overrides=APPLY)) == "apply"
    assert mode({"rules": {"auto_cache": True}}) == "advisory" and mode(None) == "off"


class _Writer:
    def __init__(self, stores=True, exporter=None):
        self.stores, self.exporter = stores, exporter


def _rec(recorded, stored):
    return ContentRecord("p", "tool", "Bash", None, "", "", "skipped", "", 0, 1, False, "", "", 1, recorded, stored)


def test_recording_is_one_row_with_a_state_and_count_per_stage():
    t = TraceRecorder()
    t.content = [_rec(True, True), _rec(True, True), _rec(False, False)]
    t.recorded["cbe"] = "queued"
    t.tool_decisions = [{}]
    pipeline_steps.recording_steps(t, writer=_Writer(exporter=object()), store_content=True,
                                   content_protection="redacted", debug_log=True, live_feed=True, cbe_available=True)
    rows = [r for r in t.rows() if r["component"] in ("recording", *RECORDING_COMPONENTS)]
    assert [r["component"] for r in rows] == ["recording"]
    st = json.loads(rows[0]["detail"])["stages"]
    assert st == {
        "cbe_eval": {"state": "queued", "count": 1, "note": "reply for evaluation"},
        "content_store": {"state": "queued", "count": 2, "note": "2 content pair(s) (redacted)"},
        "debug_log": {"state": "written", "count": 3, "note": "3 entries (redacted)"},
        "runs_db": {"state": "queued", "count": 2, "note": "trace steps, 1 tool decision(s), 2 packet(s)"},
        "otel_export": {"state": "queued", "count": 1, "note": "request record, 1 tool decision(s)"},
        "live_feed": {"state": "queued", "count": 2, "note": "2 packet(s) for the dashboard"},
    }
    assert rows[0]["action"] == "applied"
    assert {s["state"] for s in st.values()} <= {"queued", "written", "skipped", "error"}


def test_a_content_store_gate_failure_is_an_error():
    t = TraceRecorder()
    t.content = [_rec(True, False), _rec(True, True)]
    pipeline_steps.recording_steps(t, writer=None, store_content=True, content_protection="redacted",
                                   debug_log=False, live_feed=False, cbe_available=True)
    row = next(r for r in t.rows() if r["component"] == "recording")
    st = json.loads(row["detail"])["stages"]
    assert row["action"] == "error" and list(st) == ["content_store"]
    assert st["content_store"] == {"state": "error", "count": 1,
                                   "note": "1 content pair(s) not stored (storage gate failed)"}


def test_everything_off_by_config_writes_no_recording_row():
    t = TraceRecorder()
    pipeline_steps.recording_steps(t, writer=None, store_content=False, content_protection=None, debug_log=False,
                                   live_feed=False, cbe_available=False)
    assert t.rows() == []


def test_rule_actions_row_only_when_actions_were_queued():
    class D:
        firings = [{"rule_id": "r", "mode": "enforce"}, {"rule_id": "s", "mode": "shadow"}]
        actions = [{"action": "notify"}, {"action": "notify"}, {"action": "tag"}]
    t = TraceRecorder()
    pipeline_steps.rule_actions_step(t, D())
    row = t.rows()[0]
    assert row["action"] == "applied" and row["decision"] == "2 rule firing(s), 1 enforced; queued: notify ×2, tag ×1"

    class Quiet:
        firings = [{"rule_id": "r", "mode": "enforce"}]
        actions = []
    t = TraceRecorder()
    pipeline_steps.rule_actions_step(t, Quiet())
    assert t.rows() == []


@pytest.mark.parametrize("ctx,expect", [
    (dict(turn_seq=3, new_turn=True), "turn 3: new turn"),
    (dict(turn_seq=3, new_turn=False), "turn 3: loop request"),
    (dict(turn_seq=3, retry=True), "turn 3: retry of the turn prompt"),
    (dict(turn_seq=1, new_turn=True, parent_run_id="p"), "subagent run, turn 1: new turn"),
    (dict(turn_seq=0, counted=False), "linked, not counted (count_tokens)"),
])
def test_run_step_words(ctx, expect):
    class C:
        pass
    c = C()
    for k, v in {"turn_seq": 0, "new_turn": False, "retry": False, "parent_run_id": None, "counted": True,
                 "first_request": False, **ctx}.items():
        setattr(c, k, v)
    t = TraceRecorder()
    t.step("provider_policy", "applied", "anthropic+sdk")
    pipeline_steps.run_step(t, c)
    assert json.loads(t.rows()[0]["detail"])["stages"]["run_tracker"]["note"] == expect
