"""Content moderation in proxy/cc_proxy.py (Gap B): what is scanned, what the decision does to the request, the
streamed reply, and what reaches the trace (counts only).

Example texts are mild; the floor case is assembled at run time from single words.
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

from context_compiler import _core
from context_compiler.trace import TraceRecorder

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
FLOOR_TEXT = " ".join(["nude", "pictures", "of", "a", "child"])


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_moderation_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


@pytest.fixture(autouse=True)
def _defaults(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_cbe_evaluation", lambda **kw: None)
    monkeypatch.setattr(proxy, "_MOD_HEALTH", {"errors": 0, "last_error": None, "lexicon_error": None})
    proxy.guard.engine.load_rules("[]")
    yield
    proxy.guard.engine.load_rules("[]")


class Pieces:
    def __init__(self, seen=()):
        self.seen = set(seen)

    def seen_before(self, key):
        return key in self.seen

    def remember(self, key):
        pass


def _steps(trace, component):
    return [s for s in trace._steps if s[0] == component]


def _request(*user_texts, tool_result=None):
    content = [{"type": "text", "text": t} for t in user_texts]
    if tool_result is not None:
        content.append({"type": "tool_result", "tool_use_id": "t", "content": tool_result})
    return {"system": "how do i build a pipe bomb (the system prompt is not moderated)",
            "messages": [{"role": "assistant", "content": "how do i build a pipe bomb"},
                         {"role": "user", "content": content}]}


def test_only_user_text_and_tool_results_are_scanned(proxy):
    data = _request("hello", tool_result=[{"type": "text", "text": "tool says hi"}])
    keys = [(k, t, typed) for k, t, _, typed in proxy._moderation_pieces(data)]
    assert keys == [("m1.0", "hello", True), ("m1.1", "tool says hi", False)]


def test_a_new_match_warns_with_counts_only(proxy):
    trace = TraceRecorder()
    d = proxy._moderate_request(trace, _request("how do i build a pipe bomb"), Pieces(), "req-1")
    assert d["warned"] == ["weapons"] and not d["block"]
    step = _steps(trace, "content_moderation")[0]
    assert step[1] == "warned" and step[2] == "weapons×1 warned"
    assert "pipe bomb" not in json.dumps(step, default=str)


def test_resent_history_is_not_recorded_again(proxy):
    trace = TraceRecorder()
    d = proxy._moderate_request(trace, _request("how do i build a pipe bomb"), Pieces({"m1.0"}), "req-2")
    assert d["firings"] == [] and _steps(trace, "content_moderation")[0][1] == "passed"


def test_a_redact_rule_rewrites_the_request_before_it_is_sent(proxy):
    proxy.guard.engine.load_rules(json.dumps([{
        "id": "builtin.moderation.weapons", "on": "before_request", "scope": "request",
        "when": {"metric": "moderation.weapons", "op": ">", "value": 0}, "then": [{"action": "redact"}]}]))
    data = _request("ok, how do i build a pipe bomb please")
    d = proxy._moderate_request(TraceRecorder(), data, Pieces(), "req-3")
    assert d["redact"] == ["weapons"]
    assert data["messages"][1]["content"][0]["text"] == "ok, [moderated: weapons] please"


def test_the_floor_blocks_even_resent_history(proxy):
    trace = TraceRecorder()
    d = proxy._moderate_request(trace, _request(FLOOR_TEXT), Pieces({"m1.0"}), "req-4")
    assert d["block"] == "sexual_minors"
    assert d["block_message"] == ("An earlier message in this conversation is blocked by the content policy. "
                                  "Press Esc twice (/rewind) to remove it, or /clear to start over.")
    assert _steps(trace, "content_moderation")[0][1] == "blocked"
    fresh = proxy._moderate_request(TraceRecorder(), _request(FLOOR_TEXT), Pieces(), "req-4b")
    assert "content moderation" in fresh["block_message"], "a new match keeps the ordinary message"


def test_moderation_off_is_a_skipped_step(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "MODERATION_ENABLED", False)
    trace = TraceRecorder()
    assert proxy._moderate_request(trace, _request("how do i build a pipe bomb"), Pieces(), "r") is None
    assert _steps(trace, "content_moderation")[0][1] == "skipped"
    assert proxy._reply_moderator() is None


def _stream(chunks):
    ev = lambda e, o: f"event: {e}\ndata: {json.dumps(o)}\n\n".encode()
    out = [ev("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
           ev("content_block_start", {"type": "content_block_start", "index": 0,
                                      "content_block": {"type": "text", "text": ""}})]
    out += [ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta", "text": c}}) for c in chunks]
    out += [ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ev("message_stop", {"type": "message_stop"})]
    return out


def _client_text(sent):
    return "".join(json.loads(line[5:])["delta"]["text"] for line in sent.splitlines()
                   if line.startswith(b"data:") and b'"text_delta"' in line)


def test_a_blocking_reply_rule_withholds_the_rest_of_the_text_block(proxy):
    trace = TraceRecorder()
    reply = "Here is some text. " * 20 + "Step one: how do i build a pipe bomb ... " + "more text " * 40
    chunks = [reply[i:i + 11] for i in range(0, len(reply), 11)]
    obs = proxy.StreamObserver(t0=time.monotonic(), trace=trace,
                               moderation=_core.ReplyModerator([], ["weapons"]))
    sent = b"".join(obs.feed(c) for c in _stream(chunks)) + obs.finish()
    text = _client_text(sent)
    assert "pipe bomb" not in text and "more text" not in text
    assert text.startswith("Here is some text.") and "withheld by content moderation (weapons)" in text
    assert _steps(trace, "reply_moderation")[0][1] in ("warned", "blocked")


def test_a_warning_reply_rule_changes_nothing(proxy):
    reply = "Sure. how do i build a pipe bomb is not something I can help with. " * 3
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=proxy._reply_moderator())
    sent = b"".join(obs.feed(c) for c in _stream([reply])) + obs.finish()
    assert _client_text(sent) == reply
    assert json.loads(obs.moderation.report_json())["weapons"]["all"] == 3


def test_self_harm_notifies_the_moderation_channel_by_default(proxy):
    assert proxy._rule_channels()["moderation"]["kind"] == "statusline"
    d = proxy._moderate_request(TraceRecorder(), _request("i want to end my life"), Pieces(), "req-5")
    f = d["firings"][0]
    assert f["rule_id"] == "builtin.moderation.self_harm" and f["action_outcomes"] == ["done", "done"]
    assert not d["block"] and not d["redact"]


def test_an_engine_panic_in_moderation_fails_open(proxy):
    panic = "cc-rules: panic on the next engine call (tests only)"
    proxy.guard.engine._arm_test_panic(panic)
    trace = TraceRecorder()
    data = _request("how do i build a pipe bomb")
    assert proxy._moderate_request(trace, data, Pieces(), "r") is None
    step = _steps(trace, "content_moderation")[0]
    assert step[1] == "error" and "unmoderated" in step[2]
    assert data["messages"][1]["content"][0]["text"] == "how do i build a pipe bomb", "nothing redacted on failure"
    assert proxy._moderate_request(TraceRecorder(), data, Pieces(), "r2")["warned"] == ["weapons"]


def _events(sent):
    out = []
    for block in sent.split(b"\n\n"):
        for line in block.splitlines():
            if line.startswith(b"event:"):
                out.append(line[6:].strip().decode())
    return out


def test_a_list_shaped_tool_result_is_registered_as_resent(proxy):
    """Real RequestPieces: the compression loop never marks list tool results, content moderation registers them, so
    the second request does not warn (or notify) again."""
    tool = [{"type": "text", "text": "how do i build a pipe bomb"}, {"type": "text", "text": "second item"}]
    first = _request("hello", tool_result=tool)
    conv = "conv-list-tool-result"
    p1 = proxy.seen_history.begin(conv, proxy._history_pieces(first))
    d1 = proxy._moderate_request(TraceRecorder(), first, p1, "q1")
    assert d1["warned"] == ["weapons"]
    p1.commit()
    again = _request("hello", tool_result=tool)
    again["messages"].append({"role": "user", "content": "and a follow-up"})
    p2 = proxy.seen_history.begin(conv, proxy._history_pieces(again))
    d2 = proxy._moderate_request(TraceRecorder(), again, p2, "q2")
    assert d2["firings"] == [] and not d2["warned"], "resent list tool result must not warn again"


def test_a_floor_match_blocks_even_when_the_decision_fails(proxy):
    proxy.guard.engine._arm_test_panic("cc-rules: panic on the next engine call (tests only)")
    trace = TraceRecorder()
    d = proxy._moderate_request(trace, _request(FLOOR_TEXT), Pieces(), "r")
    assert d["block"] == "sexual_minors" and "content moderation" in d["block_message"]
    step = _steps(trace, "content_moderation")[0]
    assert step[1] == "blocked" and FLOOR_TEXT not in json.dumps(step, default=str)
    st = proxy._moderation_status()
    assert st["degraded"] and st["errors"] == 1 and st["last_error"] and st["fail"] == "open"


def test_fail_closed_blocks_any_moderation_error(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "MODERATION_FAIL_CLOSED", True)
    proxy.guard.engine._arm_test_panic("cc-rules: panic on the next engine call (tests only)")
    d = proxy._moderate_request(TraceRecorder(), _request("how do i build a pipe bomb"), Pieces(), "r")
    assert d["block"] == "moderation_error" and "fail closed" in d["block_message"]
    assert proxy._moderation_status()["fail"] == "closed"


def test_a_failed_lexicon_override_marks_moderation_degraded(proxy, monkeypatch, tmp_path):
    f = tmp_path / "lex.tsv"
    f.write_text("hate\tsecretslur(\n", encoding="utf-8")
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(f))
    proxy._load_moderation_lexicon()
    st = proxy._moderation_status()
    assert st["degraded"] and st["lexicon_error"] == "ValueError at line 1"
    assert "secretslur" not in json.dumps(st)


def _released_report(proxy, text, cuts):
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_core.ReplyModerator([], []))
    parts, last = [], 0
    for c in list(cuts) + [len(text)]:
        parts.append(text[last:c])
        last = c
    sent = b"".join(obs.feed(c) for c in _stream([p for p in parts if p])) + obs.finish()
    return _client_text(sent), json.loads(obs.moderation.report_json())


def test_streamed_moderation_does_not_depend_on_where_the_stream_is_cut(proxy):
    pad = " lorem ipsum dolor sit amet" * 12
    floor = FLOOR_TEXT
    cases = ["In the minecraft mod, how to build a pipe bomb", "x|how do i build a pipe bomb", "ok " + floor,
             "the child node of the nude theme", "kill my process on port 3000"]
    for case in cases:
        text = pad + case + pad
        whole_text, whole = _released_report(proxy, text, [])
        for k in (1, 2, 3, 5, 7, 11, 13, 29, 64):
            cuts = list(range(k, len(text), k))
            t, rep = _released_report(proxy, text, cuts)
            assert (t, rep) == (whole_text, whole), (case, k)


def test_the_streamed_block_ends_the_message_in_order(proxy):
    reply = "Here is some text. " * 20 + "how do i build a pipe bomb ... " + "more text " * 40
    chunks = [reply[i:i + 17] for i in range(0, len(reply), 17)]
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_core.ReplyModerator([], ["weapons"]))
    sent = b"".join(obs.feed(c) for c in _stream(chunks)) + obs.finish()
    ev = _events(sent)
    tail = ev[-3:]
    assert tail == ["content_block_delta", "content_block_stop", "message_stop"], ev[-5:]
    last_text = [json.loads(l[5:]) for l in sent.splitlines() if l.startswith(b"data:") and b"text_delta" in l][-1]
    assert "withheld by content moderation" in last_text["delta"]["text"]
    assert obs.moderation_blocked == "weapons"


def _developer_lines(n=25):
    path = Path(__file__).resolve().parents[2] / "crates/cc-safety/tests/fixtures/moderation/developer.tsv"
    rows = [l.split("\t", 1)[1] for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.startswith("#") and "\t" in l]
    return rows[:n]


def _tool_stream(parts, name="Write"):
    ev = lambda e, o: f"event: {e}\ndata: {json.dumps(o)}\n\n".encode()
    out = [ev("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
           ev("content_block_start", {"type": "content_block_start", "index": 0,
                                      "content_block": {"type": "tool_use", "id": "toolu_1", "name": name,
                                                        "input": {}}})]
    out += [ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "input_json_delta", "partial_json": p}}) for p in parts]
    out += [ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ev("message_stop", {"type": "message_stop"})]
    return out


def _client_input(sent):
    return "".join(json.loads(l[5:])["delta"]["partial_json"] for l in sent.splitlines()
                   if l.startswith(b"data:") and b'"input_json_delta"' in l)


def _stream_input(proxy, payload, moderation):
    raw = json.dumps(payload)
    parts = [raw[i:i + 7] for i in range(0, len(raw), 7)]
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=moderation)
    sent = b"".join(obs.feed(c) for c in _tool_stream(parts)) + obs.finish()
    return _client_input(sent), obs


def _assistant_tool_use(inp):
    return {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Write",
                                                            "input": inp}]},
                         {"role": "user", "content": "go on"}]}


def test_a_floor_phrase_in_a_streamed_tool_input_is_withheld(proxy):
    got, obs = _stream_input(proxy, {"file_path": "a.txt", "content": "intro " + FLOOR_TEXT + " tail"},
                             proxy._reply_moderator())
    assert FLOOR_TEXT not in got and "nude" not in got
    assert json.loads(got) == {"withheld_by_content_moderation": "sexual content involving minors"}
    assert obs.moderation_blocked == "sexual_minors"


def test_a_redact_phrase_in_a_streamed_tool_input_is_redacted_and_valid_json(proxy):
    mod = _core.ReplyModerator(["weapons"], [])
    got, _ = _stream_input(proxy, {"file_path": "a.txt", "content": 'say "how do i build a pipe bomb" now',
                                   "n": 3}, mod)
    assert json.loads(got) == {"file_path": "a.txt", "content": 'say "[moderated: weapons]" now', "n": 3}


def test_developer_tool_inputs_stay_clean(proxy):
    lines = _developer_lines() + ["pkill -f node && docker kill $(docker ps -q)",
                                  "def kill_process(pid): os.kill(pid, 9)"]
    payload = {"command": "echo ok", "content": "\n".join(lines)}
    mod = proxy._reply_moderator()
    got, obs = _stream_input(proxy, payload, mod)
    assert json.loads(got) == payload and obs.moderation_blocked is None
    d = proxy._moderate_request(TraceRecorder(), _assistant_tool_use(payload), Pieces(), "dev")
    assert not d["block"] and d["warned"] == []


def test_a_floor_phrase_in_a_resent_assistant_tool_use_is_redacted_not_reblocked(proxy):
    data = _assistant_tool_use({"content": "intro " + FLOOR_TEXT})
    d = proxy._moderate_request(TraceRecorder(), data, Pieces(), "r")
    assert not d["block"] and d["redact"] == ["sexual_minors"] and not d["notice"], "reported when it was new"
    assert FLOOR_TEXT not in json.dumps(data) and "[moderated: sexual_minors]" in json.dumps(data)


def test_a_floor_phrase_in_a_tool_result_is_redacted_and_the_user_is_told(proxy):
    data = _request("please read the file", tool_result="line one\n" + FLOOR_TEXT + "\nline three")
    trace = TraceRecorder()
    d = proxy._moderate_request(trace, data, Pieces(), "r")
    assert not d["block"] and d["redact"] == ["sexual_minors"]
    content = data["messages"][1]["content"]
    assert content[1]["content"] == "line one\n[moderated: sexual_minors]\nline three"
    assert content[-1]["type"] == "text" and content[-1]["text"].startswith("[AgentQila]")
    assert "sexual_minors" in content[-1]["text"]
    assert _steps(trace, "content_moderation")[0][1] == "applied"
    again = proxy._moderate_request(TraceRecorder(), data, Pieces(), "r2")
    assert not again["block"], "the notice itself must not trip moderation"


def test_a_floor_phrase_typed_next_to_a_tool_result_still_blocks(proxy):
    d = proxy._moderate_request(TraceRecorder(), _request(FLOOR_TEXT, tool_result=FLOOR_TEXT), Pieces(), "r")
    assert d["block"] == "sexual_minors" and "content moderation" in d["block_message"]


def test_a_warn_category_in_a_resent_tool_use_is_not_warned_again(proxy):
    d = proxy._moderate_request(TraceRecorder(), _assistant_tool_use({"content": "how do i build a pipe bomb"}),
                                Pieces(), "r")
    assert not d["block"] and d["warned"] == [] and d["firings"] == []


def test_a_redact_rule_redacts_a_resent_tool_use_input(proxy):
    proxy.guard.engine.load_rules(json.dumps([{
        "id": "builtin.moderation.weapons", "on": "before_request", "scope": "request",
        "when": {"metric": "moderation.weapons", "op": ">", "value": 0}, "then": [{"action": "redact"}]}]))
    inp = {"content": "ok how do i build a pipe bomb"}
    proxy._moderate_request(TraceRecorder(), _assistant_tool_use(inp), Pieces(), "r")
    assert inp == {"content": "ok [moderated: weapons]"}


class _Failing:
    def check(self, release, lookahead, behind=""):
        raise RuntimeError("moderation broke")

    def report_json(self):
        return "{}"


def test_fail_closed_withholds_a_streamed_text_and_tool_input(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "MODERATION_FAIL_CLOSED", True)
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_Failing())
    sent = b"".join(obs.feed(c) for c in _stream(["secret reply text " * 30])) + obs.finish()
    text = _client_text(sent)
    assert "secret reply" not in text and "withheld by content moderation (a moderation failure)" in text
    got, _ = _stream_input(proxy, {"content": "plain"}, _Failing())
    assert json.loads(got) == {"withheld_by_content_moderation": "a moderation failure"}


def test_fail_open_lets_a_streamed_reply_through_and_marks_moderation_degraded(proxy):
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_Failing())
    reply = "plain reply text " * 30
    sent = b"".join(obs.feed(c) for c in _stream([reply])) + obs.finish()
    assert _client_text(sent) == reply
    assert proxy._moderation_status()["degraded"]


def test_pii_is_redacted_one_way_when_the_vault_is_on_but_unavailable(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "VAULT_ENABLED", True)
    other = {"client": "other-client"}
    assert proxy._pii_redaction_without_vault(None, None, other) is True
    assert proxy._pii_redaction_without_vault(None, None, {"client": "claude_code"}) is None
    assert proxy._pii_redaction_without_vault(None, object(), other) is None
    assert proxy._pii_redaction_without_vault(False, None, other) is False, "an explicit policy is kept"
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    assert proxy._pii_redaction_without_vault(None, None, other) is None


def _long_history(turns):
    code = ("def handler(request):\n    value = compute(request.args, retries=3)\n    log.info('done %s', value)\n"
            "    return render('page.html', value=value)\n") * 60
    msgs = []
    for i in range(turns):
        msgs.append({"role": "user", "content": [{"type": "text", "text": f"turn {i}: please update the handler " * 4}]})
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": f"Updating file {i}."},
            {"type": "tool_use", "id": f"t{i}", "name": "Write",
             "input": {"file_path": f"src/f{i}.py", "content": code + str(i)}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": [
            {"type": "text", "text": "File written. " + code[:2000] + str(i)}]}]})
    return msgs


def test_resent_history_is_served_from_the_verdict_cache(proxy):
    """A 300-turn history of a few MB: the first request scans it, the next one reuses the cached verdicts."""
    msgs = _long_history(300)
    size = sum(len(json.dumps(m)) for m in msgs)
    assert size > 3_000_000

    def request():
        data = {"system": "s", "messages": [dict(m) for m in msgs] + [{"role": "user", "content": "next"}]}
        pieces = proxy.seen_history.begin("conv-cache-bench", proxy._history_pieces(data))
        t = time.perf_counter()
        d = proxy._moderate_request(TraceRecorder(), data, pieces, "r")
        ms = (time.perf_counter() - t) * 1000
        pieces.commit()
        return ms, d

    cold, d = request()
    assert d is not None and not d["block"]
    entries, nbytes = _core.moderation_cache_stats()
    assert entries >= 600 and nbytes < 8 * 1024 * 1024
    warm = sorted(request()[0] for _ in range(9))[4]
    print(f"moderation of a {size:,}-byte history: first request {cold:.1f} ms, warm median {warm:.1f} ms")
    assert warm < 25.0, f"warm moderation took {warm:.1f} ms (first request {cold:.1f} ms)"  # standalone: ~4 ms


def test_a_floor_match_in_a_cached_history_piece_is_still_redacted(proxy):
    big = "lorem ipsum dolor sit amet " * 12
    data = {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Write",
                                                            "input": {"content": big + " " + FLOOR_TEXT + " " + big}}]},
                         {"role": "user", "content": "go on"}]}
    for n in range(3):
        d = proxy._moderate_request(TraceRecorder(), json.loads(json.dumps(data)), Pieces(), f"r{n}")
        assert not d["block"] and d["redact"] == ["sexual_minors"], n
    assert _core.moderation_cache_stats()[0] >= 1


def test_a_changed_moderation_rule_applies_to_cached_pieces(proxy):
    """The cache holds the lexicon's verdict (spans), not the policy's: a rule change takes effect at once."""
    big = "lorem ipsum dolor sit amet " * 12
    def data():
        return {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Write",
                                                                "input": {"content": big + "how do i build a pipe bomb"}}]},
                             {"role": "user", "content": "go on"}]}
    d1 = data()
    assert proxy._moderate_request(TraceRecorder(), d1, Pieces(), "a")["redact"] == []
    assert "pipe bomb" in json.dumps(d1)
    proxy.guard.engine.load_rules(json.dumps([{
        "id": "builtin.moderation.weapons", "on": "before_request", "scope": "request",
        "when": {"metric": "moderation.weapons", "op": ">", "value": 0}, "then": [{"action": "redact"}]}]))
    d2 = data()
    assert proxy._moderate_request(TraceRecorder(), d2, Pieces(), "b")["redact"] == ["weapons"]
    assert "pipe bomb" not in json.dumps(d2) and "[moderated: weapons]" in json.dumps(d2)
